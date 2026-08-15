import os
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from dotenv import load_dotenv

DuplicateMode = Literal["rename", "replace", "allow"]
OrganizationMode = Literal["none", "type", "date"]
UpdateMode = Literal["polling", "webhook"]


@dataclass(frozen=True)
class Settings:
    telegram_bot_token: str
    telegram_api_id: int
    telegram_api_hash: str
    google_client_id: str
    google_client_secret: str
    google_redirect_uri: str
    telegram_api_base_url: str
    temp_directory: Path
    max_file_size_bytes: int
    max_concurrent_uploads: int
    upload_chunk_size: int
    duplicate_mode: DuplicateMode
    auto_create_folders: bool
    organization_mode: OrganizationMode
    update_mode: UpdateMode
    webhook_url: str | None
    webhook_secret: str | None
    oauth_state_ttl_seconds: int
    mtproto_session_ttl_seconds: int
    application_name: str
    log_level: str
    port: int

    @classmethod
    def from_env(cls) -> "Settings":
        load_dotenv()
        bot_token = _required("TELEGRAM_BOT_TOKEN")
        api_id_raw = _required("TELEGRAM_API_ID")
        api_hash = _required("TELEGRAM_API_HASH")
        try:
            api_id = int(api_id_raw)
        except ValueError as exc:
            raise ValueError("TELEGRAM_API_ID must be an integer") from exc
        if api_id <= 0:
            raise ValueError("TELEGRAM_API_ID must be positive")

        client_id = _required("GOOGLE_CLIENT_ID")
        client_secret = _required("GOOGLE_CLIENT_SECRET")
        redirect_uri = _required("GOOGLE_REDIRECT_URI")
        if not redirect_uri.startswith(("https://", "http://localhost", "http://127.0.0.1")):
            raise ValueError("GOOGLE_REDIRECT_URI must be HTTPS, localhost, or 127.0.0.1")

        duplicate_mode = os.getenv("DUPLICATE_MODE", "rename").strip().lower()
        if duplicate_mode not in {"rename", "replace", "allow"}:
            raise ValueError("DUPLICATE_MODE must be rename, replace, or allow")
        organization_mode = os.getenv("ORGANIZATION_MODE", "none").strip().lower()
        if organization_mode not in {"none", "type", "date"}:
            raise ValueError("ORGANIZATION_MODE must be none, type, or date")
        update_mode = os.getenv("UPDATE_MODE", "polling").strip().lower()
        if update_mode not in {"polling", "webhook"}:
            raise ValueError("UPDATE_MODE must be polling or webhook")

        webhook_url = os.getenv("WEBHOOK_URL", "").strip() or None
        webhook_secret = os.getenv("WEBHOOK_SECRET", "").strip() or None
        if update_mode == "webhook" and (not webhook_url or not webhook_url.startswith("https://")):
            raise ValueError("WEBHOOK_URL must be HTTPS when UPDATE_MODE=webhook")
        if update_mode == "webhook" and (not webhook_secret or len(webhook_secret) < 16):
            raise ValueError("WEBHOOK_SECRET must be at least 16 characters when UPDATE_MODE=webhook")

        chunk_size = int(os.getenv("UPLOAD_CHUNK_SIZE", str(8 * 1024 * 1024)))
        if chunk_size < 256 * 1024 or chunk_size % (256 * 1024) != 0:
            raise ValueError("UPLOAD_CHUNK_SIZE must be a multiple of 256 KiB and at least 256 KiB")

        max_file_size = int(os.getenv("MAX_FILE_SIZE_BYTES", str(2 * 1024**3)))
        if max_file_size <= 0:
            raise ValueError("MAX_FILE_SIZE_BYTES must be positive")

        return cls(
            telegram_bot_token=bot_token,
            telegram_api_id=api_id,
            telegram_api_hash=api_hash,
            google_client_id=client_id,
            google_client_secret=client_secret,
            google_redirect_uri=redirect_uri,
            telegram_api_base_url=os.getenv("TELEGRAM_API_BASE_URL", "https://api.telegram.org").rstrip("/"),
            temp_directory=Path(os.getenv("TEMP_DIRECTORY", "/tmp/telegram-drive-bot")).expanduser(),
            max_file_size_bytes=max_file_size,
            max_concurrent_uploads=max(1, int(os.getenv("MAX_CONCURRENT_UPLOADS", "1"))),
            upload_chunk_size=chunk_size,
            duplicate_mode=duplicate_mode,  # type: ignore[arg-type]
            auto_create_folders=_bool_env("AUTO_CREATE_FOLDERS", False),
            organization_mode=organization_mode,  # type: ignore[arg-type]
            update_mode=update_mode,  # type: ignore[arg-type]
            webhook_url=webhook_url,
            webhook_secret=webhook_secret,
            oauth_state_ttl_seconds=max(60, int(os.getenv("OAUTH_STATE_TTL_SECONDS", "900"))),
            mtproto_session_ttl_seconds=max(60, int(os.getenv("MTPROTO_SESSION_TTL_SECONDS", "3600"))),
            application_name=os.getenv("APPLICATION_NAME", "Telegram Drive Bot").strip() or "Telegram Drive Bot",
            log_level=os.getenv("LOG_LEVEL", "INFO").upper(),
            port=int(os.getenv("PORT", "10000")),
        )


def _required(name: str) -> str:
    value = os.getenv(name, "").strip()
    if not value:
        raise ValueError(f"{name} is required")
    return value


def _bool_env(name: str, default: bool) -> bool:
    raw = os.getenv(name)
    if raw is None:
        return default
    return raw.strip().lower() in {"1", "true", "yes", "on"}
