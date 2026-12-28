"""Persistence coordinator for SQLAlchemy database and Google Sheets sync.

Strictly enforces:
- Intern, job, and careers inquiries are NEVER stored as sales leads.
- Google Sheets failures never crash bot replies or roll back Calendar bookings.
- Webhook deduplication IDs persist across restarts.
"""

from __future__ import annotations

import logging
from datetime import datetime, timezone
from typing import Any

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError

from app.booking_rules import normalize_booking_id
from app.booking_service import BookingRecord, format_slot
from app.db import Database
from app.guardrails import is_careers_query
from app.knowledge import IST
from app.models import (
    BookingDbRecord,
    ProcessedMessageRecord,
    SalesLeadRecord,
)
from app.sheets_client import SheetsAPIError, SheetsClientProtocol

logger = logging.getLogger(__name__)

_NON_LEAD_INTENTS = frozenset(
    {"careers", "off_topic", "error", "abuse", "blocked_injection", "paused", "booking_error"}
)


def _now_ist_str() -> str:
    return datetime.now(IST).strftime("%Y-%m-%d %H:%M IST")


class PersistenceService:
    """Persists sales leads, bookings, and processed message IDs."""

    def __init__(
        self,
        db: Database,
        sheets_client: SheetsClientProtocol | None = None,
    ) -> None:
        self._db = db
        self._sheets = sheets_client

    @property
    def db(self) -> Database:
        return self._db

    def record_processed_message(self, platform: str, message_id: str) -> bool:
        """Record (platform, message_id). Return True if already seen (duplicate)."""
        try:
            with self._db.session() as sess:
                sess.add(
                    ProcessedMessageRecord(
                        platform=platform,
                        message_id=message_id,
                        processed_at=datetime.now(timezone.utc),
                    )
                )
            return False
        except IntegrityError:
            return True
        except Exception as exc:
            logger.error("DB dedup check failed error=%s", type(exc).__name__)
            return False

    async def record_sales_lead(
        self,
        platform: str,
        chat_id: str,
        intent: str,
        is_sales_lead: bool,
        inquiry_summary: str,
        customer_name: str | None = None,
        phone: str | None = None,
        service_interest: str | None = None,
        source_status: str = "new",
    ) -> bool:
        """Upsert a sales lead in DB & Google Sheets.

        Returns False and writes nothing for intern/job/careers or non-sales intents.
        """
        if (
            not is_sales_lead
            or intent in _NON_LEAD_INTENTS
            or is_careers_query(inquiry_summary)
        ):
            logger.info(
                "Skipping non-lead inquiry platform=%s chat_id=%s intent=%s",
                platform,
                chat_id,
                intent,
            )
            return False

        clean_summary = " ".join((inquiry_summary or "").strip().split())[:400]
        row_values: list[str] | None = None
        lead_id: int | None = None

        try:
            with self._db.session() as sess:
                existing = sess.execute(
                    select(SalesLeadRecord).where(
                        SalesLeadRecord.platform == platform,
                        SalesLeadRecord.chat_id == chat_id,
                    )
                ).scalar_one_or_none()

                if existing is None:
                    existing = SalesLeadRecord(
                        platform=platform,
                        chat_id=chat_id,
                        customer_name=customer_name,
                        phone=phone,
                        service_interest=service_interest,
                        inquiry_summary=clean_summary,
                        intent=intent,
                        source_status=source_status,
                        sheet_synced=False,
                    )
                    sess.add(existing)
                    sess.flush()
                else:
                    if customer_name:
                        existing.customer_name = customer_name
                    if phone:
                        existing.phone = phone
                    if service_interest:
                        existing.service_interest = service_interest
                    if clean_summary:
                        existing.inquiry_summary = clean_summary
                    existing.intent = intent
                    # Preserve 'booked' status once achieved.
                    if existing.source_status != "booked":
                        existing.source_status = source_status
                    existing.sheet_synced = False
                    sess.flush()

                lead_id = existing.id
                row_values = [
                    _now_ist_str(),
                    existing.platform,
                    existing.chat_id,
                    existing.customer_name or "",
                    existing.phone or "",
                    existing.service_interest or "",
                    existing.intent,
                    existing.source_status,
                    existing.inquiry_summary,
                ]
        except Exception as exc:
            logger.error(
                "ALERT_HOOK category=db_error platform=%s chat_id=%s error=%s",
                platform,
                chat_id,
                type(exc).__name__,
            )
            return False

        if self._sheets is not None and row_values is not None and lead_id is not None:
            try:
                await self._sheets.upsert_lead_row(platform, chat_id, row_values)
                with self._db.session() as sess:
                    rec = sess.get(SalesLeadRecord, lead_id)
                    if rec is not None:
                        rec.sheet_synced = True
            except SheetsAPIError as exc:
                logger.warning(
                    "ALERT_HOOK category=sheets_error platform=%s chat_id=%s error=%s",
                    platform,
                    chat_id,
                    exc,
                )

        return True

    async def record_booking(
        self,
        booking: BookingRecord,
        status: str,
    ) -> None:
        """Persist confirmed/rescheduled/cancelled booking in DB & Google Sheets."""
        slot_ist = format_slot(booking.start_dt, IST)
        row_values: list[str] | None = None
        record_pk: int | None = None

        try:
            with self._db.session() as sess:
                existing = sess.execute(
                    select(BookingDbRecord).where(
                        BookingDbRecord.booking_id == booking.booking_id
                    )
                ).scalar_one_or_none()

                if existing is None:
                    existing = BookingDbRecord(
                        booking_id=booking.booking_id,
                        event_id=booking.event_id,
                        platform=booking.owner_platform,
                        chat_id=booking.owner_chat_id,
                        customer_name=booking.customer_name,
                        customer_phone=booking.customer_phone,
                        service=booking.service,
                        start_dt=booking.start_dt.astimezone(timezone.utc),
                        end_dt=booking.end_dt.astimezone(timezone.utc),
                        status=status,
                        sheet_synced=False,
                    )
                    sess.add(existing)
                    sess.flush()
                else:
                    existing.event_id = booking.event_id
                    existing.customer_name = booking.customer_name
                    existing.customer_phone = booking.customer_phone
                    existing.service = booking.service
                    existing.start_dt = booking.start_dt.astimezone(timezone.utc)
                    existing.end_dt = booking.end_dt.astimezone(timezone.utc)
                    existing.status = status
                    existing.sheet_synced = False
                    sess.flush()

                record_pk = existing.id
                row_values = [
                    _now_ist_str(),
                    existing.booking_id,
                    existing.event_id,
                    existing.platform,
                    existing.chat_id,
                    existing.customer_name,
                    existing.customer_phone,
                    existing.service,
                    slot_ist,
                    existing.status,
                ]
        except Exception as exc:
            logger.error(
                "ALERT_HOOK category=db_error platform=%s chat_id=%s booking_id=%s error=%s",
                booking.owner_platform,
                booking.owner_chat_id,
                booking.booking_id,
                type(exc).__name__,
            )
            return

        if self._sheets is not None and row_values is not None and record_pk is not None:
            try:
                await self._sheets.upsert_booking_row(booking.booking_id, row_values)
                with self._db.session() as sess:
                    rec = sess.get(BookingDbRecord, record_pk)
                    if rec is not None:
                        rec.sheet_synced = True
            except SheetsAPIError as exc:
                logger.warning(
                    "ALERT_HOOK category=sheets_error platform=%s chat_id=%s booking_id=%s error=%s",
                    booking.owner_platform,
                    booking.owner_chat_id,
                    booking.booking_id,
                    exc,
                )

        # Keep the sales lead row enriched on confirmed/rescheduled bookings.
        if status in ("confirmed", "rescheduled"):
            await self.record_sales_lead(
                platform=booking.owner_platform,
                chat_id=booking.owner_chat_id,
                intent="booking",
                is_sales_lead=True,
                inquiry_summary=f"Booked {booking.service} ({slot_ist})",
                customer_name=booking.customer_name,
                phone=booking.customer_phone,
                service_interest=booking.service,
                source_status="booked",
            )

    def set_whatsapp_consent(self, booking_id: str, consent: bool) -> bool:
        """Persist explicit WhatsApp notification consent for an Instagram booking."""
        normalized_id = normalize_booking_id(booking_id)
        try:
            with self._db.session() as sess:
                rec = sess.execute(
                    select(BookingDbRecord).where(
                        BookingDbRecord.booking_id == normalized_id
                    )
                ).scalar_one_or_none()
                if rec is None:
                    return False
                rec.whatsapp_consent = bool(consent)
            return True
        except Exception as exc:
            logger.error("Failed to update whatsapp_consent error=%s", type(exc).__name__)
            return False

    def get_booked_intervals(
        self,
        window_start: datetime,
        window_end: datetime,
        tz: Any,
        exclude_booking_id: str | None = None,
    ) -> list[tuple[datetime, datetime]]:
        """Return active (confirmed/rescheduled) booking intervals overlapping window."""
        w_start_utc = window_start.astimezone(timezone.utc)
        w_end_utc = window_end.astimezone(timezone.utc)
        normalized_exclude = (
            normalize_booking_id(exclude_booking_id) if exclude_booking_id else None
        )
        intervals: list[tuple[datetime, datetime]] = []
        try:
            with self._db.session() as sess:
                rows = sess.execute(
                    select(BookingDbRecord).where(
                        BookingDbRecord.status.in_(("confirmed", "rescheduled"))
                    )
                ).scalars().all()
                for row in rows:
                    if normalized_exclude and normalize_booking_id(row.booking_id) == normalized_exclude:
                        continue
                    s_dt = row.start_dt
                    e_dt = row.end_dt
                    if s_dt.tzinfo is None:
                        s_dt = s_dt.replace(tzinfo=timezone.utc)
                    if e_dt.tzinfo is None:
                        e_dt = e_dt.replace(tzinfo=timezone.utc)
                    if e_dt > w_start_utc and s_dt < w_end_utc:
                        intervals.append((s_dt.astimezone(tz), e_dt.astimezone(tz)))
        except Exception as exc:
            logger.error("Failed to fetch DB busy intervals error=%s", type(exc).__name__)
        return intervals

    def list_sales_leads(self) -> list[dict[str, Any]]:
        """Read-only helper for tests and admin checks."""
        with self._db.session() as sess:
            rows = sess.execute(select(SalesLeadRecord)).scalars().all()
            return [
                {
                    "platform": r.platform,
                    "chat_id": r.chat_id,
                    "customer_name": r.customer_name,
                    "phone": r.phone,
                    "service_interest": r.service_interest,
                    "intent": r.intent,
                    "source_status": r.source_status,
                    "sheet_synced": r.sheet_synced,
                    "inquiry_summary": r.inquiry_summary,
                }
                for r in rows
            ]

    def list_bookings(self) -> list[dict[str, Any]]:
        """Read-only helper for tests and admin checks."""
        with self._db.session() as sess:
            rows = sess.execute(select(BookingDbRecord)).scalars().all()
            return [
                {
                    "booking_id": r.booking_id,
                    "event_id": r.event_id,
                    "platform": r.platform,
                    "chat_id": r.chat_id,
                    "customer_name": r.customer_name,
                    "customer_phone": r.customer_phone,
                    "service": r.service,
                    "status": r.status,
                    "sheet_synced": r.sheet_synced,
                }
                for r in rows
            ]
