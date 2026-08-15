import logging
import re

from telegram import Update
from telegram.ext import ContextTypes

from bot.keyboards.drive import drive_menu, folder_list, main_menu, settings_menu
from bot.middleware.auth import require_private_chat, user_id_from_update
from google_drive.drive import DriveApiError
from services.mtproto_service import LoginNeedsPassword, MtprotoError, MtprotoUserService

logger = logging.getLogger(__name__)
FOLDER_LINK_RE = re.compile(r"https?://drive\.google\.com/(?:drive/u/\d+/|drive/)folders/([A-Za-z0-9_-]+)")


def _services(context: ContextTypes.DEFAULT_TYPE):
    data = context.application.bot_data
    return (
        data["settings"],
        data["store"],
        data["drive_auth"],
        data["drive_service"],
        data["upload_queue"],
        data["mtproto"],
    )


def _settings_for(context: ContextTypes.DEFAULT_TYPE, user_id: int):
    settings, store, *_ = _services(context)
    return store.get_or_create_drive_settings(
        user_id,
        {
            "duplicate_mode": settings.duplicate_mode,
            "auto_create_folders": settings.auto_create_folders,
            "organization_mode": settings.organization_mode,
        },
    )


async def start_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not await require_private_chat(update, context):
        return
    _, _, auth, _, _, mtproto = _services(context)
    user_id = user_id_from_update(update)
    telegram_ready = await mtproto.is_connected(user_id)
    drive_ready = await auth.is_connected(user_id)
    await update.effective_message.reply_text(
        "Public Telegram → Google Drive bot\n\n"
        "This bot downloads the original Telegram media through your authorized Telegram account, "
        "so large files can be handled without the normal Bot API download limit.\n\n"
        "Setup:\n"
        "1. /telegram_login — connect your Telegram account\n"
        "2. /connect — connect your Google Drive\n"
        "3. /drive — choose a destination folder\n"
        "4. Send a document or video here\n\n"
        f"Telegram account: {'connected' if telegram_ready else 'not connected'}\n"
        f"Google Drive: {'connected' if drive_ready else 'not connected'}\n\n"
        "Sessions are memory-only and must be connected again after a Render restart.",
        reply_markup=main_menu(),
    )


async def help_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not await require_private_chat(update, context):
        return
    await update.effective_message.reply_text(
        "Commands\n\n"
        "/telegram_login — connect your Telegram account for large-file downloads\n"
        "/telegram_status — show Telegram account status\n"
        "/telegram_logout — remove your in-memory Telegram session\n"
        "/connect — connect Google Drive\n"
        "/drive — browse/select a Drive folder\n"
        "/folder — show the current folder\n"
        "/newfolder — create a folder inside the current folder\n"
        "/status — show upload status\n"
        "/settings — upload settings\n"
        "/disconnect — disconnect Google Drive\n"
        "/cancel — cancel a pending login or folder action\n\n"
        "Never send Telegram OTPs or passwords to anyone except this bot's private login prompt."
    )


async def telegram_login_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not await require_private_chat(update, context):
        return
    _, store, _, _, _, mtproto = _services(context)
    user_id = user_id_from_update(update)
    if await mtproto.is_connected(user_id):
        await update.effective_message.reply_text("Your Telegram account is already connected. Use /telegram_logout to replace it.")
        return
    context.user_data["awaiting_phone"] = True
    store.clear_mtproto_login_state(user_id)
    await update.effective_message.reply_text(
        "Send your Telegram phone number in international format, for example:\n\n"
        "+14155550123\n\n"
        "This is used only to authorize your own Telegram account for downloading files. "
        "Do not send the OTP or 2FA password until the bot asks for it. Use /cancel to stop."
    )


async def telegram_status_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not await require_private_chat(update, context):
        return
    *_, mtproto = _services(context)
    connected = await mtproto.is_connected(user_id_from_update(update))
    await update.effective_message.reply_text(
        "Telegram account status: connected" if connected else "Telegram account status: not connected. Use /telegram_login."
    )


async def telegram_logout_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not await require_private_chat(update, context):
        return
    *_, mtproto = _services(context)
    await mtproto.disconnect_user(user_id_from_update(update))
    await update.effective_message.reply_text("Your in-memory Telegram session was removed.")


async def connect_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not await require_private_chat(update, context):
        return
    _, _, auth, _, _, _ = _services(context)
    url = await auth.build_authorization_url(user_id_from_update(update))
    await update.effective_message.reply_text(
        "Open this Google authorization link:\n\n" + url,
        disable_web_page_preview=True,
    )


async def drive_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not await require_private_chat(update, context):
        return
    _, _, auth, _, _, _ = _services(context)
    user_id = user_id_from_update(update)
    current = _settings_for(context, user_id)
    summary = await auth.connection_summary(user_id)
    if summary is None:
        text = "Google Drive is not connected yet. Use /connect."
    else:
        text = (
            "Google Drive\n\n"
            f"Connected account: {summary.get('email') or 'authorized account'}\n"
            f"Current folder: {current.folder_name or 'not selected'}"
        )
    await update.effective_message.reply_text(text, reply_markup=drive_menu(summary is not None))


