"""Milestone 3 pytest suite: hours.md parser, Calendar service, ownership, and booking flow."""

from __future__ import annotations

import asyncio
import base64
import json
import logging
from datetime import date, datetime, time
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest

from app.booking_rules import (
    BookingRulesError,
    check_date_validity,
    check_slot_validity,
    load_booking_rules,
    parse_date_input,
    parse_time_input,
    validate_phone,
)
from app.booking_service import BookingService
from app.calendar_client import CalendarAPIError
from app.config import Settings
from app.google_auth import GoogleConfigError, load_service_account_credentials
from app.graph import BotEngine
from app.knowledge import IST


class FakeCalendarClient:
    """In-memory Google Calendar API v3 fake supporting extendedProperties.private."""

    def __init__(
        self,
        fail_insert: bool = False,
        fail_patch: bool = False,
        fail_delete: bool = False,
        fail_list: bool = False,
    ) -> None:
        self.events: dict[str, dict[str, Any]] = {}
        self._counter = 0
        self.fail_insert = fail_insert
        self.fail_patch = fail_patch
        self.fail_delete = fail_delete
        self.fail_list = fail_list

    async def list_events(
        self,
        time_min: str,
        time_max: str | None = None,
        private_extended_properties: list[str] | None = None,
    ) -> list[dict[str, Any]]:
        if self.fail_list:
            raise CalendarAPIError("Simulated list failure")
        t_min = datetime.fromisoformat(time_min.replace("Z", "+00:00"))
        t_max = (
            datetime.fromisoformat(time_max.replace("Z", "+00:00"))
            if time_max
            else None
        )
        req_props: dict[str, str] = {}
        for item in private_extended_properties or []:
            k, v = item.split("=", 1)
            req_props[k] = v

        results: list[dict[str, Any]] = []
        for ev in self.events.values():
            if ev.get("status") == "cancelled":
                continue
            start_s = (ev.get("start") or {}).get("dateTime")
            end_s = (ev.get("end") or {}).get("dateTime")
            if start_s and end_s:
                es = datetime.fromisoformat(start_s.replace("Z", "+00:00"))
                ee = datetime.fromisoformat(end_s.replace("Z", "+00:00"))
                if ee <= t_min:
                    continue
                if t_max and es >= t_max:
                    continue
            if req_props:
                priv = (ev.get("extendedProperties") or {}).get("private") or {}
                if not all(str(priv.get(k)) == v for k, v in req_props.items()):
                    continue
            results.append(ev)
        return results

    async def insert_event(self, body: dict[str, Any]) -> dict[str, Any]:
        await asyncio.sleep(0.01)  # Force yield so race-condition test exercises lock
        if self.fail_insert:
            raise CalendarAPIError("Simulated insert failure")
        self._counter += 1
        ev_id = f"ev-{self._counter}"
        stored = dict(body)
        stored["id"] = ev_id
        stored["status"] = "confirmed"
        self.events[ev_id] = stored
        return stored

    async def patch_event(self, event_id: str, body: dict[str, Any]) -> dict[str, Any]:
        if self.fail_patch:
            raise CalendarAPIError("Simulated patch failure")
        if event_id not in self.events:
            raise CalendarAPIError("Event not found")
        ev = dict(self.events[event_id])
        ev.update(body)
        self.events[event_id] = ev
        return ev

    async def delete_event(self, event_id: str) -> None:
        if self.fail_delete:
            raise CalendarAPIError("Simulated delete failure")
        self.events.pop(event_id, None)


def _make_service(
    fake_cal: FakeCalendarClient,
    now_dt: datetime = datetime(2026, 12, 27, 9, 0, 0, tzinfo=IST),
) -> BookingService:
    return BookingService(calendar_client=fake_cal, clock=lambda: now_dt)


def _make_settings(**overrides: Any) -> Settings:
    return Settings(_env_file=None, **overrides)


# --- hours.md parser & validators ---


def test_load_booking_rules_from_real_hours_md() -> None:
    rules = load_booking_rules()
    assert str(rules.timezone) == "Asia/Kolkata"
    assert rules.weekly_hours[0] == (time(10, 0), time(17, 0))  # Mon
    assert rules.weekly_hours[4] == (time(10, 0), time(17, 0))  # Fri
    assert rules.weekly_hours[5] == (time(11, 0), time(17, 0))  # Sat
    assert rules.weekly_hours[6] is None  # Sun closed
    assert rules.min_notice_minutes == 120
    assert rules.slot_minutes == 30
    assert rules.buffer_minutes == 15
    assert rules.fixed_holidays == {}
    assert rules.dated_holidays == {}


def test_missing_rule_in_hours_md_raises(tmp_path: Path) -> None:
    bad = tmp_path / "hours.md"
    bad.write_text("# Hours\n- **Timezone:** IST\n", encoding="utf-8")
    with pytest.raises(BookingRulesError):
        load_booking_rules(bad)


def test_date_and_slot_validation_rules() -> None:
    rules = load_booking_rules()
    now = datetime(2026, 12, 28, 9, 0, 0, tzinfo=IST)  # Monday 9:00 AM

    # Past date
    ok, _ = check_date_validity(date(2026, 12, 27), rules, now)
    assert not ok
    # Sunday
    ok, reason = check_date_validity(date(2027, 1, 3), rules, now)
    assert not ok and "Sunday" in (reason or "")

    # Notice < 2 hours (9:00 AM -> 10:30 AM is only 1.5h)
    ok, _ = check_slot_validity(datetime(2026, 12, 28, 10, 30, tzinfo=IST), rules, now)
    assert not ok
    # Notice >= 2 hours (11:00 AM ok)
    ok, _ = check_slot_validity(datetime(2026, 12, 28, 11, 0, tzinfo=IST), rules, now)
    assert ok
    # Extends past closing (Mon 4:45 PM -> 5:15 PM > 5:00 PM)
    ok, _ = check_slot_validity(datetime(2026, 12, 28, 16, 45, tzinfo=IST), rules, now)
    assert not ok
    # Last valid Mon slot (4:30 PM -> 5:00 PM)
    ok, _ = check_slot_validity(datetime(2026, 12, 28, 16, 30, tzinfo=IST), rules, now)
    assert ok
    # Saturday closing 5:00 PM -> 4:30 PM valid, 4:45 PM invalid
    assert check_slot_validity(datetime(2027, 1, 2, 16, 30, tzinfo=IST), rules, now)[0]
    assert not check_slot_validity(datetime(2027, 1, 2, 16, 45, tzinfo=IST), rules, now)[0]


def test_phone_date_time_parsers() -> None:
    assert validate_phone("9876543210") == "+919876543210"
    assert validate_phone("09876543210") == "+919876543210"
    assert validate_phone("+91 98765-43210") == "+919876543210"
    assert validate_phone("+14155552671") == "+14155552671"
    assert validate_phone("12345") is None
    assert validate_phone("not-a-phone") is None

    today = date(2026, 12, 27)
    assert parse_date_input("tomorrow", today) == date(2026, 12, 28)
    assert parse_date_input("kal", today) == date(2026, 12, 28)
    assert parse_date_input("parso", today) == date(2026, 12, 29)
    assert parse_date_input("28 Dec 2026", today) == date(2026, 12, 28)
    assert parse_date_input("2026-12-30", today) == date(2026, 12, 30)
    assert parse_date_input("31 Feb 2027", today) is None

    assert parse_time_input("11:30 AM") == time(11, 30)
    assert parse_time_input("3pm") == time(15, 0)
    assert parse_time_input("14:30") == time(14, 30)
    assert parse_time_input("4") is None  # Ambiguous without AM/PM


# --- Google credentials loader ---


def test_google_credentials_b64_and_file(tmp_path: Path) -> None:
    fake_info = {"type": "service_account", "project_id": "test"}
    b64 = base64.b64encode(json.dumps(fake_info).encode("utf-8")).decode("ascii")

    with patch("app.google_auth.service_account.Credentials.from_service_account_info") as mock_info:
        load_service_account_credentials(
            _make_settings(google_service_account_json_b64=b64),
            scopes=["https://www.googleapis.com/auth/calendar"],
        )
        mock_info.assert_called_once()

    cred_file = tmp_path / "sa.json"
    cred_file.write_text(json.dumps(fake_info), encoding="utf-8")
    with patch("app.google_auth.service_account.Credentials.from_service_account_file") as mock_file:
        load_service_account_credentials(
            _make_settings(google_application_credentials=str(cred_file)),
            scopes=["https://www.googleapis.com/auth/calendar"],
        )
        mock_file.assert_called_once()

    with pytest.raises(GoogleConfigError):
        load_service_account_credentials(
            _make_settings(google_service_account_json_b64="!!!bad-base64!!!"),
            scopes=["https://www.googleapis.com/auth/calendar"],
        )


