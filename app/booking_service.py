"""Booking service with strict hours.md validation, ownership isolation, and double-booking prevention."""

from __future__ import annotations

import asyncio
import logging
import secrets
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

BookingChangeCallback = Callable[[Any, str], Awaitable[None]]
DbBusyProvider = Callable[
    [datetime, datetime, ZoneInfo, str | None], list[tuple[datetime, datetime]]
]

from app.booking_rules import (
    BookingRules,
    BookingRulesError,
    check_date_validity,
    check_slot_validity,
    generate_candidate_slots,
    load_booking_rules,
    normalize_booking_id,
    validate_phone,
)
from app.calendar_client import CalendarAPIError, CalendarClientProtocol

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class BookingRecord:
    """Normalized booking owned by a single (platform, chat_id) customer."""

    event_id: str
    booking_id: str
    owner_platform: str
    owner_chat_id: str
    customer_name: str
    customer_phone: str
    service: str
    start_dt: datetime
    end_dt: datetime


@dataclass(frozen=True)
class BookingOutcome:
    """Result returned by create/reschedule/cancel operations."""

    ok: bool
    message: str
    booking: BookingRecord | None = None
    suggested_slots: tuple[datetime, ...] = ()
    error_code: str | None = None


def _parse_event_bounds(
    event: dict[str, Any], tz: ZoneInfo
) -> tuple[datetime, datetime] | None:
    if event.get("status") == "cancelled" or event.get("transparency") == "transparent":
        return None

    start_obj = event.get("start") or {}
    end_obj = event.get("end") or {}

    start_dt_str = start_obj.get("dateTime")
    end_dt_str = end_obj.get("dateTime")
    if start_dt_str and end_dt_str:
        s = datetime.fromisoformat(start_dt_str.replace("Z", "+00:00")).astimezone(tz)
        e = datetime.fromisoformat(end_dt_str.replace("Z", "+00:00")).astimezone(tz)
        return s, e

    # All-day busy event blocks the whole day in local tz.
    start_date_str = start_obj.get("date")
    end_date_str = end_obj.get("date")
    if start_date_str and end_date_str:
        sd = date.fromisoformat(start_date_str)
        ed = date.fromisoformat(end_date_str)
        s = datetime.combine(sd, time.min, tzinfo=tz)
        e = datetime.combine(ed, time.min, tzinfo=tz)
        return s, e

    return None


def _event_to_booking(event: dict[str, Any], tz: ZoneInfo) -> BookingRecord | None:
    props = (event.get("extendedProperties") or {}).get("private") or {}
    owner_platform = str(props.get("owner_platform") or "")
    owner_chat_id = str(props.get("owner_chat_id") or "")
    booking_id = str(props.get("booking_id") or "")
    event_id = str(event.get("id") or "")
    if not (owner_platform and owner_chat_id and booking_id and event_id):
        return None

    bounds = _parse_event_bounds(event, tz)
    if bounds is None:
        return None
    start_dt, end_dt = bounds

    return BookingRecord(
        event_id=event_id,
        booking_id=booking_id,
        owner_platform=owner_platform,
        owner_chat_id=owner_chat_id,
        customer_name=str(props.get("customer_name") or ""),
        customer_phone=str(props.get("customer_phone") or ""),
        service=str(props.get("service") or event.get("summary") or "Consultation"),
        start_dt=start_dt,
        end_dt=end_dt,
    )


def _overlaps_with_buffer(
    slot_start: datetime,
    slot_end: datetime,
    busy_start: datetime,
    busy_end: datetime,
    buffer_minutes: int,
) -> bool:
    buf = timedelta(minutes=buffer_minutes)
    return slot_start < (busy_end + buf) and slot_end > (busy_start - buf)


def format_slot(dt: datetime, tz: ZoneInfo) -> str:
    local = dt.astimezone(tz)
    return f"{local.strftime('%d %b %Y')} at {local.strftime('%I:%M %p').lstrip('0')} IST"


def format_time_short(dt: datetime, tz: ZoneInfo) -> str:
    return dt.astimezone(tz).strftime("%I:%M %p").lstrip("0")