async def folder_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await current_command(update, context)


async def current_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not await require_private_chat(update, context):
        return
    _, _, auth, _, _, _ = _services(context)
    user_id = user_id_from_update(update)
    if not await auth.is_connected(user_id):
        await update.effective_message.reply_text("Connect Google Drive first with /connect.")
        return
    current = _settings_for(context, user_id)
    if not current.folder_id:
        await update.effective_message.reply_text("No Drive folder is selected. Use /drive.")
        return
    await update.effective_message.reply_text(
        f"Current Drive folder\n\n{current.folder_name}\n"
        f"https://drive.google.com/drive/folders/{current.folder_id}",
        reply_markup=drive_menu(True),
    )


async def newfolder_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not await require_private_chat(update, context):
        return
    current = _settings_for(context, user_id_from_update(update))
    parent_id = current.folder_id or "root"
    context.user_data["awaiting_create_folder"] = parent_id
    await update.effective_message.reply_text("Send the new folder name, or use /cancel.")


async def status_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not await require_private_chat(update, context):
        return
    _, store, _, _, queue, _ = _services(context)
    records = store.list_recent_uploads(user_id_from_update(update), limit=10)
    lines = [f"Upload status\n\nActive: {queue.active_count}\nQueued: {queue.queued_count}\n"]
    if not records:
        lines.append("No uploads yet.")
    else:
        for record in records:
            lines.append(f"{record.status}: {record.filename} ({record.progress_percent}%)")
            if record.drive_web_view_link:
                lines.append(record.drive_web_view_link)
            if record.error_message:
                lines.append(record.error_message)
    await update.effective_message.reply_text("\n".join(lines))


async def settings_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not await require_private_chat(update, context):
        return
    current = _settings_for(context, user_id_from_update(update))
    await update.effective_message.reply_text(
        "Settings\n\nChoose a setting to cycle through its values.",
        reply_markup=settings_menu(current.duplicate_mode, current.organization_mode, current.auto_create_folders),
    )


async def disconnect_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not await require_private_chat(update, context):
        return
    _, _, auth, _, _, _ = _services(context)
    await auth.disconnect(user_id_from_update(update))
    await update.effective_message.reply_text("Google Drive disconnected for this Telegram account.")


async def cancel_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    user_id = user_id_from_update(update)
    if not await require_private_chat(update, context):
        return
    context.user_data.pop("awaiting_phone", None)
    context.user_data.pop("awaiting_login_code", None)
    context.user_data.pop("awaiting_login_password", None)
    context.user_data.pop("awaiting_folder_link", None)
    context.user_data.pop("awaiting_create_folder", None)
    _services(context)[1].clear_mtproto_login_state(user_id)
    await update.effective_message.reply_text("Cancelled.")


