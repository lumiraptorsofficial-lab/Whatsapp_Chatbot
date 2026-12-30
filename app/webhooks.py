"""Meta webhook signature verification and payload parsing.

Follows official Meta Cloud API and Instagram Messaging API webhook formats:
- X-Hub-Signature-256: "sha256=<hex HMAC-SHA256 of raw request body>"
- WhatsApp payload: object == "whatsapp_business_account"
- Instagram payload: object == "instagram" (message echoes have is_echo=True)
"""

from __future__ import annotations

import hashlib
import hmac
import logging
from dataclasses import dataclass
from typing import Any, Literal

logger = logging.getLogger(__name__)

Platform = Literal["whatsapp", "instagram"]


@dataclass(frozen=True)
class IncomingEvent:
    """Normalized incoming (or echo) message event from WhatsApp or Instagram."""

    platform: Platform
    message_id: str
    chat_id: str
    sender_id: str
    recipient_id: str
    timestamp: str
    message_type: str
    text: str | None = None
    sender_name: str | None = None
    phone_number_id: str | None = None
    is_echo: bool = False
    is_self: bool = False
    app_id: str | None = None
    interactive_id: str | None = None

    @property
    def normalized_text(self) -> str:
        """Return message text lowercased and stripped (empty string when absent)."""
        return (self.text or "").strip().lower()


def verify_webhook_signature(
    raw_body: bytes,
    signature_header: str | None,
    platform: Platform,
    meta_app_secret: str,
    instagram_app_secret: str = "",
) -> tuple[bool, str | None]:
    """Verify Meta's X-Hub-Signature-256 HMAC-SHA256 header against raw_body.

    For WhatsApp, checks META_APP_SECRET.
    For Instagram, checks META_APP_SECRET first and also tries INSTAGRAM_APP_SECRET.
    Returns (is_valid, matched_secret_env_name). Never logs or returns secret values.
    """
    if not signature_header or not signature_header.startswith("sha256="):
        logger.warning(
            "Webhook signature missing or malformed for platform=%s", platform
        )
        return False, None

    provided_digest = signature_header[len("sha256=") :].strip().lower()
    if not provided_digest:
        logger.warning("Webhook signature digest empty for platform=%s", platform)
        return False, None

    candidates: list[tuple[str, str]] = []
    if meta_app_secret:
        candidates.append(("META_APP_SECRET", meta_app_secret))
    if platform == "instagram" and instagram_app_secret:
        candidates.append(("INSTAGRAM_APP_SECRET", instagram_app_secret))

    if not candidates:
        logger.error(
            "No app secret configured for webhook verification on platform=%s",
            platform,
        )
        return False, None

    for secret_name, secret_value in candidates:
        expected_digest = hmac.new(
            key=secret_value.encode("utf-8"),
            msg=raw_body,
            digestmod=hashlib.sha256,
        ).hexdigest()
        if hmac.compare_digest(provided_digest, expected_digest):
            logger.info(
                "Webhook signature verified for platform=%s using %s",
                platform,
                secret_name,
            )
            return True, secret_name

    logger.warning(
        "Webhook signature mismatch for platform=%s (tried: %s)",
        platform,
        ", ".join(name for name, _ in candidates),
    )
    return False, None


