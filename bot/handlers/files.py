import logging

from telegram import Update
from telegram.ext import ContextTypes

from bot.middleware.auth import require_private_chat, user_id_from_update
from config import Settings
from services.memory_store import InMemoryStore, UploadStatus
from services.mtproto_service import MtprotoUserService
from services.telegram_service import TelegramFileService
from services.upload_queue import UploadQueueManager

logger = logging.getLogger(__name__)


async def file_message(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not await require_private_chat(update, context):
        return
    message = update.effective_message
    chat = update.effective_chat
    user = update.effective_user
    if message is None or chat is None or user is None:
        return

    data = context.application.bot_data
    settings: Settings = data["settings"]
    store: InMemoryStore = data["store"]
    telegram_service: TelegramFileService = data["telegram_service"]
    queue: UploadQueueManager = data["upload_queue"]
    mtproto: MtprotoUserService = data["mtproto"]
    user_id = user.id

    if not await mtproto.is_connected(user_id):
        await message.reply_text("Connect your Telegram account first with /telegram_login, then send the file again.")
        return

    info = telegram_service.extract_file(message)
    if info is None:
        return
    if info.size_bytes and info.size_bytes > settings.max_file_size_bytes:
        await message.reply_text(
            f"This file is larger than the configured limit of {_format_size(settings.max_file_size_bytes)}."
        )
        return

    drive_settings = store.get_or_create_drive_settings(
        user_id,
        {
            "duplicate_mode": settings.duplicate_mode,
            "auto_create_folders": settings.auto_create_folders,
            "organization_mode": settings.organization_mode,
        },
    )
    if not drive_settings.folder_id:
        await message.reply_text("Select a Google Drive folder first with /drive, then send the file again.")
        return
    if not await data["drive_auth"].is_connected(user_id):
        await message.reply_text("Connect Google Drive first with /connect, then send the file again.")
        return

    record = store.create_upload(
        telegram_user_id=user_id,
        telegram_chat_id=chat.id,
        telegram_message_id=message.message_id,
        telegram_file_id=info.file_id,
        filename=info.filename,
        mime_type=info.mime_type,
        size_bytes=info.size_bytes,
        target_folder_id=drive_settings.folder_id,
        target_folder_name=drive_settings.folder_name,
    )
    try:
        await queue.enqueue(record.id, info, chat.id)
    except Exception:
        logger.exception("Could not enqueue upload %s", record.id)
        store.update_upload(record.id, status=UploadStatus.FAILED, error_message="Upload queue unavailable")
        await message.reply_text("The upload queue is unavailable. Please try again shortly.")
        return

    size_text = f" ({_format_size(info.size_bytes)})" if info.size_bytes else ""
    await message.reply_text(f"Queued {info.filename}{size_text}. Position: {queue.queued_count}")


def _format_size(size: int | None) -> str:
    if not size:
        return "0 B"
    value = float(size)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if value < 1024 or unit == "TB":
            return f"{value:.2f} {unit}"
        value /= 1024
    return f"{size} B"
