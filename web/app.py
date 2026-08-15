import logging

from fastapi import FastAPI, Header, HTTPException, Request
from fastapi.responses import HTMLResponse
from telegram import Update
from telegram.ext import Application

from config import Settings
from google_drive.auth import GoogleAuthService

logger = logging.getLogger(__name__)


def create_web_app(settings: Settings, auth: GoogleAuthService, application: Application) -> FastAPI:
    app = FastAPI(title=settings.application_name)

    @app.get("/health")
    async def health() -> dict:
        return {"status": "ok", "service": settings.application_name, "mode": settings.update_mode}

    @app.get("/")
    async def root() -> dict:
        return {"service": settings.application_name, "status": "running"}

    @app.get("/auth/google/callback", response_class=HTMLResponse)
    async def google_callback(code: str | None = None, state: str | None = None, error: str | None = None) -> HTMLResponse:
        if error:
            return HTMLResponse(
                f"<html><body><h2>Google authorization was cancelled</h2><p>{_escape_html(error)}</p>"
                "<p>You can close this window and try /connect again.</p></body></html>",
                status_code=400,
            )
        if not code or not state:
            return HTMLResponse(
                "<html><body><h2>Google authorization failed</h2><p>Missing authorization code or state.</p></body></html>",
                status_code=400,
            )
        try:
            result = await auth.complete_authorization(state, code)
            try:
                await application.bot.send_message(
                    chat_id=result.telegram_user_id,
                    text=(
                        "Google Drive connected successfully.\n"
                        f"Account: {result.google_email or 'authorized account'}\n\n"
                        "Now use /drive to select a destination folder."
                    ),
                )
            except Exception:
                logger.exception("Could not send OAuth completion message to Telegram user %s", result.telegram_user_id)
            return HTMLResponse(
                "<html><body><h2>Google Drive connected</h2>"
                "<p>You can close this window and return to Telegram.</p></body></html>"
            )
        except Exception as exc:
            logger.exception("Google OAuth callback failed")
            return HTMLResponse(
                f"<html><body><h2>Google authorization failed</h2><p>{_escape_html(str(exc))}</p>"
                "<p>Close this window and send /connect again.</p></body></html>",
                status_code=400,
            )

    @app.post("/telegram/webhook")
    async def telegram_webhook(request: Request, x_telegram_bot_api_secret_token: str | None = Header(default=None)) -> dict:
        if settings.update_mode != "webhook":
            raise HTTPException(status_code=404, detail="Webhook mode is disabled")
        if x_telegram_bot_api_secret_token != settings.webhook_secret:
            raise HTTPException(status_code=403, detail="Invalid webhook secret")
        payload = await request.json()
        await application.process_update(Update.de_json(payload, application.bot))
        return {"ok": True}

    return app


def _escape_html(value: str) -> str:
    return (
        value.replace("&", "&amp;")
        .replace("<", "&lt;")
        .replace(">", "&gt;")
        .replace('"', "&quot;")
        .replace("'", "&#x27;")
    )
