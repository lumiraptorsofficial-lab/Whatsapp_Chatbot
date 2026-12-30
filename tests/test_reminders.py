"""Milestone 6 pytest suite: confirmations, templates, consent, APScheduler, catch-up."""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import httpx
import pytest

from app.booking_service import BookingService
from app.config import Settings
from app.db import Database
from app.graph import BotEngine
from app.knowledge import IST
from app.models import BookingDbRecord, ChatSessionRecord
from app.reminders import ReminderService
from tests.test_booking import FakeCalendarClient


def _make_settings(**overrides: Any) -> Settings:
    defaults: dict[str, Any] = {
        "whatsapp_access_token": "wa-token",
        "whatsapp_phone_number_id": "12345",
        "instagram_access_token": "ig-token",
        "instagram_user_id": "17841400000000001",
        "meta_graph_api_version": "v27.0",
        "whatsapp_template_lang": "en",
        "wa_tpl_booking_confirmed": "lumiraptors_booking_confirmed",
        "wa_tpl_booking_reminder": "lumiraptors_booking_reminder",
        "wa_tpl_booking_rescheduled": "lumiraptors_booking_rescheduled",
        "wa_tpl_booking_cancelled": "lumiraptors_booking_cancelled",
        "reminder_hours_before": "1",
        "reminder_repeat_hours": 24.0,
    }
    defaults.update(overrides)
    return Settings(_env_file=None, **defaults)


def _make_db(path: str = "sqlite:///:memory:") -> Database:
    db = Database(path)
    db.init_schema()
    return db


def _mock_http(recorded: list[tuple[str, dict[str, Any]]], status_code: int = 200) -> httpx.AsyncClient:
    async def handler(request: httpx.Request) -> httpx.Response:
        recorded.append((str(request.url), json.loads(request.content)))
        if status_code >= 400:
            return httpx.Response(status_code, json={"error": {"message": "fail"}})
        return httpx.Response(200, json={"messages": [{"id": f"out.{len(recorded)}"}]})

    return httpx.AsyncClient(transport=httpx.MockTransport(handler))


def _seed_booking(
    db: Database,
    booking_id: str,
    platform: str,
    chat_id: str,
    phone: str,
    start_dt: datetime,
    status: str = "confirmed",
    whatsapp_consent: bool = False,
    created_at: datetime | None = None,
) -> None:
    kwargs: dict[str, Any] = {
        "booking_id": booking_id,
        "event_id": f"ev-{booking_id}",
        "platform": platform,
        "chat_id": chat_id,
        "customer_name": "Aarav Sharma",
        "customer_phone": phone,
        "service": "Website Development",
        "start_dt": start_dt,
        "end_dt": start_dt + timedelta(minutes=30),
        "status": status,
        "whatsapp_consent": whatsapp_consent,
    }
    if created_at is not None:
        kwargs["created_at"] = created_at
    with db.session() as sess:
        sess.add(BookingDbRecord(**kwargs))


def _seed_last_msg(db: Database, platform: str, chat_id: str, ts: datetime) -> None:
    with db.session() as sess:
        sess.add(
            ChatSessionRecord(
                platform=platform,
                chat_id=chat_id,
                first_reply_sent=True,
                last_customer_msg_at=ts,
            )
        )


@pytest.mark.asyncio
async def test_whatsapp_24h_window_text_vs_template_and_idempotency() -> None:
    now = datetime(2026, 12, 27, 12, 0, tzinfo=timezone.utc)
    db = _make_db()
    recorded: list[tuple[str, dict[str, Any]]] = []
    client = _mock_http(recorded)

    # Inside 24h window -> free-form text
    _seed_booking(db, "LR-IN24", "whatsapp", "919876543210", "+919876543210", now + timedelta(hours=5))
    _seed_last_msg(db, "whatsapp", "919876543210", now - timedelta(hours=2))

    # Outside 24h window -> approved template
    _seed_booking(db, "LR-OUT24", "whatsapp", "919876543299", "+919876543299", now + timedelta(hours=5))
    _seed_last_msg(db, "whatsapp", "919876543299", now - timedelta(hours=30))

    svc = ReminderService(
        settings=_make_settings(),
        db=db,
        http_client=client,
        clock=lambda: now,
        use_scheduler=False,
    )

    sent1 = await svc.send_booking_notification("LR-IN24", "remind_1h", "slot1")
    sent_dup = await svc.send_booking_notification("LR-IN24", "remind_1h", "slot1")
    sent_tpl = await svc.send_booking_notification("LR-OUT24", "remind_1h", "slot2")

    await client.aclose()
    db.dispose()

    assert sent1 is True
    assert sent_dup is False  # Never sent twice!
    assert sent_tpl is True
    assert len(recorded) == 2

    # First was free-form text
    assert recorded[0][1]["type"] == "text"
    # Second was approved Utility template with 5 positional params
    tpl_body = recorded[1][1]
    assert tpl_body["type"] == "template"
    assert tpl_body["template"]["name"] == "lumiraptors_booking_reminder"
    assert tpl_body["template"]["language"]["code"] == "en"
    params = tpl_body["template"]["components"][0]["parameters"]
    assert len(params) == 5
    assert params[4]["text"] == "LR-OUT24"


