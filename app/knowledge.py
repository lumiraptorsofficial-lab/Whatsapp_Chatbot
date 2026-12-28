"""Knowledge base loader with dynamic IST offer expiration filtering.

Reads all knowledge/*.md files dynamically (no hardcoded filename list).
For offer sections containing a "Valid until:" timestamp (case-insensitive),
parses the expiry in IST (Asia/Kolkata) and excludes expired or unparseable
sections so expired offers are never passed to the LLM.
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

logger = logging.getLogger(__name__)

IST = ZoneInfo("Asia/Kolkata")
DEFAULT_KNOWLEDGE_DIR = Path(__file__).resolve().parent.parent / "knowledge"

_VALID_UNTIL_RE = re.compile(
    r"(?im)^[\s\-*]*\*?\*?valid\s+until\*?\*?\s*:\s*\*?\*?\s*(.+?)\s*$"
)
_TZ_SUFFIX_RE = re.compile(r"\s*\(?\s*(?:IST|UTC\+0?5:?30)\s*\)?\s*$", re.IGNORECASE)

_DATETIME_FORMATS = (
    "%d %b %Y, %I:%M %p",
    "%d %B %Y, %I:%M %p",
    "%d %b %Y %I:%M %p",
    "%d %B %Y %I:%M %p",
    "%d %b %Y, %H:%M",
    "%d %B %Y, %H:%M",
    "%d %b %Y %H:%M",
    "%d %B %Y %H:%M",
    "%Y-%m-%d %H:%M",
    "%Y-%m-%d, %H:%M",
    "%Y-%m-%d %I:%M %p",
    "%Y-%m-%d, %I:%M %p",
    "%Y-%m-%d",
    "%d %b %Y",
    "%d %B %Y",
)


@dataclass(frozen=True)
class KnowledgeSnapshot:
    """Compiled, IST-filtered knowledge base ready for prompting."""

    context_text: str
    loaded_files: tuple[str, ...]
    has_pricing_file: bool
    active_offers_count: int
    expired_offers_count: int


def parse_ist_valid_until(raw_value: str) -> datetime | None:
    """Parse a 'Valid until' timestamp string into an IST-aware datetime.

    If only a date is supplied (no clock time), treats it as end-of-day
    (23:59:59 IST) on that date. Returns None if parsing fails.
    """
    cleaned = raw_value.strip().strip("*").strip()
    cleaned = _TZ_SUFFIX_RE.sub("", cleaned).strip()
    cleaned = re.sub(r"\s+", " ", cleaned)

    for fmt in _DATETIME_FORMATS:
        try:
            dt = datetime.strptime(cleaned, fmt)
        except ValueError:
            continue
        if "%H" not in fmt and "%I" not in fmt:
            dt = dt.replace(hour=23, minute=59, second=59)
        elif "%S" not in fmt:
            dt = dt.replace(second=59)
        return dt.replace(tzinfo=IST)

    # ISO-8601 fallback (e.g., 2026-12-27T23:59:00+05:30)
    try:
        iso_dt = datetime.fromisoformat(raw_value.strip().strip("*").strip())
        if iso_dt.tzinfo is None:
            return iso_dt.replace(tzinfo=IST)
        return iso_dt.astimezone(IST)
    except ValueError:
        return None


def filter_expired_sections(
    markdown_text: str,
    now_ist: datetime,
    source_name: str,
) -> tuple[str, int, int]:
    """Filter out markdown '## ' sections whose 'Valid until' has passed in IST.

    Returns (filtered_markdown, active_timed_count, expired_timed_count).
    Unparseable 'Valid until' sections are dropped (fail-closed) so potentially
    expired offers are never advertised.
    """
    parts = re.split(r"(?m)(?=^##\s+)", markdown_text)
    kept_parts: list[str] = []
    active_count = 0
    expired_count = 0

    for part in parts:
        stripped = part.strip()
        if not stripped:
            continue

        match = _VALID_UNTIL_RE.search(stripped)
        if not match:
            kept_parts.append(stripped)
            continue

        expiry_raw = match.group(1)
        expiry_dt = parse_ist_valid_until(expiry_raw)
        if expiry_dt is None:
            logger.warning(
                "Dropping section in %s due to unparseable 'Valid until': %r",
                source_name,
                expiry_raw,
            )
            expired_count += 1
            continue

        if now_ist <= expiry_dt:
            kept_parts.append(stripped)
            active_count += 1
        else:
            logger.info(
                "Filtered expired offer in %s (valid until %s IST)",
                source_name,
                expiry_dt.isoformat(),
            )
            expired_count += 1

    return "\n\n".join(kept_parts).strip(), active_count, expired_count


def load_knowledge(
    knowledge_dir: Path | None = None,
    now: datetime | None = None,
) -> KnowledgeSnapshot:
    """Load all *.md files from knowledge_dir with live IST offer filtering."""
    base_dir = knowledge_dir or DEFAULT_KNOWLEDGE_DIR
    now_ist = (now.astimezone(IST) if now and now.tzinfo else now.replace(tzinfo=IST)) if now else datetime.now(IST)

    if not base_dir.exists():
        logger.error("Knowledge directory does not exist: %s", base_dir)
        return KnowledgeSnapshot(
            context_text="",
            loaded_files=(),
            has_pricing_file=False,
            active_offers_count=0,
            expired_offers_count=0,
        )

    md_files = sorted(base_dir.glob("*.md"), key=lambda p: p.name.lower())
    has_pricing_file = any(p.name.lower() == "pricing.md" for p in md_files)

    sections: list[str] = []
    loaded_names: list[str] = []
    total_active = 0
    total_expired = 0

    for md_path in md_files:
        raw_text = md_path.read_text(encoding="utf-8")
        filtered_text, active, expired = filter_expired_sections(
            raw_text, now_ist=now_ist, source_name=md_path.name
        )
        total_active += active
        total_expired += expired
        loaded_names.append(md_path.name)

        if md_path.name.lower() == "offers.md" and active == 0:
            sections.append(
                f"### File: {md_path.name}\n"
                "(No active offers are currently available. Do not mention any past or expired offers.)"
            )
        elif filtered_text:
            sections.append(f"### File: {md_path.name}\n{filtered_text}")

    return KnowledgeSnapshot(
        context_text="\n\n---\n\n".join(sections),
        loaded_files=tuple(loaded_names),
        has_pricing_file=has_pricing_file,
        active_offers_count=total_active,
        expired_offers_count=total_expired,
    )
