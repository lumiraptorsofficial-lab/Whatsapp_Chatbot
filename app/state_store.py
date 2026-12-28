"""Conversation state store backed by memory and optional SQLAlchemy DB.

Supports:
- First-reply disclosure tracking
- Pause / resume (manual team command + auto-resume after HANDOVER_AUTO_RESUME_HOURS)
  * 'handover' and 'staff_reply' auto-resume after the configured timeout.
  * 'abuse' stays paused until a team /resume command.
- Pending booking flow state
- Short rolling conversation history
- Telegram alert callback hook (with log fallback)
"""

from __future__ import annotations

import asyncio
import json
import logging
from collections import deque
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import TYPE_CHECKING, Any, Literal

from sqlalchemy import select

if TYPE_CHECKING:
    from app.db import Database

logger = logging.getLogger(__name__)

ChatKey = tuple[str, str]
Role = Literal["user", "assistant"]
AlertCallback = Callable[[str, str, str, str, bool], Awaitable[None]]

_AUTO_RESUME_REASONS = frozenset({"handover", "staff_reply"})


@dataclass
class ChatSession:
    first_reply_sent: bool = False
    paused: bool = False
    pause_reason: str | None = None
    paused_at: datetime | None = None
    unanswered_count: int = 0
    pending_booking: dict[str, Any] | None = None
    history: deque[tuple[Role, str]] = field(default_factory=lambda: deque(maxlen=12))


