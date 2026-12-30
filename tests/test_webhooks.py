"""Milestone 1 pytest suite: webhooks, signatures, dedup, ordering, and replies."""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import logging
from typing import Any

import httpx
import pytest

from app.config import Settings
from app.dispatcher import ChatDispatcher, MessageDeduplicator
from app.graph import BotEngine
from app.main import create_app
from app.webhooks import IncomingEvent, verify_webhook_signature


class _EchoFakeLLM:
    """Minimal async fake LLM for webhook plumbing tests."""

    async def ainvoke(self, messages: list[Any]) -> Any:
        user_msg = str(messages[-1].content)
        payload = {
            "reply": f'Received: "{user_msg}"',
            "intent": "faq",
            "needs_handover": False,
            "language": "en",
        }
        return type("Resp", (), {"content": json.dumps(payload)})()


def _make_bot_engine(settings: Settings) -> BotEngine:
    return BotEngine(settings=settings, llm=_EchoFakeLLM())

TEST_VERIFY_TOKEN = "test-verify-token-abc"
TEST_META_SECRET = "super-secret-meta-value-never-log"
TEST_IG_SECRET = "super-secret-ig-value-never-log"
TEST_WA_TOKEN = "wa-test-bearer-token"
TEST_IG_TOKEN = "ig-test-bearer-token"
TEST_IG_USER_ID = "17841400000000001"
TEST_PHONE_ID = "106540352242922"


def _sign(body: bytes, secret: str) -> str:
    digest = hmac.new(secret.encode("utf-8"), body, hashlib.sha256).hexdigest()
    return f"sha256={digest}"


def _make_settings(**overrides: Any) -> Settings:
    defaults: dict[str, Any] = {
        "meta_verify_token": TEST_VERIFY_TOKEN,
        "meta_app_secret": TEST_META_SECRET,
        "instagram_app_secret": TEST_IG_SECRET,
        "whatsapp_access_token": TEST_WA_TOKEN,
        "whatsapp_phone_number_id": TEST_PHONE_ID,
        "instagram_access_token": TEST_IG_TOKEN,
        "instagram_user_id": TEST_IG_USER_ID,
        "meta_graph_api_version": "v27.0",
        "instagram_graph_base_url": "https://graph.instagram.com",
        "handover_auto_resume_hours": 12.0,
    }
    defaults.update(overrides)
    return Settings(_env_file=None, **defaults)


def _wa_text_payload(
    message_id: str = "wamid.TEST1",
    sender: str = "919876543210",
    body: str = "Hello LumiRaptors!",
    phone_number_id: str = TEST_PHONE_ID,
) -> dict[str, Any]:
    return {
        "object": "whatsapp_business_account",
        "entry": [
            {
                "id": "102290129340398",
                "changes": [
                    {
                        "field": "messages",
                        "value": {
                            "messaging_product": "whatsapp",
                            "metadata": {
                                "display_phone_number": "919196047377",
                                "phone_number_id": phone_number_id,
                            },
                            "contacts": [
                                {"profile": {"name": "Aarav"}, "wa_id": sender}
                            ],
                            "messages": [
                                {
                                    "from": sender,
                                    "id": message_id,
                                    "timestamp": "1766770000",
                                    "type": "text",
                                    "text": {"body": body},
                                }
                            ],
                        },
                    }
                ],
            }
        ],
    }


def _ig_text_payload(
    mid: str = "ig.mid.1",
    sender_id: str = "ig_user_123",
    recipient_id: str = "ig_biz_999",
    text: str = "Hi from Instagram!",
    is_echo: bool = False,
    is_self: bool = False,
) -> dict[str, Any]:
    return {
        "object": "instagram",
        "entry": [
            {
                "id": recipient_id,
                "time": 1766770000000,
                "messaging": [
                    {
                        "sender": {"id": sender_id},
                        "recipient": {"id": recipient_id},
                        "timestamp": 1766770000123,
                        "message": {
                            "mid": mid,
                            "text": text,
                            "is_echo": is_echo,
                            "is_self": is_self,
                        },
                    }
                ],
            }
        ],
    }


