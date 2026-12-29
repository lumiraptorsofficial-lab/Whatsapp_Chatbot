"""FastAPI application entry point for the LumiRaptors chatbot."""

from __future__ import annotations

import hmac
import json
import logging
from contextlib import asynccontextmanager
from typing import AsyncIterator

import httpx
from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.responses import JSONResponse, PlainTextResponse

from app.booking_service import BookingService
from app.calendar_client import GoogleCalendarClient
from app.config import Settings, get_settings
from app.db import Database
from app.dispatcher import ChatDispatcher, MessageDeduplicator
from app.echo_tracker import OutboundEchoTracker
from app.graph import BotEngine
from app.handlers import handle_event
from app.persistence import PersistenceService
from app.reminders import ReminderService
from app.sheets_client import GoogleSheetsClient
from app.state_store import ConversationStateStore
from app.telegram_client import TelegramClient, format_alert_text
from app.telegram_commands import handle_telegram_command
from app.webhooks import (
    Platform,
    parse_instagram_events,
    parse_whatsapp_events,
    verify_webhook_signature,
)

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(name)s: %(message)s",
)
logger = logging.getLogger(__name__)


_TELEGRAM_ERROR_CATEGORIES = frozenset(
    {
        "llm_error",
        "calendar_error",
        "booking_rules_error",
        "sheets_error",
        "db_error",
        "messaging_error",
        "reminder_error",
        "webhook_error",
        "unhandled_error",
    }
)


