"""Parser and deterministic validators driven strictly by knowledge/hours.md.

No business hours, slot length, buffer, minimum notice, or holidays are hardcoded.
If any required field is missing from knowledge/hours.md, raises BookingRulesError.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

DEFAULT_HOURS_PATH = Path(__file__).resolve().parent.parent / "knowledge" / "hours.md"

_DAY_NAME_TO_IDX = {
    "monday": 0,
    "mon": 0,
    "tuesday": 1,
    "tue": 1,
    "wednesday": 2,
    "wed": 2,
    "thursday": 3,
    "thu": 3,
    "friday": 4,
    "fri": 4,
    "saturday": 5,
    "sat": 5,
    "sunday": 6,
    "sun": 6,
}

_MONTH_NAME_TO_NUM = {
    "jan": 1,
    "january": 1,
    "feb": 2,
    "february": 2,
    "mar": 3,
    "march": 3,
    "apr": 4,
    "april": 4,
    "may": 5,
    "jun": 6,
    "june": 6,
    "jul": 7,
    "july": 7,
    "aug": 8,
    "august": 8,
    "sep": 9,
    "sept": 9,
    "september": 9,
    "oct": 10,
    "october": 10,
    "nov": 11,
    "november": 11,
    "dec": 12,
    "december": 12,
}

_TIME_RANGE_RE = re.compile(
    r"(\d{1,2}(?::\d{2})?\s*(?:AM|PM))\s*[–—-]\s*(\d{1,2}(?::\d{2})?\s*(?:AM|PM))",
    re.IGNORECASE,
)
_KV_RE = re.compile(r"^[\-\*]\s*\*\*(.+?):?\*\*\s*:?\s*(.*)$")
_DURATION_RE = re.compile(r"(\d+)\s*(hours?|hrs?|hr|minutes?|mins?|min)\b", re.IGNORECASE)
_ISO_DATE_RE = re.compile(r"(\d{4})-(\d{2})-(\d{2})")
_FIXED_HOLIDAY_RE = re.compile(
    r"(\d{1,2})\s+(jan(?:uary)?|feb(?:ruary)?|mar(?:ch)?|apr(?:il)?|may|jun(?:e)?|jul(?:y)?|aug(?:ust)?|sep(?:t(?:ember)?)?|oct(?:ober)?|nov(?:ember)?|dec(?:ember)?)\b",
    re.IGNORECASE,
)
BOOKING_ID_RE = re.compile(r"\bLR\s*-\s*([A-Z0-9]{4,10})\b", re.IGNORECASE)


def extract_booking_id(text: str | None) -> str | None:
    """Extract and normalize a Booking ID ('LR-XXXXXX') from free text.

    Matches case-insensitively and allows optional spaces around the hyphen:
    e.g. 'LR-B7B8AD', 'lr-b7b8ad', 'LR- B7B8AD', 'LR - B7B8AD', 'lr -b7b8ad'.
    """
    if not text:
        return None
    match = BOOKING_ID_RE.search(text)
    if not match:
        return None
    return f"LR-{match.group(1).upper()}"


def normalize_booking_id(raw: str | None) -> str:
    """Normalize a Booking ID string (strip spaces, uppercase) to 'LR-XXXXXX'."""
    if not raw:
        return ""
    extracted = extract_booking_id(raw)
    if extracted is not None:
        return extracted
    return re.sub(r"\s+", "", raw).upper()


class BookingRulesError(RuntimeError):
    """Raised when knowledge/hours.md is missing required booking rules."""


@dataclass(frozen=True)
class BookingRules:
    """Structured booking rules parsed directly from knowledge/hours.md."""

    timezone: ZoneInfo
    weekly_hours: dict[int, tuple[time, time] | None]  # 0=Mon..6=Sun
    min_notice_minutes: int
    slot_minutes: int
    buffer_minutes: int
    fixed_holidays: dict[tuple[int, int], str]  # (month, day) -> name
    dated_holidays: dict[date, str]  # exact date -> name


def _parse_clock_12h(raw: str) -> time:
    cleaned = re.sub(r"\s+", " ", raw.strip().upper())
    for fmt in ("%I:%M %p", "%I %p"):
        try:
            return datetime.strptime(cleaned, fmt).time()
        except ValueError:
            continue
    raise BookingRulesError(f"Unparseable time in hours.md: {raw!r}")


def _parse_duration_minutes(raw: str) -> int | None:
    match = _DURATION_RE.search(raw)
    if not match:
        return None
    amount = int(match.group(1))
    unit = match.group(2).lower()
    if unit.startswith(("h",)):
        return amount * 60
    return amount


def _parse_timezone(raw: str) -> ZoneInfo:
    cleaned = raw.strip()
    if re.search(r"\b(IST|Asia/Kolkata|UTC\+0?5:?30)\b", cleaned, re.IGNORECASE):
        return ZoneInfo("Asia/Kolkata")
    try:
        return ZoneInfo(cleaned)
    except Exception as exc:
        raise BookingRulesError(f"Unsupported timezone in hours.md: {raw!r}") from exc


def _expand_day_label(label: str) -> list[int]:
    cleaned = label.strip().lower()
    range_match = re.match(r"([a-z]+)\s*[–—-]\s*([a-z]+)", cleaned)
    if range_match:
        start_name, end_name = range_match.group(1), range_match.group(2)
        if start_name in _DAY_NAME_TO_IDX and end_name in _DAY_NAME_TO_IDX:
            s_idx = _DAY_NAME_TO_IDX[start_name]
            e_idx = _DAY_NAME_TO_IDX[end_name]
            days = []
            cur = s_idx
            while True:
                days.append(cur)
                if cur == e_idx:
                    break
                cur = (cur + 1) % 7
            return days
    if cleaned in _DAY_NAME_TO_IDX:
        return [_DAY_NAME_TO_IDX[cleaned]]
    return []


def load_booking_rules(hours_path: Path | None = None) -> BookingRules:
    """Parse knowledge/hours.md into validated BookingRules."""
    path = hours_path or DEFAULT_HOURS_PATH
    if not path.is_file():
        raise BookingRulesError(f"Missing required hours file: {path}")

    text = path.read_text(encoding="utf-8")
    tz: ZoneInfo | None = None
    weekly_hours: dict[int, tuple[time, time] | None] = {}
    min_notice_minutes: int | None = None
    slot_minutes: int | None = None
    buffer_minutes: int | None = None
    fixed_holidays: dict[tuple[int, int], str] = {}
    dated_holidays: dict[date, str] = {}
    in_holidays = False

    for line in text.splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            in_holidays = False
            continue

        kv = _KV_RE.match(stripped)
        if kv:
            key = kv.group(1).strip().rstrip(":").lower()
            val = kv.group(2).strip()
            in_holidays = False

            if key == "timezone":
                tz = _parse_timezone(val)
            elif key == "minimum notice":
                min_notice_minutes = _parse_duration_minutes(val)
            elif key == "default slot length":
                slot_minutes = _parse_duration_minutes(val)
            elif key == "buffer between bookings":
                buffer_minutes = _parse_duration_minutes(val)
            elif key == "holidays":
                in_holidays = True
            else:
                day_indices = _expand_day_label(key)
                if day_indices:
                    if re.search(r"\bclosed\b", val, re.IGNORECASE):
                        for idx in day_indices:
                            weekly_hours[idx] = None
                    else:
                        tr = _TIME_RANGE_RE.search(val)
                        if not tr:
                            raise BookingRulesError(
                                f"Unparseable hours for {key!r}: {val!r}"
                            )
                        window = (
                            _parse_clock_12h(tr.group(1)),
                            _parse_clock_12h(tr.group(2)),
                        )
                        for idx in day_indices:
                            weekly_hours[idx] = window
            continue

        if in_holidays and stripped.startswith(("-", "*")):
            entry = stripped.lstrip("-* ").strip()
            name = entry.split(":", 1)[0].strip() if ":" in entry else entry
            iso_match = _ISO_DATE_RE.search(entry)
            if iso_match:
                h_date = date(
                    int(iso_match.group(1)),
                    int(iso_match.group(2)),
                    int(iso_match.group(3)),
                )
                dated_holidays[h_date] = name
                continue
            fixed_match = _FIXED_HOLIDAY_RE.search(entry)
            if fixed_match:
                day_num = int(fixed_match.group(1))
                month_num = _MONTH_NAME_TO_NUM[fixed_match.group(2).lower()]
                fixed_holidays[(month_num, day_num)] = name

    missing: list[str] = []
    if tz is None:
        missing.append("Timezone")
    if len(weekly_hours) < 7:
        missing.append("Weekly business hours (all 7 days)")
    if min_notice_minutes is None:
        missing.append("Minimum notice")
    if slot_minutes is None or slot_minutes <= 0:
        missing.append("Default slot length")
    if buffer_minutes is None or buffer_minutes < 0:
        missing.append("Buffer between bookings")

    if missing:
        raise BookingRulesError(
            "Missing required rules in knowledge/hours.md: " + ", ".join(missing)
        )

    return BookingRules(
        timezone=tz,  # type: ignore[arg-type]
        weekly_hours=weekly_hours,
        min_notice_minutes=min_notice_minutes,  # type: ignore[arg-type]
        slot_minutes=slot_minutes,  # type: ignore[arg-type]
        buffer_minutes=buffer_minutes,  # type: ignore[arg-type]
        fixed_holidays=fixed_holidays,
        dated_holidays=dated_holidays,
    )


def get_holiday_name(d: date, rules: BookingRules) -> str | None:
    if d in rules.dated_holidays:
        return rules.dated_holidays[d]
    return rules.fixed_holidays.get((d.month, d.day))


def check_date_validity(
    d: date, rules: BookingRules, now_dt: datetime
) -> tuple[bool, str | None]:
    """Validate whether a calendar date can accept bookings."""
    local_now = now_dt.astimezone(rules.timezone)
    if d < local_now.date():
        return False, "That date is in the past. Please choose today or a future date."

    holiday = get_holiday_name(d, rules)
    if holiday:
        return False, f"We're closed on {d.strftime('%d %b %Y')} for {holiday}."

    window = rules.weekly_hours.get(d.weekday())
    if window is None:
        return False, f"We're closed on {d.strftime('%A')}s."

    return True, None


def check_slot_validity(
    start_dt: datetime, rules: BookingRules, now_dt: datetime
) -> tuple[bool, str | None]:
    """Validate a candidate appointment start datetime against hours.md rules."""
    local_start = start_dt.astimezone(rules.timezone)
    local_now = now_dt.astimezone(rules.timezone)
    local_end = local_start + timedelta(minutes=rules.slot_minutes)

    ok_date, reason = check_date_validity(local_start.date(), rules, local_now)
    if not ok_date:
        return False, reason

    open_t, close_t = rules.weekly_hours[local_start.weekday()]  # type: ignore[misc]
    open_dt = datetime.combine(local_start.date(), open_t, tzinfo=rules.timezone)
    close_dt = datetime.combine(local_start.date(), close_t, tzinfo=rules.timezone)

    if local_start < open_dt or local_end > close_dt:
        return (
            False,
            f"On {local_start.strftime('%A')}s we're open "
            f"{open_t.strftime('%I:%M %p').lstrip('0')} – "
            f"{close_t.strftime('%I:%M %p').lstrip('0')} IST "
            f"(slots are {rules.slot_minutes} minutes).",
        )

    min_allowed = local_now + timedelta(minutes=rules.min_notice_minutes)
    if local_start < min_allowed:
        hours_note = (
            f"{rules.min_notice_minutes // 60} hours"
            if rules.min_notice_minutes % 60 == 0
            else f"{rules.min_notice_minutes} minutes"
        )
        return (
            False,
            f"Please book at least {hours_note} in advance (IST).",
        )

    return True, None


def generate_candidate_slots(
    d: date, rules: BookingRules, now_dt: datetime
) -> list[datetime]:
    """Return all rule-valid start datetimes for a given date."""
    ok_date, _ = check_date_validity(d, rules, now_dt)
    if not ok_date:
        return []

    open_t, close_t = rules.weekly_hours[d.weekday()]  # type: ignore[misc]
    cur = datetime.combine(d, open_t, tzinfo=rules.timezone)
    close_dt = datetime.combine(d, close_t, tzinfo=rules.timezone)
    step = timedelta(minutes=rules.slot_minutes)

    candidates: list[datetime] = []
    while cur + step <= close_dt:
        ok, _ = check_slot_validity(cur, rules, now_dt)
        if ok:
            candidates.append(cur)
        cur += step
    return candidates


def validate_phone(raw: str) -> str | None:
    """Validate and normalize a phone number to E.164 format.

    Accepts Indian 10-digit mobile numbers (prefixes +91), 91XXXXXXXXXX,
    0XXXXXXXXXX, or international +XXXXXXXX... (8–15 digits).
    """
    if not raw:
        return None
    cleaned = re.sub(r"[\s\-\(\)\.]", "", raw.strip())
    if not cleaned:
        return None

    if cleaned.startswith("+"):
        digits = cleaned[1:]
        if digits.isdigit() and 8 <= len(digits) <= 15 and not digits.startswith("0"):
            return f"+{digits}"
        return None

    if not cleaned.isdigit():
        return None

    if len(cleaned) == 10 and cleaned[0] in "6789":
        return f"+91{cleaned}"
    if len(cleaned) == 11 and cleaned.startswith("0") and cleaned[1] in "6789":
        return f"+91{cleaned[1:]}"
    if len(cleaned) == 12 and cleaned.startswith("91") and cleaned[2] in "6789":
        return f"+{cleaned}"
    if 10 <= len(cleaned) <= 15 and not cleaned.startswith("0"):
        return f"+{cleaned}"
    return None


def parse_date_input(raw: str, today: date) -> date | None:
    """Parse common customer date expressions in English and Hinglish."""
    text = raw.strip().lower()
    if not text:
        return None

    if re.search(r"\b(day\s+after\s+tomorrow|parso)\b", text):
        return today + timedelta(days=2)
    if re.search(r"\b(tomorrow|kal)\b", text):
        return today + timedelta(days=1)
    if re.search(r"\b(today|aaj)\b", text):
        return today

    iso = re.search(r"\b(\d{4})-(\d{2})-(\d{2})\b", text)
    if iso:
        try:
            return date(int(iso.group(1)), int(iso.group(2)), int(iso.group(3)))
        except ValueError:
            return None

    dmy_slash = re.search(r"\b(\d{1,2})[\/\-](\d{1,2})[\/\-](\d{4})\b", text)
    if dmy_slash:
        try:
            return date(
                int(dmy_slash.group(3)),
                int(dmy_slash.group(2)),
                int(dmy_slash.group(1)),
            )
        except ValueError:
            return None

    # "28 Dec 2026" or "28 December"
    dm_match = re.search(
        r"\b(\d{1,2})(?:st|nd|rd|th)?\s+"
        r"(jan(?:uary)?|feb(?:ruary)?|mar(?:ch)?|apr(?:il)?|may|jun(?:e)?|"
        r"jul(?:y)?|aug(?:ust)?|sep(?:t(?:ember)?)?|oct(?:ober)?|nov(?:ember)?|dec(?:ember)?)"
        r"(?:,?\s+(\d{4}))?\b",
        text,
    )
    if dm_match:
        day_num = int(dm_match.group(1))
        month_num = _MONTH_NAME_TO_NUM[dm_match.group(2)]
        year_num = int(dm_match.group(3)) if dm_match.group(3) else today.year
        try:
            parsed = date(year_num, month_num, day_num)
        except ValueError:
            return None
        if not dm_match.group(3) and parsed < today:
            try:
                parsed = date(today.year + 1, month_num, day_num)
            except ValueError:
                return None
        return parsed

    # "Dec 28, 2026" or "December 28"
    md_match = re.search(
        r"\b(jan(?:uary)?|feb(?:ruary)?|mar(?:ch)?|apr(?:il)?|may|jun(?:e)?|"
        r"jul(?:y)?|aug(?:ust)?|sep(?:t(?:ember)?)?|oct(?:ober)?|nov(?:ember)?|dec(?:ember)?)"
        r"\s+(\d{1,2})(?:st|nd|rd|th)?(?:,?\s+(\d{4}))?\b",
        text,
    )
    if md_match:
        month_num = _MONTH_NAME_TO_NUM[md_match.group(1)]
        day_num = int(md_match.group(2))
        year_num = int(md_match.group(3)) if md_match.group(3) else today.year
        try:
            parsed = date(year_num, month_num, day_num)
        except ValueError:
            return None
        if not md_match.group(3) and parsed < today:
            try:
                parsed = date(today.year + 1, month_num, day_num)
            except ValueError:
                return None
        return parsed

    # Weekday names ("monday", "next tuesday", "sat")
    wd_match = re.search(
        r"\b(?:(next)\s+)?(monday|mon|tuesday|tue|wednesday|wed|thursday|thu|friday|fri|saturday|sat|sunday|sun)\b",
        text,
    )
    if wd_match:
        target_wd = _DAY_NAME_TO_IDX[wd_match.group(2)]
        days_ahead = (target_wd - today.weekday()) % 7
        if days_ahead == 0 and wd_match.group(1):
            days_ahead = 7
        elif days_ahead == 0:
            return today
        return today + timedelta(days=days_ahead)

    return None


def parse_time_input(raw: str) -> time | None:
    """Parse explicit 12-hour (AM/PM) or 24-hour (HH:MM) clock times.

    Ambiguous bare numbers like '4' return None so the bot asks AM/PM rather
    than guessing.
    """
    text = raw.strip().lower()
    if not text:
        return None

    m12 = re.search(r"\b(\d{1,2})(?:[:.](\d{2}))?\s*(am|pm|a\.m\.|p\.m\.)\b", text)
    if m12:
        hour = int(m12.group(1))
        minute = int(m12.group(2) or "0")
        meridiem = m12.group(3).replace(".", "")
        if not (1 <= hour <= 12 and 0 <= minute <= 59):
            return None
        if meridiem == "am":
            hour = 0 if hour == 12 else hour
        else:
            hour = 12 if hour == 12 else hour + 12
        return time(hour, minute)

    m24 = re.search(r"\b([01]?\d|2[0-3]):([0-5]\d)\b", text)
    if m24:
        return time(int(m24.group(1)), int(m24.group(2)))

    return None