async def text_message(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not await require_private_chat(update, context):
        return
    text = (update.effective_message.text or "").strip()
    user_id = user_id_from_update(update)
    settings, store, _, drive_service, _, mtproto = _services(context)

    if context.user_data.pop("awaiting_phone", False):
        try:
            masked = await mtproto.begin_login(user_id, text)
            context.user_data["awaiting_login_code"] = True
            await update.effective_message.reply_text(
                f"Telegram sent a login code to {masked}. Send the code here exactly as Telegram shows it.\n\n"
                "The bot will not display it again. Use /cancel to stop."
            )
        except MtprotoError as exc:
            await update.effective_message.reply_text(str(exc))
        return

    if context.user_data.get("awaiting_login_code"):
        try:
            await mtproto.finish_code(user_id, text)
            context.user_data.pop("awaiting_login_code", None)
            context.user_data.pop("awaiting_login_password", None)
            await update.effective_message.reply_text("Telegram account connected successfully. Now use /connect for Google Drive.")
        except LoginNeedsPassword:
            context.user_data.pop("awaiting_login_code", None)
            context.user_data["awaiting_login_password"] = True
            await update.effective_message.reply_text("Telegram requires your 2-step verification password. Send it now, or use /cancel.")
        except MtprotoError as exc:
            await update.effective_message.reply_text(str(exc))
        return

    if context.user_data.get("awaiting_login_password"):
        try:
            await mtproto.finish_password(user_id, text)
            context.user_data.pop("awaiting_login_password", None)
            await update.effective_message.reply_text("Telegram account connected successfully. Now use /connect for Google Drive.")
        except MtprotoError as exc:
            await update.effective_message.reply_text(str(exc))
        return

    if context.user_data.pop("awaiting_folder_link", False):
        await set_folder_from_link(update, context, text)
        return

    if "awaiting_create_folder" in context.user_data:
        parent_id = context.user_data.pop("awaiting_create_folder")
        try:
            folder = await drive_service.create_folder(user_id, text, parent_id)
            await update.effective_message.reply_text(f"Folder created: {folder.get('name')}\nUse /drive to select it.")
        except Exception as exc:
            await update.effective_message.reply_text(f"Could not create folder: {exc}")
        return

    if FOLDER_LINK_RE.search(text):
        await set_folder_from_link(update, context, text)
        return
    await update.effective_message.reply_text("Use /help for instructions, or send a file after setup.")


async def set_folder_from_link(update: Update, context: ContextTypes.DEFAULT_TYPE, text: str) -> None:
    _, _, _, drive_service, _, _ = _services(context)
    match = FOLDER_LINK_RE.search(text)
    if not match:
        await update.effective_message.reply_text("That does not look like a Google Drive folder link.")
        return
    try:
        folder = await drive_service.get_folder(user_id_from_update(update), match.group(1))
        _services(context)[1].update_drive_settings(
            user_id_from_update(update), folder_id=folder["id"], folder_name=folder.get("name")
        )
        await update.effective_message.reply_text(
            f"Drive folder selected: {folder.get('name')}\nFuture uploads will go there.",
            reply_markup=drive_menu(True),
        )
    except DriveApiError as exc:
        await update.effective_message.reply_text(f"Could not use that folder: {exc}")


async def callback_query(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not await require_private_chat(update, context):
        return
    query = update.callback_query
    await query.answer()
    data = query.data or ""
    user_id = user_id_from_update(update)
    _, store, auth, drive_service, _, mtproto = _services(context)
    if data == "noop":
        return
    if data == "menu":
        await query.edit_message_text("Telegram → Google Drive bot", reply_markup=main_menu())
        return
    if data == "status":
        await query.edit_message_text("Use /status to see your upload history.")
        return
    if data == "telegram:status":
        connected = await mtproto.is_connected(user_id)
        await query.edit_message_text(
            "Telegram account: connected" if connected else "Telegram account: not connected. Use /telegram_login."
        )
        return
    if data == "settings":
        await _show_settings(query, context, user_id)
        return
    if data == "drive:menu":
        await query.edit_message_text("Google Drive", reply_markup=drive_menu(await auth.is_connected(user_id)))
        return
    if data == "drive:connect":
        await query.edit_message_text(
            "Open this Google authorization link:\n\n" + await auth.build_authorization_url(user_id),
            disable_web_page_preview=True,
        )
        return
    if data == "drive:link":
        context.user_data["awaiting_folder_link"] = True
        await query.edit_message_text("Send a Google Drive folder link, or use /cancel.")
        return
    if data == "drive:current":
        current = _settings_for(context, user_id)
        await query.edit_message_text(
            "Current folder: " + (current.folder_name or "not selected"), reply_markup=drive_menu(True)
        )
        return
    if data.startswith("drive:browse:"):
        parts = data.split(":", 3)
        parent_id = parts[2]
        token = parts[3] if len(parts) > 3 else None
        try:
            folders, next_token = await drive_service.list_folders(user_id, parent_id, token)
            await query.edit_message_text("Choose a folder:", reply_markup=folder_list(folders, parent_id, next_token))
        except Exception as exc:
            await query.edit_message_text(f"Could not browse folders: {exc}", reply_markup=drive_menu(True))
        return
    if data.startswith("drive:select:"):
        try:
            folder = await drive_service.get_folder(user_id, data.split(":", 2)[2])
            store.update_drive_settings(user_id, folder_id=folder["id"], folder_name=folder.get("name"))
            await query.edit_message_text(
                f"Current folder set to: {folder.get('name')}", reply_markup=drive_menu(True)
            )
        except Exception as exc:
            await query.edit_message_text(f"Could not select that folder: {exc}")
        return
    if data.startswith("drive:create"):
        parts = data.split(":", 2)
        context.user_data["awaiting_create_folder"] = parts[2] if len(parts) > 2 else "root"
        await query.edit_message_text("Send the new folder name, or use /cancel.")
        return
    if data == "drive:disconnect":
        await auth.disconnect(user_id)
        await query.edit_message_text("Google Drive disconnected.", reply_markup=drive_menu(False))
        return
    if data.startswith("settings:"):
        await _cycle_setting(query, context, user_id, data.split(":", 1)[1])


async def _show_settings(query, context, user_id: int) -> None:
    current = _settings_for(context, user_id)
    await query.edit_message_text(
        "Settings",
        reply_markup=settings_menu(current.duplicate_mode, current.organization_mode, current.auto_create_folders),
    )


async def _cycle_setting(query, context, user_id: int, setting: str) -> None:
    store = _services(context)[1]
    current = _settings_for(context, user_id)
    if setting == "duplicate":
        values = ["rename", "replace", "allow"]
        store.update_drive_settings(user_id, duplicate_mode=values[(values.index(current.duplicate_mode) + 1) % len(values)])
    elif setting == "organization":
        values = ["none", "type", "date"]
        store.update_drive_settings(user_id, organization_mode=values[(values.index(current.organization_mode) + 1) % len(values)])
    elif setting == "auto":
        store.update_drive_settings(user_id, auto_create_folders=not current.auto_create_folders)
    await _show_settings(query, context, user_id)