def parse_whatsapp_events(payload: dict[str, Any]) -> list[IncomingEvent]:
    """Extract normalized message events from a WhatsApp Cloud API webhook payload.

    Ignores delivery/read status updates (value.statuses) and unrelated fields.
    """
    if payload.get("object") != "whatsapp_business_account":
        return []

    events: list[IncomingEvent] = []
    for entry in payload.get("entry") or []:
        for change in entry.get("changes") or []:
            field = change.get("field")
            value = change.get("value") or {}
            metadata = value.get("metadata") or {}
            phone_number_id = str(metadata.get("phone_number_id") or "")

            contact_names: dict[str, str] = {}
            first_contact_wa_id = ""
            for contact in value.get("contacts") or []:
                wa_id = str(contact.get("wa_id") or "")
                if wa_id and not first_contact_wa_id:
                    first_contact_wa_id = wa_id
                profile_name = (contact.get("profile") or {}).get("name")
                if wa_id and profile_name:
                    contact_names[wa_id] = str(profile_name)

            if field == "smb_message_echoes":
                for msg in value.get("message_echoes") or []:
                    message_id = str(msg.get("id") or "").strip()
                    sender_id = str(msg.get("from") or "").strip()
                    customer_chat_id = str(msg.get("to") or first_contact_wa_id).strip()
                    if not message_id or not customer_chat_id:
                        continue
                    msg_type = str(msg.get("type") or "unknown")
                    text_body = (
                        (msg.get("text") or {}).get("body") if msg_type == "text" else None
                    )
                    events.append(
                        IncomingEvent(
                            platform="whatsapp",
                            message_id=message_id,
                            chat_id=customer_chat_id,
                            sender_id=sender_id,
                            recipient_id=customer_chat_id,
                            timestamp=str(msg.get("timestamp") or ""),
                            message_type=msg_type,
                            text=text_body,
                            sender_name=contact_names.get(customer_chat_id),
                            phone_number_id=phone_number_id or None,
                            is_echo=True,
                            is_self=False,
                        )
                    )
                continue

            if field != "messages":
                continue

            for msg in value.get("messages") or []:
                message_id = str(msg.get("id") or "").strip()
                sender_id = str(msg.get("from") or "").strip()
                if not message_id or not sender_id:
                    continue

                msg_type = str(msg.get("type") or "unknown")
                text_body: str | None = None
                interactive_id: str | None = None
                if msg_type == "text":
                    raw_text = (msg.get("text") or {}).get("body")
                    text_body = str(raw_text).strip() if raw_text is not None else None
                elif msg_type == "button":
                    raw_btn = (msg.get("button") or {}).get("text")
                    text_body = str(raw_btn).strip() if raw_btn is not None else None
                elif msg_type == "interactive":
                    interactive = msg.get("interactive") or {}
                    itype = interactive.get("type")
                    if itype == "button_reply":
                        br = interactive.get("button_reply") or {}
                        interactive_id = str(br.get("id") or "").strip() or None
                        btn_title = str(br.get("title") or "").strip()
                        text_body = btn_title or interactive_id
                    elif itype == "list_reply":
                        lr = interactive.get("list_reply") or {}
                        interactive_id = str(lr.get("id") or "").strip() or None
                        list_title = str(lr.get("title") or "").strip()
                        text_body = list_title or interactive_id

                events.append(
                    IncomingEvent(
                        platform="whatsapp",
                        message_id=message_id,
                        chat_id=sender_id,
                        sender_id=sender_id,
                        recipient_id=phone_number_id,
                        timestamp=str(msg.get("timestamp") or ""),
                        message_type=msg_type,
                        text=text_body,
                        sender_name=contact_names.get(sender_id),
                        phone_number_id=phone_number_id or None,
                        is_echo=False,
                        is_self=False,
                        interactive_id=interactive_id,
                    )
                )

    return events


def parse_instagram_events(
    payload: dict[str, Any],
    instagram_user_id: str = "",
) -> list[IncomingEvent]:
    """Extract normalized message events from an Instagram Messaging webhook payload.

    Treats both message.is_echo=True and sender.id == instagram_user_id as echoes
    so callers ignore them cleanly and return 200 OK without pausing or alerting.
    """
    if payload.get("object") != "instagram":
        return []

    own_ig_id = instagram_user_id.strip()
    events: list[IncomingEvent] = []
    for entry in payload.get("entry") or []:
        for item in entry.get("messaging") or []:
            message = item.get("message")
            if not isinstance(message, dict):
                # Skip read receipts, reactions, postbacks, etc. in Milestone 1
                continue

            message_id = str(message.get("mid") or "").strip()
            sender_id = str((item.get("sender") or {}).get("id") or "").strip()
            recipient_id = str((item.get("recipient") or {}).get("id") or "").strip()
            if not message_id or not sender_id:
                continue

            is_echo = bool(message.get("is_echo", False)) or (
                bool(own_ig_id) and sender_id == own_ig_id
            )
            is_self = bool(message.get("is_self", False))
            if is_echo or is_self:
                logger.info(
                    "Ignored Instagram echo/self webhook message_id=%s sender_id=%s",
                    message_id,
                    sender_id,
                )
                continue

            app_id_raw = message.get("app_id")
            app_id = str(app_id_raw) if app_id_raw is not None else None
            quick_reply_payload = (
                str((message.get("quick_reply") or {}).get("payload") or "") or None
            )

            chat_id = sender_id

            text_body = message.get("text")
            if text_body is not None:
                msg_type = "text"
            elif message.get("attachments"):
                attachments = message.get("attachments") or []
                first_type = (
                    str(attachments[0].get("type") or "attachment")
                    if attachments and isinstance(attachments[0], dict)
                    else "attachment"
                )
                msg_type = first_type
            else:
                msg_type = "unknown"

            events.append(
                IncomingEvent(
                    platform="instagram",
                    message_id=message_id,
                    chat_id=chat_id,
                    sender_id=sender_id,
                    recipient_id=recipient_id,
                    timestamp=str(item.get("timestamp") or ""),
                    message_type=msg_type,
                    text=str(text_body) if text_body is not None else None,
                    is_echo=False,
                    is_self=False,
                    app_id=app_id,
                    interactive_id=quick_reply_payload,
                )
            )

    return events