class ConversationStateStore:
    """Tracks per-chat session flags, handover pause/auto-resume, and bounded history."""

    def __init__(
        self,
        max_history_messages: int = 12,
        db: Database | None = None,
        auto_resume_hours: float = 12.0,
        clock: Callable[[], datetime] | None = None,
        alert_callback: AlertCallback | None = None,
    ) -> None:
        self._max_history = max_history_messages
        self._db = db
        self._auto_resume_hours = auto_resume_hours
        self._clock = clock or (lambda: datetime.now(timezone.utc))
        self._alert_callback = alert_callback
        self._sessions: dict[ChatKey, ChatSession] = {}

    def _now_utc(self) -> datetime:
        dt = self._clock()
        return dt.astimezone(timezone.utc) if dt.tzinfo else dt.replace(tzinfo=timezone.utc)

    def _load_from_db(self, platform: str, chat_id: str) -> ChatSession | None:
        if self._db is None:
            return None
        from app.models import ChatSessionRecord

        try:
            with self._db.session() as sess:
                rec = sess.execute(
                    select(ChatSessionRecord).where(
                        ChatSessionRecord.platform == platform,
                        ChatSessionRecord.chat_id == chat_id,
                    )
                ).scalar_one_or_none()
                if rec is None:
                    return None
                pending = (
                    json.loads(rec.pending_booking_json)
                    if rec.pending_booking_json
                    else None
                )
                paused_at = rec.paused_at
                if paused_at is not None and paused_at.tzinfo is None:
                    paused_at = paused_at.replace(tzinfo=timezone.utc)
                return ChatSession(
                    first_reply_sent=rec.first_reply_sent,
                    paused=rec.paused,
                    pause_reason=rec.pause_reason,
                    paused_at=paused_at,
                    pending_booking=pending,
                    history=deque(maxlen=self._max_history),
                )
        except Exception as exc:
            logger.error("Failed to load chat session from DB error=%s", type(exc).__name__)
            return None

    def _persist_to_db(self, platform: str, chat_id: str, session: ChatSession) -> None:
        if self._db is None:
            return
        from app.models import ChatSessionRecord

        try:
            with self._db.session() as sess:
                rec = sess.execute(
                    select(ChatSessionRecord).where(
                        ChatSessionRecord.platform == platform,
                        ChatSessionRecord.chat_id == chat_id,
                    )
                ).scalar_one_or_none()
                pending_json = (
                    json.dumps(session.pending_booking)
                    if session.pending_booking is not None
                    else None
                )
                if rec is None:
                    rec = ChatSessionRecord(
                        platform=platform,
                        chat_id=chat_id,
                        first_reply_sent=session.first_reply_sent,
                        paused=session.paused,
                        pause_reason=session.pause_reason,
                        paused_at=session.paused_at if session.paused else None,
                        pending_booking_json=pending_json,
                        last_customer_msg_at=self._now_utc(),
                    )
                    sess.add(rec)
                else:
                    rec.first_reply_sent = session.first_reply_sent
                    rec.paused = session.paused
                    rec.pause_reason = session.pause_reason
                    rec.paused_at = session.paused_at if session.paused else None
                    rec.pending_booking_json = pending_json
                    rec.last_customer_msg_at = self._now_utc()
        except Exception as exc:
            logger.error("Failed to persist chat session to DB error=%s", type(exc).__name__)

    def _get(self, platform: str, chat_id: str) -> ChatSession:
        key = (platform, chat_id)
        session = self._sessions.get(key)
        if session is None:
            session = self._load_from_db(platform, chat_id) or ChatSession(
                history=deque(maxlen=self._max_history)
            )
            self._sessions[key] = session
        return session

    def _maybe_auto_resume(self, platform: str, chat_id: str, session: ChatSession) -> None:
        if not session.paused:
            return
        if session.pause_reason not in _AUTO_RESUME_REASONS:
            return
        if session.paused_at is None or self._auto_resume_hours <= 0:
            return
        resume_at = session.paused_at + timedelta(hours=self._auto_resume_hours)
        if self._now_utc() >= resume_at:
            logger.info(
                "Auto-resuming chat after %.2fh platform=%s chat_id=%s prev_reason=%s",
                self._auto_resume_hours,
                platform,
                chat_id,
                session.pause_reason,
            )
            session.paused = False
            session.pause_reason = None
            session.paused_at = None
            self._persist_to_db(platform, chat_id, session)

    def touch_customer_message(self, platform: str, chat_id: str) -> None:
        """Record latest inbound customer message timestamp for the 24h window."""
        session = self._get(platform, chat_id)
        self._persist_to_db(platform, chat_id, session)

    def has_sent_first_reply(self, platform: str, chat_id: str) -> bool:
        return self._get(platform, chat_id).first_reply_sent

    def mark_first_reply_sent(self, platform: str, chat_id: str) -> None:
        session = self._get(platform, chat_id)
        session.first_reply_sent = True
        self._persist_to_db(platform, chat_id, session)

    def is_paused(self, platform: str, chat_id: str) -> bool:
        """Chat pausing is disabled: clear any stale paused flag and always return False."""
        session = self._get(platform, chat_id)
        if session.paused:
            logger.info(
                "Clearing stale paused state platform=%s chat_id=%s prev_reason=%s",
                platform,
                chat_id,
                session.pause_reason,
            )
            session.paused = False
            session.pause_reason = None
            session.paused_at = None
            self._persist_to_db(platform, chat_id, session)
        return False

    def pause_user(self, platform: str, chat_id: str, reason: str) -> None:
        """No-op: chat pausing is disabled on both WhatsApp and Instagram."""
        logger.info(
            "Skipping pause request (pausing disabled) platform=%s chat_id=%s reason=%s",
            platform,
            chat_id,
            reason,
        )

    def resume_user(self, platform: str, chat_id: str) -> bool:
        """Resume a paused chat immediately. Returns True if it was previously paused."""
        session = self._get(platform, chat_id)
        was_paused = session.paused
        session.paused = False
        session.pause_reason = None
        session.paused_at = None
        self._persist_to_db(platform, chat_id, session)
        logger.info(
            "Resumed chat platform=%s chat_id=%s was_paused=%s",
            platform,
            chat_id,
            was_paused,
        )
        return was_paused

    def list_paused(self) -> list[dict[str, Any]]:
        """Chat pausing is disabled; always returns an empty list."""
        return []

    def get_unanswered_count(self, platform: str, chat_id: str) -> int:
        return self._get(platform, chat_id).unanswered_count

    def increment_unanswered_count(self, platform: str, chat_id: str) -> int:
        session = self._get(platform, chat_id)
        session.unanswered_count += 1
        return session.unanswered_count

    def reset_unanswered_count(self, platform: str, chat_id: str) -> None:
        session = self._get(platform, chat_id)
        session.unanswered_count = 0

    def get_pending_booking(self, platform: str, chat_id: str) -> dict[str, Any] | None:
        pending = self._get(platform, chat_id).pending_booking
        return dict(pending) if pending is not None else None

    def set_pending_booking(
        self, platform: str, chat_id: str, state: dict[str, Any] | None
    ) -> None:
        session = self._get(platform, chat_id)
        session.pending_booking = dict(state) if state is not None else None
        self._persist_to_db(platform, chat_id, session)

    def get_history(self, platform: str, chat_id: str) -> list[tuple[Role, str]]:
        return list(self._get(platform, chat_id).history)

    def append_turn(
        self, platform: str, chat_id: str, user_text: str, assistant_text: str
    ) -> None:
        session = self._get(platform, chat_id)
        session.history.append(("user", user_text))
        session.history.append(("assistant", assistant_text))

    def emit_alert(
        self,
        platform: str,
        chat_id: str,
        category: str,
        detail: str,
        include_resume_hint: bool = False,
    ) -> None:
        """Log alert and dispatch asynchronously to Telegram callback if configured."""
        logger.warning(
            "ALERT_HOOK category=%s platform=%s chat_id=%s detail=%s",
            category,
            platform,
            chat_id,
            detail[:200],
        )
        if self._alert_callback is None:
            return
        try:
            loop = asyncio.get_running_loop()
            loop.create_task(
                self._alert_callback(
                    category, platform, chat_id, detail, include_resume_hint
                )
            )
        except RuntimeError:
            pass

    async def emit_alert_async(
        self,
        platform: str,
        chat_id: str,
        category: str,
        detail: str,
        include_resume_hint: bool = False,
    ) -> None:
        """Log alert and await Telegram callback directly."""
        logger.warning(
            "ALERT_HOOK category=%s platform=%s chat_id=%s detail=%s",
            category,
            platform,
            chat_id,
            detail[:200],
        )
        if self._alert_callback is not None:
            await self._alert_callback(
                category, platform, chat_id, detail, include_resume_hint
            )
