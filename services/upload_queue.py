import asyncio
import logging
import re
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

from telegram import Bot, InlineKeyboardButton, InlineKeyboardMarkup

from config import Settings
from google_drive.drive import DriveApiError, DriveService
from services.memory_store import InMemoryStore, UploadRecord, UploadStatus
from services.mtproto_service import MtprotoError, MtprotoUserService
from services.telegram_service import TelegramFileInfo, TelegramFileService

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class QueueItem:
    upload_id: int
    file_info: TelegramFileInfo
    chat_id: int


class UploadQueueManager:
    def __init__(
        self,
        settings: Settings,
        store: InMemoryStore,
        drive_service: DriveService,
        telegram_service: TelegramFileService,
        mtproto: MtprotoUserService,
    ) -> None:
        self.settings = settings
        self.store = store
        self.drive_service = drive_service
        self.telegram_service = telegram_service
        self.mtproto = mtproto
        self._queue: asyncio.Queue[QueueItem | None] = asyncio.Queue()
        self._workers: list[asyncio.Task] = []
        self._active = 0
        self._stopping = False
        self._bot: Bot | None = None

    async def start(self, bot: Bot) -> None:
        self._bot = bot
        self._stopping = False
        for index in range(self.settings.max_concurrent_uploads):
            self._workers.append(asyncio.create_task(self._worker(index), name=f"upload-worker-{index}"))

    async def stop(self) -> None:
        self._stopping = True
        for _ in self._workers:
            await self._queue.put(None)
        if self._workers:
            await asyncio.gather(*self._workers, return_exceptions=True)
        self._workers.clear()

    async def enqueue(self, upload_id: int, file_info: TelegramFileInfo, chat_id: int) -> None:
        if self._stopping:
            raise RuntimeError("Upload queue is stopping")
        await self._queue.put(QueueItem(upload_id=upload_id, file_info=file_info, chat_id=chat_id))

    @property
    def queued_count(self) -> int:
        return self._queue.qsize()

    @property
    def active_count(self) -> int:
        return self._active

    async def _worker(self, worker_index: int) -> None:
        while True:
            item = await self._queue.get()
            if item is None:
                self._queue.task_done()
                return
            self._active += 1
            try:
                await self._process(item)
            except Exception:
                logger.exception("Unhandled upload worker error for record %s", item.upload_id)
            finally:
                self._active -= 1
                self._queue.task_done()

    async def _process(self, item: QueueItem) -> None:
        record = self.store.get_upload(item.upload_id)
        if record is None or self._bot is None:
            return
        status_message = await self._bot.send_message(
            chat_id=item.chat_id,
            text=f"Processing `{_escape(record.filename)}`\\nDownloading from Telegram…",
            parse_mode="MarkdownV2",
        )
        staging_path = self._staging_path(record.id, record.filename)
        last_update = {"time": 0.0, "value": -1}
        try:
            self.store.update_upload(record.id, status=UploadStatus.DOWNLOADING, progress_percent=0)

            async def on_download_progress(value: int) -> None:
                if value != 100 and value - last_update["value"] < 5 and time.monotonic() - last_update["time"] < 4:
                    return
                last_update.update(time=time.monotonic(), value=value)
                self.store.update_upload(record.id, status=UploadStatus.DOWNLOADING, progress_percent=value)
                await self._safe_edit(
                    status_message.chat_id,
                    status_message.message_id,
                    f"Downloading `{_escape(record.filename)}`\\n📊 {value}%",
                )

            await self.mtproto.download(
                record.telegram_user_id,
                record.telegram_message_id,
                item.file_info,
                staging_path,
                on_progress=on_download_progress,
            )
            self.store.update_upload(
                record.id,
                status=UploadStatus.UPLOADING,
                staging_path=str(staging_path),
                progress_percent=0,
            )
            last_update.update(time=0.0, value=-1)
            await self._safe_edit(
                status_message.chat_id,
                status_message.message_id,
                f"Uploading `{_escape(record.filename)}` to Google Drive\\n📊 0%",
            )

            settings = self.store.get_or_create_drive_settings(
                record.telegram_user_id,
                {
                    "duplicate_mode": self.settings.duplicate_mode,
                    "auto_create_folders": self.settings.auto_create_folders,
                    "organization_mode": self.settings.organization_mode,
                },
            )
            folder_id, folder_name = await self.drive_service.organization_folder(
                record.telegram_user_id,
                record.target_folder_id,
                record.target_folder_name,
                record.mime_type,
                settings.organization_mode if settings.auto_create_folders else "none",
            )
            if folder_id != record.target_folder_id:
                self.store.update_upload(record.id, target_folder_id=folder_id, target_folder_name=folder_name)
                record.target_folder_id = folder_id
                record.target_folder_name = folder_name

            async def on_upload_progress(value: int) -> None:
                if value != 100 and value - last_update["value"] < 5 and time.monotonic() - last_update["time"] < 4:
                    return
                last_update.update(time=time.monotonic(), value=value)
                self.store.update_upload(record.id, status=UploadStatus.UPLOADING, progress_percent=value)
                await self._safe_edit(
                    status_message.chat_id,
                    status_message.message_id,
                    f"Uploading `{_escape(record.filename)}` to Google Drive\\n📊 {value}%",
                )

            async def on_session(uri: str) -> None:
                self.store.update_upload(record.id, resumable_session_uri=uri)

            result = await self.drive_service.upload_file(
                record.telegram_user_id,
                staging_path,
                record.filename,
                record.mime_type,
                folder_id,
                settings.duplicate_mode,
                on_progress=on_upload_progress,
                on_session=on_session,
                existing_session_uri=record.resumable_session_uri,
            )
            self.store.update_upload(
                record.id,
                status=UploadStatus.COMPLETE,
                progress_percent=100,
                drive_file_id=result.get("id"),
                drive_web_view_link=result.get("webViewLink"),
                resumable_session_uri=None,
                completed_at=datetime.now(timezone.utc),
            )
            await self._send_success(item.chat_id, record, folder_name, result)
            await self._safe_edit(
                status_message.chat_id,
                status_message.message_id,
                f"Uploaded `{_escape(record.filename)}` successfully",
            )
        except Exception as exc:
            logger.exception("Upload failed for record %s", item.upload_id)
            message = _friendly_error(exc)
            self.store.update_upload(record.id, status=UploadStatus.FAILED, error_message=message)
            await self._safe_edit(
                status_message.chat_id,
                status_message.message_id,
                f"Upload failed for `{_escape(record.filename)}`\\n\\n{_escape(message)}",
            )
        finally:
            self._remove_staging(staging_path)
            record.staging_path = None

    async def _send_success(self, chat_id: int, record: UploadRecord, folder_name: str | None, result: dict) -> None:
        file_url = result.get("webViewLink") or f"https://drive.google.com/open?id={result.get('id', '')}"
        folder_url = f"https://drive.google.com/drive/folders/{record.target_folder_id}"
        keyboard = InlineKeyboardMarkup(
            [[InlineKeyboardButton("Open file", url=file_url)], [InlineKeyboardButton("Open folder", url=folder_url)]]
        )
        await self._bot.send_message(
            chat_id=chat_id,
            text=(
                "Upload complete\n\n"
                f"Name: {result.get('name') or record.filename}\n"
                f"Size: {_format_size(record.size_bytes or 0)}\n"
                f"Folder: {folder_name or record.target_folder_id}"
            ),
            reply_markup=keyboard,
        )

    def _staging_path(self, upload_id: int, filename: str) -> Path:
        safe_name = re.sub(r"[^A-Za-z0-9._()\- ]", "_", Path(filename).name).strip() or f"upload_{upload_id}.bin"
        folder = self.settings.temp_directory / str(upload_id)
        folder.mkdir(parents=True, exist_ok=True)
        return folder / safe_name

    @staticmethod
    def _remove_staging(path: Path) -> None:
        try:
            if path.exists():
                path.unlink()
            if path.parent.exists() and not any(path.parent.iterdir()):
                path.parent.rmdir()
        except OSError:
            logger.warning("Could not remove staging file %s", path, exc_info=True)

    async def _safe_edit(self, chat_id: int, message_id: int, text: str) -> None:
        if self._bot is None:
            return
        try:
            await self._bot.edit_message_text(chat_id=chat_id, message_id=message_id, text=text, parse_mode="MarkdownV2")
        except Exception:
            logger.debug("Progress message could not be edited", exc_info=True)


def _friendly_error(exc: Exception) -> str:
    if isinstance(exc, DriveApiError):
        if exc.status_code in {401, 403}:
            return "Google Drive permission was denied. Reconnect Google Drive or select another folder."
        if exc.status_code == 507:
            return "Google Drive reported insufficient storage."
        if exc.status_code == 404:
            return "The destination folder or upload session no longer exists. Select the folder again and retry."
        return f"Google Drive error: {exc}"
    if isinstance(exc, MtprotoError):
        return str(exc)
    if isinstance(exc, (TimeoutError, ConnectionError)):
        return "The network connection failed. Please retry the file."
    return str(exc)[:500] or "An unexpected error occurred."


def _format_size(size: int) -> str:
    value = float(size)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if value < 1024 or unit == "TB":
            return f"{value:.2f} {unit}"
        value /= 1024
    return f"{size} B"


def _escape(value: str) -> str:
    return re.sub(r"([_\*\[\]()~`>#+\-=|{}.!])", r"\\\1", value)
