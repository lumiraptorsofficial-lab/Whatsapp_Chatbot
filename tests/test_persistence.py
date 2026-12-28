"""Milestone 4 pytest suite: SQLAlchemy DB, Neon pool config, Sheets sync, and lead filtering."""

from __future__ import annotations

import json
import logging
from datetime import date, datetime, time
from typing import Any
from unittest.mock import patch

import pytest

from app.booking_service import BookingService
from app.config import Settings
from app.db import Database, build_engine, normalize_database_url
from app.dispatcher import MessageDeduplicator
from app.graph import BotEngine
from app.knowledge import IST
from app.persistence import PersistenceService
from app.sheets_client import SheetsAPIError
from app.state_store import ConversationStateStore
from tests.test_booking import FakeCalendarClient


class FakeSheetsClient:
    """In-memory Google Sheets fake tracking upserted Leads and Bookings rows."""

    def __init__(self, fail: bool = False) -> None:
        self.fail = fail
        self.leads: dict[tuple[str, str], list[str]] = {}
        self.bookings: dict[str, list[str]] = {}

    async def upsert_lead_row(
        self, platform: str, chat_id: str, values: list[str]
    ) -> None:
        if self.fail:
            raise SheetsAPIError("Simulated Sheets error")
        self.leads[(platform, chat_id)] = list(values)

    async def upsert_booking_row(self, booking_id: str, values: list[str]) -> None:
        if self.fail:
            raise SheetsAPIError("Simulated Sheets error")
        self.bookings[booking_id] = list(values)


class _StubLLM:
    def __init__(self, reply: str, intent: str, needs_handover: bool = False) -> None:
        self._payload = json.dumps(
            {
                "reply": reply,
                "intent": intent,
                "needs_handover": needs_handover,
                "language": "en",
            }
        )

    async def ainvoke(self, messages: list[Any]) -> Any:
        return type("Resp", (), {"content": self._payload})()


def _make_memory_db() -> Database:
    db = Database("sqlite:///:memory:")
    db.init_schema()
    db.init_schema()  # Idempotent
    return db


def test_normalize_database_url_and_postgres_pool_pre_ping() -> None:
    assert (
        normalize_database_url("postgres://u:p@ep-pooler.neon.tech/db?sslmode=require")
        == "postgresql+psycopg://u:p@ep-pooler.neon.tech/db?sslmode=require"
    )
    assert (
        normalize_database_url("postgresql://u:p@ep-pooler.neon.tech/db?sslmode=require")
        == "postgresql+psycopg://u:p@ep-pooler.neon.tech/db?sslmode=require"
    )
    assert normalize_database_url("sqlite:///bot.db") == "sqlite:///bot.db"

    with patch("app.db.create_engine") as mock_create:
        build_engine("postgresql://u:p@ep-pooler.neon.tech/db?sslmode=require")
        _, kwargs = mock_create.call_args
        assert kwargs["pool_pre_ping"] is True
        assert kwargs["pool_recycle"] == 180


@pytest.mark.asyncio
async def test_sales_lead_upsert_and_intern_job_exclusion() -> None:
    db = _make_memory_db()
    sheets = FakeSheetsClient()
    persistence = PersistenceService(db=db, sheets_client=sheets)

    # Valid sales lead saved + synced
    saved = await persistence.record_sales_lead(
        platform="whatsapp",
        chat_id="lead1",
        intent="services",
        is_sales_lead=True,
        inquiry_summary="Interested in custom website development",
    )
    assert saved is True
    assert len(persistence.list_sales_leads()) == 1
    assert persistence.list_sales_leads()[0]["sheet_synced"] is True
    assert ("whatsapp", "lead1") in sheets.leads

    # Follow-up updates same row rather than duplicating
    await persistence.record_sales_lead(
        platform="whatsapp",
        chat_id="lead1",
        intent="pricing",
        is_sales_lead=True,
        inquiry_summary="Asked about website cost",
        source_status="handover",
    )
    leads = persistence.list_sales_leads()
    assert len(leads) == 1
    assert leads[0]["source_status"] == "handover"

    # Intern & job queries MUST NOT be saved as sales leads
    assert (
        await persistence.record_sales_lead(
            platform="whatsapp",
            chat_id="cand1",
            intent="careers",
            is_sales_lead=False,
            inquiry_summary="Looking for an internship",
        )
        is False
    )
    assert (
        await persistence.record_sales_lead(
            platform="instagram",
            chat_id="cand2",
            intent="faq",
            is_sales_lead=True,  # Defense-in-depth text check still blocks!
            inquiry_summary="Do you have any web developer job opening or intern role?",
        )
        is False
    )
    assert len(persistence.list_sales_leads()) == 1
    assert ("whatsapp", "cand1") not in sheets.leads
    assert ("instagram", "cand2") not in sheets.leads
    db.dispose()


