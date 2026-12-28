"""Booking confirmations and restart-safe APScheduler reminders (Milestone 6).

Key guarantees:
- Persistent SQLAlchemyJobStore backed by the app's SQLAlchemy Engine.
- Top-level picklable job function (never pickles clients/engines/locks).
- Idempotency ledger (sent_reminders) prevents duplicate sends across restarts.
- Startup catch-up sends missed reminders ONLY for future appointments.
- Approved WhatsApp Utility templates used outside the 24-hour window.
- Instagram customers receive WhatsApp messages ONLY with explicit consent and
  a validated WhatsApp phone number.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable
from datetime import datetime, timedelta, timezone
from typing import Any

import httpx
from apscheduler.jobstores.sqlalchemy import SQLAlchemyJobStore
from apscheduler.schedulers.asyncio import AsyncIOScheduler
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError

from app.booking_rules import normalize_booking_id, validate_phone
from app.booking_service import BookingRecord
from app.config import Settings
from app.db import Database
from app.echo_tracker import OutboundEchoTracker
from app.knowledge import IST
from app.messaging import (
    MessagingError,
    send_instagram_text,
    send_whatsapp_template,
    send_whatsapp_text,
)
from app.models import BookingDbRecord, ChatSessionRecord, SentReminderRecord

logger = logging.getLogger(__name__)

# Registered active ReminderService for the top-level picklable APScheduler job.
_ACTIVE_REMINDER_SERVICE: ReminderService | None = None


def set_active_reminder_service(service: ReminderService | None) -> None:
    global _ACTIVE_REMINDER_SERVICE
    _ACTIVE_REMINDER_SERVICE = service


async def run_reminder_job(
    booking_id: str,
    reminder_type: str,
    scheduled_for_iso: str,
) -> None:
    """Top-level picklable entrypoint executed by APScheduler."""
    if _ACTIVE_REMINDER_SERVICE is None:
        logger.warning(
            "Reminder job fired without active service booking_id=%s type=%s",
            booking_id,
            reminder_type,
        )
        return
    await _ACTIVE_REMINDER_SERVICE.send_booking_notification(
        booking_id=booking_id,
        reminder_type=reminder_type,
        scheduled_for_iso=scheduled_for_iso,
    )


async def run_periodic_reminder_sweep() -> None:
    """Top-level picklable 15-minute sweep executed by APScheduler."""
    if _ACTIVE_REMINDER_SERVICE is None:
        logger.warning("Periodic reminder sweep fired without active service")
        return
    await _ACTIVE_REMINDER_SERVICE.process_due_reminders()


def parse_reminder_offsets_hours(raw: str) -> list[float]:
    offsets: list[float] = []
    for part in (raw or "").split(","):
        cleaned = part.strip()
        if not cleaned:
            continue
        try:
            val = float(cleaned)
            if val > 0:
                offsets.append(val)
        except ValueError:
            logger.warning("Ignoring invalid REMINDER_HOURS_BEFORE value: %r", cleaned)
    return sorted(set(offsets), reverse=True) or [1.0]


def _reminder_type_for_hours(hours: float) -> str:
    label = str(int(hours)) if hours.is_integer() else str(hours).replace(".", "_")
    return f"remind_{label}h"


def _job_id_for(booking_id: str, reminder_type: str) -> str:
    return f"lr_reminder:{booking_id}:{reminder_type}"


def _format_date_time_ist(dt: datetime) -> tuple[str, str]:
    local = dt.astimezone(IST)
    date_str = local.strftime("%d %b %Y")
    time_str = local.strftime("%I:%M %p").lstrip("0")
    return date_str, time_str


def _build_freeform_text(
    reminder_type: str,
    name: str,
    service: str,
    date_str: str,
    time_str: str,
    booking_id: str,
) -> str:
    if reminder_type == "confirm_created":
        return (
            f"Hi {name}, your LumiRaptors consultation for {service} is confirmed for "
            f"{date_str} at {time_str} (IST). Booking ID: {booking_id}."
        )
    if reminder_type == "confirm_rescheduled":
        return (
            f"Hi {name}, your LumiRaptors consultation for {service} (Booking ID: {booking_id}) "
            f"has been rescheduled to {date_str} at {time_str} (IST)."
        )
    if reminder_type == "confirm_cancelled":
        return (
            f"Hi {name}, your LumiRaptors consultation for {service} scheduled on "
            f"{date_str} at {time_str} (IST) (Booking ID: {booking_id}) has been cancelled."
        )
    if reminder_type == "remind_daily":
        return (
            f"Reminder: Hi {name}, your LumiRaptors consultation for {service} is coming up on "
            f"{date_str} at {time_str} (IST). Booking ID: {booking_id}. "
            "Reply here if you need to reschedule or cancel."
        )
    return (
        f"Hi {name}, reminder for your LumiRaptors consultation for {service} on "
        f"{date_str} at {time_str} (IST). Booking ID: {booking_id}."
    )


def _template_name_for(settings: Settings, reminder_type: str) -> str:
    if reminder_type == "confirm_created":
        return settings.wa_tpl_booking_confirmed
    if reminder_type == "confirm_rescheduled":
        return settings.wa_tpl_booking_rescheduled
    if reminder_type == "confirm_cancelled":
        return settings.wa_tpl_booking_cancelled
    return settings.wa_tpl_booking_reminder


def _extract_out_id(channel: str, resp: dict[str, Any]) -> str | None:
    if channel == "whatsapp":
        msgs = resp.get("messages") or []
        if msgs and isinstance(msgs[0], dict):
            val = msgs[0].get("id")
            return str(val) if val else None
    elif channel == "instagram":
        val = resp.get("message_id")
        return str(val) if val else None
    return None


class ReminderService:
    """Manages confirmations, persistent APScheduler reminders, and safe catch-up."""

    def __init__(
        self,
        settings: Settings,
        db: Database,
        http_client: httpx.AsyncClient,
        echo_tracker: OutboundEchoTracker | None = None,
        clock: Callable[[], datetime] | None = None,
        alert_callback: Any | None = None,
        use_scheduler: bool = True,
    ) -> None:
        self._settings = settings
        self._db = db
        self._http = http_client
        self._echo_tracker = echo_tracker
        self._clock = clock or (lambda: datetime.now(timezone.utc))
        self._alert_callback = alert_callback
        self._offsets_hours = parse_reminder_offsets_hours(settings.reminder_hours_before)
        self._final_reminder_hours = min(self._offsets_hours)
        self._repeat_hours = max(0.0, float(settings.reminder_repeat_hours))
        self._sweep_lock = asyncio.Lock()
        self._scheduler: AsyncIOScheduler | None = None
        if use_scheduler:
            self._scheduler = AsyncIOScheduler(
                jobstores={"default": SQLAlchemyJobStore(engine=db.engine)},
                timezone=timezone.utc,
                job_defaults={
                    "coalesce": True,
                    "max_instances": 1,
                    "misfire_grace_time": 3600,
                },
            )

    def _now_utc(self) -> datetime:
        dt = self._clock()
        return dt.astimezone(timezone.utc) if dt.tzinfo else dt.replace(tzinfo=timezone.utc)

    def start(self) -> None:
        """Start APScheduler, register active target, and schedule 15-min reminder sweep."""
        set_active_reminder_service(self)
        if self._scheduler is not None and not self._scheduler.running:
            self._scheduler.start()
            self._scheduler.add_job(
                run_periodic_reminder_sweep,
                trigger="interval",
                minutes=15,
                id="lr_periodic_reminder_sweep",
                replace_existing=True,
            )
            logger.info(
                "APScheduler started with SQLAlchemyJobStore final_h=%s repeat_h=%s sweep=15m",
                self._final_reminder_hours,
                self._repeat_hours,
            )

    def shutdown(self) -> None:
        if self._scheduler is not None and self._scheduler.running:
            self._scheduler.shutdown(wait=False)
            logger.info("APScheduler stopped")
        if _ACTIVE_REMINDER_SERVICE is self:
            set_active_reminder_service(None)

    def _is_within_24h_window(self, platform: str, chat_id: str, now_utc: datetime) -> bool:
        with self._db.session() as sess:
            rec = sess.execute(
                select(ChatSessionRecord).where(
                    ChatSessionRecord.platform == platform,
                    ChatSessionRecord.chat_id == chat_id,
                )
            ).scalar_one_or_none()
            if rec is None or rec.last_customer_msg_at is None:
                return False
            last_dt = rec.last_customer_msg_at
            if last_dt.tzinfo is None:
                last_dt = last_dt.replace(tzinfo=timezone.utc)
            return (now_utc - last_dt) <= timedelta(hours=24)

    def _claim_send(
        self,
        booking_id: str,
        reminder_type: str,
        scheduled_for_iso: str,
        channel: str,
        delivery_mode: str,
    ) -> bool:
        """Atomically record a send claim; return False if already sent."""
        try:
            with self._db.session() as sess:
                sess.add(
                    SentReminderRecord(
                        booking_id=booking_id,
                        reminder_type=reminder_type,
                        scheduled_for_utc=scheduled_for_iso,
                        channel=channel,
                        delivery_mode=delivery_mode,
                        sent_at=self._now_utc(),
                    )
                )
            return True
        except IntegrityError:
            logger.info(
                "Skipping duplicate reminder booking_id=%s type=%s scheduled=%s",
                booking_id,
                reminder_type,
                scheduled_for_iso,
            )
            return False

    async def send_booking_notification(
        self,
        booking_id: str,
        reminder_type: str,
        scheduled_for_iso: str,
    ) -> bool:
        """Deliver one confirmation or reminder honoring 24h window, consent, and idempotency."""
        now_utc = self._now_utc()
        is_reminder = reminder_type.startswith("remind_")

        normalized_id = normalize_booking_id(booking_id)
        with self._db.session() as sess:
            rec = sess.execute(
                select(BookingDbRecord).where(BookingDbRecord.booking_id == normalized_id)
            ).scalar_one_or_none()
            if rec is None:
                return False
            start_dt = rec.start_dt
            if start_dt.tzinfo is None:
                start_dt = start_dt.replace(tzinfo=timezone.utc)
            # Copy scalars before session closes.
            platform = rec.platform
            chat_id = rec.chat_id
            name = rec.customer_name
            phone = rec.customer_phone
            service = rec.service
            status = rec.status
            wa_consent = rec.whatsapp_consent

        # Never send reminders for cancelled or past appointments.
        if is_reminder and (status == "cancelled" or start_dt <= now_utc):
            logger.info(
                "Skipping reminder for cancelled/past booking_id=%s status=%s",
                booking_id,
                status,
            )
            return False

        # Choose channel & delivery mode.
        target_channel: str | None = None
        target_recipient: str = ""
        delivery_mode: str = "text"

        if platform == "whatsapp":
            target_channel = "whatsapp"
            target_recipient = chat_id
            delivery_mode = (
                "text"
                if self._is_within_24h_window("whatsapp", chat_id, now_utc)
                else "template"
            )
        elif platform == "instagram":
            validated_phone = validate_phone(phone)
            if wa_consent and validated_phone:
                # IG customer gave explicit WhatsApp consent -> send WhatsApp!
                # Check if they have an active WhatsApp 24h session; otherwise template.
                wa_digits = validated_phone.lstrip("+")
                target_channel = "whatsapp"
                target_recipient = wa_digits
                delivery_mode = (
                    "text"
                    if self._is_within_24h_window("whatsapp", wa_digits, now_utc)
                    else "template"
                )
            elif self._is_within_24h_window("instagram", chat_id, now_utc):
                target_channel = "instagram"
                target_recipient = chat_id
                delivery_mode = "text"
            else:
                logger.info(
                    "Skipping notification for IG booking_id=%s (no WA consent & outside IG 24h window)",
                    booking_id,
                )
                return False

        if not target_channel:
            return False

        if not self._claim_send(
            booking_id=booking_id,
            reminder_type=reminder_type,
            scheduled_for_iso=scheduled_for_iso,
            channel=target_channel,
            delivery_mode=delivery_mode,
        ):
            return False

        date_str, time_str = _format_date_time_ist(start_dt)
        try:
            resp: dict[str, Any]
            if target_channel == "whatsapp" and delivery_mode == "template":
                tpl_name = _template_name_for(self._settings, reminder_type)
                # Positional params match Milestone 1 Utility templates:
                # {{1}}=name, {{2}}=service, {{3}}=date, {{4}}=time, {{5}}=booking_id
                resp = await send_whatsapp_template(
                    client=self._http,
                    settings=self._settings,
                    to=target_recipient,
                    template_name=tpl_name,
                    body_parameters=[name, service, date_str, time_str, booking_id],
                )
            elif target_channel == "whatsapp":
                body = _build_freeform_text(
                    reminder_type, name, service, date_str, time_str, booking_id
                )
                resp = await send_whatsapp_text(
                    client=self._http,
                    settings=self._settings,
                    to=target_recipient,
                    body=body,
                )
            else:
                body = _build_freeform_text(
                    reminder_type, name, service, date_str, time_str, booking_id
                )
                resp = await send_instagram_text(
                    client=self._http,
                    settings=self._settings,
                    recipient_id=target_recipient,
                    body=body,
                )

            if self._echo_tracker is not None:
                self._echo_tracker.record(
                    target_channel, _extract_out_id(target_channel, resp)
                )
            return True
        except MessagingError as exc:
            logger.error(
                "ALERT_HOOK category=reminder_error booking_id=%s type=%s error=%s",
                booking_id,
                reminder_type,
                exc,
            )
            if self._alert_callback is not None:
                await self._alert_callback(
                    "reminder_error",
                    target_channel,
                    target_recipient,
                    f"booking_id={booking_id} type={reminder_type} error={exc}",
                    False,
                )
            return False

    def cancel_booking_jobs(self, booking_id: str) -> None:
        if self._scheduler is None:
            return
        for hours in self._offsets_hours:
            jid = _job_id_for(booking_id, _reminder_type_for_hours(hours))
            if self._scheduler.get_job(jid) is not None:
                self._scheduler.remove_job(jid)

    def _schedule_reminder_jobs(self, booking_id: str, start_dt: datetime) -> None:
        if self._scheduler is None:
            return
        now_utc = self._now_utc()
        start_utc = start_dt.astimezone(timezone.utc)
        for hours in self._offsets_hours:
            r_type = _reminder_type_for_hours(hours)
            fire_at = start_utc - timedelta(hours=hours)
            if fire_at <= now_utc or start_utc <= now_utc:
                continue
            jid = _job_id_for(booking_id, r_type)
            if self._scheduler.get_job(jid) is None:
                self._scheduler.add_job(
                    run_reminder_job,
                    trigger="date",
                    run_date=fire_at,
                    args=[booking_id, r_type, start_utc.isoformat()],
                    id=jid,
                )

    async def handle_booking_change(
        self,
        booking: BookingRecord,
        status: str,
        send_confirmation: bool = False,
    ) -> None:
        """Schedule/cancel reminder jobs. Only send a separate confirmation if requested.

        Interactive booking/reschedule/cancel turns already reply with ONE confirmation
        message from booking_flow.py, so send_confirmation defaults to False to prevent
        duplicate confirmation messages.
        """
        start_utc = booking.start_dt.astimezone(timezone.utc)
        slot_key = start_utc.isoformat()

        if status == "confirmed":
            self._schedule_reminder_jobs(booking.booking_id, start_utc)
            if send_confirmation:
                await self.send_booking_notification(
                    booking.booking_id, "confirm_created", slot_key
                )
        elif status == "rescheduled":
            self.cancel_booking_jobs(booking.booking_id)
            self._reset_reminder_flags(booking.booking_id)
            self._schedule_reminder_jobs(booking.booking_id, start_utc)
            if send_confirmation:
                await self.send_booking_notification(
                    booking.booking_id, "confirm_rescheduled", slot_key
                )
        elif status == "cancelled":
            self.cancel_booking_jobs(booking.booking_id)
            if send_confirmation:
                await self.send_booking_notification(
                    booking.booking_id, "confirm_cancelled", slot_key
                )

    def _reset_reminder_flags(self, booking_id: str) -> None:
        normalized_id = normalize_booking_id(booking_id)
        with self._db.session() as sess:
            rec = sess.execute(
                select(BookingDbRecord).where(BookingDbRecord.booking_id == normalized_id)
            ).scalar_one_or_none()
            if rec is not None:
                rec.last_daily_reminder_at = None
                rec.one_hour_reminder_sent = False

    def _mark_daily_reminder_sent(self, booking_id: str, sent_at: datetime) -> None:
        normalized_id = normalize_booking_id(booking_id)
        with self._db.session() as sess:
            rec = sess.execute(
                select(BookingDbRecord).where(BookingDbRecord.booking_id == normalized_id)
            ).scalar_one_or_none()
            if rec is not None:
                rec.last_daily_reminder_at = sent_at

    def _mark_one_hour_reminder_sent(self, booking_id: str) -> None:
        normalized_id = normalize_booking_id(booking_id)
        with self._db.session() as sess:
            rec = sess.execute(
                select(BookingDbRecord).where(BookingDbRecord.booking_id == normalized_id)
            ).scalar_one_or_none()
            if rec is not None:
                rec.one_hour_reminder_sent = True

    async def process_due_reminders(self) -> int:
        """Evaluate all upcoming confirmed/rescheduled bookings and send due reminders.

        Rules:
        - Skip cancelled bookings or bookings already started (now >= appointment_start).
        - Final reminder: if 0 < (start - now) <= final_hours (default 1h) and
          one_hour_reminder_sent is False -> send final reminder & set flag True.
        - Repeating reminder: if (start - now) > final_hours and REMINDER_REPEAT_HOURS > 0 ->
          send daily reminder if last_daily_reminder_at is empty (and >= repeat_hours since
          booking creation) OR (now - last_daily_reminder_at) >= repeat_hours; immediately
          update last_daily_reminder_at = now.
        """
        async with self._sweep_lock:
            now_utc = self._now_utc()
            final_window = timedelta(hours=self._final_reminder_hours)
            final_r_type = _reminder_type_for_hours(self._final_reminder_hours)
            repeat_delta = timedelta(hours=self._repeat_hours) if self._repeat_hours > 0 else None
            sent_count = 0

            with self._db.session() as sess:
                rows = sess.execute(
                    select(BookingDbRecord).where(
                        BookingDbRecord.status.in_(("confirmed", "rescheduled"))
                    )
                ).scalars().all()
                candidates: list[
                    tuple[str, datetime, datetime, datetime | None, bool]
                ] = []
                for r in rows:
                    s_dt = r.start_dt
                    if s_dt.tzinfo is None:
                        s_dt = s_dt.replace(tzinfo=timezone.utc)
                    if s_dt <= now_utc:
                        continue
                    c_dt = r.created_at
                    if c_dt.tzinfo is None:
                        c_dt = c_dt.replace(tzinfo=timezone.utc)
                    last_dt = r.last_daily_reminder_at
                    if last_dt is not None and last_dt.tzinfo is None:
                        last_dt = last_dt.replace(tzinfo=timezone.utc)
                    candidates.append(
                        (
                            r.booking_id,
                            s_dt,
                            c_dt,
                            last_dt,
                            bool(r.one_hour_reminder_sent),
                        )
                    )

            for booking_id, start_utc, created_utc, last_daily_utc, one_h_sent in candidates:
                remaining = start_utc - now_utc
                if remaining <= timedelta(0):
                    continue

                if remaining <= final_window:
                    if not one_h_sent:
                        sent = await self.send_booking_notification(
                            booking_id, final_r_type, start_utc.isoformat()
                        )
                        if sent:
                            self._mark_one_hour_reminder_sent(booking_id)
                            sent_count += 1
                    continue

                if repeat_delta is not None:
                    ref_dt = last_daily_utc if last_daily_utc is not None else created_utc
                    if (now_utc - ref_dt) >= repeat_delta:
                        # Unique key per repeat cycle prevents duplicate sends within a sweep.
                        cycle_key = (
                            f"{start_utc.isoformat()}|daily|{int(now_utc.timestamp() // 60)}"
                        )
                        sent = await self.send_booking_notification(
                            booking_id, "remind_daily", cycle_key
                        )
                        if sent:
                            self._mark_daily_reminder_sent(booking_id, now_utc)
                            sent_count += 1

            logger.info(
                "Reminder sweep completed future_bookings=%d sent=%d",
                len(candidates),
                sent_count,
            )
            return sent_count

    async def catch_up_on_startup(self) -> int:
        """After restart, immediately evaluate due reminders for future bookings."""
        return await self.process_due_reminders()
