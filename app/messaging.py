"""Outbound messaging clients for WhatsApp Cloud API and Instagram Messaging API.

Never logs access tokens or Authorization headers.
"""

from __future__ import annotations

import logging
from typing import Any

import httpx

from app.config import Settings
from app.guardrails import ensure_safe_customer_reply

logger = logging.getLogger(__name__)


class MessagingError(RuntimeError):
    """Raised when sending an outbound WhatsApp or Instagram message fails."""

    def __init__(
        self,
        message: str,
        *,
        status_code: int | None = None,
        error_code: int | None = None,
        error_body: str | None = None,
    ) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.error_code = error_code
        self.error_body = error_body


def resolve_reminder_template(settings: Settings) -> tuple[str, str]:
    """Return (template_name, language_code) for WhatsApp reminder templates.

    Prefers WHATSAPP_REMINDER_TEMPLATE_NAME / WHATSAPP_REMINDER_TEMPLATE_LANG
    when explicitly set; falls back to legacy WA_TPL_BOOKING_REMINDER /
    WHATSAPP_TEMPLATE_LANG and defaults ('lumiraptors_booking_reminder', 'en').
    """
    name = (settings.whatsapp_reminder_template_name or "").strip()
    if "whatsapp_reminder_template_name" not in settings.model_fields_set:
        legacy_name = (settings.wa_tpl_booking_reminder or "").strip()
        if legacy_name:
            name = legacy_name

    lang = (settings.whatsapp_reminder_template_lang or "").strip()
    if "whatsapp_reminder_template_lang" not in settings.model_fields_set:
        legacy_lang = (settings.whatsapp_template_lang or "").strip()
        if legacy_lang:
            lang = legacy_lang

    return (name or "lumiraptors_booking_reminder", lang or "en")


async def send_whatsapp_text(
    client: httpx.AsyncClient,
    settings: Settings,
    to: str,
    body: str,
    phone_number_id: str | None = None,
) -> dict[str, Any]:
    """Send a plain text message via the WhatsApp Cloud API."""
    token = settings.whatsapp_access_token.strip()
    target_phone_id = (phone_number_id or settings.whatsapp_phone_number_id).strip()
    if not token or not target_phone_id:
        raise MessagingError(
            "WhatsApp credentials missing (WHATSAPP_ACCESS_TOKEN or WHATSAPP_PHONE_NUMBER_ID)."
        )

    url = (
        f"https://graph.facebook.com/{settings.meta_graph_api_version}"
        f"/{target_phone_id}/messages"
    )
    headers = {
        "Authorization": f"Bearer {token}",
        "Content-Type": "application/json",
    }
    body = ensure_safe_customer_reply(body)
    payload = {
        "messaging_product": "whatsapp",
        "recipient_type": "individual",
        "to": to,
        "type": "text",
        "text": {
            "preview_url": False,
            "body": body,
        },
    }

    try:
        response = await client.post(url, headers=headers, json=payload)
        response.raise_for_status()
        data = response.json()
        logger.info("Sent WhatsApp message successfully to=%s", to)
        return data
    except httpx.HTTPStatusError as exc:
        logger.error(
            "WhatsApp API error status=%s to=%s body=%s",
            exc.response.status_code,
            to,
            exc.response.text[:300],
        )
        raise MessagingError(
            f"WhatsApp API returned HTTP {exc.response.status_code}"
        ) from exc
    except httpx.HTTPError as exc:
        logger.error("WhatsApp network error to=%s error=%s", to, type(exc).__name__)
        raise MessagingError(f"WhatsApp network error: {type(exc).__name__}") from exc


