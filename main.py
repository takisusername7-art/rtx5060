import asyncio
import logging
import os
import signal

import uvicorn
from telegram import Update
from telegram.ext import (
    Application,
    ApplicationBuilder,
    CallbackQueryHandler,
    CommandHandler,
    MessageHandler,
    filters,
)

from bot.handlers.commands import (
    callback_query,
    cancel_command,
    connect_command,
    current_command,
    disconnect_command,
    drive_command,
    folder_command,
    help_command,
    newfolder_command,
    settings_command,
    start_command,
    status_command,
    telegram_login_command,
    telegram_logout_command,
    telegram_status_command,
    text_message,
)
from bot.handlers.files import file_message
from config import Settings
from google_drive.auth import GoogleAuthService
from google_drive.drive import DriveService
from services.memory_store import InMemoryStore
from services.mtproto_service import MtprotoUserService
from services.telegram_service import TelegramFileService
from services.upload_queue import UploadQueueManager
from web.app import create_web_app

logger = logging.getLogger(__name__)


def configure_logging(level: str) -> None:
    logging.basicConfig(
        level=getattr(logging, level.upper(), logging.INFO),
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    )


def build_application(settings: Settings, bot_data: dict) -> Application:
    builder = (
        ApplicationBuilder()
        .token(settings.telegram_bot_token)
        .base_url(f"{settings.telegram_api_base_url}/bot")
        .base_file_url(f"{settings.telegram_api_base_url}/file/bot")
    )
    application = builder.build()
    application.bot_data.update(bot_data)

    application.add_handler(CommandHandler("start", start_command))
    application.add_handler(CommandHandler("help", help_command))
    application.add_handler(CommandHandler("telegram_login", telegram_login_command))
    application.add_handler(CommandHandler("telegram_status", telegram_status_command))
    application.add_handler(CommandHandler("telegram_logout", telegram_logout_command))
    application.add_handler(CommandHandler("connect", connect_command))
    application.add_handler(CommandHandler("drive", drive_command))
    application.add_handler(CommandHandler("folder", folder_command))
    application.add_handler(CommandHandler("current", current_command))
    application.add_handler(CommandHandler("newfolder", newfolder_command))
    application.add_handler(CommandHandler("status", status_command))
    application.add_handler(CommandHandler("settings", settings_command))
    application.add_handler(CommandHandler("disconnect", disconnect_command))
    application.add_handler(CommandHandler("cancel", cancel_command))
    application.add_handler(CallbackQueryHandler(callback_query))

    media_filters = filters.Document.ALL | filters.VIDEO | filters.AUDIO | filters.PHOTO | filters.VOICE | filters.ANIMATION | filters.VIDEO_NOTE
    application.add_handler(MessageHandler(media_filters, file_message))
    application.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, text_message))
    return application


async def run() -> None:
    settings = Settings.from_env()
    configure_logging(settings.log_level)
    settings.temp_directory.mkdir(parents=True, exist_ok=True)

    store = InMemoryStore()
    auth = GoogleAuthService(settings, store)
    drive = DriveService(settings, auth)
    telegram_service = TelegramFileService()
    mtproto = MtprotoUserService(settings, store)
    queue = UploadQueueManager(settings, store, drive, telegram_service, mtproto)

    bot_data = {
        "settings": settings,
        "store": store,
        "drive_auth": auth,
        "drive_service": drive,
        "telegram_service": telegram_service,
        "mtproto": mtproto,
        "upload_queue": queue,
    }
    application = build_application(settings, bot_data)
    web_app = create_web_app(settings, auth, application)
    web_config = uvicorn.Config(
        web_app,
        host=os.getenv("WEB_HOST", "0.0.0.0"),
        port=settings.port,
        log_level=settings.log_level.lower(),
        proxy_headers=True,
    )
    web_server = uvicorn.Server(web_config)
    web_task = asyncio.create_task(web_server.serve(), name="oauth-web-server")
    stop_event = asyncio.Event()
    loop = asyncio.get_running_loop()
    for signame in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(signame, stop_event.set)
        except NotImplementedError:
            pass

    await application.initialize()
    await application.start()
    me = await application.bot.get_me()
    if not me.username:
        raise RuntimeError("The Telegram bot must have a username")
    mtproto.set_bot_username(me.username)
    await queue.start(application.bot)
    if settings.update_mode == "polling":
        await application.updater.start_polling(allowed_updates=Update.ALL_TYPES)
        logger.info("Telegram bot started in long-polling mode as @%s", me.username)
    else:
        webhook_path = "/telegram/webhook"
        await application.bot.set_webhook(
            url=f"{settings.webhook_url.rstrip('/')}{webhook_path}",
            secret_token=settings.webhook_secret,
            allowed_updates=Update.ALL_TYPES,
        )
        logger.info("Telegram bot webhook configured at %s", settings.webhook_url)

    try:
        await stop_event.wait()
    finally:
        if settings.update_mode == "polling":
            await application.updater.stop()
        else:
            await application.bot.delete_webhook(drop_pending_updates=False)
        await queue.stop()
        await mtproto.close()
        await application.stop()
        await application.shutdown()
        web_server.should_exit = True
        await web_task
        logger.info("Bot stopped cleanly")


def main() -> None:
    try:
        asyncio.run(run())
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
