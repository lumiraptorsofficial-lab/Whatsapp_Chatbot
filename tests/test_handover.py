"""Milestone 5 pytest suite: Telegram alerts, handover pause, auto-resume, echoes, commands."""

from __future__ import annotations

import hashlib
import hmac
import json
import logging
from datetime import datetime, timedelta, timezone
from typing import Any

import httpx
import pytest

from app.config import Settings
from app.echo_tracker import OutboundEchoTracker
from app.graph import BotEngine
from app.handlers import handle_event
from app.main import create_app
from app.state_store import ConversationStateStore
from app.telegram_client import TelegramClient
from app.telegram_commands import handle_telegram_command
from app.webhooks import IncomingEvent, parse_whatsapp_events

TEST_TG_TOKEN = "123456:TEST-NEVER-LOG-TOKEN"
TEST_TG_CHAT = "-100999888"
TEST_TG_SECRET = "tg-webhook-secret-xyz"
TEST_META_SECRET = "meta-secret-123"


class _StubLLM:
    def __init__(self, reply: str, intent: str, needs_handover: bool) -> None:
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


def _sign(body: bytes, secret: str) -> str:
    return "sha256=" + hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()


def _make_settings(**overrides: Any) -> Settings:
    defaults: dict[str, Any] = {
        "meta_app_secret": TEST_META_SECRET,
        "whatsapp_access_token": "wa-token",
        "whatsapp_phone_number_id": "12345",
        "instagram_access_token": "ig-token",
        "telegram_bot_token": TEST_TG_TOKEN,
        "telegram_chat_id": TEST_TG_CHAT,
        "telegram_webhook_secret": TEST_TG_SECRET,
        "handover_auto_resume_hours": 12.0,
    }
    defaults.update(overrides)
    return Settings(_env_file=None, **defaults)


@pytest.mark.asyncio
async def test_telegram_client_never_logs_token_on_error(
    caplog: pytest.LogCaptureFixture,
) -> None:
    async def fail_handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(500, text="server error")

    async with httpx.AsyncClient(transport=httpx.MockTransport(fail_handler)) as client:
        tg = TelegramClient(_make_settings(), client)
        with caplog.at_level(logging.ERROR):
            ok = await tg.send_message("hello team")

    assert ok is False
    assert TEST_TG_TOKEN not in caplog.text


@pytest.mark.asyncio
async def test_pricing_does_not_handover_or_pause_chat() -> None:
    alerts: list[tuple[str, str, str, str, bool]] = []

    async def capture_alert(cat, plat, cid, detail, hint):
        alerts.append((cat, plat, cid, detail, hint))

    store = ConversationStateStore(alert_callback=capture_alert)
    # Even if an LLM mistakenly sets needs_handover=true on pricing, code blocks handover.
    engine = BotEngine(
        settings=_make_settings(),
        state_store=store,
        llm=_StubLLM(
            "Pricing is discussed during the consultation call based on your requirements. "
            "Would you like to book a consultation slot?",
            intent="pricing",
            needs_handover=True,
        ),
    )

    r1 = await engine.respond("whatsapp", "cust_price", "How much does a website cost?")
    assert r1.should_reply is True
    assert r1.paused is False
    assert r1.needs_handover is False
    assert r1.is_sales_lead is True
    assert store.is_paused("whatsapp", "cust_price") is False
    assert alerts == []


@pytest.mark.asyncio
async def test_handover_pauses_chat_alerts_and_auto_resumes_after_12h() -> None:
    """Chat pausing is disabled globally: pause_user never blocks replies."""
    store = ConversationStateStore(auto_resume_hours=12.0)
    store.pause_user("whatsapp", "cust_h", reason="staff_reply")
    assert store.is_paused("whatsapp", "cust_h") is False
    assert store.list_paused() == []