# --- BookingService: buffer, double booking, concurrency, ownership ---


@pytest.mark.asyncio
async def test_buffer_and_double_booking_and_concurrency() -> None:
    cal = FakeCalendarClient()
    svc = _make_service(cal)

    # First booking at 11:00–11:30 AM on Mon 28 Dec 2026
    r1 = await svc.create_booking(
        "whatsapp", "u1", "Website Development", date(2026, 12, 28), time(11, 0), "Aarav", "9876543210"
    )
    assert r1.ok and r1.booking is not None

    # Exact duplicate rejected
    dup = await svc.create_booking(
        "whatsapp", "u2", "Video Editing", date(2026, 12, 28), time(11, 0), "Priya", "9876543211"
    )
    assert not dup.ok and dup.error_code == "slot_busy"
    assert len(dup.suggested_slots) > 0

    # Within 15-min buffer (11:30 AM starts right at end, needs 15m gap -> blocked)
    buf_blocked = await svc.create_booking(
        "whatsapp", "u2", "Video Editing", date(2026, 12, 28), time(11, 30), "Priya", "9876543211"
    )
    assert not buf_blocked.ok and buf_blocked.error_code == "slot_busy"

    # After 15-min buffer (11:45 AM) -> allowed!
    buf_ok = await svc.create_booking(
        "whatsapp", "u2", "Video Editing", date(2026, 12, 28), time(11, 45), "Priya", "9876543211"
    )
    assert buf_ok.ok

    # Concurrent double booking race on 2:00 PM -> exactly 1 succeeds
    c1, c2 = await asyncio.gather(
        svc.create_booking(
            "whatsapp", "u3", "AI Automation", date(2026, 12, 28), time(14, 0), "Dev", "9876543212"
        ),
        svc.create_booking(
            "instagram", "u4", "AI Automation", date(2026, 12, 28), time(14, 0), "Neha", "9876543213"
        ),
    )
    assert sum(1 for r in (c1, c2) if r.ok) == 1
    assert sum(1 for r in (c1, c2) if not r.ok and r.error_code == "slot_busy") == 1


@pytest.mark.asyncio
async def test_ownership_isolation_and_transparent_events() -> None:
    cal = FakeCalendarClient()
    svc = _make_service(cal)

    # Transparent event should NOT block booking
    cal.events["ev-free"] = {
        "id": "ev-free",
        "status": "confirmed",
        "transparency": "transparent",
        "start": {"dateTime": "2026-12-28T11:00:00+05:30"},
        "end": {"dateTime": "2026-12-28T11:30:00+05:30"},
    }

    r_a = await svc.create_booking(
        "whatsapp", "user_a", "Website Development", date(2026, 12, 28), time(11, 0), "Aarav", "9876543210"
    )
    assert r_a.ok and r_a.booking is not None
    bid_a = r_a.booking.booking_id

    # User B cannot see, reschedule, or cancel User A's booking
    assert await svc.list_customer_bookings("whatsapp", "user_b") == []
    resched_b = await svc.reschedule_booking(
        "whatsapp", "user_b", bid_a, date(2026, 12, 29), time(12, 0)
    )
    assert not resched_b.ok and resched_b.error_code == "not_found"
    cancel_b = await svc.cancel_booking("whatsapp", "user_b", bid_a)
    assert not cancel_b.ok and cancel_b.error_code == "not_found"

    # User A CAN reschedule slightly overlapping their own old slot (excludes self)
    resched_a = await svc.reschedule_booking(
        "whatsapp", "user_a", bid_a, date(2026, 12, 28), time(11, 15)
    )
    assert resched_a.ok and resched_a.booking is not None
    assert resched_a.booking.start_dt.time() == time(11, 15)


# --- End-to-end LangGraph multi-turn booking flow ---


@pytest.mark.asyncio
async def test_multiturn_book_view_reschedule_cancel_flow() -> None:
    cal = FakeCalendarClient()
    svc = _make_service(cal)
    engine = BotEngine(
        settings=_make_settings(),
        booking_service=svc,
        clock=lambda: datetime(2026, 12, 27, 9, 0, 0, tzinfo=IST),
    )

    r1 = await engine.respond("whatsapp", "cust1", "I want to book a consultation")
    assert "privacy.php" not in r1.reply.lower()
    assert "service" in r1.reply.lower()

    r2 = await engine.respond("whatsapp", "cust1", "Website Development")
    assert "date" in r2.reply.lower()

    # Reject Sunday closed mid-flow
    r_sun = await engine.respond("whatsapp", "cust1", "2027-01-03")
    assert "sunday" in r_sun.reply.lower()

    r3 = await engine.respond("whatsapp", "cust1", "28 Dec 2026")
    assert "time" in r3.reply.lower()

    r4 = await engine.respond("whatsapp", "cust1", "11:30 AM")
    assert "name" in r4.reply.lower()

    r5 = await engine.respond("whatsapp", "cust1", "Aarav Sharma")
    assert "phone" in r5.reply.lower()

    r6 = await engine.respond("whatsapp", "cust1", "9876543210")
    assert "confirmed" in r6.reply.lower()
    assert "LR-" in r6.reply

    # View own bookings
    r_view = await engine.respond("whatsapp", "cust1", "show my bookings")
    assert "Website Development" in r_view.reply
    assert "LR-" in r_view.reply

    # Reschedule
    r_rs1 = await engine.respond("whatsapp", "cust1", "reschedule my booking to 29 Dec 2026")
    assert "time" in r_rs1.reply.lower()
    r_rs2 = await engine.respond("whatsapp", "cust1", "3:00 PM")
    assert "rescheduled" in r_rs2.reply.lower()
    assert "29 Dec 2026" in r_rs2.reply

    # Cancel -> No keeps it
    r_c1 = await engine.respond("whatsapp", "cust1", "cancel my booking")
    assert "yes" in r_c1.reply.lower()
    r_c_no = await engine.respond("whatsapp", "cust1", "No")
    assert "kept" in r_c_no.reply.lower()
    assert len(await svc.list_customer_bookings("whatsapp", "cust1")) == 1

    # Cancel -> Yes removes it
    await engine.respond("whatsapp", "cust1", "cancel my booking")
    r_c_yes = await engine.respond("whatsapp", "cust1", "Yes")
    assert "cancelled" in r_c_yes.reply.lower()
    assert await svc.list_customer_bookings("whatsapp", "cust1") == []


@pytest.mark.asyncio
async def test_calendar_failure_never_confirms_and_alerts(
    caplog: pytest.LogCaptureFixture,
) -> None:
    cal = FakeCalendarClient(fail_insert=True)
    svc = _make_service(cal)
    engine = BotEngine(
        settings=_make_settings(),
        booking_service=svc,
        clock=lambda: datetime(2026, 12, 27, 9, 0, 0, tzinfo=IST),
    )

    await engine.respond("whatsapp", "u_err", "Book Website Development on 28 Dec 2026 at 11:30 AM")
    await engine.respond("whatsapp", "u_err", "Aarav Sharma")
    with caplog.at_level(logging.WARNING):
        final = await engine.respond("whatsapp", "u_err", "9876543210")

    assert "confirmed" not in final.reply.lower()
    assert "nothing was changed" in final.reply.lower()
    assert "ALERT_HOOK category=calendar_error" in caplog.text


