from datetime import timedelta

import pytest

from services.memory_store import InMemoryStore, UploadStatus, now_utc
from services.mtproto_service import MtprotoError, _mask_phone, _normalize_phone


def test_oauth_state_preserves_and_consumes_pkce_verifier() -> None:
    store = InMemoryStore()
    record = store.create_oauth_state("state-1", 123, 900, code_verifier="verifier-abc")
    assert record.code_verifier == "verifier-abc"
    consumed = store.consume_oauth_state("state-1")
    assert consumed is not None
    assert consumed.telegram_user_id == 123
    assert consumed.code_verifier == "verifier-abc"
    assert store.consume_oauth_state("state-1") is None


def test_expired_oauth_state_is_rejected() -> None:
    store = InMemoryStore()
    record = store.create_oauth_state("expired", 123, 900, code_verifier="v")
    record.expires_at = now_utc() - timedelta(seconds=1)
    assert store.consume_oauth_state("expired") is None


def test_drive_and_upload_state_are_isolated_per_user() -> None:
    store = InMemoryStore()
    one = store.get_or_create_drive_settings(1, {"duplicate_mode": "rename"})
    two = store.get_or_create_drive_settings(2, {"duplicate_mode": "rename"})
    one.folder_id = "folder-one"
    assert two.folder_id is None
    record = store.create_upload(
        telegram_user_id=1,
        telegram_chat_id=1,
        telegram_message_id=50,
        telegram_file_id="file-id",
        filename="video.mp4",
        mime_type="video/mp4",
        size_bytes=10,
        target_folder_id="folder-one",
        target_folder_name="One",
    )
    assert record.status == UploadStatus.QUEUED
    assert store.list_recent_uploads(2) == []


def test_phone_validation_and_masking() -> None:
    assert _normalize_phone(" +1 (415) 555-0123 ") == "+14155550123"
    assert _mask_phone("+14155550123").startswith("+14")
    with pytest.raises(MtprotoError):
        _normalize_phone("4155550123")


def test_runtime_imports() -> None:
    import main  # noqa: F401

    assert callable(main.build_application)