async def send_whatsapp_template(
    client: httpx.AsyncClient,
    settings: Settings,
    to: str,
    template_name: str | None = None,
    body_parameters: list[str] | None = None,
    language_code: str | None = None,
    phone_number_id: str | None = None,
) -> dict[str, Any]:
    """Send an approved WhatsApp Utility template with positional body parameters."""
    token = settings.whatsapp_access_token.strip()
    target_phone_id = (phone_number_id or settings.whatsapp_phone_number_id).strip()
    if not token or not target_phone_id:
        raise MessagingError(
            "WhatsApp credentials missing (WHATSAPP_ACCESS_TOKEN or WHATSAPP_PHONE_NUMBER_ID)."
        )

    default_tpl_name, default_tpl_lang = resolve_reminder_template(settings)
    resolved_template_name = (
        template_name if template_name is not None else default_tpl_name
    ).strip()
    resolved_language_code = (
        language_code if language_code is not None else default_tpl_lang
    ).strip()

    url = (
        f"https://graph.facebook.com/{settings.meta_graph_api_version}"
        f"/{target_phone_id}/messages"
    )
    headers = {
        "Authorization": f"Bearer {token}",
        "Content-Type": "application/json",
    }
    components: list[dict[str, Any]] = []
    if body_parameters:
        components.append(
            {
                "type": "body",
                "parameters": [
                    {"type": "text", "text": str(val)} for val in body_parameters
                ],
            }
        )
    payload: dict[str, Any] = {
        "messaging_product": "whatsapp",
        "recipient_type": "individual",
        "to": to,
        "type": "template",
        "template": {
            "name": resolved_template_name,
            "language": {"code": resolved_language_code},
            "components": components,
        },
    }

    try:
        response = await client.post(url, headers=headers, json=payload)
        response.raise_for_status()
        data = response.json()
        logger.info(
            "Sent WhatsApp template=%s lang=%s successfully to=%s",
            resolved_template_name,
            resolved_language_code,
            to,
        )
        return data
    except httpx.HTTPStatusError as exc:
        status_code = exc.response.status_code
        raw_body = exc.response.text[:300]
        error_code: int | None = None
        try:
            err_json = exc.response.json()
            if isinstance(err_json, dict):
                err_obj = err_json.get("error")
                if isinstance(err_obj, dict) and err_obj.get("code") is not None:
                    error_code = int(err_obj["code"])
        except (ValueError, TypeError):
            error_code = None
        logger.error(
            "WhatsApp template API error status=%s code=%s template=%s lang=%s to=%s body=%s",
            status_code,
            error_code,
            resolved_template_name,
            resolved_language_code,
            to,
            raw_body,
        )
        detail = f"WhatsApp template API returned HTTP {status_code}"
        if error_code is not None:
            detail += f" (code {error_code})"
        raise MessagingError(
            detail,
            status_code=status_code,
            error_code=error_code,
            error_body=raw_body,
        ) from exc
    except httpx.HTTPError as exc:
        logger.error(
            "WhatsApp template network error template=%s lang=%s to=%s error=%s",
            resolved_template_name,
            resolved_language_code,
            to,
            type(exc).__name__,
        )
        raise MessagingError(
            f"WhatsApp template network error: {type(exc).__name__}"
        ) from exc


async def send_whatsapp_interactive_list(
    client: httpx.AsyncClient,
    settings: Settings,
    to: str,
    body_text: str,
    button_text: str,
    section_title: str,
    rows: list[dict[str, str]],
    footer_text: str | None = None,
    phone_number_id: str | None = None,
) -> dict[str, Any]:
    """Send a WhatsApp Interactive List Message (max 10 rows, title <=24, desc <=72)."""
    token = settings.whatsapp_access_token.strip()
    target_phone_id = (phone_number_id or settings.whatsapp_phone_number_id).strip()
    if not token or not target_phone_id:
        raise MessagingError(
            "WhatsApp credentials missing (WHATSAPP_ACCESS_TOKEN or WHATSAPP_PHONE_NUMBER_ID)."
        )

    url = (
        f"https://graph.facebook.com/{settings.meta_graph_api_version}"
        f"/{target_phone_id}/messages"
    )
    headers = {
        "Authorization": f"Bearer {token}",
        "Content-Type": "application/json",
    }
    interactive: dict[str, Any] = {
        "type": "list",
        "body": {"text": body_text},
        "action": {
            "button": button_text[:20],
            "sections": [
                {
                    "title": section_title[:24],
                    "rows": [
                        (
                            {
                                "id": row["id"],
                                "title": row["title"][:24],
                                "description": row["description"][:72],
                            }
                            if row.get("description")
                            else {
                                "id": row["id"],
                                "title": row["title"][:24],
                            }
                        )
                        for row in rows[:10]
                    ],
                }
            ],
        },
    }
    if footer_text:
        interactive["footer"] = {"text": footer_text[:60]}

    payload = {
        "messaging_product": "whatsapp",
        "recipient_type": "individual",
        "to": to,
        "type": "interactive",
        "interactive": interactive,
    }

    try:
        response = await client.post(url, headers=headers, json=payload)
        response.raise_for_status()
        data = response.json()
        logger.info("Sent WhatsApp interactive list successfully to=%s", to)
        return data
    except httpx.HTTPStatusError as exc:
        logger.error(
            "WhatsApp interactive list API error status=%s to=%s body=%s",
            exc.response.status_code,
            to,
            exc.response.text[:300],
        )
        raise MessagingError(
            f"WhatsApp interactive list API returned HTTP {exc.response.status_code}"
        ) from exc
    except httpx.HTTPError as exc:
        logger.error(
            "WhatsApp interactive list network error to=%s error=%s",
            to,
            type(exc).__name__,
        )
        raise MessagingError(
            f"WhatsApp interactive list network error: {type(exc).__name__}"
        ) from exc