@pytest.mark.asyncio
async def test_available_slots_exclude_calendar_and_db_bookings() -> None:
    cal = FakeCalendarClient()
    # Book 10:00-10:30 AM in Google Calendar (blocks 10:00 AM and 10:30 AM via 15m buffer)
    cal.events["ev-cal-busy"] = {
        "id": "ev-cal-busy",
        "status": "confirmed",
        "start": {"dateTime": "2026-12-28T10:00:00+05:30"},
        "end": {"dateTime": "2026-12-28T10:30:00+05:30"},
    }

    # Also simulate a booked slot stored in DB at 12:00-12:30 PM (blocks 11:30 via 15m buffer too)
    def fake_db_busy(w_start, w_end, tz, exclude_bid):
        return [
            (
                datetime(2026, 12, 28, 12, 0, tzinfo=IST),
                datetime(2026, 12, 28, 12, 30, tzinfo=IST),
            )
        ]

    svc = BookingService(
        calendar_client=cal,
        clock=lambda: datetime(2026, 12, 27, 9, 0, 0, tzinfo=IST),
        db_busy_provider=fake_db_busy,
    )
    engine = BotEngine(
        settings=_make_settings(),
        booking_service=svc,
        clock=lambda: datetime(2026, 12, 27, 9, 0, 0, tzinfo=IST),
    )

    await engine.respond("whatsapp", "slot_u1", "Book Website Development")
    resp = await engine.respond("whatsapp", "slot_u1", "28 Dec 2026")
    # Message body must stay short & clean (NO time slots printed in text body)
    assert resp.reply == "Please select a time slot on Mon, 28 Dec 2026 (IST):"
    assert "AM" not in resp.reply
    assert "PM" not in resp.reply
    # WhatsApp interactive time list holds free slots exclusively (<= 10 rows incl. Exit Booking)
    assert resp.interactive_menu is not None
    assert resp.interactive_menu["button_text"] == "Select Time"
    assert resp.interactive_menu["section_title"] == "Select Time Slot"
    t_rows = resp.interactive_menu["rows"]
    assert len(t_rows) <= 10
    assert t_rows[-1] == {"id": "exit_booking", "title": "Exit Booking"}
    titles = {r["title"] for r in t_rows[:-1]}
    assert "10:00 AM" not in titles
    assert "10:30 AM" not in titles
    assert "11:30 AM" not in titles
    assert "12:00 PM" not in titles
    assert "12:30 PM" not in titles
    assert "11:00 AM" in titles


@pytest.mark.asyncio
async def test_fully_booked_day_apologizes_and_asks_for_another_date() -> None:
    cal = FakeCalendarClient()
    # Block the entire Saturday 2 Jan 2027 (11:00 AM - 5:00 PM IST)
    cal.events["ev-full-day"] = {
        "id": "ev-full-day",
        "status": "confirmed",
        "start": {"dateTime": "2027-01-02T11:00:00+05:30"},
        "end": {"dateTime": "2027-01-02T17:00:00+05:30"},
    }
    svc = _make_service(cal, now_dt=datetime(2026, 12, 27, 9, 0, 0, tzinfo=IST))
    engine = BotEngine(
        settings=_make_settings(),
        booking_service=svc,
        clock=lambda: datetime(2026, 12, 27, 9, 0, 0, tzinfo=IST),
    )

    await engine.respond("whatsapp", "full_u1", "Book Website Development")
    resp = await engine.respond("whatsapp", "full_u1", "2027-01-02")
    assert "sorry, all slots for 02 jan 2027 are already booked" in resp.reply.lower()
    assert "choose another date" in resp.reply.lower()
    assert resp.interactive_menu is not None
    assert resp.interactive_menu["button_text"] == "Select Date"
    d_rows = resp.interactive_menu["rows"]
    assert len(d_rows) == 8  # 7 open dates + Exit Booking
    assert d_rows[-1] == {"id": "exit_booking", "title": "Exit Booking"}
    assert "date_2027-01-02" not in {r["id"] for r in d_rows}
    pending = engine.state_store.get_pending_booking("whatsapp", "full_u1")
    assert pending is not None
    assert "date" not in pending
    assert pending["expecting"] == "date"


@pytest.mark.asyncio
async def test_booking_service_menu_names_only_and_autoselect_date_step() -> None:
    import httpx
    from app.handlers import handle_event
    from app.webhooks import IncomingEvent

    cal = FakeCalendarClient()
    svc = _make_service(cal)
    settings = _make_settings(whatsapp_access_token="wa-tok", whatsapp_phone_number_id="123")
    engine = BotEngine(
        settings=settings,
        booking_service=svc,
        clock=lambda: datetime(2026, 12, 27, 9, 0, 0, tzinfo=IST),
    )
    recorded: list[dict[str, Any]] = []

    async def mock_wa(request: httpx.Request) -> httpx.Response:
        recorded.append(json.loads(request.content))
        return httpx.Response(200, json={"messages": [{"id": f"out.{len(recorded)}"}]})

    async with httpx.AsyncClient(transport=httpx.MockTransport(mock_wa)) as client:
        # Step 1: WhatsApp "book a consultation" sends names-only interactive list
        await handle_event(
            IncomingEvent(
                platform="whatsapp",
                message_id="m_b1",
                chat_id="svc_wa",
                sender_id="svc_wa",
                recipient_id="123",
                timestamp="1",
                message_type="text",
                text="book a consultation",
            ),
            settings=settings,
            http_client=client,
            bot_engine=engine,
        )
        assert len(recorded) == 1
        assert recorded[0]["type"] == "interactive"
        assert recorded[0]["interactive"]["type"] == "list"
        rows = recorded[0]["interactive"]["action"]["sections"][0]["rows"]
        assert len(rows) == 10
        assert all("description" not in r for r in rows)
        assert rows[-1] == {"id": "exit_booking", "title": "Exit Booking"}
        assert "type \"exit\" anytime" not in recorded[0]["interactive"]["body"]["text"].lower()

        # Step 2: selecting a service advances straight to the interactive date list
        await handle_event(
            IncomingEvent(
                platform="whatsapp",
                message_id="m_b2",
                chat_id="svc_wa",
                sender_id="svc_wa",
                recipient_id="123",
                timestamp="2",
                message_type="interactive",
                text="AI Automation",
                interactive_id="svc_ai",
            ),
            settings=settings,
            http_client=client,
            bot_engine=engine,
        )
        assert len(recorded) == 2
        assert recorded[1]["type"] == "interactive"
        assert recorded[1]["interactive"]["type"] == "list"
        assert recorded[1]["interactive"]["action"]["button"] == "Select Date"
        date_body = recorded[1]["interactive"]["body"]["text"]
        assert "AI Automation" in date_body
        assert "date" in date_body.lower()
        assert "type \"exit\" anytime" not in date_body.lower()
        date_rows = recorded[1]["interactive"]["action"]["sections"][0]["rows"]
        assert len(date_rows) == 8  # 7 open dates + Exit Booking
        assert date_rows[-1] == {"id": "exit_booking", "title": "Exit Booking"}
        assert all(r["id"].startswith("date_") for r in date_rows[:-1])

    # Instagram accepts numbered names-only reply ("7" -> "AI Automation") with no repeated exit tip
    ig_start = await engine.respond("instagram", "svc_ig", "book a consultation")
    assert "1. Website Development" in ig_start.reply
    assert "7. AI Automation" in ig_start.reply
    assert "type \"exit\" anytime" not in ig_start.reply.lower()
    ig_next = await engine.respond("instagram", "svc_ig", "7")
    assert "AI Automation" in ig_next.reply
    assert "date" in ig_next.reply.lower()
    assert "type \"exit\" anytime" not in ig_next.reply.lower()


