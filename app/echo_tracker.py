"""Tracks outbound bot message IDs so webhook echoes distinguish bot vs. staff."""

from __future__ import annotations

import time
from collections import OrderedDict


class OutboundEchoTracker:
    """Bounded TTL cache of (platform, message_id) sent by this bot."""

    def __init__(self, max_entries: int = 10_000, ttl_seconds: int = 86_400) -> None:
        self._max_entries = max_entries
        self._ttl_seconds = ttl_seconds
        self._sent: OrderedDict[tuple[str, str], float] = OrderedDict()

    def record(self, platform: str, message_id: str | None) -> None:
        if not message_id:
            return
        now = time.monotonic()
        self._evict_expired(now)
        key = (platform, message_id.strip())
        self._sent[key] = now
        self._sent.move_to_end(key)
        while len(self._sent) > self._max_entries:
            self._sent.popitem(last=False)

    def is_bot_echo(self, platform: str, message_id: str) -> bool:
        now = time.monotonic()
        self._evict_expired(now)
        return (platform, message_id.strip()) in self._sent

    def _evict_expired(self, now: float) -> None:
        cutoff = now - self._ttl_seconds
        while self._sent:
            oldest_key, oldest_ts = next(iter(self._sent.items()))
            if oldest_ts < cutoff:
                self._sent.pop(oldest_key)
            else:
                break
