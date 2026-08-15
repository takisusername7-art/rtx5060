import asyncio
import secrets
from dataclasses import dataclass

from google.auth.transport.requests import Request
from google.oauth2.credentials import Credentials
from google_auth_oauthlib.flow import Flow

from config import Settings
from services.memory_store import InMemoryStore

DRIVE_SCOPES = ["https://www.googleapis.com/auth/drive"]
GOOGLE_TOKEN_URI = "https://oauth2.googleapis.com/token"
GOOGLE_REVOKE_URI = "https://oauth2.googleapis.com/revoke"


@dataclass(frozen=True)
class AuthorizationResult:
    telegram_user_id: int
    google_email: str | None
    google_subject: str | None


class GoogleAuthService:
    def __init__(self, settings: Settings, store: InMemoryStore) -> None:
        self.settings = settings
        self.store = store

    def _client_config(self) -> dict:
        return {
            "web": {
                "client_id": self.settings.google_client_id,
                "client_secret": self.settings.google_client_secret,
                "auth_uri": "https://accounts.google.com/o/oauth2/auth",
                "token_uri": GOOGLE_TOKEN_URI,
                "redirect_uris": [self.settings.google_redirect_uri],
            }
        }

    async def build_authorization_url(self, telegram_user_id: int) -> str:
        state = secrets.token_urlsafe(32)
        flow = Flow.from_client_config(self._client_config(), scopes=DRIVE_SCOPES, state=state)
        flow.redirect_uri = self.settings.google_redirect_uri
        url, _ = flow.authorization_url(
            access_type="offline",
            include_granted_scopes="true",
            prompt="consent",
            state=state,
        )
        # The library generates a PKCE verifier when creating the URL. A new
        # Flow object is created in the callback, so keep the verifier with the
        # short-lived in-memory state record.
        self.store.create_oauth_state(
            state,
            telegram_user_id,
            self.settings.oauth_state_ttl_seconds,
            code_verifier=flow.code_verifier,
        )
        return url

    async def complete_authorization(self, state: str, code: str) -> AuthorizationResult:
        oauth_state = self.store.consume_oauth_state(state)
        if oauth_state is None:
            raise ValueError("The Google authorization link is invalid or expired")
        flow = Flow.from_client_config(
            self._client_config(),
            scopes=DRIVE_SCOPES,
            state=state,
            code_verifier=oauth_state.code_verifier,
        )
        flow.redirect_uri = self.settings.google_redirect_uri
        await asyncio.to_thread(flow.fetch_token, code=code)
        credentials = flow.credentials
        if not credentials.refresh_token:
            raise ValueError("Google did not return a refresh token; reconnect and approve offline access")
        user_info = await asyncio.to_thread(self._fetch_user_info, credentials)
        self.store.save_drive_connection(
            telegram_user_id=oauth_state.telegram_user_id,
            refresh_token=credentials.refresh_token,
            google_email=user_info.get("email"),
            google_subject=user_info.get("sub"),
            granted_scopes=" ".join(credentials.scopes or DRIVE_SCOPES),
        )
        return AuthorizationResult(
            telegram_user_id=oauth_state.telegram_user_id,
            google_email=user_info.get("email"),
            google_subject=user_info.get("sub"),
        )

    def _fetch_user_info(self, credentials: Credentials) -> dict:
        if not credentials.valid or credentials.expired:
            credentials.refresh(Request())
        from googleapiclient.discovery import build

        service = build("drive", "v3", credentials=credentials, cache_discovery=False)
        about = service.about().get(fields="user(displayName,emailAddress,permissionId)").execute()
        user = about.get("user", {})
        return {"email": user.get("emailAddress"), "sub": user.get("permissionId")}

    async def get_credentials(self, telegram_user_id: int) -> Credentials:
        connection = self.store.get_drive_connection(telegram_user_id)
        if connection is None:
            raise ValueError("Google Drive is not connected")
        credentials = Credentials(
            token=None,
            refresh_token=connection.refresh_token,
            token_uri=GOOGLE_TOKEN_URI,
            client_id=self.settings.google_client_id,
            client_secret=self.settings.google_client_secret,
            scopes=DRIVE_SCOPES,
        )
        await asyncio.to_thread(credentials.refresh, Request())
        return credentials

    async def is_connected(self, telegram_user_id: int) -> bool:
        return self.store.get_drive_connection(telegram_user_id) is not None

    async def connection_summary(self, telegram_user_id: int) -> dict | None:
        connection = self.store.get_drive_connection(telegram_user_id)
        if connection is None:
            return None
        return {"email": connection.google_email, "subject": connection.google_subject}

    async def disconnect(self, telegram_user_id: int) -> None:
        connection = self.store.delete_drive_connection(telegram_user_id)
        if connection is None:
            return
        import httpx

        try:
            async with httpx.AsyncClient(timeout=15) as client:
                await client.post(GOOGLE_REVOKE_URI, params={"token": connection.refresh_token})
        except httpx.HTTPError:
            pass