@pytest.mark.asyncio
@pytest.mark.parametrize("reply_type", ["button_reply", "list_reply"])
async def test_exit_booking_interactive_id_clears_state_and_resends_welcome(
    reply_type: str,
) -> None:
    import httpx
    from app.handlers import handle_event
    from app.webhooks import IncomingEvent, parse_whatsapp_events

    cal = FakeCalendarClient()
    svc = _make_service(cal)
    settings = _make_settings(whatsapp_access_token="wa-tok", whatsapp_phone_number_id="123")
    engine = BotEngine(
        settings=settings,
        booking_service=svc,
        clock=lambda: datetime(2026, 12, 27, 9, 0, 0, tzinfo=IST),
    )

    await engine.respond("whatsapp", "919876543210", "Book Website Development")
    await engine.respond("whatsapp", "919876543210", "28 Dec 2026")
    assert engine.state_store.get_pending_booking("whatsapp", "919876543210") is not None

    webhook_payload = {
        "object": "whatsapp_business_account",
        "entry": [
            {
                "id": "1",
                "changes": [
                    {
                        "field": "messages",
                        "value": {
                            "metadata": {"phone_number_id": "123"},
                            "messages": [
                                {
                                    "from": "919876543210",
                                    "id": f"wamid.EXIT_{reply_type}",
                                    "timestamp": "1766770000",
                                    "type": "interactive",
                                    "interactive": {
                                        "type": reply_type,
                                        reply_type: {
                                            "id": "exit_booking",
                                            "title": "Exit" if reply_type == "button_reply" else "Exit Booking",
                                        },
                                    },
                                }
                            ],
                        },
                    }
                ],
            }
        ],
    }
    events = parse_whatsapp_events(webhook_payload)
    assert len(events) == 1
    assert events[0].interactive_id == "exit_booking"

    recorded: list[dict[str, Any]] = []

    async def mock_wa(request: httpx.Request) -> httpx.Response:
        recorded.append(json.loads(request.content))
        return httpx.Response(200, json={"messages": [{"id": f"out.{len(recorded)}"}]})

    async with httpx.AsyncClient(transport=httpx.MockTransport(mock_wa)) as client:
        await handle_event(events[0], settings=settings, http_client=client, bot_engine=engine)

    assert engine.state_store.get_pending_booking("whatsapp", "919876543210") is None
    assert len(recorded) == 3  # cancel notice + follow-up All Services list + follow-up closing text
    assert "cancelled the ongoing booking process" in recorded[0]["text"]["body"].lower()
    assert recorded[1]["type"] == "interactive"
    assert recorded[1]["interactive"]["action"]["button"] == "All Services"
    followup_body = recorded[1]["interactive"]["body"]["text"].lower()
    assert "hello" not in followup_body
    assert "welcome" not in followup_body
    assert (
        recorded[2]["text"]["body"]
        == "I can help with bookings (scheduling, rescheduling, and cancel), offers, and support! "
        "How can we assist you with your business today?"
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("abort_text", ["exit", "Cancel this ongoing booking"])
async def test_abort_ongoing_booking_at_time_step_resends_welcome_menu(
    abort_text: str,
) -> None:
    import httpx
    from app.handlers import handle_event
    from app.webhooks import IncomingEvent

    cal = FakeCalendarClient()
    svc = _make_service(cal)
    settings = _make_settings(whatsapp_access_token="wa-tok", whatsapp_phone_number_id="123")
    engine = BotEngine(
        settings=settings,
        booking_service=svc,
        clock=lambda: datetime(2026, 12, 27, 9, 0, 0, tzinfo=IST),
    )

    await engine.respond("whatsapp", "abort_u", "Book Website Development")
    at_time = await engine.respond("whatsapp", "abort_u", "28 Dec 2026")
    assert "time" in at_time.reply.lower()

    recorded: list[dict[str, Any]] = []

    async def mock_wa(request: httpx.Request) -> httpx.Response:
        recorded.append(json.loads(request.content))
        return httpx.Response(200, json={"messages": [{"id": f"out.{len(recorded)}"}]})

    async with httpx.AsyncClient(transport=httpx.MockTransport(mock_wa)) as client:
        await handle_event(
            IncomingEvent(
                platform="whatsapp",
                message_id=f"m_abort_{abort_text}",
                chat_id="abort_u",
                sender_id="abort_u",
                recipient_id="123",
                timestamp="3",
                message_type="text",
                text=abort_text,
            ),
            settings=settings,
            http_client=client,
            bot_engine=engine,
        )

    assert engine.state_store.get_pending_booking("whatsapp", "abort_u") is None
    assert len(recorded) == 3  # cancel notice + follow-up All Services list + follow-up closing text
    assert "cancelled the ongoing booking process" in recorded[0]["text"]["body"].lower()
    assert "am/pm" not in recorded[0]["text"]["body"].lower()
    assert recorded[1]["type"] == "interactive"
    assert recorded[1]["interactive"]["action"]["button"] == "All Services"
    followup_body = recorded[1]["interactive"]["body"]["text"].lower()
    assert "hello" not in followup_body
    assert "welcome" not in followup_body
    assert (
        recorded[2]["text"]["body"]
        == "I can help with bookings (scheduling, rescheduling, and cancel), offers, and support! "
        "How can we assist you with your business today?"
    )


@pytest.mark.asyncio
async def test_welcome_menu_resent_after_booking_confirmed_and_cancelled() -> None:
    import httpx
    from app.handlers import handle_event
    from app.webhooks import IncomingEvent

    cal = FakeCalendarClient()
    svc = _make_service(cal)
    settings = _make_settings(whatsapp_access_token="wa-tok", whatsapp_phone_number_id="123")
    engine = BotEngine(
        settings=settings,
        booking_service=svc,
        clock=lambda: datetime(2026, 12, 27, 9, 0, 0, tzinfo=IST),
    )

    recorded: list[dict[str, Any]] = []

    async def mock_wa(request: httpx.Request) -> httpx.Response:
        recorded.append(json.loads(request.content))
        return httpx.Response(200, json={"messages": [{"id": f"out.{len(recorded)}"}]})

    await engine.respond("whatsapp", "w_cust", "Book Website Development on 28 Dec 2026 at 11:30 AM")
    await engine.respond("whatsapp", "w_cust", "Aarav Sharma")

    async with httpx.AsyncClient(transport=httpx.MockTransport(mock_wa)) as client:
        # Finish booking (phone step) -> ONE thank-you confirmation + follow-up All Services list
        await handle_event(
            IncomingEvent(
                platform="whatsapp",
                message_id="m_fin",
                chat_id="w_cust",
                sender_id="w_cust",
                recipient_id="123",
                timestamp="1",
                message_type="text",
                text="9876543210",
            ),
            settings=settings,
            http_client=client,
            bot_engine=engine,
        )
        assert len(recorded) == 3
        conf_body = recorded[0]["text"]["body"]
        assert "thank you" in conf_body.lower()
        assert "confirmed" in conf_body.lower()
        assert "LR-" in conf_body
        assert recorded[1]["type"] == "interactive"
        assert recorded[1]["interactive"]["action"]["button"] == "All Services"
        fu_body = recorded[1]["interactive"]["body"]["text"].lower()
        assert "hello" not in fu_body
        assert "hi!" not in fu_body
        assert "welcome" not in fu_body
        assert "more services" in fu_body
        assert (
            recorded[2]["text"]["body"]
            == "I can help with bookings (scheduling, rescheduling, and cancel), offers, and support! "
            "How can we assist you with your business today?"
        )

        # Cancel booking -> ask confirmation -> Yes -> cancelled + follow-up All Services list + closing text
        recorded.clear()
        await engine.respond("whatsapp", "w_cust", "cancel my booking")
        await handle_event(
            IncomingEvent(
                platform="whatsapp",
                message_id="m_cyes",
                chat_id="w_cust",
                sender_id="w_cust",
                recipient_id="123",
                timestamp="2",
                message_type="text",
                text="Yes",
            ),
            settings=settings,
            http_client=client,
            bot_engine=engine,
        )
        assert len(recorded) == 3
        assert "cancelled" in recorded[0]["text"]["body"].lower()
        assert recorded[1]["type"] == "interactive"
        assert recorded[1]["interactive"]["action"]["button"] == "All Services"
        assert "welcome" not in recorded[1]["interactive"]["body"]["text"].lower()
        assert (
            recorded[2]["text"]["body"]
            == "I can help with bookings (scheduling, rescheduling, and cancel), offers, and support! "
            "How can we assist you with your business today?"
        )


@pytest.mark.parametrize(
    "raw,expected",
    [
        ("LR-B7B8AD", "LR-B7B8AD"),
        ("lr-b7b8ad", "LR-B7B8AD"),
        ("LR- B7B8AD", "LR-B7B8AD"),
        ("LR - B7B8AD", "LR-B7B8AD"),
        ("lr -b7b8ad", "LR-B7B8AD"),
        ("Please cancel LR - B7B8AD asap", "LR-B7B8AD"),
        ("no booking id here", None),
    ],
)
def test_extract_booking_id_handles_spaces_and_case(raw: str, expected: str | None) -> None:
    from app.booking_rules import extract_booking_id

    assert extract_booking_id(raw) == expected


@pytest.mark.asyncio
async def test_bare_spaced_and_lowercase_ids_in_cancel_reschedule_and_status() -> None:
    from app.booking_flow import detect_booking_action

    assert detect_booking_action("cancel LR- B7B8AD") == "cancel"
    assert detect_booking_action("cancel lr - b7b8ad") == "cancel"
    assert detect_booking_action("reschedule LR - B7B8AD") == "reschedule"
    assert detect_booking_action("check status of lr- b7b8ad") == "view"

    cal = FakeCalendarClient()
    svc = _make_service(cal)
    r1 = await svc.create_booking(
        "whatsapp", "u_multi", "Website Development", date(2026, 12, 28), time(11, 0), "Aarav", "9876543210"
    )
    r2 = await svc.create_booking(
        "whatsapp", "u_multi", "Video Editing", date(2026, 12, 28), time(14, 0), "Aarav", "9876543210"
    )
    assert r1.booking and r2.booking
    bid1 = r1.booking.booking_id  # e.g. LR-XXXXXX
    bid2 = r2.booking.booking_id
    spaced_bid1 = bid1.replace("LR-", "lr - ")
    spaced_bid2 = bid2.replace("LR-", "LR- ")

    # Lookup normalizes spaces and lowercase
    found = await svc.find_customer_booking_by_id("whatsapp", "u_multi", spaced_bid1)
    assert found is not None and found.booking_id == bid1

    engine = BotEngine(
        settings=_make_settings(whatsapp_access_token="wa-tok", whatsapp_phone_number_id="123"),
        booking_service=svc,
        clock=lambda: datetime(2026, 12, 27, 9, 0, 0, tzinfo=IST),
    )

    # Status check with spaced/lowercase ID
    status_resp = await engine.respond("whatsapp", "u_multi", f"status of {spaced_bid1}")
    assert bid1 in status_resp.reply
    assert bid2 not in status_resp.reply

    # Reschedule with 2 bookings -> asks Booking ID (with Exit button) -> bare spaced ID accepted!
    rs_start = await engine.respond("whatsapp", "u_multi", "reschedule my booking")
    assert rs_start.send_exit_button is True
    assert "which booking id" in rs_start.reply.lower()
    rs_id = await engine.respond("whatsapp", "u_multi", spaced_bid1)
    assert bid1 in rs_id.reply
    assert "date" in rs_id.reply.lower()
    assert rs_id.interactive_menu is not None
    assert rs_id.interactive_menu["button_text"] == "Select Date"
    assert rs_id.interactive_menu["rows"][-1] == {"id": "exit_booking", "title": "Exit Booking"}
    rs_date = await engine.respond("whatsapp", "u_multi", "29 Dec 2026")
    assert "time" in rs_date.reply.lower()
    assert rs_date.reply_buttons == [
        {"id": "period_morning", "title": "Morning"},
        {"id": "period_afternoon", "title": "Afternoon"},
        {"id": "period_evening", "title": "Evening"},
    ]
    rs_period = await engine.respond("whatsapp", "u_multi", "Afternoon", interactive_id="period_afternoon")
    assert rs_period.interactive_menu is not None
    assert rs_period.interactive_menu["button_text"] == "Select Time"
    assert rs_period.interactive_menu["rows"][-2:] == [
        {"id": "period_back", "title": "Back"},
        {"id": "exit_booking", "title": "Exit Booking"},
    ]
    rs_done = await engine.respond("whatsapp", "u_multi", "3:00 PM")
    assert "rescheduled" in rs_done.reply.lower()
    assert rs_done.send_welcome_after is True

    # Cancel with 2 bookings -> asks Booking ID (with Exit button) -> bare spaced ID accepted!
    c_start = await engine.respond("whatsapp", "u_multi", "cancel my booking")
    assert c_start.send_exit_button is True
    assert "which booking id" in c_start.reply.lower()
    c_id = await engine.respond("whatsapp", "u_multi", spaced_bid2)
    assert bid2 in c_id.reply
    assert "yes" in c_id.reply.lower()
    c_done = await engine.respond("whatsapp", "u_multi", "Yes")
    assert "cancelled" in c_done.reply.lower()
    assert c_done.send_welcome_after is True
    remaining = await svc.list_customer_bookings("whatsapp", "u_multi")
    assert [b.booking_id for b in remaining] == [bid1]


@pytest.mark.asyncio
async def test_instagram_exit_quick_reply_parity() -> None:
    import httpx
    from app.handlers import handle_event
    from app.webhooks import parse_instagram_events

    cal = FakeCalendarClient()
    svc = _make_service(cal)
    settings = _make_settings(
        instagram_access_token="ig-tok",
        instagram_user_id="17841400000000099",
    )
    engine = BotEngine(
        settings=settings,
        booking_service=svc,
        clock=lambda: datetime(2026, 12, 27, 9, 0, 0, tzinfo=IST),
    )

    recorded: list[dict[str, Any]] = []

    async def mock_ig(request: httpx.Request) -> httpx.Response:
        recorded.append(json.loads(request.content))
        return httpx.Response(200, json={"message_id": f"mid.out.{len(recorded)}"})

    async with httpx.AsyncClient(transport=httpx.MockTransport(mock_ig)) as client:
        # Advance to date step on Instagram -> should attach native Exit quick reply
        await engine.respond("instagram", "ig_qr", "Book Website Development")
        await handle_event(
            parse_instagram_events(
                {
                    "object": "instagram",
                    "entry": [
                        {
                            "id": "17841400000000099",
                            "messaging": [
                                {
                                    "sender": {"id": "ig_qr"},
                                    "recipient": {"id": "17841400000000099"},
                                    "timestamp": "1",
                                    "message": {"mid": "m_ig_d", "text": "28 Dec 2026"},
                                }
                            ],
                        }
                    ],
                },
                instagram_user_id="17841400000000099",
            )[0],
            settings=settings,
            http_client=client,
            bot_engine=engine,
        )
        assert len(recorded) == 1
        assert recorded[0]["message"]["quick_replies"] == [
            {"content_type": "text", "title": "Exit", "payload": "exit_booking"}
        ]

        # Tapping Exit quick reply clears booking state and re-sends welcome menu
        qr_event = parse_instagram_events(
            {
                "object": "instagram",
                "entry": [
                    {
                        "id": "17841400000000099",
                        "messaging": [
                            {
                                "sender": {"id": "ig_qr"},
                                "recipient": {"id": "17841400000000099"},
                                "timestamp": "2",
                                "message": {
                                    "mid": "m_ig_exit",
                                    "text": "Exit",
                                    "quick_reply": {"payload": "exit_booking"},
                                },
                            }
                        ],
                    }
                ],
            },
            instagram_user_id="17841400000000099",
        )[0]
        assert qr_event.interactive_id == "exit_booking"
        await handle_event(qr_event, settings=settings, http_client=client, bot_engine=engine)

    assert engine.state_store.get_pending_booking("instagram", "ig_qr") is None
    assert len(recorded) == 3  # time prompt + cancel notice + follow-up numbered list
    assert "cancelled the ongoing booking process" in recorded[1]["message"]["text"].lower()
    ig_fu = recorded[2]["message"]["text"]
    assert "1. Website Development" in ig_fu
    assert "more services" in ig_fu.lower()
    assert "welcome" not in ig_fu.lower()
    assert (
        "\n\nI can help with bookings (scheduling, rescheduling, and cancel), offers, and support! "
        "How can we assist you with your business today?" in ig_fu
    )


@pytest.mark.asyncio
async def test_yes_after_booking_offer_and_direct_keywords_start_booking_immediately() -> None:
    from app.booking_flow import detect_booking_action

    assert detect_booking_action("book") == "book"
    assert detect_booking_action("book now") == "book"
    assert detect_booking_action("consultancy") == "book"
    assert detect_booking_action("consultation") == "book"

    class _OfferBookingLLM:
        async def ainvoke(self, messages: list[Any]) -> Any:
            return type(
                "Resp",
                (),
                {
                    "content": json.dumps(
                        {
                            "reply": (
                                "Project pricing depends on requirements and is discussed during a call. "
                                "Would you like to book a consultation?"
                            ),
                            "intent": "pricing",
                            "needs_handover": False,
                            "language": "en",
                        }
                    )
                },
            )()

    cal = FakeCalendarClient()
    svc = _make_service(cal)
    engine = BotEngine(
        settings=_make_settings(),
        llm=_OfferBookingLLM(),
        booking_service=svc,
        clock=lambda: datetime(2026, 12, 27, 9, 0, 0, tzinfo=IST),
    )

    # Step 1: bot asks "Would you like to book a consultation?"
    r_ask = await engine.respond("whatsapp", "yes_u1", "How much does a website cost?")
    assert "would you like to book a consultation" in r_ask.reply.lower()
    assert engine.state_store.get_pending_booking("whatsapp", "yes_u1") == {
        "action": "awaiting_booking_confirmation"
    }

    # Step 2: replying "yes" immediately starts booking & returns names-only service menu!
    r_yes = await engine.respond("whatsapp", "yes_u1", "yes")
    assert r_yes.send_service_menu is True
    assert "which service" in r_yes.reply.lower()
    assert engine.state_store.get_pending_booking("whatsapp", "yes_u1") == {
        "action": "book",
        "expecting": "service",
    }

    # Same on Instagram -> numbered list of service names directly
    await engine.respond("instagram", "yes_ig", "What is your price?")
    r_ig_yes = await engine.respond("instagram", "yes_ig", "sure")
    assert "1. Website Development" in r_ig_yes.reply
    assert engine.state_store.get_pending_booking("instagram", "yes_ig") == {
        "action": "book",
        "expecting": "service",
    }

    # Typing "consultancy" directly also triggers booking flow immediately
    r_direct = await engine.respond("whatsapp", "direct_u", "consultancy")
    assert r_direct.send_service_menu is True
    assert "which service" in r_direct.reply.lower()


@pytest.mark.asyncio
async def test_whatsapp_interactive_date_and_time_list_selection_flow() -> None:
    import httpx
    from app.handlers import handle_event
    from app.webhooks import parse_whatsapp_events

    cal = FakeCalendarClient()
    # Block all of Mon 28 Dec 2026 (10:00-19:00 IST) -> date menu must skip it.
    cal.events["ev-full-mon"] = {
        "id": "ev-full-mon",
        "status": "confirmed",
        "start": {"dateTime": "2026-12-28T10:00:00+05:30"},
        "end": {"dateTime": "2026-12-28T19:00:00+05:30"},
    }
    # Block 10:00-10:30 AM on Tue 29 Dec 2026 -> 10:00 AM and 10:30 AM (buffer) excluded.
    cal.events["ev-tue-10"] = {
        "id": "ev-tue-10",
        "status": "confirmed",
        "start": {"dateTime": "2026-12-29T10:00:00+05:30"},
        "end": {"dateTime": "2026-12-29T10:30:00+05:30"},
    }
    svc = _make_service(cal, now_dt=datetime(2026, 12, 27, 9, 0, 0, tzinfo=IST))
    settings = _make_settings(whatsapp_access_token="wa-tok", whatsapp_phone_number_id="123")
    engine = BotEngine(
        settings=settings,
        booking_service=svc,
        clock=lambda: datetime(2026, 12, 27, 9, 0, 0, tzinfo=IST),
    )

    def _wa_list_event(msg_id: str, reply_id: str, title: str):
        payload = {
            "object": "whatsapp_business_account",
            "entry": [
                {
                    "id": "1",
                    "changes": [
                        {
                            "field": "messages",
                            "value": {
                                "metadata": {"phone_number_id": "123"},
                                "messages": [
                                    {
                                        "from": "919876543210",
                                        "id": msg_id,
                                        "timestamp": "1766770000",
                                        "type": "interactive",
                                        "interactive": {
                                            "type": "list_reply",
                                            "list_reply": {"id": reply_id, "title": title},
                                        },
                                    }
                                ],
                            },
                        }
                    ],
                }
            ],
        }
        return parse_whatsapp_events(payload)[0]

    recorded: list[dict[str, Any]] = []

    async def mock_wa(request: httpx.Request) -> httpx.Response:
        recorded.append(json.loads(request.content))
        return httpx.Response(200, json={"messages": [{"id": f"out.{len(recorded)}"}]})

    async with httpx.AsyncClient(transport=httpx.MockTransport(mock_wa)) as client:
        # Step 1: Select service -> WhatsApp receives Date Interactive List skipping full Mon 28 Dec
        await engine.respond("whatsapp", "919876543210", "book a consultation")
        await handle_event(
            _wa_list_event("m_svc", "svc_web", "Website Development"),
            settings=settings,
            http_client=client,
            bot_engine=engine,
        )
        assert len(recorded) == 1
        assert recorded[0]["type"] == "interactive"
        assert recorded[0]["interactive"]["type"] == "list"
        assert recorded[0]["interactive"]["action"]["button"] == "Select Date"
        date_sec = recorded[0]["interactive"]["action"]["sections"][0]
        assert date_sec["title"] == "Available Dates"
        d_rows = date_sec["rows"]
        assert len(d_rows) == 8  # 7 open dates (dynamically rolled over) + Exit Booking
        assert d_rows[-1] == {"id": "exit_booking", "title": "Exit Booking"}
        d_ids = [r["id"] for r in d_rows[:-1]]
        assert "date_2026-12-27" not in d_ids  # Sunday closed
        assert "date_2026-12-28" not in d_ids  # Fully booked
        assert d_ids == [
            "date_2026-12-29",
            "date_2026-12-30",
            "date_2026-12-31",
            "date_2027-01-01",
            "date_2027-01-02",
            "date_2027-01-04",  # skips Sunday 3 Jan
            "date_2027-01-05",  # rolled over so user always sees 7 open dates
        ]
        assert d_rows[0]["title"] == "Tue, 29 Dec 2026"

        # Step 2: Tap date_2026-12-29 -> >9 free slots -> Morning/Afternoon/Evening buttons
        await handle_event(
            _wa_list_event("m_date", "date_2026-12-29", "Tue, 29 Dec 2026"),
            settings=settings,
            http_client=client,
            bot_engine=engine,
        )
        assert len(recorded) == 2
        assert recorded[1]["type"] == "interactive"
        assert recorded[1]["interactive"]["type"] == "button"
        assert recorded[1]["interactive"]["body"]["text"] == (
            "Please choose a time window on Tue, 29 Dec 2026 (IST):"
        )
        period_btns = [
            b["reply"] for b in recorded[1]["interactive"]["action"]["buttons"]
        ]
        assert period_btns == [
            {"id": "period_morning", "title": "Morning"},
            {"id": "period_afternoon", "title": "Afternoon"},
            {"id": "period_evening", "title": "Evening"},
        ]

        # Step 2b: Tap Morning -> Interactive List with ONLY free Morning slots + Back + Exit
        morning_ev = parse_whatsapp_events(
            {
                "object": "whatsapp_business_account",
                "entry": [
                    {
                        "id": "1",
                        "changes": [
                            {
                                "field": "messages",
                                "value": {
                                    "metadata": {"phone_number_id": "123"},
                                    "messages": [
                                        {
                                            "from": "919876543210",
                                            "id": "m_period_morning",
                                            "timestamp": "1766770001",
                                            "type": "interactive",
                                            "interactive": {
                                                "type": "button_reply",
                                                "button_reply": {
                                                    "id": "period_morning",
                                                    "title": "Morning",
                                                },
                                            },
                                        }
                                    ],
                                },
                            }
                        ],
                    }
                ],
            }
        )[0]
        await handle_event(morning_ev, settings=settings, http_client=client, bot_engine=engine)
        assert len(recorded) == 3
        assert recorded[2]["type"] == "interactive"
        assert recorded[2]["interactive"]["type"] == "list"
        assert recorded[2]["interactive"]["action"]["button"] == "Select Time"
        assert recorded[2]["interactive"]["body"]["text"] == (
            "Please select a morning time slot on Tue, 29 Dec 2026 (IST):"
        )
        time_sec = recorded[2]["interactive"]["action"]["sections"][0]
        assert time_sec["title"] == "Select Time Slot"
        t_rows = time_sec["rows"]
        assert len(t_rows) <= 10
        assert t_rows[-2:] == [
            {"id": "period_back", "title": "Back"},
            {"id": "exit_booking", "title": "Exit Booking"},
        ]
        t_ids = [r["id"] for r in t_rows[:-2]]
        assert "slot_10:00" not in t_ids  # Booked
        assert "slot_10:30" not in t_ids  # Blocked by 15m buffer
        assert t_ids == ["slot_11:00", "slot_11:30", "slot_12:00", "slot_12:30"]
        assert t_rows[0]["title"] == "11:00 AM"

        # Step 3: Tap slot_11:00 -> advances directly to Name prompt with Exit button
        await handle_event(
            _wa_list_event("m_slot", "slot_11:00", "11:00 AM"),
            settings=settings,
            http_client=client,
            bot_engine=engine,
        )
        assert len(recorded) == 4
        assert recorded[3]["type"] == "interactive"
        assert recorded[3]["interactive"]["type"] == "button"
        assert "name" in recorded[3]["interactive"]["body"]["text"].lower()

        # Finish booking so we can also test interactive reschedule date/time taps
        await engine.respond("whatsapp", "919876543210", "Aarav Sharma")
        done = await engine.respond("whatsapp", "919876543210", "9876543210")
        assert "confirmed" in done.reply.lower()

        # Reschedule flow: date list -> tap date_2026-12-30 -> Afternoon -> slot_14:00 -> rescheduled!
        rs1 = await engine.respond("whatsapp", "919876543210", "reschedule my booking")
        assert rs1.interactive_menu is not None
        assert rs1.interactive_menu["button_text"] == "Select Date"
        rs2 = await engine.respond(
            "whatsapp", "919876543210", "Wed, 30 Dec 2026", interactive_id="date_2026-12-30"
        )
        assert rs2.reply_buttons == [
            {"id": "period_morning", "title": "Morning"},
            {"id": "period_afternoon", "title": "Afternoon"},
            {"id": "period_evening", "title": "Evening"},
        ]
        rs2b = await engine.respond(
            "whatsapp", "919876543210", "Afternoon", interactive_id="period_afternoon"
        )
        assert rs2b.interactive_menu is not None
        assert rs2b.interactive_menu["button_text"] == "Select Time"
        rs3 = await engine.respond(
            "whatsapp", "919876543210", "2:00 PM", interactive_id="slot_14:00"
        )
        assert "rescheduled" in rs3.reply.lower()
        assert "30 Dec 2026" in rs3.reply
        assert "2:00 PM" in rs3.reply
        assert rs3.send_welcome_after is True

    # Instagram numbered list parity: pick date "1" -> numbered slots -> pick slot "1" -> Name step
    ig1 = await engine.respond("instagram", "ig_menu_u", "Book Website Development")
    assert "1. Tue, 29 Dec 2026" in ig1.reply
    assert ig1.interactive_menu is None
    assert ig1.send_exit_button is True
    ig2 = await engine.respond("instagram", "ig_menu_u", "1")
    assert "1. 11:00 AM" in ig2.reply
    assert ig2.interactive_menu is None
    assert ig2.send_exit_button is True
    ig3 = await engine.respond("instagram", "ig_menu_u", "1")
    assert "name" in ig3.reply.lower()


@pytest.mark.asyncio
async def test_reminder_handle_booking_change_does_not_duplicate_confirmation() -> None:
    from datetime import timezone
    from app.db import Database
    from app.models import BookingDbRecord
    from app.reminders import ReminderService

    db = Database("sqlite:///:memory:")
    db.init_schema()
    now_utc = datetime(2026, 12, 27, 12, 0, tzinfo=timezone.utc)
    start_utc = datetime(2026, 12, 29, 9, 30, tzinfo=timezone.utc)

    cal = FakeCalendarClient()
    svc = _make_service(cal, now_dt=datetime(2026, 12, 27, 17, 30, tzinfo=IST))
    outcome = await svc.create_booking(
        "whatsapp", "dup_chk", "Website Development", date(2026, 12, 29), time(15, 0), "Riya", "9876543210"
    )
    assert outcome.ok and outcome.booking is not None

    with db.session() as sess:
        sess.add(
            BookingDbRecord(
                booking_id=outcome.booking.booking_id,
                event_id=outcome.booking.event_id,
                platform="whatsapp",
                chat_id="dup_chk",
                customer_name="Riya",
                customer_phone="+919876543210",
                service="Website Development",
                start_dt=start_utc,
                end_dt=start_utc,
                status="confirmed",
                whatsapp_consent=True,
            )
        )

    sent: list[str] = []

    async def mock_wa(request: httpx.Request) -> httpx.Response:
        sent.append(str(request.url))
        return httpx.Response(200, json={"messages": [{"id": "out.1"}]})

    import httpx

    async with httpx.AsyncClient(transport=httpx.MockTransport(mock_wa)) as client:
        rem = ReminderService(
            settings=_make_settings(whatsapp_access_token="wa", whatsapp_phone_number_id="123"),
            db=db,
            http_client=client,
            clock=lambda: now_utc,
            use_scheduler=False,
        )
        await rem.handle_booking_change(outcome.booking, "confirmed")
    db.dispose()
    assert sent == []


@pytest.mark.asyncio
async def test_period_buttons_hide_empty_windows_and_support_back() -> None:
    cal = FakeCalendarClient()
    # Block Evening (4:30-5:00 PM) on Mon 28 Dec -> leaves 6 Morning + 6 Afternoon = 12 slots (>9)
    cal.events["ev-eve-block"] = {
        "id": "ev-eve-block",
        "status": "confirmed",
        "start": {"dateTime": "2026-12-28T16:30:00+05:30"},
        "end": {"dateTime": "2026-12-28T17:00:00+05:30"},
    }
    svc = _make_service(cal, now_dt=datetime(2026, 12, 27, 9, 0, tzinfo=IST))
    engine = BotEngine(
        settings=_make_settings(),
        booking_service=svc,
        clock=lambda: datetime(2026, 12, 27, 9, 0, tzinfo=IST),
    )

    await engine.respond("whatsapp", "p_u1", "Book Website Development")
    p_resp = await engine.respond("whatsapp", "p_u1", "2026-12-28")
    # Only Morning & Afternoon remain -> Evening button omitted, Exit button included as 3rd
    assert p_resp.reply_buttons == [
        {"id": "period_morning", "title": "Morning"},
        {"id": "period_afternoon", "title": "Afternoon"},
        {"id": "exit_booking", "title": "Exit"},
    ]
    assert "AM" not in p_resp.reply and "PM" not in p_resp.reply

    # Tap Afternoon -> ALL unbooked Afternoon slots (excludes 4:30 PM & 4:00 PM buffer)
    aft = await engine.respond("whatsapp", "p_u1", "Afternoon", interactive_id="period_afternoon")
    assert aft.interactive_menu is not None
    assert "AM" not in aft.reply and "PM" not in aft.reply
    a_ids = [r["id"] for r in aft.interactive_menu["rows"][:-2]]
    assert a_ids == [
        "slot_13:00",
        "slot_13:30",
        "slot_14:00",
        "slot_14:30",
        "slot_15:00",
        "slot_15:30",
    ]
    assert aft.interactive_menu["rows"][-2:] == [
        {"id": "period_back", "title": "Back"},
        {"id": "exit_booking", "title": "Exit Booking"},
    ]

    # Tap Back -> returns period buttons again
    back = await engine.respond("whatsapp", "p_u1", "Back", interactive_id="period_back")
    assert back.reply_buttons == [
        {"id": "period_morning", "title": "Morning"},
        {"id": "period_afternoon", "title": "Afternoon"},
        {"id": "exit_booking", "title": "Exit"},
    ]

    # Add 2:00-2:30 PM booking -> total drops to 9 open slots -> direct "Select Time" list!
    cal.events["ev-2pm"] = {
        "id": "ev-2pm",
        "status": "confirmed",
        "start": {"dateTime": "2026-12-28T14:00:00+05:30"},
        "end": {"dateTime": "2026-12-28T14:30:00+05:30"},
    }
    await engine.respond("whatsapp", "p_u2", "Book Website Development")
    direct = await engine.respond("whatsapp", "p_u2", "2026-12-28")
    assert direct.reply_buttons is None
    assert direct.interactive_menu is not None
    assert direct.interactive_menu["button_text"] == "Select Time"
    assert direct.interactive_menu["rows"][-1] == {"id": "exit_booking", "title": "Exit Booking"}
    d_ids = [r["id"] for r in direct.interactive_menu["rows"][:-1]]
    assert len(d_ids) == 9
    assert "slot_13:30" not in d_ids
    assert "slot_14:00" not in d_ids
    assert "slot_14:30" not in d_ids
    assert "slot_16:30" not in d_ids


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "decline_text,expected_lang_snippet",
    [
        ("No", "no problem!"),
        ("Not now", "no problem!"),
        ("Nope", "no problem!"),
        ("No thanks", "no problem!"),
        ("nahi", "koi baat nahi!"),
        ("abhi nahi", "koi baat nahi!"),
    ],
)
async def test_decline_sends_friendly_closing_without_welcome_or_fallback(
    decline_text: str,
    expected_lang_snippet: str,
) -> None:
    import httpx
    from app.handlers import handle_event
    from app.webhooks import IncomingEvent

    class _FailIfCalledLLM:
        async def ainvoke(self, messages: list[Any]) -> Any:
            raise AssertionError("Decline should not fall through to LLM fallback")

    cal = FakeCalendarClient()
    svc = _make_service(cal)
    settings = _make_settings(whatsapp_access_token="wa-tok", whatsapp_phone_number_id="123")
    engine = BotEngine(
        settings=settings,
        llm=_FailIfCalledLLM(),
        booking_service=svc,
        clock=lambda: datetime(2026, 12, 27, 9, 0, tzinfo=IST),
    )

    # Case 1: declining when awaiting_booking_confirmation is active -> returns to main menu
    engine.state_store.set_pending_booking(
        "whatsapp", "dec_u1", {"action": "awaiting_booking_confirmation"}
    )
    res1 = await engine.respond("whatsapp", "dec_u1", decline_text)
    assert res1.intent == "decline"
    assert res1.send_welcome_after is True
    assert res1.send_service_menu is False
    assert res1.is_sales_lead is False
    assert expected_lang_snippet in res1.reply.lower()
    assert "welcome" not in res1.reply.lower()
    assert "i can only help" not in res1.reply.lower()
    assert engine.state_store.get_pending_booking("whatsapp", "dec_u1") is None

    # Case 2: declining with NO pending state (e.g., after "Would you like help with any more services?")
    recorded: list[dict[str, Any]] = []

    async def mock_wa(request: httpx.Request) -> httpx.Response:
        recorded.append(json.loads(request.content))
        return httpx.Response(200, json={"messages": [{"id": f"out.{len(recorded)}"}]})

    async with httpx.AsyncClient(transport=httpx.MockTransport(mock_wa)) as client:
        await handle_event(
            IncomingEvent(
                platform="whatsapp",
                message_id=f"m_dec_{decline_text}",
                chat_id="dec_u2",
                sender_id="dec_u2",
                recipient_id="123",
                timestamp="1",
                message_type="text",
                text=decline_text,
            ),
            settings=settings,
            http_client=client,
            bot_engine=engine,
        )
    assert len(recorded) == 1  # ONLY the polite closing text; NO All Services / greeting / fallback
    body = recorded[0]["text"]["body"].lower()
    assert expected_lang_snippet in body
    assert "hello" not in body
    assert "welcome" not in body
    assert "i can only help" not in body