def _build_mock_client(
    recorded: list[httpx.Request], status_code: int = 200
) -> httpx.AsyncClient:
    async def handler(request: httpx.Request) -> httpx.Response:
        recorded.append(request)
        if status_code >= 400:
            return httpx.Response(status_code, json={"error": {"message": "fail"}})
        return httpx.Response(200, json={"messages": [{"id": "out.1"}]})

    return httpx.AsyncClient(transport=httpx.MockTransport(handler))


@pytest.mark.asyncio
async def test_health_does_not_touch_db() -> None:
    app = create_app(settings=_make_settings(database_url="invalid://cannot-connect"))
    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as client:
            resp_get = await client.get("/health")
            resp_head = await client.head("/health")
    assert resp_get.status_code == 200
    assert resp_get.json() == {"status": "ok"}
    assert resp_head.status_code == 200


@pytest.mark.asyncio
@pytest.mark.parametrize("path", ["/webhook/whatsapp", "/webhook/instagram"])
async def test_webhook_get_verification(path: str) -> None:
    app = create_app(settings=_make_settings())
    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as client:
            ok = await client.get(
                path,
                params={
                    "hub.mode": "subscribe",
                    "hub.verify_token": TEST_VERIFY_TOKEN,
                    "hub.challenge": "123456789",
                },
            )
            bad_token = await client.get(
                path,
                params={
                    "hub.mode": "subscribe",
                    "hub.verify_token": "wrong",
                    "hub.challenge": "123456789",
                },
            )
            bad_mode = await client.get(
                path,
                params={
                    "hub.mode": "unsubscribe",
                    "hub.verify_token": TEST_VERIFY_TOKEN,
                    "hub.challenge": "123456789",
                },
            )
    assert ok.status_code == 200
    assert ok.text == "123456789"
    assert bad_token.status_code == 403
    assert bad_mode.status_code == 403


@pytest.mark.asyncio
async def test_webhook_get_missing_configured_token_returns_503() -> None:
    app = create_app(settings=_make_settings(meta_verify_token=""))
    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as client:
            resp = await client.get(
                "/webhook/whatsapp",
                params={
                    "hub.mode": "subscribe",
                    "hub.verify_token": "",
                    "hub.challenge": "abc",
                },
            )
    assert resp.status_code == 503


@pytest.mark.asyncio
async def test_whatsapp_signature_verification_and_reply(
    caplog: pytest.LogCaptureFixture,
) -> None:
    recorded: list[httpx.Request] = []
    mock_http = _build_mock_client(recorded)
    settings = _make_settings()
    app = create_app(
        settings=settings,
        http_client=mock_http,
        bot_engine=_make_bot_engine(settings),
    )
    payload_bytes = json.dumps(_wa_text_payload()).encode("utf-8")

    with caplog.at_level(logging.INFO):
        async with app.router.lifespan_context(app):
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app), base_url="http://test"
            ) as client:
                missing_sig = await client.post("/webhook/whatsapp", content=payload_bytes)
                bad_sig = await client.post(
                    "/webhook/whatsapp",
                    content=payload_bytes,
                    headers={"X-Hub-Signature-256": "sha256=deadbeef"},
                )
                ok = await client.post(
                    "/webhook/whatsapp",
                    content=payload_bytes,
                    headers={
                        "X-Hub-Signature-256": _sign(payload_bytes, TEST_META_SECRET)
                    },
                )
                await app.state.dispatcher.wait_idle()
    await mock_http.aclose()

    assert missing_sig.status_code == 403
    assert bad_sig.status_code == 403
    assert ok.status_code == 200
    assert ok.json() == {"status": "ok", "queued": 1}

    assert len(recorded) == 2
    req = recorded[0]
    assert (
        str(req.url) == f"https://graph.facebook.com/v27.0/{TEST_PHONE_ID}/messages"
    )
    assert req.headers["authorization"] == f"Bearer {TEST_WA_TOKEN}"
    body = json.loads(req.content)
    assert body["messaging_product"] == "whatsapp"
    assert body["to"] == "919876543210"
    assert body["type"] == "interactive"
    assert body["interactive"]["type"] == "list"
    assert body["interactive"]["action"]["button"] == "All Services"
    assert body["interactive"]["body"]["text"].startswith(
        "Hello! Welcome to LumiRaptors. How can we help you scale your business or project today?"
    )
    assert "automated assistant" not in body["interactive"]["body"]["text"].lower()
    assert "privacy.php" not in body["interactive"]["body"]["text"].lower()
    rows = body["interactive"]["action"]["sections"][0]["rows"]
    assert 1 <= len(rows) <= 10
    assert all(len(r["title"]) <= 24 and len(r["description"]) <= 72 for r in rows)

    follow_up = json.loads(recorded[1].content)
    assert follow_up["type"] == "text"
    assert "I'm here to assist you regarding LumiRaptors service booking" in follow_up["text"]["body"]

    # Logged which secret matched, never its value
    assert "META_APP_SECRET" in caplog.text
    assert TEST_META_SECRET not in caplog.text
    assert TEST_WA_TOKEN not in caplog.text