def create_app(
    settings: Settings | None = None,
    http_client: httpx.AsyncClient | None = None,
    bot_engine: BotEngine | None = None,
    persistence: PersistenceService | None = None,
) -> FastAPI:
    """Create and configure the FastAPI app (injectable for tests)."""
    resolved_settings = settings or get_settings()
    owns_client = http_client is None

    @asynccontextmanager
    async def lifespan(application: FastAPI) -> AsyncIterator[None]:
        client = (
            http_client
            if http_client is not None
            else httpx.AsyncClient(timeout=resolved_settings.http_timeout_seconds)
        )
        db: Database | None = None
        active_persistence = persistence

        telegram = TelegramClient(settings=resolved_settings, http_client=client)
        echo_tracker = OutboundEchoTracker()
        reminder_service: ReminderService | None = None

        async def _send_alert(
            category: str,
            platform: str,
            chat_id: str,
            detail: str,
            include_resume_hint: bool,
        ) -> None:
            # Telegram is strictly for real errors (never staff_reply or handover alerts).
            if category not in _TELEGRAM_ERROR_CATEGORIES:
                logger.info(
                    "Suppressing non-error Telegram alert category=%s platform=%s chat_id=%s",
                    category,
                    platform,
                    chat_id,
                )
                return
            text = format_alert_text(
                category=category,
                platform=platform,
                chat_id=chat_id,
                detail=detail,
                include_resume_hint=include_resume_hint,
            )
            await telegram.send_message(text)

        if bot_engine is not None:
            engine = bot_engine
        else:
            if active_persistence is None:
                try:
                    db = Database(resolved_settings.database_url)
                    db.init_schema()
                except Exception as exc:
                    # Keep app & /health alive even if DB is temporarily unreachable.
                    logger.error(
                        "Database initialization failed error=%s", type(exc).__name__
                    )
                    db = None

                sheets = (
                    GoogleSheetsClient(resolved_settings)
                    if resolved_settings.google_sheet_id.strip()
                    else None
                )
                if db is not None:
                    active_persistence = PersistenceService(db=db, sheets_client=sheets)
            else:
                sheets = (
                    GoogleSheetsClient(resolved_settings)
                    if resolved_settings.google_sheet_id.strip()
                    else None
                )

            if db is not None:
                try:
                    reminder_service = ReminderService(
                        settings=resolved_settings,
                        db=db,
                        http_client=client,
                        echo_tracker=echo_tracker,
                        alert_callback=_send_alert,
                        sheets_client=sheets,
                    )
                    reminder_service.start()
                    await reminder_service.catch_up_on_startup()
                except Exception as exc:
                    logger.error(
                        "ReminderService initialization failed error=%s",
                        type(exc).__name__,
                    )
                    reminder_service = None

            async def _on_booking_change(record, status: str) -> None:
                if active_persistence is not None:
                    await active_persistence.record_booking(record, status)
                if reminder_service is not None:
                    await reminder_service.handle_booking_change(record, status)

            async def _on_whatsapp_consent(booking_id: str, consent: bool) -> None:
                if active_persistence is not None:
                    active_persistence.set_whatsapp_consent(booking_id, consent)
                if consent and reminder_service is not None:
                    await reminder_service.send_booking_notification(
                        booking_id=booking_id,
                        reminder_type="confirm_created",
                        scheduled_for_iso="ig_consent_confirm",
                    )

            booking_service = BookingService(
                calendar_client=GoogleCalendarClient(resolved_settings),
                on_booking_change=_on_booking_change,
                db_busy_provider=(
                    active_persistence.get_booked_intervals
                    if active_persistence is not None
                    else None
                ),
            )
            state_store = ConversationStateStore(
                db=db,
                auto_resume_hours=resolved_settings.handover_auto_resume_hours,
                alert_callback=_send_alert,
            )
            engine = BotEngine(
                settings=resolved_settings,
                state_store=state_store,
                booking_service=booking_service,
                persistence=active_persistence,
                on_whatsapp_consent=_on_whatsapp_consent,
            )

        deduplicator = MessageDeduplicator(
            max_entries=resolved_settings.dedup_max_entries,
            ttl_seconds=resolved_settings.dedup_ttl_seconds,
            db_checker=(
                active_persistence.record_processed_message
                if active_persistence is not None
                else None
            ),
        )

        async def _dispatch_handler(event):
            await handle_event(
                event,
                resolved_settings,
                client,
                bot_engine=engine,
                echo_tracker=echo_tracker,
            )

        dispatcher = ChatDispatcher(handler=_dispatch_handler, deduplicator=deduplicator)
        application.state.settings = resolved_settings
        application.state.http_client = client
        application.state.telegram = telegram
        application.state.echo_tracker = echo_tracker
        application.state.reminder_service = reminder_service
        application.state.bot_engine = engine
        application.state.persistence = active_persistence
        application.state.dispatcher = dispatcher
        logger.info("LumiRaptors chatbot started (Milestone 6 confirmations & reminders)")
        try:
            yield
        finally:
            await dispatcher.wait_idle()
            if reminder_service is not None:
                reminder_service.shutdown()
            if owns_client:
                await client.aclose()
            if db is not None:
                db.dispose()
            logger.info("LumiRaptors chatbot stopped")

    application = FastAPI(
        title="LumiRaptors WhatsApp & Instagram Chatbot",
        version="0.1.0",
        lifespan=lifespan,
    )

    @application.api_route("/health", methods=["GET", "HEAD"])
    async def health() -> dict[str, str]:
        """Lightweight liveness check (GET & HEAD). Must NEVER touch the database."""
        return {"status": "ok"}

    def _verify_challenge(
        mode: str | None,
        token: str | None,
        challenge: str | None,
        platform: Platform,
    ) -> PlainTextResponse:
        expected_token = resolved_settings.meta_verify_token
        if not expected_token:
            logger.error("META_VERIFY_TOKEN is not configured")
            raise HTTPException(status_code=503, detail="Verify token not configured")

        if (
            mode == "subscribe"
            and token is not None
            and challenge is not None
            and hmac.compare_digest(token, expected_token)
        ):
            logger.info("Webhook verified for platform=%s", platform)
            return PlainTextResponse(content=challenge, status_code=200)

        logger.warning("Webhook verification failed for platform=%s", platform)
        raise HTTPException(status_code=403, detail="Verification failed")

    async def _receive_webhook(request: Request, platform: Platform) -> JSONResponse:
        raw_body = await request.body()
        sig_header = request.headers.get("X-Hub-Signature-256")
        valid, _matched_secret = verify_webhook_signature(
            raw_body=raw_body,
            signature_header=sig_header,
            platform=platform,
            meta_app_secret=resolved_settings.meta_app_secret,
            instagram_app_secret=resolved_settings.instagram_app_secret,
        )
        if not valid:
            raise HTTPException(status_code=403, detail="Invalid signature")

        try:
            payload = json.loads(raw_body)
        except json.JSONDecodeError as exc:
            raise HTTPException(status_code=400, detail="Invalid JSON payload") from exc

        if not isinstance(payload, dict):
            raise HTTPException(status_code=400, detail="JSON payload must be an object")

        events = (
            parse_whatsapp_events(payload)
            if platform == "whatsapp"
            else parse_instagram_events(
                payload, instagram_user_id=resolved_settings.instagram_user_id
            )
        )

        dispatcher: ChatDispatcher = request.app.state.dispatcher
        accepted = 0
        for event in events:
            if dispatcher.enqueue(event):
                accepted += 1

        return JSONResponse(
            content={"status": "ok", "queued": accepted},
            status_code=200,
        )

    @application.get("/webhook/whatsapp")
    async def verify_whatsapp_webhook(
        hub_mode: str | None = Query(default=None, alias="hub.mode"),
        hub_verify_token: str | None = Query(default=None, alias="hub.verify_token"),
        hub_challenge: str | None = Query(default=None, alias="hub.challenge"),
    ) -> PlainTextResponse:
        return _verify_challenge(hub_mode, hub_verify_token, hub_challenge, "whatsapp")

    @application.post("/webhook/whatsapp")
    async def receive_whatsapp_webhook(request: Request) -> JSONResponse:
        return await _receive_webhook(request, "whatsapp")

    @application.get("/webhook/instagram")
    async def verify_instagram_webhook(
        hub_mode: str | None = Query(default=None, alias="hub.mode"),
        hub_verify_token: str | None = Query(default=None, alias="hub.verify_token"),
        hub_challenge: str | None = Query(default=None, alias="hub.challenge"),
    ) -> PlainTextResponse:
        return _verify_challenge(hub_mode, hub_verify_token, hub_challenge, "instagram")

    @application.post("/webhook/instagram")
    async def receive_instagram_webhook(request: Request) -> JSONResponse:
        return await _receive_webhook(request, "instagram")

    @application.post("/webhook/telegram")
    async def receive_telegram_webhook(request: Request) -> JSONResponse:
        secret = resolved_settings.telegram_webhook_secret.strip()
        if secret:
            provided = request.headers.get("X-Telegram-Bot-Api-Secret-Token") or ""
            if not hmac.compare_digest(provided, secret):
                logger.warning("Telegram webhook secret token mismatch")
                raise HTTPException(status_code=401, detail="Invalid secret token")

        try:
            update = await request.json()
        except Exception as exc:
            raise HTTPException(status_code=400, detail="Invalid JSON") from exc

        if not isinstance(update, dict):
            raise HTTPException(status_code=400, detail="JSON payload must be an object")

        engine: BotEngine = request.app.state.bot_engine
        tg_client: TelegramClient = request.app.state.telegram
        reply_chat_id, reply_text = handle_telegram_command(
            update=update,
            authorized_chat_id=resolved_settings.telegram_chat_id,
            state_store=engine.state_store,
        )
        if reply_chat_id and reply_text:
            await tg_client.send_message(reply_text, chat_id=reply_chat_id)

        return JSONResponse(content={"status": "ok"}, status_code=200)

    return application


app = create_app()