@pytest.mark.asyncio
async def test_startup_catchup_future_only_and_never_duplicates() -> None:
    now = datetime(2026, 12, 27, 12, 0, tzinfo=timezone.utc)
    db = _make_db()
    recorded: list[tuple[str, dict[str, Any]]] = []
    client = _mock_http(recorded)

    # Past appointment -> must NEVER send missed reminder
    _seed_booking(
        db,
        "LR-PAST",
        "whatsapp",
        "919800000001",
        "+919800000001",
        now - timedelta(hours=2),
        created_at=now - timedelta(days=2),
    )
    # Cancelled future appointment -> must NEVER send missed reminder
    _seed_booking(
        db,
        "LR-CANC",
        "whatsapp",
        "919800000002",
        "+919800000002",
        now + timedelta(minutes=45),
        status="cancelled",
        created_at=now - timedelta(days=2),
    )
    # Confirmed future appointment 45 min away -> final 1-hour reminder due once!
    _seed_booking(
        db,
        "LR-FUT",
        "whatsapp",
        "919800000003",
        "+919800000003",
        now + timedelta(minutes=45),
        created_at=now - timedelta(days=2),
    )

    svc = ReminderService(
        settings=_make_settings(),
        db=db,
        http_client=client,
        clock=lambda: now,
        use_scheduler=False,
    )

    first_catchup = await svc.catch_up_on_startup()
    second_catchup = await svc.catch_up_on_startup()

    await client.aclose()
    db.dispose()

    assert first_catchup == 1
    assert second_catchup == 0
    assert len(recorded) == 1
    assert recorded[0][1]["to"] == "919800000003"
    assert recorded[0][1]["type"] == "template"


@pytest.mark.asyncio
async def test_instagram_whatsapp_consent_gate() -> None:
    now = datetime(2026, 12, 27, 12, 0, tzinfo=timezone.utc)
    db = _make_db()
    recorded: list[tuple[str, dict[str, Any]]] = []
    client = _mock_http(recorded)

    # No consent, outside IG 24h window -> skip completely (NO WhatsApp!)
    _seed_booking(db, "LR-IGNO", "instagram", "ig_1", "+919811111111", now + timedelta(hours=5), whatsapp_consent=False)
    # No consent, inside IG 24h window -> send on Instagram DM only (NO WhatsApp!)
    _seed_booking(db, "LR-IGDM", "instagram", "ig_2", "+919822222222", now + timedelta(hours=5), whatsapp_consent=False)
    _seed_last_msg(db, "instagram", "ig_2", now - timedelta(hours=1))
    # Explicit consent + valid phone -> send on WhatsApp template!
    _seed_booking(db, "LR-IGOK", "instagram", "ig_3", "+919833333333", now + timedelta(hours=5), whatsapp_consent=True)
    # Explicit consent + invalid phone -> NO WhatsApp!
    _seed_booking(db, "LR-IGBAD", "instagram", "ig_4", "invalid", now + timedelta(hours=5), whatsapp_consent=True)

    svc = ReminderService(
        settings=_make_settings(),
        db=db,
        http_client=client,
        clock=lambda: now,
        use_scheduler=False,
    )

    assert await svc.send_booking_notification("LR-IGNO", "confirm_created", "s1") is False
    assert await svc.send_booking_notification("LR-IGDM", "confirm_created", "s2") is True
    assert await svc.send_booking_notification("LR-IGOK", "confirm_created", "s3") is True
    assert await svc.send_booking_notification("LR-IGBAD", "confirm_created", "s4") is False

    await client.aclose()
    db.dispose()

    assert len(recorded) == 2
    assert "graph.instagram.com/v27.0/17841400000000001/messages" in recorded[0][0]
    assert "graph.facebook.com" in recorded[1][0]
    assert recorded[1][1]["type"] == "template"
    assert recorded[1][1]["to"] == "919833333333"