@pytest.mark.asyncio
async def test_booking_lifecycle_persists_db_and_sheets_and_handles_sheets_error(
    caplog: pytest.LogCaptureFixture,
) -> None:
    db = _make_memory_db()
    sheets = FakeSheetsClient()
    persistence = PersistenceService(db=db, sheets_client=sheets)
    cal = FakeCalendarClient()
    svc = BookingService(
        calendar_client=cal,
        clock=lambda: datetime(2026, 12, 27, 9, 0, 0, tzinfo=IST),
        on_booking_change=persistence.record_booking,
    )

    created = await svc.create_booking(
        "whatsapp",
        "cust_db",
        "Website Development",
        date(2026, 12, 28),
        time(11, 0),
        "Aarav Sharma",
        "9876543210",
    )
    assert created.ok and created.booking is not None
    bid = created.booking.booking_id

    rows = persistence.list_bookings()
    assert len(rows) == 1
    assert rows[0]["status"] == "confirmed"
    assert rows[0]["sheet_synced"] is True
    assert sheets.bookings[bid][-1] == "confirmed"
    # Enriched sales lead created with booked status
    leads = persistence.list_sales_leads()
    assert len(leads) == 1
    assert leads[0]["source_status"] == "booked"
    assert leads[0]["customer_name"] == "Aarav Sharma"

    # Reschedule updates DB + Sheets
    resched = await svc.reschedule_booking(
        "whatsapp", "cust_db", bid, date(2026, 12, 29), time(15, 0)
    )
    assert resched.ok
    assert persistence.list_bookings()[0]["status"] == "rescheduled"
    assert sheets.bookings[bid][-1] == "rescheduled"

    # Sheets failure on cancel must NOT fail cancellation or crash
    sheets.fail = True
    with caplog.at_level(logging.WARNING):
        cancelled = await svc.cancel_booking("whatsapp", "cust_db", bid)
    assert cancelled.ok
    assert persistence.list_bookings()[0]["status"] == "cancelled"
    assert persistence.list_bookings()[0]["sheet_synced"] is False
    assert "ALERT_HOOK category=sheets_error" in caplog.text
    db.dispose()


def test_persistent_dedup_and_session_state_survive_restart() -> None:
    db = _make_memory_db()
    p = PersistenceService(db=db)

    dedup1 = MessageDeduplicator(db_checker=p.record_processed_message)
    assert dedup1.is_duplicate_or_record("whatsapp", "wamid.PERSIST1") is False
    # Simulate process restart with brand-new in-memory cache
    dedup2 = MessageDeduplicator(db_checker=p.record_processed_message)
    assert dedup2.is_duplicate_or_record("whatsapp", "wamid.PERSIST1") is True

    store1 = ConversationStateStore(db=db)
    store1.mark_first_reply_sent("whatsapp", "u_restart")
    store1.set_pending_booking("whatsapp", "u_restart", {"action": "book", "expecting": "date"})

    # Simulate a legacy paused row left in DB -> automatically ignored/cleared on read
    from app.models import ChatSessionRecord
    from sqlalchemy import select
    with db.session() as sess:
        rec = sess.execute(
            select(ChatSessionRecord).where(ChatSessionRecord.chat_id == "u_restart")
        ).scalar_one()
        rec.paused = True
        rec.pause_reason = "staff_reply"

    # Simulate process restart with fresh ConversationStateStore
    store2 = ConversationStateStore(db=db)
    assert store2.has_sent_first_reply("whatsapp", "u_restart") is True
    assert store2.is_paused("whatsapp", "u_restart") is False
    assert store2.get_pending_booking("whatsapp", "u_restart") == {
        "action": "book",
        "expecting": "date",
    }
    db.dispose()


@pytest.mark.asyncio
async def test_bot_engine_saves_sales_leads_and_skips_careers() -> None:
    db = _make_memory_db()
    sheets = FakeSheetsClient()
    persistence = PersistenceService(db=db, sheets_client=sheets)
    settings = Settings(_env_file=None)

    # Sales query
    sales_engine = BotEngine(
        settings=settings,
        llm=_StubLLM("We build custom websites!", intent="services"),
        persistence=persistence,
    )
    res_sales = await sales_engine.respond("whatsapp", "buyer1", "Tell me about Website Development")
    assert res_sales.is_sales_lead is True
    assert len(persistence.list_sales_leads()) == 1

    # Internship query
    careers_engine = BotEngine(
        settings=settings,
        llm=_StubLLM("We have a Freelance Web Developer role.", intent="careers"),
        persistence=persistence,
    )
    res_job = await careers_engine.respond("instagram", "intern1", "Any internship available?")
    assert res_job.is_sales_lead is False
    assert len(persistence.list_sales_leads()) == 1  # Still just buyer1!
    assert ("instagram", "intern1") not in sheets.leads
    db.dispose()
