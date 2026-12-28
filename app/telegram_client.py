"""Telegram Bot API client for team alerts and command replies.

Never logs TELEGRAM_BOT_TOKEN or request URLs containing the bot token.
"""

from __future__ import annotations

import logging

import httpx

from app.config import Settings

logger = logging.getLogger(__name__)


def format_alert_text(
    category: str,
    platform: str,
    chat_id: str,
    detail: str,
    include_resume_hint: bool = False,
) -> str:
    """Build a concise plain-text alert for the LumiRaptors team."""
    lines = [
        f"🚨 LumiRaptors Bot Alert [{category}]",
        f"Platform: {platform}",
        f"Chat ID: {chat_id}",
    ]
    if detail:
        lines.append(f"Detail: {detail[:500]}")
    if include_resume_hint and platform in ("whatsapp", "instagram") and chat_id:
        lines.append(f"Resume: /resume {platform} {chat_id}")
    return "\n".join(lines)


class TelegramClient:
    """Async sender for Telegram Bot API sendMessage (never raises on failure)."""

    def __init__(
        self,
        settings: Settings,
        http_client: httpx.AsyncClient,
    ) -> None:
        self._settings = settings
        self._http = http_client

    @property
    def is_configured(self) -> bool:
        return bool(
            self._settings.telegram_bot_token.strip()
            and self._settings.telegram_chat_id.strip()
        )

    async def send_message(
        self,
        text: str,
        chat_id: str | None = None,
    ) -> bool:
        """Send a plain-text message to the configured team Telegram chat."""
        token = self._settings.telegram_bot_token.strip()
        target_chat = (chat_id or self._settings.telegram_chat_id).strip()
        if not token or not target_chat:
            logger.debug("Telegram not configured; skipping alert send")
            return False

        url = f"https://api.telegram.org/bot{token}/sendMessage"
        payload = {
            "chat_id": target_chat,
            "text": text[:4000],
            "disable_web_page_preview": True,
        }
        try:
            resp = await self._http.post(url, json=payload)
            resp.raise_for_status()
            logger.info("Sent Telegram alert successfully")
            return True
        except httpx.HTTPStatusError as exc:
            # Never log exc.request.url because it contains the bot token.
            logger.error("Telegram API HTTP error status=%s", exc.response.status_code)
            return False
        except httpx.HTTPError as exc:
            logger.error("Telegram network error=%s", type(exc).__name__)
            return False