@pytest.mark.asyncio
async def test_instagram_booking_asks_whatsapp_consent_and_records_answer() -> None:
    recorded_consent: list[tuple[str, bool]] = []

    async def on_consent(bid: str, consent: bool) -> None:
        recorded_consent.append((bid, consent))

    cal = FakeCalendarClient()
    svc = BookingService(
        calendar_client=cal,
        clock=lambda: datetime(2026, 12, 27, 9, 0, tzinfo=IST),
    )
    engine = BotEngine(
        settings=_make_settings(),
        booking_service=svc,
        on_whatsapp_consent=on_consent,
        clock=lambda: datetime(2026, 12, 27, 9, 0, tzinfo=IST),
    )

    await engine.respond("instagram", "ig_cust", "Book Website Development on 28 Dec 2026 at 11:30 AM")
    await engine.respond("instagram", "ig_cust", "Priya Verma")
    conf = await engine.respond("instagram", "ig_cust", "9876543210")
    assert "confirmed" in conf.reply.lower()
    assert "whatsapp" in conf.reply.lower()

    after_yes = await engine.respond("instagram", "ig_cust", "Yes")
    assert "reminders on whatsapp" in after_yes.reply.lower()
    assert len(recorded_consent) == 1
    assert recorded_consent[0][1] is True


@pytest.mark.asyncio
async def test_apscheduler_sqlalchemy_jobstore_schedules_and_cancels(tmp_path: Path) -> None:
    db_file = tmp_path / "sched.db"
    db = _make_db(f"sqlite:///{db_file.as_posix()}")
    recorded: list[tuple[str, dict[str, Any]]] = []
    client = _mock_http(recorded)
    now = datetime(2026, 12, 27, 12, 0, tzinfo=timezone.utc)
    future_start = now + timedelta(days=2)
    _seed_booking(db, "LR-SCH1", "whatsapp", "919876543210", "+919876543210", future_start)

    svc = ReminderService(
        settings=_make_settings(reminder_hours_before="24,1"),
        db=db,
        http_client=client,
        clock=lambda: now,
        use_scheduler=True,
    )
    svc.start()
    try:
        assert svc._scheduler is not None
        assert svc._scheduler.get_job("lr_periodic_reminder_sweep") is not None
        svc._schedule_reminder_jobs("LR-SCH1", future_start)
        assert len(svc._scheduler.get_jobs()) == 3  # 24h + 1h + 15m periodic sweep

        svc.cancel_booking_jobs("LR-SCH1")
        # Only the shared periodic sweep remains
        assert [j.id for j in svc._scheduler.get_jobs()] == ["lr_periodic_reminder_sweep"]
    finally:
        svc.shutdown()
        await client.aclose()
        db.dispose()


