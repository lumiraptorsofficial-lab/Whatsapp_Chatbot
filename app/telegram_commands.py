"""Telegram team command handler (/resume, /pause, /paused, /help)."""

from __future__ import annotations

import logging
from typing import Any

from app.state_store import ConversationStateStore

logger = logging.getLogger(__name__)

_VALID_PLATFORMS = frozenset({"whatsapp", "instagram"})


def handle_telegram_command(
    update: dict[str, Any],
    authorized_chat_id: str,
    state_store: ConversationStateStore,
) -> tuple[str | None, str | None]:
    """Process one incoming Telegram Bot API update.

    Strictly checks that message.chat.id matches TELEGRAM_CHAT_ID.
    Returns (reply_chat_id, reply_text) or (None, None) if ignored.
    """
    message = update.get("message") or update.get("channel_post")
    if not isinstance(message, dict):
        return None, None

    chat_id = str((message.get("chat") or {}).get("id") or "").strip()
    expected_chat_id = authorized_chat_id.strip()
    if not expected_chat_id or chat_id != expected_chat_id:
        logger.warning("Ignored unauthorized Telegram command from chat_id=%s", chat_id)
        return None, None

    text = str(message.get("text") or "").strip()
    if not text.startswith("/"):
        return None, None

    parts = text.split()
    cmd = parts[0].split("@", 1)[0].lower()

    if cmd == "/help":
        return (
            chat_id,
            "LumiRaptors Bot Team Commands:\n"
            "/paused — list paused chats\n"
            "/resume <whatsapp|instagram> <chat_id> — resume bot replies\n"
            "/pause <whatsapp|instagram> <chat_id> — pause bot replies",
        )

    if cmd == "/paused":
        paused = state_store.list_paused()
        if not paused:
            return chat_id, "No chats are currently paused."
        lines = ["Paused chats:"]
        for item in paused:
            lines.append(
                f"• {item['platform']} {item['chat_id']} (reason={item['reason']})"
            )
        return chat_id, "\n".join(lines)

    if cmd == "/resume":
        if len(parts) < 3:
            return chat_id, "Usage: /resume <whatsapp|instagram> <chat_id>"
        platform = parts[1].lower()
        target_chat = parts[2].strip()
        if platform not in _VALID_PLATFORMS or not target_chat:
            return chat_id, "Usage: /resume <whatsapp|instagram> <chat_id>"
        was_paused = state_store.resume_user(platform, target_chat)
        if was_paused:
            return chat_id, f"Resumed bot replies for {platform} {target_chat}."
        return chat_id, f"{platform} {target_chat} was not paused."

    if cmd == "/pause":
        if len(parts) < 3:
            return chat_id, "Usage: /pause <whatsapp|instagram> <chat_id>"
        platform = parts[1].lower()
        target_chat = parts[2].strip()
        if platform not in _VALID_PLATFORMS or not target_chat:
            return chat_id, "Usage: /pause <whatsapp|instagram> <chat_id>"
        state_store.pause_user(platform, target_chat, reason="handover")
        return chat_id, f"Paused bot replies for {platform} {target_chat}."

    return chat_id, "Unknown command. Send /help for available commands."