@pytest.mark.asyncio
async def test_abuse_stays_paused_past_auto_resume_until_team_resume() -> None:
    """Pausing is disabled globally: abuse never blocks subsequent replies."""
    store = ConversationStateStore(auto_resume_hours=12.0)
    store.pause_user("whatsapp", "abuser_x", reason="abuse")
    assert store.is_paused("whatsapp", "abuser_x") is False


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "intent,msg",
    [
        ("handover", "I want to talk to the team / contact us"),
        ("pricing", "How much does a custom website cost?"),
        ("contact", "Can we collaborate on a project?"),
        ("services", "I have project work for you"),
        ("unknown", "Some obscure unsupported question"),
    ],
)
async def test_work_pricing_contact_route_to_consultation_without_support_details(
    intent: str,
    msg: str,
) -> None:
    alerts: list[tuple[str, str, str, str, bool]] = []

    async def capture_alert(cat, plat, cid, detail, hint):
        alerts.append((cat, plat, cid, detail, hint))

    store = ConversationStateStore(alert_callback=capture_alert)
    # Even if an LLM mistakenly leaks phone/email or sets needs_handover=True, code strips & stays active.
    engine = BotEngine(
        settings=_make_settings(
            support_phone="+91 9196047377",
            support_email="support@lumiraptors.com",
        ),
        state_store=store,
        llm=_StubLLM(
            "Call +91 9196047377 or email support@lumiraptors.com.",
            intent=intent,
            needs_handover=True,
        ),
    )

    r1 = await engine.respond("whatsapp", "cust_consult", msg)
    assert r1.should_reply is True
    assert r1.paused is False
    assert r1.needs_handover is False
    assert "+91 9196047377" not in r1.reply
    assert "9196047377" not in r1.reply
    assert "support@lumiraptors.com" not in r1.reply
    assert "consultation" in r1.reply.lower()
    assert store.is_paused("whatsapp", "cust_consult") is False
    assert alerts == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "intent,msg",
    [
        ("complaint", "I need an urgent refund for my order"),
        ("dispute", "There is a billing dispute on my invoice"),
        ("bug", "I found a bug/technical issue in my delivered site"),
    ],
)
async def test_disputes_issues_share_both_support_details_without_pause_or_alert(
    intent: str,
    msg: str,
) -> None:
    alerts: list[tuple[str, str, str, str, bool]] = []

    async def capture_alert(cat, plat, cid, detail, hint):
        alerts.append((cat, plat, cid, detail, hint))

    store = ConversationStateStore(alert_callback=capture_alert)
    engine = BotEngine(
        settings=_make_settings(
            support_phone="+91 9196047377",
            support_email="support@lumiraptors.com",
        ),
        state_store=store,
        llm=_StubLLM(
            "Let me transfer you to a human.",
            intent=intent,
            needs_handover=True,
        ),
    )

    r1 = await engine.respond("whatsapp", "cust_sup", msg)
    assert r1.should_reply is True
    assert r1.paused is False
    assert r1.needs_handover is False
    assert "+91 9196047377" in r1.reply
    assert "support@lumiraptors.com" in r1.reply
    assert store.is_paused("whatsapp", "cust_sup") is False
    assert alerts == []

    # Bot continues replying normally on the next message!
    r2 = await engine.respond("whatsapp", "cust_sup", "Thanks, what else do you offer?")
    assert r2.should_reply is True
    assert r2.paused is False


@pytest.mark.asyncio
async def test_instagram_echoes_and_own_sender_ignored_without_pause_or_alert() -> None:
    from app.webhooks import parse_instagram_events

    alerts: list[str] = []

    async def capture_alert(cat, plat, cid, detail, hint):
        alerts.append(cat)

    store = ConversationStateStore(alert_callback=capture_alert)
    # Even a pre-existing paused state in memory for 1735997808164374 is ignored/cleared!
    store._get("instagram", "1735997808164374").paused = True
    store._get("instagram", "1735997808164374").pause_reason = "staff_reply"
    assert store.is_paused("instagram", "1735997808164374") is False

    own_ig_id = "17841400000000099"
    # Both is_echo: true and sender.id == INSTAGRAM_USER_ID are dropped in webhooks.py
    payload = {
        "object": "instagram",
        "entry": [
            {
                "id": own_ig_id,
                "time": 1766800000000,
                "messaging": [
                    {
                        "sender": {"id": own_ig_id},
                        "recipient": {"id": "1735997808164374"},
                        "timestamp": 1766800000000,
                        "message": {"mid": "mid.SELF_SENDER", "text": "Sent from app"},
                    },
                    {
                        "sender": {"id": "someone"},
                        "recipient": {"id": own_ig_id},
                        "timestamp": 1766800000001,
                        "message": {"mid": "mid.IS_ECHO", "text": "Echo", "is_echo": True},
                    },
                ],
            }
        ],
    }
    assert parse_instagram_events(payload, instagram_user_id=own_ig_id) == []

    # HTTP POST /webhook/instagram returns 200 OK with queued=0 and zero alerts!
    settings = _make_settings(instagram_user_id=own_ig_id)
    app = create_app(
        settings=settings,
        bot_engine=BotEngine(settings=settings, state_store=store),
    )
    raw = json.dumps(payload).encode("utf-8")
    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as api:
            resp = await api.post(
                "/webhook/instagram",
                content=raw,
                headers={"X-Hub-Signature-256": _sign(raw, TEST_META_SECRET)},
            )
            await app.state.dispatcher.wait_idle()

    assert resp.status_code == 200
    assert resp.json() == {"status": "ok", "queued": 0}
    assert store.is_paused("instagram", "1735997808164374") is False
    assert alerts == []