@pytest.mark.asyncio
async def test_repeating_daily_and_final_one_hour_reminders_lifecycle() -> None:
    t0 = datetime(2026, 12, 27, 10, 0, tzinfo=timezone.utc)
    start_dt = t0 + timedelta(days=3)  # 72 hours away
    current_time = [t0]

    db = _make_db()
    recorded: list[tuple[str, dict[str, Any]]] = []
    client = _mock_http(recorded)

    # Booking 3 days away on WhatsApp (no recent customer message -> outside 24h window -> template!)
    _seed_booking(
        db,
        "LR-3DAY",
        "whatsapp",
        "919876543210",
        "+919876543210",
        start_dt,
        created_at=t0,
    )
    # Booking 3 days away on Instagram with active DM window
    _seed_booking(
        db,
        "LR-IG3D",
        "instagram",
        "ig_3d",
        "+919876543211",
        start_dt,
        whatsapp_consent=False,
        created_at=t0,
    )
    _seed_last_msg(db, "instagram", "ig_3d", t0 + timedelta(days=3))  # keep IG 24h window open

    svc = ReminderService(
        settings=_make_settings(reminder_hours_before="1", reminder_repeat_hours=24.0),
        db=db,
        http_client=client,
        clock=lambda: current_time[0],
        use_scheduler=False,
    )

    # 1) T0 + 1h: < 24h since creation -> 0 reminders
    current_time[0] = t0 + timedelta(hours=1)
    assert await svc.process_due_reminders() == 0

    # 2) T0 + 24h: 1st daily reminder fires for BOTH WA (template) and IG (DM)
    current_time[0] = t0 + timedelta(hours=24)
    assert await svc.process_due_reminders() == 2
    assert await svc.process_due_reminders() == 0  # immediate re-run -> zero duplicates!
    assert len(recorded) == 2
    assert recorded[0][1]["type"] == "template"
    assert recorded[0][1]["template"]["name"] == "lumiraptors_booking_reminder"
    assert "coming up" in recorded[1][1]["message"]["text"].lower()

    # 3) T0 + 48h: 2nd daily reminder fires for both
    current_time[0] = t0 + timedelta(hours=48)
    assert await svc.process_due_reminders() == 2
    assert await svc.process_due_reminders() == 0
    assert len(recorded) == 4

    # 4) T0 + 71h 15m (45 min before start): final 1-hour reminder fires exactly ONCE for both
    current_time[0] = t0 + timedelta(hours=71, minutes=15)
    assert await svc.process_due_reminders() == 2
    assert await svc.process_due_reminders() == 0
    assert len(recorded) == 6
    with db.session() as sess:
        rec = sess.execute(
            __import__("sqlalchemy").select(BookingDbRecord).where(BookingDbRecord.booking_id == "LR-3DAY")
        ).scalar_one()
        assert rec.one_hour_reminder_sent is True
        assert rec.last_daily_reminder_at is not None

    # 5) T0 + 72h (appointment start reached): stops completely
    current_time[0] = start_dt
    assert await svc.process_due_reminders() == 0
    assert len(recorded) == 6

    await client.aclose()
    db.dispose()


@pytest.mark.asyncio
async def test_repeat_hours_zero_disables_daily_but_keeps_final_one_hour() -> None:
    t0 = datetime(2026, 12, 27, 10, 0, tzinfo=timezone.utc)
    start_dt = t0 + timedelta(days=3)
    current_time = [t0 + timedelta(hours=24)]

    db = _make_db()
    recorded: list[tuple[str, dict[str, Any]]] = []
    client = _mock_http(recorded)

    _seed_booking(
        db,
        "LR-NOREP",
        "whatsapp",
        "919876543210",
        "+919876543210",
        start_dt,
        created_at=t0,
    )
    svc = ReminderService(
        settings=_make_settings(reminder_hours_before="1", reminder_repeat_hours=0.0),
        db=db,
        http_client=client,
        clock=lambda: current_time[0],
        use_scheduler=False,
    )

    assert await svc.process_due_reminders() == 0  # daily disabled!
    current_time[0] = start_dt - timedelta(minutes=30)
    assert await svc.process_due_reminders() == 1  # final 1h still fires once
    assert await svc.process_due_reminders() == 0
    assert len(recorded) == 1

    await client.aclose()
    db.dispose()