class BookingService:
    """Thread/async-safe booking manager backed by Google Calendar API v3."""

    def __init__(
        self,
        calendar_client: CalendarClientProtocol,
        hours_path: Path | None = None,
        clock: Callable[[], datetime] | None = None,
        on_booking_change: BookingChangeCallback | None = None,
        db_busy_provider: DbBusyProvider | None = None,
    ) -> None:
        self._calendar = calendar_client
        self._hours_path = hours_path
        self._clock = clock
        self._on_booking_change = on_booking_change
        self._db_busy_provider = db_busy_provider
        self._lock = asyncio.Lock()

    def load_rules(self) -> BookingRules:
        return load_booking_rules(self._hours_path)

    def _now(self, rules: BookingRules) -> datetime:
        if self._clock is not None:
            dt = self._clock()
            return dt.astimezone(rules.timezone) if dt.tzinfo else dt.replace(tzinfo=rules.timezone)
        return datetime.now(rules.timezone)

    async def _fetch_busy_intervals(
        self,
        window_start: datetime,
        window_end: datetime,
        rules: BookingRules,
        exclude_event_id: str | None = None,
        exclude_booking_id: str | None = None,
    ) -> list[tuple[datetime, datetime]]:
        events = await self._calendar.list_events(
            time_min=window_start.isoformat(),
            time_max=window_end.isoformat(),
        )
        busy: list[tuple[datetime, datetime]] = []
        for ev in events:
            if exclude_event_id and str(ev.get("id") or "") == exclude_event_id:
                continue
            bounds = _parse_event_bounds(ev, rules.timezone)
            if bounds is not None:
                busy.append(bounds)
        if self._db_busy_provider is not None:
            busy.extend(
                self._db_busy_provider(
                    window_start, window_end, rules.timezone, exclude_booking_id
                )
            )
        return busy

    async def list_customer_bookings(
        self, platform: str, chat_id: str
    ) -> list[BookingRecord]:
        """Return ONLY upcoming active bookings owned by (platform, chat_id)."""
        rules = self.load_rules()
        now_local = self._now(rules)
        events = await self._calendar.list_events(
            time_min=now_local.isoformat(),
            private_extended_properties=[
                f"owner_platform={platform}",
                f"owner_chat_id={chat_id}",
            ],
        )
        records: list[BookingRecord] = []
        for ev in events:
            rec = _event_to_booking(ev, rules.timezone)
            if rec is None:
                continue
            # Defense-in-depth ownership check in Python code.
            if rec.owner_platform != platform or rec.owner_chat_id != chat_id:
                continue
            if rec.end_dt > now_local:
                records.append(rec)
        records.sort(key=lambda r: r.start_dt)
        return records

    async def find_customer_booking_by_id(
        self, platform: str, chat_id: str, booking_id: str
    ) -> BookingRecord | None:
        normalized = normalize_booking_id(booking_id)
        if not normalized:
            return None
        for rec in await self.list_customer_bookings(platform, chat_id):
            if normalize_booking_id(rec.booking_id) == normalized:
                return rec
        return None

    async def get_available_dates(
        self,
        limit: int = 7,
        max_search_days: int = 60,
        exclude_event_id: str | None = None,
        exclude_booking_id: str | None = None,
    ) -> list[date]:
        """Return up to `limit` upcoming open dates that have at least 1 free slot."""
        rules = self.load_rules()
        today = self._now(rules).date()
        available: list[date] = []
        for offset in range(max_search_days):
            d = today + timedelta(days=offset)
            slots = await self.get_available_slots_for_date(
                d,
                exclude_event_id=exclude_event_id,
                exclude_booking_id=exclude_booking_id,
            )
            if slots:
                available.append(d)
                if len(available) >= limit:
                    break
        return available

    async def get_available_slots_for_date(
        self,
        target_date: date,
        exclude_event_id: str | None = None,
        exclude_booking_id: str | None = None,
    ) -> list[datetime]:
        """Return ALL remaining available slots on target_date (excluding Calendar + DB bookings)."""
        rules = self.load_rules()
        now_local = self._now(rules)
        candidates = generate_candidate_slots(target_date, rules, now_local)
        if not candidates:
            return []

        step_dur = timedelta(minutes=rules.slot_minutes)
        buf_dur = timedelta(minutes=rules.buffer_minutes)
        day_start = candidates[0] - buf_dur
        day_end = candidates[-1] + step_dur + buf_dur
        busy = await self._fetch_busy_intervals(
            day_start,
            day_end,
            rules,
            exclude_event_id=exclude_event_id,
            exclude_booking_id=exclude_booking_id,
        )
        return [
            cand
            for cand in candidates
            if not any(
                _overlaps_with_buffer(cand, cand + step_dur, b_s, b_e, rules.buffer_minutes)
                for b_s, b_e in busy
            )
        ]

    async def suggest_free_slots(
        self,
        target_date: date,
        preferred_time: time | None = None,
        limit: int | None = 4,
        exclude_event_id: str | None = None,
        exclude_booking_id: str | None = None,
    ) -> list[datetime]:
        """Return free slots on target_date (or next open days). If limit is None, returns all."""
        rules = self.load_rules()
        now_local = self._now(rules)
        results: list[datetime] = []

        for offset in range(7):
            d = target_date + timedelta(days=offset)
            free_today = await self.get_available_slots_for_date(
                d,
                exclude_event_id=exclude_event_id,
                exclude_booking_id=exclude_booking_id,
            )
            if not free_today:
                continue

            if offset == 0 and preferred_time is not None:
                pref_dt = datetime.combine(d, preferred_time, tzinfo=rules.timezone)
                free_today.sort(key=lambda dt: abs((dt - pref_dt).total_seconds()))

            for slot in free_today:
                results.append(slot)
                if limit is not None and len(results) >= limit:
                    return results

            if limit is None and offset == 0:
                return results

        return results

    async def check_date(self, target_date: date) -> tuple[bool, str | None, BookingRules]:
        rules = self.load_rules()
        now_local = self._now(rules)
        ok, reason = check_date_validity(target_date, rules, now_local)
        return ok, reason, rules

    async def create_booking(
        self,
        platform: str,
        chat_id: str,
        service: str,
        target_date: date,
        target_time: time,
        customer_name: str,
        phone: str,
    ) -> BookingOutcome:
        """Validate rules & availability under lock, then insert into Google Calendar."""
        rules = self.load_rules()
        normalized_phone = validate_phone(phone)
        if not normalized_phone:
            return BookingOutcome(
                ok=False,
                message="Please enter a valid phone number (e.g., +919876543210 or 10-digit mobile).",
                error_code="invalid_phone",
            )

        clean_name = " ".join(customer_name.strip().split())
        if len(clean_name) < 2:
            return BookingOutcome(
                ok=False,
                message="Please share your full name.",
                error_code="invalid_name",
            )

        clean_service = " ".join(service.strip().split())
        if len(clean_service) < 2:
            return BookingOutcome(
                ok=False,
                message="Which service would you like to book?",
                error_code="invalid_service",
            )

        async with self._lock:
            now_local = self._now(rules)
            start_dt = datetime.combine(target_date, target_time, tzinfo=rules.timezone)
            end_dt = start_dt + timedelta(minutes=rules.slot_minutes)

            ok_slot, reason = check_slot_validity(start_dt, rules, now_local)
            if not ok_slot:
                suggestions = await self.suggest_free_slots(target_date, preferred_time=target_time)
                return BookingOutcome(
                    ok=False,
                    message=reason or "That time slot isn't available.",
                    suggested_slots=tuple(suggestions),
                    error_code="invalid_slot",
                )

            buf = timedelta(minutes=rules.buffer_minutes)
            busy = await self._fetch_busy_intervals(start_dt - buf, end_dt + buf, rules)
            if any(
                _overlaps_with_buffer(start_dt, end_dt, b_s, b_e, rules.buffer_minutes)
                for b_s, b_e in busy
            ):
                suggestions = await self.suggest_free_slots(target_date, preferred_time=target_time)
                return BookingOutcome(
                    ok=False,
                    message="That slot is already booked (or within the buffer window).",
                    suggested_slots=tuple(suggestions),
                    error_code="slot_busy",
                )

            booking_id = f"LR-{secrets.token_hex(3).upper()}"
            event_body = {
                "summary": f"LumiRaptors: {clean_service} ({clean_name})",
                "description": (
                    f"Booking ID: {booking_id}\n"
                    f"Service: {clean_service}\n"
                    f"Customer: {clean_name}\n"
                    f"Phone: {normalized_phone}\n"
                    f"Channel: {platform}"
                ),
                "start": {"dateTime": start_dt.isoformat(), "timeZone": str(rules.timezone)},
                "end": {"dateTime": end_dt.isoformat(), "timeZone": str(rules.timezone)},
                "extendedProperties": {
                    "private": {
                        "owner_platform": platform,
                        "owner_chat_id": chat_id,
                        "booking_id": booking_id,
                        "customer_name": clean_name,
                        "customer_phone": normalized_phone,
                        "service": clean_service,
                    }
                },
            }

            created = await self._calendar.insert_event(event_body)
            event_id = str(created.get("id") or "")
            if not event_id:
                raise CalendarAPIError("Google Calendar insert did not return an event id.")

            record = BookingRecord(
                event_id=event_id,
                booking_id=booking_id,
                owner_platform=platform,
                owner_chat_id=chat_id,
                customer_name=clean_name,
                customer_phone=normalized_phone,
                service=clean_service,
                start_dt=start_dt,
                end_dt=end_dt,
            )
            logger.info(
                "Created booking_id=%s event_id=%s platform=%s chat_id=%s start=%s",
                booking_id,
                event_id,
                platform,
                chat_id,
                start_dt.isoformat(),
            )
            if self._on_booking_change is not None:
                await self._on_booking_change(record, "confirmed")
            return BookingOutcome(
                ok=True,
                message="Booking confirmed.",
                booking=record,
            )

    async def reschedule_booking(
        self,
        platform: str,
        chat_id: str,
        booking_id: str,
        new_date: date,
        new_time: time,
    ) -> BookingOutcome:
        """Reschedule only if owned by (platform, chat_id) and new slot is free."""
        rules = self.load_rules()
        async with self._lock:
            existing = await self.find_customer_booking_by_id(platform, chat_id, booking_id)
            if existing is None:
                return BookingOutcome(
                    ok=False,
                    message="I couldn't find an upcoming booking with that ID for your chat.",
                    error_code="not_found",
                )

            now_local = self._now(rules)
            new_start = datetime.combine(new_date, new_time, tzinfo=rules.timezone)
            new_end = new_start + timedelta(minutes=rules.slot_minutes)

            ok_slot, reason = check_slot_validity(new_start, rules, now_local)
            if not ok_slot:
                suggestions = await self.suggest_free_slots(
                    new_date, preferred_time=new_time, exclude_event_id=existing.event_id
                )
                return BookingOutcome(
                    ok=False,
                    message=reason or "That new time slot isn't available.",
                    suggested_slots=tuple(suggestions),
                    error_code="invalid_slot",
                )

            buf = timedelta(minutes=rules.buffer_minutes)
            busy = await self._fetch_busy_intervals(
                new_start - buf,
                new_end + buf,
                rules,
                exclude_event_id=existing.event_id,
                exclude_booking_id=existing.booking_id,
            )
            if any(
                _overlaps_with_buffer(new_start, new_end, b_s, b_e, rules.buffer_minutes)
                for b_s, b_e in busy
            ):
                suggestions = await self.suggest_free_slots(
                    new_date, preferred_time=new_time, exclude_event_id=existing.event_id
                )
                return BookingOutcome(
                    ok=False,
                    message="That new slot is already booked (or within the buffer window).",
                    suggested_slots=tuple(suggestions),
                    error_code="slot_busy",
                )

            patch_body = {
                "start": {"dateTime": new_start.isoformat(), "timeZone": str(rules.timezone)},
                "end": {"dateTime": new_end.isoformat(), "timeZone": str(rules.timezone)},
            }
            updated = await self._calendar.patch_event(existing.event_id, patch_body)
            if not updated.get("id"):
                raise CalendarAPIError("Google Calendar patch did not return an event id.")

            updated_record = BookingRecord(
                event_id=existing.event_id,
                booking_id=existing.booking_id,
                owner_platform=existing.owner_platform,
                owner_chat_id=existing.owner_chat_id,
                customer_name=existing.customer_name,
                customer_phone=existing.customer_phone,
                service=existing.service,
                start_dt=new_start,
                end_dt=new_end,
            )
            logger.info(
                "Rescheduled booking_id=%s event_id=%s platform=%s chat_id=%s new_start=%s",
                existing.booking_id,
                existing.event_id,
                platform,
                chat_id,
                new_start.isoformat(),
            )
            if self._on_booking_change is not None:
                await self._on_booking_change(updated_record, "rescheduled")
            return BookingOutcome(
                ok=True,
                message="Booking rescheduled.",
                booking=updated_record,
            )

    async def cancel_booking(
        self, platform: str, chat_id: str, booking_id: str
    ) -> BookingOutcome:
        """Cancel only if owned by (platform, chat_id). Confirms after delete succeeds."""
        async with self._lock:
            existing = await self.find_customer_booking_by_id(platform, chat_id, booking_id)
            if existing is None:
                return BookingOutcome(
                    ok=False,
                    message="I couldn't find an upcoming booking with that ID for your chat.",
                    error_code="not_found",
                )

            await self._calendar.delete_event(existing.event_id)
            logger.info(
                "Cancelled booking_id=%s event_id=%s platform=%s chat_id=%s",
                existing.booking_id,
                existing.event_id,
                platform,
                chat_id,
            )
            if self._on_booking_change is not None:
                await self._on_booking_change(existing, "cancelled")
            return BookingOutcome(
                ok=True,
                message="Booking cancelled.",
                booking=existing,
            )