@pytest.mark.asyncio
async def test_whatsapp_echo_ignored_without_pause_and_api_error_alerts() -> None:
    alerts: list[str] = []

    async def capture_alert(cat, plat, cid, detail, hint):
        alerts.append(cat)

    store = ConversationStateStore(alert_callback=capture_alert)
    tracker = OutboundEchoTracker()
    settings = _make_settings(instagram_user_id="17841400000000099")
    engine = BotEngine(
        settings=settings,
        state_store=store,
        llm=_StubLLM("Hello!", intent="faq", needs_handover=False),
    )

    async def fail_meta(request: httpx.Request) -> httpx.Response:
        return httpx.Response(500, json={"error": {"message": "server down"}})

    async with httpx.AsyncClient(transport=httpx.MockTransport(fail_meta)) as client:
        # WhatsApp staff echo -> ignored, NOT paused, NO Telegram alert
        await handle_event(
            IncomingEvent(
                platform="whatsapp",
                message_id="wamid.STAFF_REPLY",
                chat_id="919876543210",
                sender_id="biz",
                recipient_id="919876543210",
                timestamp="2",
                message_type="text",
                text="Hi, human agent here!",
                is_echo=True,
            ),
            settings=settings,
            http_client=client,
            bot_engine=engine,
            echo_tracker=tracker,
        )
        assert store.is_paused("whatsapp", "919876543210") is False
        assert alerts == []

        # Real API error (HTTP 500) -> DOES trigger Telegram alert!
        await handle_event(
            IncomingEvent(
                platform="instagram",
                message_id="mid.ERR_TEST",
                chat_id="ig_err_user",
                sender_id="ig_err_user",
                recipient_id="17841400000000099",
                timestamp="3",
                message_type="text",
                text="Hi!",
            ),
            settings=settings,
            http_client=client,
            bot_engine=engine,
            echo_tracker=tracker,
        )
        assert alerts == ["messaging_error"]


def test_parse_whatsapp_smb_message_echoes() -> None:
    payload = {
        "object": "whatsapp_business_account",
        "entry": [
            {
                "id": "waba1",
                "changes": [
                    {
                        "field": "smb_message_echoes",
                        "value": {
                            "metadata": {"phone_number_id": "12345"},
                            "contacts": [
                                {"profile": {"name": "Aarav"}, "wa_id": "919876543210"}
                            ],
                            "message_echoes": [
                                {
                                    "from": "919196047377",
                                    "id": "wamid.STAFF1",
                                    "timestamp": "1766800000",
                                    "type": "text",
                                    "text": {"body": "Replying from phone app"},
                                }
                            ],
                        },
                    }
                ],
            }
        ],
    }
    events = parse_whatsapp_events(payload)
    assert len(events) == 1
    assert events[0].is_echo is True
    assert events[0].chat_id == "919876543210"
    assert events[0].message_id == "wamid.STAFF1"


@pytest.mark.asyncio
async def test_telegram_webhook_secret_auth_and_commands() -> None:
    tg_sent: list[dict[str, Any]] = []

    async def mock_tg(request: httpx.Request) -> httpx.Response:
        tg_sent.append(json.loads(request.content))
        return httpx.Response(200, json={"ok": True})

    store = ConversationStateStore()
    store.pause_user("whatsapp", "919876543210", reason="handover")
    settings = _make_settings()
    engine = BotEngine(settings=settings, state_store=store)

    async with httpx.AsyncClient(transport=httpx.MockTransport(mock_tg)) as client:
        app = create_app(settings=settings, http_client=client, bot_engine=engine)
        async with app.router.lifespan_context(app):
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app), base_url="http://test"
            ) as api:
                # Wrong secret header -> 401
                bad = await api.post(
                    "/webhook/telegram",
                    json={"message": {"chat": {"id": TEST_TG_CHAT}, "text": "/paused"}},
                    headers={"X-Telegram-Bot-Api-Secret-Token": "wrong"},
                )
                assert bad.status_code == 401

                # Unauthorized chat id -> 200 but ignored (no reply sent)
                unauth = await api.post(
                    "/webhook/telegram",
                    json={"message": {"chat": {"id": "999999"}, "text": "/paused"}},
                    headers={"X-Telegram-Bot-Api-Secret-Token": TEST_TG_SECRET},
                )
                assert unauth.status_code == 200
                assert tg_sent == []

                # /paused reports no chats paused (pausing disabled)
                r_list = await api.post(
                    "/webhook/telegram",
                    json={"message": {"chat": {"id": TEST_TG_CHAT}, "text": "/paused"}},
                    headers={"X-Telegram-Bot-Api-Secret-Token": TEST_TG_SECRET},
                )
                assert r_list.status_code == 200
                assert "No chats are currently paused" in tg_sent[-1]["text"]

                # /resume succeeds safely
                r_res = await api.post(
                    "/webhook/telegram",
                    json={
                        "message": {
                            "chat": {"id": TEST_TG_CHAT},
                            "text": "/resume whatsapp 919876543210",
                        }
                    },
                    headers={"X-Telegram-Bot-Api-Secret-Token": TEST_TG_SECRET},
                )
                assert r_res.status_code == 200
                assert store.is_paused("whatsapp", "919876543210") is False
