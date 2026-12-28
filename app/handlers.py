"""Webhook event handler routing messages through LangGraph BotEngine.

Handles:
- First-message welcome flow & post-booking/cancel/abort welcome re-send:
  * WhatsApp: Interactive List Message ("All Services") + follow-up capabilities text
  * Instagram: Cleaned greeting + numbered services list + blank line + capabilities text
- Names-only service selection menu during booking ("book a consultation")
- Staff-reply echo detection (pauses chat & alerts team on Telegram)
- Ignoring the bot's own outbound echoes via OutboundEchoTracker
- Recording outbound message IDs after WhatsApp/Instagram sends succeed
- Alerting Telegram on outbound MessagingError failures
"""

from __future__ import annotations

import logging
from typing import Any

import httpx

from app.config import Settings
from app.echo_tracker import OutboundEchoTracker
from app.graph import BotEngine
from app.guardrails import (
    EXIT_BOOKING_ID,
    EXIT_BUTTON_TITLE,
    FOLLOW_UP_SERVICES_BODY,
    FOLLOW_UP_SERVICES_CLOSING_TEXT,
    WELCOME_CLOSING_TEXT,
    WELCOME_GREETING_BODY,
    WHATSAPP_SERVICE_ROWS,
    WHATSAPP_SERVICE_TITLES_ONLY,
    apply_first_message_disclosure,
    build_instagram_followup_services_message,
    build_instagram_welcome_message,
    ensure_safe_customer_reply,
)
from app.messaging import (
    MessagingError,
    send_instagram_text,
    send_whatsapp_interactive_list,
    send_whatsapp_reply_buttons,
    send_whatsapp_text,
)
from app.webhooks import IncomingEvent

logger = logging.getLogger(__name__)


def _extract_outbound_message_id(platform: str, response_data: dict[str, Any]) -> str | None:
    if platform == "whatsapp":
        msgs = response_data.get("messages") or []
        if msgs and isinstance(msgs[0], dict):
            mid = msgs[0].get("id")
            return str(mid) if mid else None
    elif platform == "instagram":
        mid = response_data.get("message_id")
        return str(mid) if mid else None
    return None


def _build_non_text_reply(event: IncomingEvent, bot_engine: BotEngine) -> str | None:
    if bot_engine.state_store.is_paused(event.platform, event.chat_id):
        return None

    reply = (
        f"I received your {event.message_type} message, "
        "but I can only read text right now. How can I help you with LumiRaptors?"
    )
    if not bot_engine.state_store.has_sent_first_reply(event.platform, event.chat_id):
        reply = apply_first_message_disclosure(reply, "en")
        bot_engine.state_store.mark_first_reply_sent(event.platform, event.chat_id)
    return reply


async def _send_welcome_bundle(
    event: IncomingEvent,
    settings: Settings,
    http_client: httpx.AsyncClient,
    tracker: OutboundEchoTracker | None,
) -> None:
    """Send the exact welcome message + services menu for WhatsApp or Instagram."""
    if event.platform == "whatsapp":
        resp_list = await send_whatsapp_interactive_list(
            client=http_client,
            settings=settings,
            to=event.sender_id,
            body_text=WELCOME_GREETING_BODY,
            button_text="All Services",
            section_title="LumiRaptors Services",
            rows=list(WHATSAPP_SERVICE_ROWS),
            phone_number_id=event.phone_number_id,
        )
        if tracker is not None:
            tracker.record("whatsapp", _extract_outbound_message_id("whatsapp", resp_list))
        resp_closing = await send_whatsapp_text(
            client=http_client,
            settings=settings,
            to=event.sender_id,
            body=WELCOME_CLOSING_TEXT,
            phone_number_id=event.phone_number_id,
        )
        if tracker is not None:
            tracker.record("whatsapp", _extract_outbound_message_id("whatsapp", resp_closing))
    elif event.platform == "instagram":
        resp_ig = await send_instagram_text(
            client=http_client,
            settings=settings,
            recipient_id=event.sender_id,
            body=build_instagram_welcome_message(),
        )
        if tracker is not None:
            tracker.record("instagram", _extract_outbound_message_id("instagram", resp_ig))


async def _send_followup_services_menu(
    event: IncomingEvent,
    settings: Settings,
    http_client: httpx.AsyncClient,
    tracker: OutboundEchoTracker | None,
) -> None:
    """Ask if the user needs any more services and show All Services (no greeting/fallback)."""
    if event.platform == "whatsapp":
        resp_list = await send_whatsapp_interactive_list(
            client=http_client,
            settings=settings,
            to=event.sender_id,
            body_text=FOLLOW_UP_SERVICES_BODY,
            button_text="All Services",
            section_title="LumiRaptors Services",
            rows=list(WHATSAPP_SERVICE_ROWS),
            phone_number_id=event.phone_number_id,
        )
        if tracker is not None:
            tracker.record("whatsapp", _extract_outbound_message_id("whatsapp", resp_list))
        resp_closing = await send_whatsapp_text(
            client=http_client,
            settings=settings,
            to=event.sender_id,
            body=FOLLOW_UP_SERVICES_CLOSING_TEXT,
            phone_number_id=event.phone_number_id,
        )
        if tracker is not None:
            tracker.record("whatsapp", _extract_outbound_message_id("whatsapp", resp_closing))
    elif event.platform == "instagram":
        resp_ig = await send_instagram_text(
            client=http_client,
            settings=settings,
            recipient_id=event.sender_id,
            body=build_instagram_followup_services_message(),
        )
        if tracker is not None:
            tracker.record("instagram", _extract_outbound_message_id("instagram", resp_ig))