async def send_whatsapp_reply_buttons(
    client: httpx.AsyncClient,
    settings: Settings,
    to: str,
    body_text: str,
    buttons: list[dict[str, str]],
    footer_text: str | None = None,
    phone_number_id: str | None = None,
) -> dict[str, Any]:
    """Send a WhatsApp Interactive Reply Button message (1–3 buttons, title <=20 chars)."""
    token = settings.whatsapp_access_token.strip()
    target_phone_id = (phone_number_id or settings.whatsapp_phone_number_id).strip()
    if not token or not target_phone_id:
        raise MessagingError(
            "WhatsApp credentials missing (WHATSAPP_ACCESS_TOKEN or WHATSAPP_PHONE_NUMBER_ID)."
        )

    url = (
        f"https://graph.facebook.com/{settings.meta_graph_api_version}"
        f"/{target_phone_id}/messages"
    )
    headers = {
        "Authorization": f"Bearer {token}",
        "Content-Type": "application/json",
    }
    interactive: dict[str, Any] = {
        "type": "button",
        "body": {"text": body_text[:1024]},
        "action": {
            "buttons": [
                {
                    "type": "reply",
                    "reply": {
                        "id": btn["id"][:256],
                        "title": btn["title"][:20],
                    },
                }
                for btn in buttons[:3]
            ]
        },
    }
    if footer_text:
        interactive["footer"] = {"text": footer_text[:60]}

    payload = {
        "messaging_product": "whatsapp",
        "recipient_type": "individual",
        "to": to,
        "type": "interactive",
        "interactive": interactive,
    }

    try:
        response = await client.post(url, headers=headers, json=payload)
        response.raise_for_status()
        data = response.json()
        logger.info("Sent WhatsApp reply button message successfully to=%s", to)
        return data
    except httpx.HTTPStatusError as exc:
        logger.error(
            "WhatsApp reply button API error status=%s to=%s body=%s",
            exc.response.status_code,
            to,
            exc.response.text[:300],
        )
        raise MessagingError(
            f"WhatsApp reply button API returned HTTP {exc.response.status_code}"
        ) from exc
    except httpx.HTTPError as exc:
        logger.error(
            "WhatsApp reply button network error to=%s error=%s",
            to,
            type(exc).__name__,
        )
        raise MessagingError(
            f"WhatsApp reply button network error: {type(exc).__name__}"
        ) from exc


async def send_instagram_text(
    client: httpx.AsyncClient,
    settings: Settings,
    recipient_id: str,
    body: str,
    instagram_user_id: str | None = None,
    quick_replies: list[dict[str, str]] | None = None,
) -> dict[str, Any]:
    """Send a plain text DM (with optional Quick Replies) via /{INSTAGRAM_USER_ID}/messages."""
    token = settings.instagram_access_token.strip()
    ig_user_id = (instagram_user_id or settings.instagram_user_id).strip()
    if not token or not ig_user_id:
        raise MessagingError(
            "Instagram credentials missing (INSTAGRAM_ACCESS_TOKEN or INSTAGRAM_USER_ID)."
        )

    base_url = settings.instagram_graph_base_url.rstrip("/")
    url = f"{base_url}/{settings.meta_graph_api_version}/{ig_user_id}/messages"
    headers = {
        "Authorization": f"Bearer {token}",
        "Content-Type": "application/json",
    }
    body = ensure_safe_customer_reply(body)
    message_obj: dict[str, Any] = {"text": body}
    if quick_replies:
        message_obj["quick_replies"] = [
            {
                "content_type": "text",
                "title": qr["title"][:20],
                "payload": qr["payload"],
            }
            for qr in quick_replies[:13]
        ]
    payload: dict[str, Any] = {
        "recipient": {"id": recipient_id},
        "message": message_obj,
    }

    try:
        response = await client.post(url, headers=headers, json=payload)
        response.raise_for_status()
        data = response.json()
        logger.info("Sent Instagram message successfully to=%s", recipient_id)
        return data
    except httpx.HTTPStatusError as exc:
        logger.error(
            "Instagram API error status=%s to=%s body=%s",
            exc.response.status_code,
            recipient_id,
            exc.response.text[:300],
        )
        raise MessagingError(
            f"Instagram API returned HTTP {exc.response.status_code}"
        ) from exc
    except httpx.HTTPError as exc:
        logger.error(
            "Instagram network error to=%s error=%s", recipient_id, type(exc).__name__
        )
        raise MessagingError(f"Instagram network error: {type(exc).__name__}") from exc
