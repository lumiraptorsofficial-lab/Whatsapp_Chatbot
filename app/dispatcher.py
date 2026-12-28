"""Idempotent message deduplication and per-chat ordered async dispatching."""

from __future__ import annotations

import asyncio
import logging
import time
from collections import OrderedDict
from collections.abc import Awaitable, Callable

from app.webhooks import IncomingEvent

logger = logging.getLogger(__name__)

EventHandler = Callable[[IncomingEvent], Awaitable[None]]


class MessageDeduplicator:
    """Bounded TTL cache with optional DB persistence for duplicate rejection."""

    def __init__(
        self,
        max_entries: int = 10_000,
        ttl_seconds: int = 86_400,
        db_checker: Callable[[str, str], bool] | None = None,
    ) -> None:
        self._max_entries = max_entries
        self._ttl_seconds = ttl_seconds
        self._db_checker = db_checker
        self._seen: OrderedDict[tuple[str, str], float] = OrderedDict()

    def is_duplicate_or_record(self, platform: str, message_id: str) -> bool:
        """Return True if already seen within TTL or DB; otherwise record and return False."""
        now = time.monotonic()
        self._evict_expired(now)

        key = (platform, message_id)
        if key in self._seen:
            self._seen.move_to_end(key)
            return True

        if self._db_checker is not None and self._db_checker(platform, message_id):
            self._seen[key] = now
            return True

        self._seen[key] = now
        while len(self._seen) > self._max_entries:
            self._seen.popitem(last=False)
        return False

    def _evict_expired(self, now: float) -> None:
        cutoff = now - self._ttl_seconds
        while self._seen:
            oldest_key, oldest_ts = next(iter(self._seen.items()))
            if oldest_ts < cutoff:
                self._seen.pop(oldest_key)
            else:
                break


class ChatDispatcher:
    """Processes events strictly in FIFO order per (platform, chat_id).

    Different chats execute concurrently without blocking each other.
    Idle worker tasks clean themselves up automatically once their queue drains.
    """

    def __init__(
        self,
        handler: EventHandler,
        deduplicator: MessageDeduplicator,
    ) -> None:
        self._handler = handler
        self._deduplicator = deduplicator
        self._queues: dict[tuple[str, str], asyncio.Queue[IncomingEvent]] = {}
        self._workers: dict[tuple[str, str], asyncio.Task[None]] = {}

    def enqueue(self, event: IncomingEvent) -> bool:
        """Deduplicate and enqueue event without blocking the HTTP response.

        Returns True if accepted for processing, False if ignored as duplicate.
        """
        if self._deduplicator.is_duplicate_or_record(event.platform, event.message_id):
            logger.info(
                "Ignored duplicate message platform=%s message_id=%s",
                event.platform,
                event.message_id,
            )
            return False

        chat_key = (event.platform, event.chat_id)
        queue = self._queues.get(chat_key)
        if queue is None:
            queue = asyncio.Queue()
            self._queues[chat_key] = queue

        queue.put_nowait(event)

        worker = self._workers.get(chat_key)
        if worker is None or worker.done():
            self._workers[chat_key] = asyncio.create_task(
                self._drain_chat(chat_key, queue)
            )
        return True

    async def _drain_chat(
        self,
        chat_key: tuple[str, str],
        queue: asyncio.Queue[IncomingEvent],
    ) -> None:
        while True:
            try:
                event = queue.get_nowait()
            except asyncio.QueueEmpty:
                # Re-check and clean up only when truly empty in this loop tick.
                if self._queues.get(chat_key) is queue:
                    self._queues.pop(chat_key, None)
                    self._workers.pop(chat_key, None)
                break

            try:
                await self._handler(event)
            except Exception:
                logger.exception(
                    "Unhandled error while processing platform=%s chat_id=%s message_id=%s",
                    event.platform,
                    event.chat_id,
                    event.message_id,
                )
            finally:
                queue.task_done()

    async def wait_idle(self) -> None:
        """Wait until all currently queued chat workers complete."""
        while self._workers:
            tasks = list(self._workers.values())
            await asyncio.gather(*tasks, return_exceptions=True)
