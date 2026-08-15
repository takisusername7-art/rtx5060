from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any


class UploadStatus:
    QUEUED = "queued"
    DOWNLOADING = "downloading"
    UPLOADING = "uploading"
    COMPLETE = "complete"
    FAILED = "failed"


def now_utc() -> datetime:
    return datetime.now(timezone.utc)


@dataclass
class DriveSettings:
    telegram_user_id: int
    folder_id: str | None = None
    folder_name: str | None = None
    duplicate_mode: str = "rename"
    auto_create_folders: bool = False
    organization_mode: str = "none"
    updated_at: datetime = field(default_factory=now_utc)


@dataclass
class DriveConnection:
    telegram_user_id: int
    refresh_token: str
    google_email: str | None = None
    google_subject: str | None = None
    granted_scopes: str | None = None
    updated_at: datetime = field(default_factory=now_utc)


@dataclass
class OAuthState:
    state: str
    telegram_user_id: int
    expires_at: datetime
    code_verifier: str | None = None


@dataclass
class MtprotoLoginState:
    telegram_user_id: int
    phone_number: str
    phone_code_hash: str
    expires_at: datetime
    password_required: bool = False


@dataclass
class UploadRecord:
    id: int
    telegram_user_id: int
    telegram_chat_id: int
    telegram_message_id: int
    telegram_file_id: str
    filename: str
    mime_type: str
    size_bytes: int | None
    target_folder_id: str
    target_folder_name: str | None
    status: str = UploadStatus.QUEUED
    progress_percent: int = 0
    staging_path: str | None = None
    resumable_session_uri: str | None = None
    drive_file_id: str | None = None
    drive_web_view_link: str | None = None
    error_message: str | None = None
    created_at: datetime = field(default_factory=now_utc)
    completed_at: datetime | None = None


class InMemoryStore:
    """Runtime-only state. All users must reconnect after a process restart."""

    def __init__(self) -> None:
        self.drive_settings: dict[int, DriveSettings] = {}
        self.drive_connections: dict[int, DriveConnection] = {}
        self.oauth_states: dict[str, OAuthState] = {}
        self.mtproto_login_states: dict[int, MtprotoLoginState] = {}
        self.uploads: dict[int, UploadRecord] = {}
        self._next_upload_id = 1

    def get_or_create_drive_settings(self, telegram_user_id: int, defaults: dict[str, Any]) -> DriveSettings:
        settings = self.drive_settings.get(telegram_user_id)
        if settings is None:
            settings = DriveSettings(
                telegram_user_id=telegram_user_id,
                duplicate_mode=defaults.get("duplicate_mode", "rename"),
                auto_create_folders=defaults.get("auto_create_folders", False),
                organization_mode=defaults.get("organization_mode", "none"),
            )
            self.drive_settings[telegram_user_id] = settings
        return settings

    def update_drive_settings(self, telegram_user_id: int, **values: Any) -> DriveSettings:
        settings = self.get_or_create_drive_settings(telegram_user_id, {})
        for key, value in values.items():
            if hasattr(settings, key):
                setattr(settings, key, value)
        settings.updated_at = now_utc()
        return settings

    def save_drive_connection(
        self,
        telegram_user_id: int,
        refresh_token: str,
        google_email: str | None,
        google_subject: str | None,
        granted_scopes: str | None,
    ) -> DriveConnection:
        connection = DriveConnection(
            telegram_user_id=telegram_user_id,
            refresh_token=refresh_token,
            google_email=google_email,
            google_subject=google_subject,
            granted_scopes=granted_scopes,
        )
        self.drive_connections[telegram_user_id] = connection
        return connection

    def get_drive_connection(self, telegram_user_id: int) -> DriveConnection | None:
        return self.drive_connections.get(telegram_user_id)

    def delete_drive_connection(self, telegram_user_id: int) -> DriveConnection | None:
        return self.drive_connections.pop(telegram_user_id, None)

    def create_oauth_state(
        self,
        state: str,
        telegram_user_id: int,
        ttl_seconds: int,
        code_verifier: str | None = None,
    ) -> OAuthState:
        record = OAuthState(
            state=state,
            telegram_user_id=telegram_user_id,
            expires_at=now_utc() + timedelta(seconds=ttl_seconds),
            code_verifier=code_verifier,
        )
        self.oauth_states[state] = record
        return record

    def consume_oauth_state(self, state: str) -> OAuthState | None:
        record = self.oauth_states.pop(state, None)
        if record is None or record.expires_at < now_utc():
            return None
        return record

    def set_mtproto_login_state(
        self,
        telegram_user_id: int,
        phone_number: str,
        phone_code_hash: str,
        ttl_seconds: int,
    ) -> MtprotoLoginState:
        record = MtprotoLoginState(
            telegram_user_id=telegram_user_id,
            phone_number=phone_number,
            phone_code_hash=phone_code_hash,
            expires_at=now_utc() + timedelta(seconds=ttl_seconds),
        )
        self.mtproto_login_states[telegram_user_id] = record
        return record

    def get_mtproto_login_state(self, telegram_user_id: int) -> MtprotoLoginState | None:
        record = self.mtproto_login_states.get(telegram_user_id)
        if record is None:
            return None
        if record.expires_at < now_utc():
            self.mtproto_login_states.pop(telegram_user_id, None)
            return None
        return record

    def clear_mtproto_login_state(self, telegram_user_id: int) -> None:
        self.mtproto_login_states.pop(telegram_user_id, None)

    def create_upload(self, **values: Any) -> UploadRecord:
        record = UploadRecord(id=self._next_upload_id, **values)
        self._next_upload_id += 1
        self.uploads[record.id] = record
        return record

    def get_upload(self, upload_id: int) -> UploadRecord | None:
        return self.uploads.get(upload_id)

    def update_upload(self, upload_id: int, **values: Any) -> UploadRecord | None:
        record = self.uploads.get(upload_id)
        if record is None:
            return None
        for key, value in values.items():
            if hasattr(record, key):
                setattr(record, key, value)
        return record

    def list_recent_uploads(self, telegram_user_id: int, limit: int = 10) -> list[UploadRecord]:
        records = [item for item in self.uploads.values() if item.telegram_user_id == telegram_user_id]
        records.sort(key=lambda item: item.created_at, reverse=True)
        return records[:limit]

    def mark_interrupted_uploads_failed(self) -> int:
        count = 0
        for record in self.uploads.values():
            if record.status in {UploadStatus.DOWNLOADING, UploadStatus.UPLOADING}:
                record.status = UploadStatus.FAILED
                record.error_message = "Bot restarted while this upload was active"
                count += 1
        return count
