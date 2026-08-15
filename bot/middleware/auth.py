from telegram import Update
from telegram.ext import ContextTypes


async def require_private_chat(update: Update, context: ContextTypes.DEFAULT_TYPE) -> bool:
    chat = update.effective_chat
    message = update.effective_message
    if chat is None or chat.type != "private":
        if message is not None:
            await message.reply_text("For privacy, use this bot in a private chat.")
        return False
    return True


def user_id_from_update(update: Update) -> int:
    if update.effective_user is None:
        raise ValueError("Telegram user is unavailable")
    return update.effective_user.id