@pytest.mark.asyncio
async def test_whatsapp_ignores_statuses_and_duplicates() -> None:
    recorded: list[httpx.Request] = []
    mock_http = _build_mock_client(recorded)
    settings = _make_settings()
    app = create_app(
        settings=settings,
        http_client=mock_http,
        bot_engine=_make_bot_engine(settings),
    )

    status_payload = json.dumps(
        {
            "object": "whatsapp_business_account",
            "entry": [
                {
                    "id": "1",
                    "changes": [
                        {
                            "field": "messages",
                            "value": {
                                "statuses": [{"id": "wamid.S1", "status": "delivered"}]
                            },
                        }
                    ],
                }
            ],
        }
    ).encode("utf-8")
    msg_payload = json.dumps(_wa_text_payload(message_id="wamid.DUP1")).encode("utf-8")

    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as client:
            r_status = await client.post(
                "/webhook/whatsapp",
                content=status_payload,
                headers={"X-Hub-Signature-256": _sign(status_payload, TEST_META_SECRET)},
            )
            r_first = await client.post(
                "/webhook/whatsapp",
                content=msg_payload,
                headers={"X-Hub-Signature-256": _sign(msg_payload, TEST_META_SECRET)},
            )
            r_dup = await client.post(
                "/webhook/whatsapp",
                content=msg_payload,
                headers={"X-Hub-Signature-256": _sign(msg_payload, TEST_META_SECRET)},
            )
            await app.state.dispatcher.wait_idle()
    await mock_http.aclose()

    assert r_status.status_code == 200 and r_status.json()["queued"] == 0
    assert r_first.status_code == 200 and r_first.json()["queued"] == 1
    assert r_dup.status_code == 200 and r_dup.json()["queued"] == 0
    assert len(recorded) == 2  # Welcome list + closing follow-up sent only once