@pytest.mark.asyncio
async def test_consultation_prompt_sends_yes_no_buttons_and_fixes_confirmation_loop() -> None:
    import httpx
    from app.handlers import handle_event
    from app.webhooks import parse_whatsapp_events

    class _OfferBookingLLM:
        async def ainvoke(self, messages: list[Any]) -> Any:
            return type(
                "Resp",
                (),
                {
                    "content": json.dumps(
                        {
                            "reply": (
                                "Project pricing depends on requirements and is discussed during a call. "
                                "Would you like to book a consultation?"
                            ),
                            "intent": "pricing",
                            "needs_handover": False,
                            "language": "en",
                        }
                    )
                },
            )()

    cal = FakeCalendarClient()
    svc = _make_service(cal)
    settings = _make_settings(whatsapp_access_token="wa-tok", whatsapp_phone_number_id="123")
    engine = BotEngine(
        settings=settings,
        llm=_OfferBookingLLM(),
        booking_service=svc,
        clock=lambda: datetime(2026, 12, 27, 9, 0, tzinfo=IST),
    )

    recorded: list[dict[str, Any]] = []

    async def mock_wa(request: httpx.Request) -> httpx.Response:
        recorded.append(json.loads(request.content))
        return httpx.Response(200, json={"messages": [{"id": f"out.{len(recorded)}"}]})

    def _wa_webhook(msg: dict[str, Any]) -> dict[str, Any]:
        return {
            "object": "whatsapp_business_account",
            "entry": [
                {
                    "id": "1",
                    "changes": [
                        {
                            "field": "messages",
                            "value": {
                                "metadata": {"phone_number_id": "123"},
                                "messages": [msg],
                            },
                        }
                    ],
                }
            ],
        }

    async with httpx.AsyncClient(transport=httpx.MockTransport(mock_wa)) as client:
        # 1) Text webhook parses trimmed text + normalized_text property
        ask_ev = parse_whatsapp_events(
            _wa_webhook(
                {
                    "from": "919876543210",
                    "id": "wamid.ASK1",
                    "timestamp": "1",
                    "type": "text",
                    "text": {"body": "  How much does a Website cost?  "},
                }
            )
        )[0]
        assert ask_ev.text == "How much does a Website cost?"
        assert ask_ev.normalized_text == "how much does a website cost?"

        # Bot sends interactive Yes / No reply buttons on WhatsApp
        await handle_event(ask_ev, settings=settings, http_client=client, bot_engine=engine)
        assert len(recorded) == 1
        assert recorded[0]["type"] == "interactive"
        assert recorded[0]["interactive"]["type"] == "button"
        assert "would you like to book a consultation?" in recorded[0]["interactive"]["body"]["text"].lower()
        assert recorded[0]["interactive"]["action"]["buttons"] == [
            {"type": "reply", "reply": {"id": "book_yes", "title": "Yes"}},
            {"type": "reply", "reply": {"id": "book_no", "title": "No"}},
        ]
        assert engine.state_store.get_pending_booking("whatsapp", "919876543210") == {
            "action": "awaiting_booking_confirmation"
        }

        # 2) Typing "Yes, 3:00 PM works for us." breaks loop, starts booking, and extracts 15:00!
        loop_ev = parse_whatsapp_events(
            _wa_webhook(
                {
                    "from": "919876543210",
                    "id": "wamid.YES_TIME",
                    "timestamp": "2",
                    "type": "text",
                    "text": {"body": "Yes, 3:00 PM works for us."},
                }
            )
        )[0]
        assert loop_ev.normalized_text == "yes, 3:00 pm works for us."
        await handle_event(loop_ev, settings=settings, http_client=client, bot_engine=engine)
        assert len(recorded) == 2
        assert recorded[1]["type"] == "interactive"
        assert recorded[1]["interactive"]["type"] == "list"
        assert "which service" in recorded[1]["interactive"]["body"]["text"].lower()
        assert engine.state_store.get_pending_booking("whatsapp", "919876543210") == {
            "action": "book",
            "time": "15:00",
            "expecting": "service",
        }

        # Picking service -> date -> skips time prompt straight to Name because 15:00 was extracted!
        r_svc = await engine.respond("whatsapp", "919876543210", "Website Development")
        assert "date" in r_svc.reply.lower()
        r_date = await engine.respond("whatsapp", "919876543210", "28 Dec 2026")
        assert "name" in r_date.reply.lower()

        # 3) Tapping button_reply id="book_yes" starts booking flow immediately
        engine.state_store.set_pending_booking(
            "whatsapp", "919876543211", {"action": "awaiting_booking_confirmation"}
        )
        btn_yes = parse_whatsapp_events(
            _wa_webhook(
                {
                    "from": "919876543211",
                    "id": "wamid.BTN_YES",
                    "timestamp": "3",
                    "type": "interactive",
                    "interactive": {
                        "type": "button_reply",
                        "button_reply": {"id": "book_yes", "title": "Yes"},
                    },
                }
            )
        )[0]
        assert btn_yes.interactive_id == "book_yes"
        assert btn_yes.text == "Yes"
        assert btn_yes.normalized_text == "yes"
        r_yes = await engine.respond(
            "whatsapp", "919876543211", btn_yes.text or "", interactive_id=btn_yes.interactive_id
        )
        assert r_yes.send_service_menu is True
        assert "which service" in r_yes.reply.lower()

        # 4) Substring "yes" (not exact) also confirms and extracts time
        engine.state_store.set_pending_booking(
            "whatsapp", "919876543212", {"action": "awaiting_booking_confirmation"}
        )
        r_sub = await engine.respond("whatsapp", "919876543212", "Actually yes, 4pm works")
        assert r_sub.send_service_menu is True
        assert engine.state_store.get_pending_booking("whatsapp", "919876543212") == {
            "action": "book",
            "time": "16:00",
            "expecting": "service",
        }

        # 5) Tapping button_reply id="book_no" declines and returns to main menu
        recorded.clear()
        engine.state_store.set_pending_booking(
            "whatsapp", "919876543213", {"action": "awaiting_booking_confirmation"}
        )
        btn_no = parse_whatsapp_events(
            _wa_webhook(
                {
                    "from": "919876543213",
                    "id": "wamid.BTN_NO",
                    "timestamp": "4",
                    "type": "interactive",
                    "interactive": {
                        "type": "button_reply",
                        "button_reply": {"id": "book_no", "title": "No"},
                    },
                }
            )
        )[0]
        assert btn_no.interactive_id == "book_no"
        assert btn_no.text == "No"
        await handle_event(btn_no, settings=settings, http_client=client, bot_engine=engine)
        assert engine.state_store.get_pending_booking("whatsapp", "919876543213") is None
        assert len(recorded) == 3  # polite decline + All Services main menu + closing text
        assert "no problem" in recorded[0]["text"]["body"].lower()
        assert recorded[1]["type"] == "interactive"
        assert recorded[1]["interactive"]["action"]["button"] == "All Services"

        # 6) Text starting with "no" (including containing "yes" as in "yesterday") declines cleanly
        engine.state_store.set_pending_booking(
            "whatsapp", "919876543214", {"action": "awaiting_booking_confirmation"}
        )
        r_no_sub = await engine.respond("whatsapp", "919876543214", "No, yesterday didn't work")
        assert r_no_sub.intent == "decline"
        assert r_no_sub.send_welcome_after is True
        assert engine.state_store.get_pending_booking("whatsapp", "919876543214") is None

        # 7) "show my bookings" with no upcoming bookings also sends Yes / No buttons & sets state
        r_empty = await engine.respond("whatsapp", "919876543215", "show my bookings")
        assert "would you like to book a consultation?" in r_empty.reply.lower()
        assert r_empty.reply_buttons == [
            {"id": "book_yes", "title": "Yes"},
            {"id": "book_no", "title": "No"},
        ]
        assert engine.state_store.get_pending_booking("whatsapp", "919876543215") == {
            "action": "awaiting_booking_confirmation"
        }