@pytest.mark.asyncio
async def test_reminder_sweep_syncs_all_sheet_bookings_updates_kl_and_logs_reason(
    caplog: pytest.LogCaptureFixture,
) -> None:
    import logging

    class _FakeReminderSheets:
        def __init__(self, rows: list[dict[str, str]]) -> None:
            self.rows = rows
            self.updates: list[dict[str, Any]] = []

        async def fetch_booking_rows(self) -> list[dict[str, str]]:
            return [dict(r) for r in self.rows]

        async def update_booking_reminder_columns(
            self,
            booking_id: str,
            last_daily_reminder_at: str | None = None,
            one_hour_reminder_sent: bool | None = None,
        ) -> bool:
            self.updates.append(
                {
                    "booking_id": booking_id,
                    "last_daily_reminder_at": last_daily_reminder_at,
                    "one_hour_reminder_sent": one_hour_reminder_sent,
                }
            )
            for row in self.rows:
                if row["booking_id"] == booking_id:
                    if last_daily_reminder_at is not None:
                        row["last_daily_reminder_at"] = last_daily_reminder_at
                    if one_hour_reminder_sent is not None:
                        row["one_hour_reminder_sent"] = "true" if one_hour_reminder_sent else "false"
                    return True
            return False

    # Now: 29 Dec 2026 18:30 IST (13:00 UTC). Sheet has 6 confirmed future bookings + 1 cancelled.
    now = datetime(2026, 12, 29, 13, 0, tzinfo=timezone.utc)
    fake_sheets = _FakeReminderSheets(
        [
            {
                "updated_at": "2026-12-27 10:00 IST",  # >24h ago -> daily due!
                "booking_id": "LR-B01",
                "event_id": "ev-1",
                "platform": "whatsapp",
                "chat_id": "919800000001",
                "customer_name": "A1",
                "phone": "+919800000001",
                "service": "Website Development",
                "slot_ist": "30 Dec 2026 at 11:00 AM IST",
                "status": "confirmed",
                "last_daily_reminder_at": "",
                "one_hour_reminder_sent": "false",
            },
            {
                "updated_at": "2026-12-29 16:00 IST",  # <24h ago -> waiting cooldown
                "booking_id": "LR-B02",
                "event_id": "ev-2",
                "platform": "whatsapp",
                "chat_id": "919800000002",
                "customer_name": "A2",
                "phone": "+919800000002",
                "service": "AI Automation",
                "slot_ist": "30 Dec 2026 at 2:00 PM IST",
                "status": "confirmed",
                "last_daily_reminder_at": "",
                "one_hour_reminder_sent": "false",
            },
            {
                "updated_at": "2026-12-27 10:00 IST",  # within 1h -> final 1h due!
                "booking_id": "LR-B03",
                "event_id": "ev-3",
                "platform": "whatsapp",
                "chat_id": "919800000003",
                "customer_name": "A3",
                "phone": "+919800000003",
                "service": "Video Editing",
                "slot_ist": "29 Dec 2026 at 7:15 PM IST",
                "status": "confirmed",
                "last_daily_reminder_at": "2026-12-28T10:00:00+00:00",
                "one_hour_reminder_sent": "false",
            },
            {
                "updated_at": "2026-12-27 10:00 IST",  # already sent daily 2h ago
                "booking_id": "LR-B04",
                "event_id": "ev-4",
                "platform": "whatsapp",
                "chat_id": "919800000004",
                "customer_name": "A4",
                "phone": "+919800000004",
                "service": "Research",
                "slot_ist": "01 Jan 2027 at 11:00 AM IST",
                "status": "confirmed",
                "last_daily_reminder_at": "2026-12-29T11:00:00+00:00",
                "one_hour_reminder_sent": "false",
            },
            {
                "updated_at": "2026-12-27 10:00 IST",  # already sent 1h flag in Sheet
                "booking_id": "LR-B05",
                "event_id": "ev-5",
                "platform": "whatsapp",
                "chat_id": "919800000005",
                "customer_name": "A5",
                "phone": "+919800000005",
                "service": "Outreach",
                "slot_ist": "29 Dec 2026 at 7:00 PM IST",
                "status": "confirmed",
                "last_daily_reminder_at": "",
                "one_hour_reminder_sent": "true",
            },
            {
                "updated_at": "2026-12-29 17:00 IST",  # <24h since creation
                "booking_id": "LR-B06",
                "event_id": "ev-6",
                "platform": "whatsapp",
                "chat_id": "919800000006",
                "customer_name": "A6",
                "phone": "+919800000006",
                "service": "Graphic Designing",
                "slot_ist": "02 Jan 2027 at 12:00 PM IST",
                "status": "confirmed",
                "last_daily_reminder_at": "",
                "one_hour_reminder_sent": "false",
            },
            {
                "updated_at": "2026-12-27 10:00 IST",  # cancelled -> skipped completely
                "booking_id": "LR-CANC",
                "event_id": "ev-c",
                "platform": "whatsapp",
                "chat_id": "919800000099",
                "customer_name": "C",
                "phone": "+919800000099",
                "service": "Research",
                "slot_ist": "01 Jan 2027 at 3:00 PM IST",
                "status": "cancelled",
                "last_daily_reminder_at": "",
                "one_hour_reminder_sent": "false",
            },
        ]
    )

    # Empty DB simulates a fresh Render restart without prior rows!
    db = _make_db()
    recorded: list[tuple[str, dict[str, Any]]] = []
    client = _mock_http(recorded)

    svc = ReminderService(
        settings=_make_settings(reminder_hours_before="1", reminder_repeat_hours=24.0),
        db=db,
        http_client=client,
        clock=lambda: now,
        use_scheduler=False,
        sheets_client=fake_sheets,
    )

    with caplog.at_level(logging.INFO):
        sent = await svc.process_due_reminders()
        sent_again = await svc.process_due_reminders()

    assert sent == 2  # LR-B01 (daily due) and LR-B03 (final 1h due)
    assert sent_again == 0  # zero duplicates!
    assert "future_bookings=6 sent=2" in caplog.text
    for bid in ("LR-B01", "LR-B02", "LR-B03", "LR-B04", "LR-B05", "LR-B06"):
        assert f"Reminder check booking_id={bid}" in caplog.text
    assert "reason=daily_due" in caplog.text
    assert "reason=final_1h_due" in caplog.text
    assert "reason=already_sent_final_1h" in caplog.text
    assert "reason=waiting_first_daily_remaining=" in caplog.text
    assert "reason=daily_cooldown_remaining=" in caplog.text

    # Verify Sheet columns K & L were updated
    assert fake_sheets.rows[0]["last_daily_reminder_at"] == now.isoformat()
    assert fake_sheets.rows[2]["one_hour_reminder_sent"] == "true"

    # Restart simulation: brand-new empty DB reading the updated Sheet sends ZERO duplicates!
    db2 = _make_db()
    recorded2: list[tuple[str, dict[str, Any]]] = []
    client2 = _mock_http(recorded2)
    svc2 = ReminderService(
        settings=_make_settings(reminder_hours_before="1", reminder_repeat_hours=24.0),
        db=db2,
        http_client=client2,
        clock=lambda: now,
        use_scheduler=False,
        sheets_client=fake_sheets,
    )
    assert await svc2.process_due_reminders() == 0
    assert recorded2 == []

    await client.aclose()
    await client2.aclose()
    db.dispose()
    db2.dispose()