@pytest.mark.asyncio
async def test_instagram_tries_both_secrets_and_logs_which_matched(
    caplog: pytest.LogCaptureFixture,
) -> None:
    recorded: list[httpx.Request] = []
    mock_http = _build_mock_client(recorded)
    settings = _make_settings()
    app = create_app(
        settings=settings,
        http_client=mock_http,
        bot_engine=_make_bot_engine(settings),
    )
    payload_bytes = json.dumps(_ig_text_payload(mid="ig.mid.100")).encode("utf-8")

    with caplog.at_level(logging.INFO):
        async with app.router.lifespan_context(app):
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app), base_url="http://test"
            ) as client:
                resp = await client.post(
                    "/webhook/instagram",
                    content=payload_bytes,
                    headers={
                        "X-Hub-Signature-256": _sign(payload_bytes, TEST_IG_SECRET)
                    },
                )
                await app.state.dispatcher.wait_idle()
    await mock_http.aclose()

    assert resp.status_code == 200
    assert resp.json() == {"status": "ok", "queued": 1}
    assert len(recorded) == 1
    req = recorded[0]
    assert str(req.url) == f"https://graph.instagram.com/v27.0/{TEST_IG_USER_ID}/messages"
    body = json.loads(req.content)
    assert body["recipient"]["id"] == "ig_user_123"
    ig_text = body["message"]["text"]
    assert ig_text.startswith(
        "Hello! Welcome to LumiRaptors. How can we help you scale your business or project today?"
    )
    assert "automated assistant" not in ig_text.lower()
    assert "privacy.php" not in ig_text.lower()
    assert "1. Website Development" in ig_text
    assert "11. Financial planning & cost advisory" in ig_text
    assert "12. Market expansion & brand" in ig_text
    assert "\n\nI'm here to assist you regarding LumiRaptors service booking" in ig_text

    assert "INSTAGRAM_APP_SECRET" in caplog.text
    assert TEST_IG_SECRET not in caplog.text
    assert TEST_META_SECRET not in caplog.text


def test_whatsapp_does_not_accept_instagram_secret() -> None:
    raw = b'{"object":"whatsapp_business_account"}'
    sig = _sign(raw, TEST_IG_SECRET)
    ok, matched = verify_webhook_signature(
        raw_body=raw,
        signature_header=sig,
        platform="whatsapp",
        meta_app_secret=TEST_META_SECRET,
        instagram_app_secret=TEST_IG_SECRET,
    )
    assert ok is False
    assert matched is None


@pytest.mark.asyncio
async def test_instagram_ignores_echo_and_self_events() -> None:
    recorded: list[httpx.Request] = []
    mock_http = _build_mock_client(recorded)
    settings = _make_settings()
    app = create_app(
        settings=settings,
        http_client=mock_http,
        bot_engine=_make_bot_engine(settings),
    )

    echo_bytes = json.dumps(_ig_text_payload(mid="ig.echo.1", is_echo=True)).encode(
        "utf-8"
    )
    self_bytes = json.dumps(_ig_text_payload(mid="ig.self.1", is_self=True)).encode(
        "utf-8"
    )

    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as client:
            r1 = await client.post(
                "/webhook/instagram",
                content=echo_bytes,
                headers={"X-Hub-Signature-256": _sign(echo_bytes, TEST_META_SECRET)},
            )
            r2 = await client.post(
                "/webhook/instagram",
                content=self_bytes,
                headers={"X-Hub-Signature-256": _sign(self_bytes, TEST_META_SECRET)},
            )
            await app.state.dispatcher.wait_idle()
    await mock_http.aclose()

    assert r1.status_code == 200
    assert r2.status_code == 200
    assert recorded == []


@pytest.mark.asyncio
async def test_per_chat_fifo_ordering() -> None:
    order: list[str] = []

    async def handler(event: IncomingEvent) -> None:
        if event.message_id == "m1":
            await asyncio.sleep(0.05)
        elif event.message_id == "m2":
            await asyncio.sleep(0.01)
        order.append(event.message_id)

    dispatcher = ChatDispatcher(handler=handler, deduplicator=MessageDeduplicator())
    for mid in ("m1", "m2", "m3"):
        dispatcher.enqueue(
            IncomingEvent(
                platform="whatsapp",
                message_id=mid,
                chat_id="same-chat",
                sender_id="same-chat",
                recipient_id="biz",
                timestamp="1",
                message_type="text",
                text=mid,
            )
        )
    await dispatcher.wait_idle()
    assert order == ["m1", "m2", "m3"]