async def handle_event(
    event: IncomingEvent,
    settings: Settings,
    http_client: httpx.AsyncClient,
    bot_engine: BotEngine | None = None,
    echo_tracker: OutboundEchoTracker | None = None,
) -> None:
    """Handle one normalized incoming or echo webhook event."""
    engine = bot_engine or BotEngine(settings=settings)
    tracker = echo_tracker

    if event.is_self:
        logger.info(
            "Ignoring self event platform=%s message_id=%s",
            event.platform,
            event.message_id,
        )
        return

    if event.is_echo:
        # Ignore all echoes cleanly on both platforms (no pause, no Telegram alert).
        logger.info(
            "Ignoring echo event platform=%s message_id=%s chat_id=%s",
            event.platform,
            event.message_id,
            event.chat_id,
        )
        return

    send_welcome_menu = False
    send_welcome_after = False
    send_service_menu = False
    send_exit_button = False
    interactive_menu: dict[str, Any] | None = None
    reply_buttons: list[dict[str, str]] | None = None
    if event.text and event.text.strip():
        result = await engine.respond(
            platform=event.platform,
            chat_id=event.chat_id,
            user_text=event.text.strip(),
            interactive_id=event.interactive_id,
        )
        if not result.should_reply or not result.reply:
            return
        reply_text = ensure_safe_customer_reply(result.reply, result.language)
        send_service_menu = result.send_service_menu
        send_welcome_after = result.send_welcome_after
        send_exit_button = result.send_exit_button
        interactive_menu = result.interactive_menu
        reply_buttons = result.reply_buttons
        send_welcome_menu = (
            result.is_first_reply
            and result.intent not in ("abuse", "decline")
            and not send_service_menu
            and not send_welcome_after
            and not send_exit_button
            and interactive_menu is None
            and reply_buttons is None
        )
        logger.info(
            "Prepared reply platform=%s chat_id=%s intent=%s lead=%s handover=%s lang=%s first=%s",
            event.platform,
            event.chat_id,
            result.intent,
            result.is_sales_lead,
            result.needs_handover,
            result.language,
            result.is_first_reply,
        )
    else:
        non_text_reply = _build_non_text_reply(event, engine)
        if not non_text_reply:
            return
        reply_text = non_text_reply

    try:
        if send_welcome_menu:
            await _send_welcome_bundle(event, settings, http_client, tracker)
        elif event.platform == "whatsapp":
            if send_service_menu:
                resp_data = await send_whatsapp_interactive_list(
                    client=http_client,
                    settings=settings,
                    to=event.sender_id,
                    body_text=reply_text,
                    button_text="All Services",
                    section_title="LumiRaptors Services",
                    rows=list(WHATSAPP_SERVICE_TITLES_ONLY),
                    phone_number_id=event.phone_number_id,
                )
            elif interactive_menu is not None:
                resp_data = await send_whatsapp_interactive_list(
                    client=http_client,
                    settings=settings,
                    to=event.sender_id,
                    body_text=reply_text,
                    button_text=interactive_menu["button_text"],
                    section_title=interactive_menu["section_title"],
                    rows=list(interactive_menu["rows"]),
                    phone_number_id=event.phone_number_id,
                )
            elif reply_buttons:
                resp_data = await send_whatsapp_reply_buttons(
                    client=http_client,
                    settings=settings,
                    to=event.sender_id,
                    body_text=reply_text,
                    buttons=list(reply_buttons),
                    phone_number_id=event.phone_number_id,
                )
            elif send_exit_button:
                resp_data = await send_whatsapp_reply_buttons(
                    client=http_client,
                    settings=settings,
                    to=event.sender_id,
                    body_text=reply_text,
                    buttons=[{"id": EXIT_BOOKING_ID, "title": EXIT_BUTTON_TITLE}],
                    phone_number_id=event.phone_number_id,
                )
            else:
                resp_data = await send_whatsapp_text(
                    client=http_client,
                    settings=settings,
                    to=event.sender_id,
                    body=reply_text,
                    phone_number_id=event.phone_number_id,
                )
            if tracker is not None:
                tracker.record("whatsapp", _extract_outbound_message_id("whatsapp", resp_data))
        elif event.platform == "instagram":
            qr_list = (
                [{"title": EXIT_BUTTON_TITLE, "payload": EXIT_BOOKING_ID}]
                if send_exit_button
                else None
            )
            resp_data = await send_instagram_text(
                client=http_client,
                settings=settings,
                recipient_id=event.sender_id,
                body=reply_text,
                quick_replies=qr_list,
            )
            if tracker is not None:
                tracker.record("instagram", _extract_outbound_message_id("instagram", resp_data))

        if send_welcome_after:
            await _send_followup_services_menu(event, settings, http_client, tracker)
    except MessagingError as exc:
        logger.error(
            "Failed to send reply platform=%s chat_id=%s message_id=%s error=%s",
            event.platform,
            event.chat_id,
            event.message_id,
            exc,
        )
        await engine.state_store.emit_alert_async(
            platform=event.platform,
            chat_id=event.chat_id,
            category="messaging_error",
            detail=str(exc),
        )