@pytest.mark.asyncio
async def test_custom_reminder_template_name_and_lang_env_vars(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app.messaging import send_whatsapp_template

    monkeypatch.setenv("WHATSAPP_REMINDER_TEMPLATE_NAME", "custom_booking_alert")
    monkeypatch.setenv("WHATSAPP_REMINDER_TEMPLATE_LANG", "en_US")
    monkeypatch.setenv("WA_TPL_BOOKING_REMINDER", "legacy_ignored_name")
    monkeypatch.setenv("WHATSAPP_TEMPLATE_LANG", "hi")
    settings = Settings(
        _env_file=None,
        whatsapp_access_token="wa-token",
        whatsapp_phone_number_id="12345",
        meta_graph_api_version="v27.0",
    )

    now = datetime(2026, 12, 30, 12, 0, tzinfo=timezone.utc)
    db = _make_db()
    recorded: list[tuple[str, dict[str, Any]]] = []
    client = _mock_http(recorded)

    # Direct send_whatsapp_template defaults to WHATSAPP_REMINDER_TEMPLATE_NAME & LANG
    await send_whatsapp_template(
        client=client,
        settings=settings,
        to="919876543210",
        body_parameters=["Aarav", "Web", "31 Dec 2026", "3:00 PM", "LR-CUSTOM"],
    )
    assert recorded[0][1]["template"]["name"] == "custom_booking_alert"
    assert recorded[0][1]["template"]["language"]["code"] == "en_US"

    # ReminderService outside 24h window also uses WHATSAPP_REMINDER_TEMPLATE_NAME & LANG
    _seed_booking(
        db,
        "LR-TPLENV",
        "whatsapp",
        "919876543299",
        "+919876543299",
        now + timedelta(minutes=45),
        created_at=now - timedelta(days=2),
    )
    _seed_last_msg(db, "whatsapp", "919876543299", now - timedelta(hours=30))
    svc = ReminderService(
        settings=settings,
        db=db,
        http_client=client,
        clock=lambda: now,
        use_scheduler=False,
    )
    assert await svc.send_booking_notification("LR-TPLENV", "remind_1h", "slot-tpl") is True
    assert recorded[1][1]["type"] == "template"
    assert recorded[1][1]["template"]["name"] == "custom_booking_alert"
    assert recorded[1][1]["template"]["language"]["code"] == "en_US"

    await client.aclose()
    db.dispose()


@pytest.mark.asyncio
async def test_template_404_132001_alerts_once_backs_off_and_retries_after_backoff_or_24h_reopen() -> None:
    t0 = datetime(2026, 12, 30, 10, 0, tzinfo=timezone.utc)
    current_time = [t0]
    start_dt = t0 + timedelta(days=2)  # 48h away (daily reminders due)

    db = _make_db()
    _seed_booking(
        db,
        "LR-404BK",
        "whatsapp",
        "919811112222",
        "+919811112222",
        start_dt,
        created_at=t0 - timedelta(days=2),
    )
    _seed_last_msg(db, "whatsapp", "919811112222", t0 - timedelta(hours=30))

    meta_calls: list[dict[str, Any]] = []
    meta_status = [404]

    async def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        meta_calls.append(body)
        if meta_status[0] == 404:
            return httpx.Response(
                404,
                json={
                    "error": {
                        "message": "Template name does not exist in the translation",
                        "code": 132001,
                    }
                },
            )
        return httpx.Response(200, json={"messages": [{"id": f"out.{len(meta_calls)}"}]})

    alerts: list[tuple[str, str, str, str, bool]] = []

    async def capture_alert(cat: str, plat: str, cid: str, detail: str, hint: bool) -> None:
        alerts.append((cat, plat, cid, detail, hint))

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        svc = ReminderService(
            settings=_make_settings(reminder_hours_before="1", reminder_repeat_hours=24.0),
            db=db,
            http_client=client,
            clock=lambda: current_time[0],
            alert_callback=capture_alert,
            use_scheduler=False,
        )

        # Sweep 1 (T0): HTTP 404 / #132001 -> 1 Telegram alert, backoff set for 6h
        assert await svc.process_due_reminders() == 0
        assert len(meta_calls) == 1
        assert len(alerts) == 1
        assert "132001" in alerts[0][3]

        # Sweeps at +15m, +30m, +5h45m: backed off -> 0 extra Meta calls, 0 extra alerts
        for delta in (
            timedelta(minutes=15),
            timedelta(minutes=30),
            timedelta(hours=5, minutes=45),
        ):
            current_time[0] = t0 + delta
            assert await svc.process_due_reminders() == 0
        assert len(meta_calls) == 1
        assert len(alerts) == 1

        # Sweep at +6h: backoff expired -> retries Meta template; still 404 -> NO duplicate alert!
        current_time[0] = t0 + timedelta(hours=6)
        assert await svc.process_due_reminders() == 0
        assert len(meta_calls) == 2
        assert len(alerts) == 1

        # Customer messages again at +6h15m -> reopens 24h window -> retries immediately as free-form text!
        current_time[0] = t0 + timedelta(hours=6, minutes=15)
        meta_status[0] = 200
        with db.session() as sess:
            session_rec = sess.execute(
                __import__("sqlalchemy")
                .select(ChatSessionRecord)
                .where(ChatSessionRecord.chat_id == "919811112222")
            ).scalar_one()
            session_rec.last_customer_msg_at = current_time[0] - timedelta(minutes=5)

        assert await svc.process_due_reminders() == 1
        assert len(meta_calls) == 3
        assert meta_calls[-1]["type"] == "text"
        assert len(alerts) == 1

    db.dispose()


@pytest.mark.asyncio
async def test_rescheduled_booking_updates_sheet_col_l_and_logs_error_on_failure(
    caplog: pytest.LogCaptureFixture,
) -> None:
    import logging
    from unittest.mock import MagicMock
    from app.sheets_client import GoogleSheetsClient, SheetsAPIError

    # 1) End-to-end ReminderService sweep updates column L="true" for a rescheduled booking
    now = datetime(2026, 12, 30, 12, 0, tzinfo=timezone.utc)
    sheet_rows = [
        {
            "updated_at": "2026-12-28 10:00 IST",
            "booking_id": "LR-RSCH1",
            "event_id": "ev-r1",
            "platform": "whatsapp",
            "chat_id": "919800001111",
            "customer_name": "Riya",
            "phone": "+919800001111",
            "service": "Website Development",
            "slot_ist": "30 Dec 2026 at 6:15 PM IST",  # 45 min after 12:00 UTC (17:30 IST)
            "status": "rescheduled",
            "last_daily_reminder_at": "",
            "one_hour_reminder_sent": "false",
        }
    ]

    class _FakeSheets:
        def __init__(self) -> None:
            self.calls: list[tuple[str, str | None, bool | None]] = []

        async def fetch_booking_rows(self) -> list[dict[str, str]]:
            return [dict(r) for r in sheet_rows]

        async def update_booking_reminder_columns(
            self,
            booking_id: str,
            last_daily_reminder_at: str | None = None,
            one_hour_reminder_sent: bool | None = None,
        ) -> bool:
            self.calls.append((booking_id, last_daily_reminder_at, one_hour_reminder_sent))
            for r in sheet_rows:
                if r["booking_id"] == booking_id:
                    if last_daily_reminder_at is not None:
                        r["last_daily_reminder_at"] = last_daily_reminder_at
                    if one_hour_reminder_sent is not None:
                        r["one_hour_reminder_sent"] = "true" if one_hour_reminder_sent else "false"
                    return True
            return False

    fake_sheets = _FakeSheets()
    db = _make_db()
    recorded: list[tuple[str, dict[str, Any]]] = []
    client = _mock_http(recorded)

    svc = ReminderService(
        settings=_make_settings(reminder_hours_before="1"),
        db=db,
        http_client=client,
        clock=lambda: now,
        use_scheduler=False,
        sheets_client=fake_sheets,
    )
    assert await svc.process_due_reminders() == 1
    assert sheet_rows[0]["one_hour_reminder_sent"] == "true"
    assert fake_sheets.calls == [("LR-RSCH1", None, True)]

    # 2) Real GoogleSheetsClient._update_booking_reminder_columns_sync writes L2="true" for rescheduled row
    gs_client = GoogleSheetsClient(_make_settings(google_sheet_id="sheet-123"))
    gs_client._tabs_ready = True
    mock_service = MagicMock()
    mock_values = mock_service.spreadsheets.return_value.values.return_value
    mock_values.get.return_value.execute.return_value = {
        "values": [["Booking ID"], ["LR-RSCH1"]]
    }
    gs_client._service = mock_service
    ok = gs_client._update_booking_reminder_columns_sync("LR-RSCH1", one_hour_reminder_sent=True)
    assert ok is True
    mock_values.update.assert_called_once_with(
        spreadsheetId="sheet-123",
        range="Bookings!L2",
        valueInputOption="RAW",
        body={"values": [["true"]]},
    )

    # 3) Sheet update failure logs a clear ERROR (never silently swallowed) and triggers alert
    class _FailingSheets:
        async def update_booking_reminder_columns(
            self,
            booking_id: str,
            last_daily_reminder_at: str | None = None,
            one_hour_reminder_sent: bool | None = None,
        ) -> bool:
            raise SheetsAPIError("Sheets API HTTP 500")

    alerts: list[tuple[str, str, str, str, bool]] = []

    async def capture_alert(cat: str, plat: str, cid: str, detail: str, hint: bool) -> None:
        alerts.append((cat, plat, cid, detail, hint))

    svc_fail = ReminderService(
        settings=_make_settings(),
        db=db,
        http_client=client,
        clock=lambda: now,
        alert_callback=capture_alert,
        use_scheduler=False,
        sheets_client=_FailingSheets(),
    )
    with caplog.at_level(logging.ERROR):
        updated = await svc_fail._update_sheet_reminder_flags(
            "LR-RSCH1", one_hour_reminder_sent=True
        )
    assert updated is False
    assert "LR-RSCH1" in caplog.text
    assert "update_reminder_columns" in caplog.text
    assert "Sheets API HTTP 500" in caplog.text
    assert len(alerts) == 1
    assert alerts[0][0] == "sheets_error"

    await client.aclose()
    db.dispose()
