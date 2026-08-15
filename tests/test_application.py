from pathlib import Path

from config import Settings
from main import build_application


def test_application_builds_without_network() -> None:
    settings = Settings(
        telegram_bot_token="123456:ABCDEF",
        telegram_api_id=123456,
        telegram_api_hash="hash",
        google_client_id="client",
        google_client_secret="secret",
        google_redirect_uri="https://example.com/auth/google/callback",
        telegram_api_base_url="https://api.telegram.org",
        temp_directory=Path("/tmp/test-telegram-drive-bot"),
        max_file_size_bytes=2 * 1024**3,
        max_concurrent_uploads=1,
        upload_chunk_size=8 * 1024 * 1024,
        duplicate_mode="rename",
        auto_create_folders=False,
        organization_mode="none",
        update_mode="polling",
        webhook_url=None,
        webhook_secret=None,
        oauth_state_ttl_seconds=900,
        mtproto_session_ttl_seconds=3600,
        application_name="Test Bot",
        log_level="INFO",
        port=10000,
    )
    application = build_application(settings, {})
    assert application is not None
    assert len(application.handlers) >= 1