@pytest.mark.asyncio
async def test_api_failure_handled_gracefully() -> None:
    recorded: list[httpx.Request] = []
    mock_http = _build_mock_client(recorded, status_code=500)
    settings = _make_settings()
    app = create_app(
        settings=settings,
        http_client=mock_http,
        bot_engine=_make_bot_engine(settings),
    )

    p1 = json.dumps(_wa_text_payload(message_id="wamid.FAIL1")).encode("utf-8")
    p2 = json.dumps(_wa_text_payload(message_id="wamid.FAIL2")).encode("utf-8")

    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as client:
            r1 = await client.post(
                "/webhook/whatsapp",
                content=p1,
                headers={"X-Hub-Signature-256": _sign(p1, TEST_META_SECRET)},
            )
            r2 = await client.post(
                "/webhook/whatsapp",
                content=p2,
                headers={"X-Hub-Signature-256": _sign(p2, TEST_META_SECRET)},
            )
            await app.state.dispatcher.wait_idle()
    await mock_http.aclose()

    assert r1.status_code == 200
    assert r2.status_code == 200
    assert len(recorded) == 2


@pytest.mark.asyncio
async def test_whatsapp_interactive_list_reply_feeds_into_bot() -> None:
    recorded: list[httpx.Request] = []
    mock_http = _build_mock_client(recorded)
    settings = _make_settings()
    engine = _make_bot_engine(settings)
    # Mark first reply already sent so we see the direct LLM reply to the list selection.
    engine.state_store.mark_first_reply_sent("whatsapp", "919876543210")
    app = create_app(settings=settings, http_client=mock_http, bot_engine=engine)

    payload = {
        "object": "whatsapp_business_account",
        "entry": [
            {
                "id": "1",
                "changes": [
                    {
                        "field": "messages",
                        "value": {
                            "metadata": {"phone_number_id": TEST_PHONE_ID},
                            "messages": [
                                {
                                    "from": "919876543210",
                                    "id": "wamid.LIST1",
                                    "timestamp": "1766770000",
                                    "type": "interactive",
                                    "interactive": {
                                        "type": "list_reply",
                                        "list_reply": {
                                            "id": "svc_ai",
                                            "title": "AI Automation",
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
    raw = json.dumps(payload).encode("utf-8")

    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as client:
            resp = await client.post(
                "/webhook/whatsapp",
                content=raw,
                headers={"X-Hub-Signature-256": _sign(raw, TEST_META_SECRET)},
            )
            await app.state.dispatcher.wait_idle()
    await mock_http.aclose()

    assert resp.status_code == 200
    assert len(recorded) == 1
    body = json.loads(recorded[0].content)
    assert "AI Automation" in body["text"]["body"]


@pytest.mark.asyncio
async def test_whatsapp_non_text_message_gets_friendly_reply() -> None:
    recorded: list[httpx.Request] = []
    mock_http = _build_mock_client(recorded)
    settings = _make_settings()
    app = create_app(
        settings=settings,
        http_client=mock_http,
        bot_engine=_make_bot_engine(settings),
    )

    payload = {
        "object": "whatsapp_business_account",
        "entry": [
            {
                "id": "1",
                "changes": [
                    {
                        "field": "messages",
                        "value": {
                            "metadata": {"phone_number_id": TEST_PHONE_ID},
                            "messages": [
                                {
                                    "from": "919876543210",
                                    "id": "wamid.IMG1",
                                    "timestamp": "1766770000",
                                    "type": "image",
                                    "image": {"id": "img123"},
                                }
                            ],
                        },
                    }
                ],
            }
        ],
    }
    raw = json.dumps(payload).encode("utf-8")

    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as client:
            resp = await client.post(
                "/webhook/whatsapp",
                content=raw,
                headers={"X-Hub-Signature-256": _sign(raw, TEST_META_SECRET)},
            )
            await app.state.dispatcher.wait_idle()
    await mock_http.aclose()

    assert resp.status_code == 200
    assert len(recorded) == 1
    body = json.loads(recorded[0].content)
    assert "image message" in body["text"]["body"]
