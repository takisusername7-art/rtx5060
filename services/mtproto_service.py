import asyncio
import inspect
import logging
import re
from collections.abc import Awaitable, Callable
from pathlib import Path

from telethon import TelegramClient
from telethon.errors import (
    FloodWaitError,
    PasswordHashInvalidError,
    PhoneCodeExpiredError,
    PhoneCodeInvalidError,
    PhoneNumberInvalidError,
    RPCError,
    SessionPasswordNeededError,
)
from telethon.sessions import StringSession

from config import Settings
from services.memory_store import InMemoryStore
from services.telegram_service import TelegramFileInfo

logger = logging.getLogger(__name__)
ProgressCallback = Callable[[int], Awaitable[None] | None]


class MtprotoError(RuntimeError):
    pass


class LoginNeedsPassword(MtprotoError):
    pass


class MtprotoUserService:
    """In-memory Telegram user-account clients used only for large media downloads."""

    def __init__(self, settings: Settings, store: InMemoryStore) -> None:
        self.settings = settings
        self.store = store
        self._clients: dict[int, TelegramClient] = {}
        self._locks: dict[int, asyncio.Lock] = {}
        self._bot_username: str | None = None

    def set_bot_username(self, username: str) -> None:
        self._bot_username = username.lstrip("@").strip()

    async def _client_for(self, telegram_user_id: int) -> TelegramClient:
        client = self._clients.get(telegram_user_id)
        if client is None:
            client = TelegramClient(
                StringSession(),
                self.settings.telegram_api_id,
                self.settings.telegram_api_hash,
                device_model="Telegram Drive Bot",
                system_version="Linux",
                app_version="1.0",
                flood_sleep_threshold=0,
                receive_updates=False,
            )
            self._clients[telegram_user_id] = client
        if not client.is_connected():
            await client.connect()
        return client

    def _lock_for(self, telegram_user_id: int) -> asyncio.Lock:
        lock = self._locks.get(telegram_user_id)
        if lock is None:
            lock = asyncio.Lock()
            self._locks[telegram_user_id] = lock
        return lock

    async def is_connected(self, telegram_user_id: int) -> bool:
        client = self._clients.get(telegram_user_id)
        if client is None or not client.is_connected():
            return False
        try:
            return await client.is_user_authorized()
        except RPCError:
            return False

    async def begin_login(self, telegram_user_id: int, phone_number: str) -> str:
        phone = _normalize_phone(phone_number)
        async with self._lock_for(telegram_user_id):
            client = await self._client_for(telegram_user_id)
            try:
                sent = await client.send_code_request(phone)
            except PhoneNumberInvalidError as exc:
                raise MtprotoError("That phone number is invalid. Include the country code, for example +14155550123.") from exc
            except FloodWaitError as exc:
                raise MtprotoError(f"Telegram temporarily blocked another code request. Try again in {exc.seconds} seconds.") from exc
            except RPCError as exc:
                raise MtprotoError(f"Telegram could not send the login code: {exc}") from exc
            self.store.set_mtproto_login_state(
                telegram_user_id,
                phone,
                sent.phone_code_hash,
                self.settings.mtproto_session_ttl_seconds,
            )
        return _mask_phone(phone)

    async def finish_code(self, telegram_user_id: int, code: str) -> str:
        state = self.store.get_mtproto_login_state(telegram_user_id)
        if state is None:
            raise MtprotoError("The login code request expired. Start again with /telegram_login.")
        clean_code = re.sub(r"\s+", "", code)
        async with self._lock_for(telegram_user_id):
            client = await self._client_for(telegram_user_id)
            try:
                await client.sign_in(
                    phone=state.phone_number,
                    code=clean_code,
                    phone_code_hash=state.phone_code_hash,
                )
            except SessionPasswordNeededError as exc:
                state.password_required = True
                raise LoginNeedsPassword("Your Telegram account has 2-step verification. Send the Telegram 2FA password now.") from exc
            except (PhoneCodeInvalidError, PhoneCodeExpiredError) as exc:
                raise MtprotoError("That Telegram login code is invalid or expired. Start again with /telegram_login.") from exc
            except FloodWaitError as exc:
                raise MtprotoError(f"Telegram temporarily blocked this login attempt. Try again in {exc.seconds} seconds.") from exc
            except RPCError as exc:
                raise MtprotoError(f"Telegram login failed: {exc}") from exc
            self.store.clear_mtproto_login_state(telegram_user_id)
        return "connected"

    async def finish_password(self, telegram_user_id: int, password: str) -> str:
        state = self.store.get_mtproto_login_state(telegram_user_id)
        if state is None or not state.password_required:
            raise MtprotoError("No Telegram 2FA step is pending. Start again with /telegram_login.")
        async with self._lock_for(telegram_user_id):
            client = await self._client_for(telegram_user_id)
            try:
                await client.sign_in(password=password)
            except PasswordHashInvalidError as exc:
                raise MtprotoError("The Telegram 2FA password was incorrect. Start again with /telegram_login.") from exc
            except RPCError as exc:
                raise MtprotoError(f"Telegram 2FA login failed: {exc}") from exc
            self.store.clear_mtproto_login_state(telegram_user_id)
        return "connected"

    async def download(
        self,
        telegram_user_id: int,
        message_id: int,
        info: TelegramFileInfo,
        destination: Path,
        on_progress: ProgressCallback | None = None,
    ) -> Path:
        if not await self.is_connected(telegram_user_id):
            raise MtprotoError("Connect your Telegram account first with /telegram_login.")
        if not self._bot_username:
            raise MtprotoError("The source bot username is not configured.")
        client = await self._client_for(telegram_user_id)
        destination.parent.mkdir(parents=True, exist_ok=True)
        message = await client.get_messages(self._bot_username, ids=message_id)
        if message is None or not message.media:
            raise MtprotoError("The original Telegram message could not be found for large-file download.")

        async def progress(received: int, total: int) -> None:
            if on_progress is None:
                return
            value = min(100, int(received * 100 / total)) if total else 0
            result = on_progress(value)
            if inspect.isawaitable(result):
                await result

        try:
            result = await client.download_media(message, file=str(destination), progress_callback=progress)
        except FloodWaitError as exc:
            raise MtprotoError(f"Telegram asked the bot to wait {exc.seconds} seconds before downloading.") from exc
        except RPCError as exc:
            raise MtprotoError(f"Telegram large-file download failed: {exc}") from exc
        if not result or not destination.exists():
            raise MtprotoError("Telegram did not create the local download file.")
        if info.size_bytes and destination.stat().st_size != info.size_bytes:
            raise MtprotoError(
                f"The downloaded file size does not match Telegram metadata ({destination.stat().st_size} vs {info.size_bytes} bytes)."
            )
        if on_progress:
            final_result = on_progress(100)
            if inspect.isawaitable(final_result):
                await final_result
        return destination

    async def disconnect_user(self, telegram_user_id: int) -> None:
        client = self._clients.pop(telegram_user_id, None)
        self.store.clear_mtproto_login_state(telegram_user_id)
        if client is not None:
            await client.disconnect()

    async def close(self) -> None:
        clients = list(self._clients.items())
        self._clients.clear()
        for _, client in clients:
            try:
                await client.disconnect()
            except Exception:
                logger.debug("Could not disconnect MTProto client", exc_info=True)


def _normalize_phone(value: str) -> str:
    phone = value.strip().replace(" ", "").replace("-", "").replace("(", "").replace(")", "")
    if not phone.startswith("+") or not phone[1:].isdigit():
        raise MtprotoError("Enter the phone number in international format, for example +14155550123.")
    return phone


def _mask_phone(phone: str) -> str:
    if len(phone) <= 6:
        return "+***"
    return phone[:3] + "*" * max(2, len(phone) - 6) + phone[-3:]
