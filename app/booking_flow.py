"""Deterministic multi-turn booking/view/reschedule/cancel flow (Milestone 3).

Asks strictly ONE question at a time in English or Hinglish. All date/time/phone/
holiday/notice/buffer/ownership checks and Calendar writes execute in Python code.
"""

from __future__ import annotations

import logging
import re
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import date, time
from typing import Any, Literal

from app.booking_rules import (
    BookingRulesError,
    extract_booking_id,
    parse_date_input,
    parse_time_input,
    validate_phone,
)
from app.booking_service import (
    BookingRecord,
    BookingService,
    format_slot,
    format_time_short,
)
from app.calendar_client import CalendarAPIError
from app.guardrails import (
    BOOK_CONFIRM_BUTTONS,
    BOOK_NO_ID,
    BOOK_YES_ID,
    EXIT_BOOKING_ID,
    LanguageCode,
    build_instagram_service_names_prompt,
)

logger = logging.getLogger(__name__)

BookingAction = Literal[
    "book", "view", "reschedule", "cancel", "wa_consent", "awaiting_booking_confirmation"
]
WhatsAppConsentCallback = Callable[[str, bool], Awaitable[None]]

_EXIT_FLOW_RE = re.compile(
    r"^\s*(?:exit|stop|quit|abort|never\s*mind|nevermind|chhodo|rehne\s*do|"
    r"cancel(?:\s+(?:this|the|my|an))?(?:\s+ongoing)?(?:\s+(?:booking|process|flow|appointment))?|"
    r"booking\s+cancel\s+karo)\s*[.!]?\s*$",
    re.IGNORECASE,
)
_SERVICE_NUMBER_RE = re.compile(r"^\s*(\d{1,2})\s*[.)]?\s*$")
_YES_RE = re.compile(
    r"^\s*(?:yes|y|yeah|yep|confirm|confirmed|ok|okay|haan|han|haan\s+ji|bilkul|kar\s*do|kardo)\s*[.!]?\s*$",
    re.IGNORECASE,
)
_NO_RE = re.compile(
    r"^\s*(?:no|n|nope|nah|no\s+thanks|no\s+thank\s+you|not\s+now|maybe\s+later|"
    r"nothing\s+else|that'?s\s+all|i'?m\s+good|all\s+good|don'?t|do\s+not|keep|"
    r"nahi|nhi|nahin|abhi\s+nahi|abhi\s+nhi|nahi\s+shukriya|koi\s+baat\s+nahi|"
    r"mat\s+karo|rehne\s*do)\s*[.!]?\s*$",
    re.IGNORECASE,
)


def is_decline_message(text: str) -> bool:
    """Return True when the user politely declines booking or continuing."""
    return bool(_NO_RE.match(text or ""))


def build_decline_reply(lang: LanguageCode) -> str:
    """Short polite closing reply matching English or Hinglish."""
    if lang == "hinglish":
        return (
            "Koi baat nahi! Jab bhi aapko consultation book karni ho ya koi aur service "
            "explore karni ho, bas yahan message kar dijiyega. Have a great day!"
        )
    return (
        "No problem! Whenever you need to book a consultation or explore any of our "
        "other services, just message us here. Have a great day!"
    )

_VIEW_RE = re.compile(
    r"\b(?:my\s+bookings?|view\s+(?:my\s+)?bookings?|show\s+(?:my\s+)?bookings?|"
    r"check\s+(?:my\s+)?bookings?|booking\s+status|status\s+of\s+(?:my\s+)?booking|"
    r"upcoming\s+bookings?|my\s+appointments?|"
    r"meri\s+booking|mere\s+bookings?|booking\s+dikhao|appointment\s+dikhao)\b",
    re.IGNORECASE,
)
_RESCHEDULE_RE = re.compile(
    r"\b(?:reschedule|postpone|move\s+(?:my\s+)?(?:booking|appointment|slot)|"
    r"change\s+(?:my\s+)?(?:booking|appointment|slot|date|time)|"
    r"booking\s+(?:change|shift)\s+kar|time\s+change\s+kar)\b",
    re.IGNORECASE,
)
_CANCEL_RE = re.compile(
    r"\b(?:cancel\s+(?:my\s+)?(?:booking|appointment|slot|call|meeting)|"
    r"booking\s+cancel|appointment\s+cancel)\b",
    re.IGNORECASE,
)
_AFFIRMATIVE_RE = re.compile(
    r"^\s*(?:yes|y|yeah|yep|yup|sure|ok|okay|please|pls|yes\s+please|go\s+ahead|"
    r"haan|han|haan\s+ji|bilkul|zaroor|book|book\s+now)\s*[.!]?\s*$",
    re.IGNORECASE,
)
_BOOK_PROMPT_RE = re.compile(
    r"(?:would\s+you\s+like.*(?:book|schedule)|want\s+(?:me\s+)?to\s+book|"
    r"shall\s+i\s+book|book\s+a\s+(?:consultation|slot|call)|"
    r"slot\s+book\s+kar\s+doon|consultation\s+book\s+kar)",
    re.IGNORECASE,
)


def is_booking_offer_prompt(reply_text: str) -> bool:
    """Return True if an assistant reply asks whether the user wants to book."""
    return bool(_BOOK_PROMPT_RE.search(reply_text or ""))


_BOOK_RE = re.compile(
    r"(?:^\s*(?:book|book\s+now|consultancy|consultation)\s*[.!]?\s*$|"
    r"\b(?:book\s+(?:a|an|my)?\s*(?:call|slot|appointment|meeting|consultation|session|"
    r"website|portfolio|video|content|research|graphic|ai|automation|outreach|strategy|service)|"
    r"schedule\s+(?:a|an)?\s*(?:call|appointment|meeting|consultation)|"
    r"make\s+(?:a|an)?\s*(?:booking|appointment)|"
    r"i\s+want\s+to\s+book|book\s+karna|booking\s+karna|appointment\s+book|"
    r"slot\s+book|call\s+book)\b)",
    re.IGNORECASE,
)

_KNOWN_SERVICES = (
    "Website Development",
    "Video Editing",
    "Portfolio Website",
    "Content Marketing",
    "Research",
    "Graphic Designing",
    "AI Automation",
    "Outreach",
    "Strategy & planning",
    "Operations & process",
    "Financial planning & cost advisory",
    "Market expansion & brand",
)

_SERVICE_ALIASES = (
    ("portfolio", "Portfolio Website"),
    ("website", "Website Development"),
    ("web dev", "Website Development"),
    ("video", "Video Editing"),
    ("content", "Content Marketing"),
    ("research", "Research"),
    ("graphic", "Graphic Designing"),
    ("logo", "Graphic Designing"),
    ("ai automation", "AI Automation"),
    ("chatbot", "AI Automation"),
    ("automation", "AI Automation"),
    ("outreach", "Outreach"),
    ("strategy", "Strategy & planning"),
    ("operations", "Operations & process"),
    ("financial", "Financial planning & cost advisory"),
    ("market expansion", "Market expansion & brand"),
    ("consulting", "Strategy & planning"),
)

_PHONE_EXTRACT_RE = re.compile(r"(\+?\d[\d\s\-\(\)]{8,17}\d)")


@dataclass(frozen=True)
class FlowResponse:
    reply: str
    new_pending_state: dict[str, Any] | None
    intent: str
    needs_handover: bool = False
    is_sales_lead: bool = True
    error_category: str | None = None
    send_welcome_after: bool = False
    send_service_menu: bool = False
    send_exit_button: bool = False
    interactive_menu: dict[str, Any] | None = None
    reply_buttons: list[dict[str, str]] | None = None


_PERIOD_BACK_ID = "period_back"
_PERIOD_DEFS: tuple[tuple[str, str, str], ...] = (
    ("morning", "period_morning", "Morning"),
    ("afternoon", "period_afternoon", "Afternoon"),
    ("evening", "period_evening", "Evening"),
)
_PERIOD_LABELS: dict[str, str] = {key: label for key, _, label in _PERIOD_DEFS}
_PERIOD_ID_TO_KEY: dict[str, str] = {pid: key for key, pid, _ in _PERIOD_DEFS}
_PERIOD_TEXT_RE = re.compile(r"^\s*(morning|afternoon|evening)\s*$", re.IGNORECASE)
_BACK_RE = re.compile(r"^\s*back\s*$", re.IGNORECASE)


def _bucket_slots_by_period(
    slots: list[Any], tz: Any
) -> dict[str, list[Any]]:
    """Split sorted slots into Morning (<13:00), Afternoon (13:00-16:29), Evening (>=16:30)."""
    buckets: dict[str, list[Any]] = {"morning": [], "afternoon": [], "evening": []}
    for slot in slots:
        t = slot.astimezone(tz).time()
        if t < time(13, 0):
            buckets["morning"].append(slot)
        elif t < time(16, 30):
            buckets["afternoon"].append(slot)
        else:
            buckets["evening"].append(slot)
    return buckets


def _resolve_period_from_input(
    user_text: str, interactive_id: str | None
) -> str | None:
    if interactive_id and interactive_id in _PERIOD_ID_TO_KEY:
        return _PERIOD_ID_TO_KEY[interactive_id]
    m = _PERIOD_TEXT_RE.match(user_text or "")
    if m:
        return m.group(1).lower()
    return None


def _build_period_selection_response(
    lang: LanguageCode,
    state: dict[str, Any],
    target_d: date,
    buckets: dict[str, list[Any]],
    intro_text: str,
    is_sales_lead: bool = True,
) -> FlowResponse:
    """Build WhatsApp quick-reply buttons for non-empty time windows (max 3 buttons)."""
    state["expecting"] = "time_period"
    state.pop("period", None)
    state.pop("offered_slots", None)
    buttons: list[dict[str, str]] = [
        {"id": pid, "title": label}
        for key, pid, label in _PERIOD_DEFS
        if buckets.get(key)
    ]
    # Meta allows at most 3 reply buttons; attach Exit when <= 2 windows remain.
    if len(buttons) <= 2:
        buttons.append({"id": EXIT_BOOKING_ID, "title": "Exit"})
    return FlowResponse(
        reply=intro_text,
        new_pending_state=state,
        intent="booking",
        is_sales_lead=is_sales_lead,
        reply_buttons=buttons[:3],
    )


def _build_time_or_period_response(
    platform: str,
    lang: LanguageCode,
    state: dict[str, Any],
    target_d: date,
    available_slots: list[Any],
    tz: Any,
    intro_text: str,
    period_intro_text: str,
    is_sales_lead: bool = True,
    selected_period: str | None = None,
) -> FlowResponse:
    """Show exact slots directly when <= 9 fit with Exit; else two-step window -> slots."""
    if platform != "whatsapp":
        return _build_time_selection_response(
            platform,
            lang,
            state,
            target_d,
            available_slots,
            tz,
            intro_text,
            is_sales_lead=is_sales_lead,
        )

    if len(available_slots) <= 9 and selected_period is None:
        state.pop("period", None)
        return _build_time_selection_response(
            platform,
            lang,
            state,
            target_d,
            available_slots,
            tz,
            intro_text,
            is_sales_lead=is_sales_lead,
            include_back=False,
        )

    buckets = _bucket_slots_by_period(available_slots, tz)
    non_empty_keys = [key for key, _, _ in _PERIOD_DEFS if buckets[key]]

    if selected_period is not None:
        period_slots = buckets.get(selected_period, [])
        if period_slots:
            state["period"] = selected_period
            label = _PERIOD_LABELS[selected_period]
            return _build_time_selection_response(
                platform,
                lang,
                state,
                target_d,
                period_slots,
                tz,
                _msg(
                    lang,
                    f"Please select a {label.lower()} time slot on {target_d.strftime('%a, %d %b %Y')} (IST):",
                    f"{target_d.strftime('%a, %d %b %Y')} ke liye {label.lower()} time slot chunein (IST):",
                ),
                is_sales_lead=is_sales_lead,
                include_back=(len(non_empty_keys) > 1),
            )
        if len(available_slots) <= 9:
            state.pop("period", None)
            return _build_time_selection_response(
                platform,
                lang,
                state,
                target_d,
                available_slots,
                tz,
                intro_text,
                is_sales_lead=is_sales_lead,
                include_back=False,
            )

    if len(non_empty_keys) == 1:
        only_key = non_empty_keys[0]
        state["period"] = only_key
        return _build_time_selection_response(
            platform,
            lang,
            state,
            target_d,
            buckets[only_key],
            tz,
            intro_text,
            is_sales_lead=is_sales_lead,
            include_back=False,
        )

    return _build_period_selection_response(
        lang,
        state,
        target_d,
        buckets,
        period_intro_text,
        is_sales_lead=is_sales_lead,
    )


def _build_date_selection_response(
    platform: str,
    lang: LanguageCode,
    state: dict[str, Any],
    dates: list[date],
    intro_text: str,
    is_sales_lead: bool = True,
) -> FlowResponse:
    """Build WhatsApp Interactive List or Instagram numbered list for date selection."""
    state["expecting"] = "date"
    state["offered_dates"] = [d.isoformat() for d in dates]
    if not dates:
        return FlowResponse(
            reply=intro_text
            + " "
            + _msg(
                lang,
                "Sorry, there are no available dates right now. Please try again later.",
                "Maaf kijiye, abhi koi available date nahi hai. Please thodi der baad try karein.",
            ),
            new_pending_state=None,
            intent="booking",
            is_sales_lead=is_sales_lead,
            send_welcome_after=True,
        )

    if platform == "whatsapp":
        rows = [
            {"id": f"date_{d.isoformat()}", "title": d.strftime("%a, %d %b %Y")}
            for d in dates[:7]
        ]
        rows.append({"id": EXIT_BOOKING_ID, "title": "Exit Booking"})
        return FlowResponse(
            reply=intro_text,
            new_pending_state=state,
            intent="booking",
            is_sales_lead=is_sales_lead,
            interactive_menu={
                "button_text": "Select Date",
                "section_title": "Available Dates",
                "rows": rows,
            },
        )

    numbered = "\n".join(
        f"{idx}. {d.strftime('%a, %d %b %Y')}" for idx, d in enumerate(dates[:7], start=1)
    )
    return FlowResponse(
        reply=f"{intro_text}\n{numbered}",
        new_pending_state=state,
        intent="booking",
        is_sales_lead=is_sales_lead,
        send_exit_button=True,
    )


def _build_time_selection_response(
    platform: str,
    lang: LanguageCode,
    state: dict[str, Any],
    target_d: date,
    available_slots: list[Any],
    tz: Any,
    intro_text: str,
    is_sales_lead: bool = True,
    include_back: bool = False,
) -> FlowResponse:
    """Build WhatsApp Interactive List or Instagram numbered list for free time slots."""
    state["expecting"] = "time"
    state["offered_slots"] = [s.astimezone(tz).strftime("%H:%M") for s in available_slots]

    if platform == "whatsapp":
        nav_rows: list[dict[str, str]] = []
        if include_back:
            nav_rows.append({"id": _PERIOD_BACK_ID, "title": "Back"})
        nav_rows.append({"id": EXIT_BOOKING_ID, "title": "Exit Booking"})
        max_slot_rows = 10 - len(nav_rows)
        rows = [
            {
                "id": f"slot_{s.astimezone(tz).strftime('%H:%M')}",
                "title": format_time_short(s, tz),
            }
            for s in available_slots[:max_slot_rows]
        ]
        rows.extend(nav_rows)
        return FlowResponse(
            reply=intro_text,
            new_pending_state=state,
            intent="booking",
            is_sales_lead=is_sales_lead,
            interactive_menu={
                "button_text": "Select Time",
                "section_title": "Select Time Slot",
                "rows": rows,
            },
        )

    numbered = "\n".join(
        f"{idx}. {format_time_short(s, tz)}"
        for idx, s in enumerate(available_slots, start=1)
    )
    return FlowResponse(
        reply=f"{intro_text}\n{numbered}",
        new_pending_state=state,
        intent="booking",
        is_sales_lead=is_sales_lead,
        send_exit_button=True,
    )


def _resolve_date_from_input(
    user_text: str,
    today: date,
    interactive_id: str | None,
    offered_dates: list[str] | None,
) -> date | None:
    if interactive_id and interactive_id.startswith("date_"):
        try:
            return date.fromisoformat(interactive_id[len("date_") :])
        except ValueError:
            return None
    if offered_dates:
        num_match = _SERVICE_NUMBER_RE.match(user_text)
        if num_match:
            idx = int(num_match.group(1))
            if 1 <= idx <= len(offered_dates):
                try:
                    return date.fromisoformat(offered_dates[idx - 1])
                except ValueError:
                    return None
    return parse_date_input(user_text, today)


def _resolve_time_from_input(
    user_text: str,
    interactive_id: str | None,
    offered_slots: list[str] | None,
) -> time | None:
    if interactive_id and interactive_id.startswith("slot_"):
        try:
            return time.fromisoformat(interactive_id[len("slot_") :])
        except ValueError:
            return None
    if offered_slots:
        num_match = _SERVICE_NUMBER_RE.match(user_text)
        if num_match:
            idx = int(num_match.group(1))
            if 1 <= idx <= len(offered_slots):
                try:
                    return time.fromisoformat(offered_slots[idx - 1])
                except ValueError:
                    return None
    return parse_time_input(user_text)


def detect_booking_action(text: str) -> BookingAction | None:
    """Deterministically detect explicit book/view/reschedule/cancel intents.

    Check mutating intents before 'view' so phrases like 'reschedule my booking'
    or 'cancel my booking' aren't shadowed by 'my booking'. Uses the shared
    extract_booking_id helper so IDs with spaces/lowercase match reliably.
    """
    has_booking_id = extract_booking_id(text) is not None
    lower = text.lower()
    if _RESCHEDULE_RE.search(text) or (has_booking_id and "reschedule" in lower):
        return "reschedule"
    if _CANCEL_RE.search(text) or (has_booking_id and "cancel" in lower):
        return "cancel"
    if _BOOK_RE.search(text):
        return "book"
    if _VIEW_RE.search(text) or (has_booking_id and any(w in lower for w in ("status", "check", "view", "show"))):
        return "view"
    return None


def _extract_service(text: str, allow_number: bool = False) -> str | None:
    if allow_number:
        num_match = _SERVICE_NUMBER_RE.match(text)
        if num_match:
            idx = int(num_match.group(1))
            if 1 <= idx <= len(_KNOWN_SERVICES):
                return _KNOWN_SERVICES[idx - 1]
    lower = text.lower()
    for canonical in _KNOWN_SERVICES:
        if canonical.lower() in lower:
            return canonical
    for alias, canonical in _SERVICE_ALIASES:
        if alias in lower:
            return canonical
    return None


def _extract_phone_candidate(text: str) -> str | None:
    for m in _PHONE_EXTRACT_RE.finditer(text):
        normalized = validate_phone(m.group(1))
        if normalized:
            return normalized
    return None


def _format_day_times(slots: tuple[Any, ...] | list[Any], tz: Any) -> str:
    if not slots:
        return ""
    formatted = ", ".join(format_time_short(s, tz) for s in slots)
    return f" Available slots (IST): {formatted}."


def _fully_booked_reply(target_d: date, lang: LanguageCode) -> str:
    date_label = target_d.strftime("%d %b %Y")
    return _msg(
        lang,
        f"Sorry, all slots for {date_label} are already booked. "
        "Please choose another date and I'll show you the available times.",
        f"Maaf kijiye, {date_label} ke saare slots already booked hain. "
        "Please koi aur date choose karein, main available times dikha dunga.",
    )


def _format_suggestions(slots: tuple[Any, ...] | list[Any], tz: Any) -> str:
    if not slots:
        return ""
    formatted = ", ".join(
        f"{s.astimezone(tz).strftime('%d %b')} {format_time_short(s, tz)}"
        for s in slots[:4]
    )
    return f" Available slots (IST): {formatted}."


def _format_bookings_list(bookings: list[BookingRecord], tz: Any, lang: LanguageCode) -> str:
    lines = []
    for b in bookings:
        lines.append(f"• {b.booking_id}: {b.service} — {format_slot(b.start_dt, tz)}")
    header = "Aapki upcoming bookings:" if lang == "hinglish" else "Your upcoming bookings:"
    return header + "\n" + "\n".join(lines)


def _msg(lang: LanguageCode, en: str, hi: str) -> str:
    return hi if lang == "hinglish" else en


def _calendar_error_response(
    lang: LanguageCode, pending: dict[str, Any] | None, category: str
) -> FlowResponse:
    return FlowResponse(
        reply=_msg(
            lang,
            "Sorry, I couldn't connect to our booking calendar right now so nothing was changed. "
            "I've alerted our team to help you shortly.",
            "Maaf kijiye, abhi booking calendar se connect nahi ho pa raha, isliye koi change save nahi hua. "
            "Maine hamari team ko alert kar diya hai.",
        ),
        new_pending_state=pending,
        intent="booking_error",
        needs_handover=True,
        is_sales_lead=True,
        error_category=category,
    )


async def handle_booking_turn(
    booking_service: BookingService,
    platform: str,
    chat_id: str,
    user_text: str,
    lang: LanguageCode,
    pending_state: dict[str, Any] | None,
    explicit_action: BookingAction | None = None,
    on_whatsapp_consent: WhatsAppConsentCallback | None = None,
    interactive_id: str | None = None,
) -> FlowResponse | None:
    """Process one turn if it belongs to a booking/view/reschedule/cancel flow."""
    is_exit_tap = interactive_id == EXIT_BOOKING_ID
    if is_exit_tap or (pending_state and _EXIT_FLOW_RE.match(user_text)):
        return FlowResponse(
            reply=_msg(
                lang,
                "You've cancelled the ongoing booking process.",
                "Aapne ongoing booking process cancel kar diya hai.",
            ),
            new_pending_state=None,
            intent="booking",
            is_sales_lead=False,
            send_welcome_after=True,
        )

    action: BookingAction | None = (
        pending_state.get("action") if pending_state else explicit_action
    )
    if action is None:
        return None

    if action == "awaiting_booking_confirmation":
        normalized_text = (user_text or "").strip().lower()
        if interactive_id == BOOK_NO_ID:
            return FlowResponse(
                reply=build_decline_reply(lang),
                new_pending_state=None,
                intent="decline",
                is_sales_lead=False,
                send_welcome_after=True,
            )
        if (
            interactive_id == BOOK_YES_ID
            or normalized_text.startswith("yes")
            or ("yes" in normalized_text and not normalized_text.startswith("no"))
            or bool(_AFFIRMATIVE_RE.match(user_text))
        ):
            # Immediately start the live booking flow & show names-only service menu
            # (and extract any service/date/time already included in user_text).
            action = "book"
            pending_state = None
        elif normalized_text.startswith("no") or bool(_NO_RE.match(user_text)):
            return FlowResponse(
                reply=build_decline_reply(lang),
                new_pending_state=None,
                intent="decline",
                is_sales_lead=False,
                send_welcome_after=True,
            )
        else:
            # User asked a different question -> fall back to normal Q&A.
            return None

    if action == "wa_consent" and pending_state:
        booking_id = str(pending_state.get("booking_id") or "")
        phone = str(pending_state.get("phone") or "")
        if _YES_RE.match(user_text):
            if on_whatsapp_consent is not None and booking_id:
                await on_whatsapp_consent(booking_id, True)
            return FlowResponse(
                reply=_msg(
                    lang,
                    f"Great! We'll send booking updates and reminders on WhatsApp at {phone}.",
                    f"Badhiya! Hum booking updates aur reminders WhatsApp ({phone}) par bhej denge.",
                ),
                new_pending_state=None,
                intent="booking",
                is_sales_lead=False,
                send_welcome_after=True,
            )
        if _NO_RE.match(user_text):
            if on_whatsapp_consent is not None and booking_id:
                await on_whatsapp_consent(booking_id, False)
            return FlowResponse(
                reply=_msg(
                    lang,
                    "No problem! We won't send you WhatsApp messages for this booking.",
                    "Koi baat nahi! Hum is booking ke liye WhatsApp message nahi bhejenge.",
                ),
                new_pending_state=None,
                intent="booking",
                is_sales_lead=False,
                send_welcome_after=True,
            )
        return FlowResponse(
            reply=_msg(
                lang,
                f"Would you like booking reminders on WhatsApp at {phone}? Please reply Yes or No.",
                f"Kya aap WhatsApp ({phone}) par reminders chahte hain? Please Yes ya No reply karein.",
            ),
            new_pending_state=pending_state,
            intent="booking",
            is_sales_lead=False,
        )

    try:
        rules = booking_service.load_rules()
        today = booking_service._now(rules).date()
    except BookingRulesError as exc:
        logger.error("Booking rules error: %s", exc)
        return _calendar_error_response(lang, None, category="booking_rules_error")

    try:
        if action == "view":
            requested_id = extract_booking_id(user_text)
            if requested_id is not None:
                found = await booking_service.find_customer_booking_by_id(
                    platform, chat_id, requested_id
                )
                if found is None:
                    return FlowResponse(
                        reply=_msg(
                            lang,
                            f"I couldn't find an upcoming booking with ID {requested_id} for your chat.",
                            f"Mujhe aapki chat ke liye ID {requested_id} ki koi upcoming booking nahi mili.",
                        ),
                        new_pending_state=None,
                        intent="booking",
                        is_sales_lead=False,
                    )
                return FlowResponse(
                    reply=_format_bookings_list([found], rules.timezone, lang),
                    new_pending_state=None,
                    intent="booking",
                    is_sales_lead=False,
                )
            bookings = await booking_service.list_customer_bookings(platform, chat_id)
            if not bookings:
                return FlowResponse(
                    reply=_msg(
                        lang,
                        "You don't have any upcoming bookings yet. Would you like to book a consultation?",
                        "Aapki abhi koi upcoming booking nahi hai. Kya aap consultation book karna chahte hain?",
                    ),
                    new_pending_state={"action": "awaiting_booking_confirmation"},
                    intent="booking",
                    is_sales_lead=False,
                    reply_buttons=(
                        list(BOOK_CONFIRM_BUTTONS) if platform == "whatsapp" else None
                    ),
                )
            return FlowResponse(
                reply=_format_bookings_list(bookings, rules.timezone, lang),
                new_pending_state=None,
                intent="booking",
                is_sales_lead=False,
            )

        if action == "book":
            return await _handle_book_step(
                booking_service,
                platform,
                chat_id,
                user_text,
                lang,
                pending_state,
                rules,
                today,
                on_whatsapp_consent=on_whatsapp_consent,
                interactive_id=interactive_id,
            )

        if action == "reschedule":
            return await _handle_reschedule_step(
                booking_service,
                platform,
                chat_id,
                user_text,
                lang,
                pending_state,
                rules,
                today,
                interactive_id=interactive_id,
            )

        if action == "cancel":
            return await _handle_cancel_step(
                booking_service, platform, chat_id, user_text, lang, pending_state, rules
            )
    except CalendarAPIError as exc:
        logger.error("Calendar API error during action=%s: %s", action, exc)
        return _calendar_error_response(lang, None, category="calendar_error")

    return None


async def _handle_book_step(
    booking_service: BookingService,
    platform: str,
    chat_id: str,
    user_text: str,
    lang: LanguageCode,
    pending_state: dict[str, Any] | None,
    rules: Any,
    today: date,
    on_whatsapp_consent: WhatsAppConsentCallback | None = None,
    interactive_id: str | None = None,
) -> FlowResponse:
    state: dict[str, Any] = dict(pending_state) if pending_state else {"action": "book"}
    expecting = state.get("expecting")

    # Fill fields explicitly answered on the current step or inline in the message.
    if expecting == "service" and not state.get("service"):
        svc = _extract_service(user_text, allow_number=True) or user_text.strip()
        if len(svc) >= 2:
            state["service"] = svc
    elif not state.get("service"):
        svc = _extract_service(user_text, allow_number=False)
        if svc:
            state["service"] = svc

    if expecting == "date" or not state.get("date"):
        parsed_date = _resolve_date_from_input(
            user_text,
            today,
            interactive_id,
            state.get("offered_dates") if expecting == "date" else None,
        )
        if parsed_date is not None:
            ok_date, reason, _ = await booking_service.check_date(parsed_date)
            if not ok_date:
                avail_dates = await booking_service.get_available_dates(limit=7)
                return _build_date_selection_response(
                    platform,
                    lang,
                    state,
                    avail_dates,
                    f"{reason} "
                    + _msg(lang, "Please pick an available date:", "Please ek available date chunein:"),
                )
            state["date"] = parsed_date.isoformat()
            state.pop("offered_dates", None)
        elif expecting == "date":
            avail_dates = await booking_service.get_available_dates(limit=7)
            return _build_date_selection_response(
                platform,
                lang,
                state,
                avail_dates,
                _msg(
                    lang,
                    "Please pick a valid available date (or type e.g. 2026-12-29):",
                    "Please ek valid available date chunein (ya jaise 2026-12-29 likhein):",
                ),
            )

    if expecting in ("time_period", "time") or not state.get("time"):
        if expecting == "time" and (interactive_id == _PERIOD_BACK_ID or _BACK_RE.match(user_text)):
            target_d = date.fromisoformat(state["date"])
            avail_slots = await booking_service.get_available_slots_for_date(target_d)
            if not avail_slots:
                state.pop("date", None)
                state.pop("period", None)
                avail_dates = await booking_service.get_available_dates(limit=7)
                return _build_date_selection_response(
                    platform, lang, state, avail_dates, _fully_booked_reply(target_d, lang)
                )
            return _build_time_or_period_response(
                platform,
                lang,
                state,
                target_d,
                avail_slots,
                rules.timezone,
                _msg(
                    lang,
                    f"Please select a time slot on {target_d.strftime('%a, %d %b %Y')} (IST):",
                    f"{target_d.strftime('%a, %d %b %Y')} ke liye ek time slot chunein (IST):",
                ),
                _msg(
                    lang,
                    f"Please choose a time window on {target_d.strftime('%a, %d %b %Y')} (IST):",
                    f"{target_d.strftime('%a, %d %b %Y')} ke liye ek time window chunein (IST):",
                ),
                selected_period=None,
            )

        if expecting == "time_period":
            picked_period = _resolve_period_from_input(user_text, interactive_id)
            if picked_period is not None:
                target_d = date.fromisoformat(state["date"])
                avail_slots = await booking_service.get_available_slots_for_date(target_d)
                if not avail_slots:
                    state.pop("date", None)
                    state.pop("period", None)
                    avail_dates = await booking_service.get_available_dates(limit=7)
                    return _build_date_selection_response(
                        platform, lang, state, avail_dates, _fully_booked_reply(target_d, lang)
                    )
                return _build_time_or_period_response(
                    platform,
                    lang,
                    state,
                    target_d,
                    avail_slots,
                    rules.timezone,
                    _msg(
                        lang,
                        f"Please select a time slot on {target_d.strftime('%a, %d %b %Y')} (IST):",
                        f"{target_d.strftime('%a, %d %b %Y')} ke liye ek time slot chunein (IST):",
                    ),
                    _msg(
                        lang,
                        f"Please choose a time window on {target_d.strftime('%a, %d %b %Y')} (IST):",
                        f"{target_d.strftime('%a, %d %b %Y')} ke liye ek time window chunein (IST):",
                    ),
                    selected_period=picked_period,
                )

        parsed_time = _resolve_time_from_input(
            user_text,
            interactive_id,
            state.get("offered_slots") if expecting == "time" else None,
        )
        if parsed_time is not None:
            state["time"] = parsed_time.strftime("%H:%M")
            state.pop("offered_slots", None)
            state.pop("period", None)
        elif expecting in ("time_period", "time"):
            target_d = date.fromisoformat(state["date"])
            avail_slots = await booking_service.get_available_slots_for_date(target_d)
            if not avail_slots:
                state.pop("date", None)
                state.pop("period", None)
                avail_dates = await booking_service.get_available_dates(limit=7)
                return _build_date_selection_response(
                    platform, lang, state, avail_dates, _fully_booked_reply(target_d, lang)
                )
            return _build_time_or_period_response(
                platform,
                lang,
                state,
                target_d,
                avail_slots,
                rules.timezone,
                _msg(
                    lang,
                    "Please select an available time slot (or type with AM/PM):",
                    "Please ek available time slot chunein (ya AM/PM ke saath likhein):",
                ),
                _msg(
                    lang,
                    f"Please choose a time window on {target_d.strftime('%a, %d %b %Y')} (IST):",
                    f"{target_d.strftime('%a, %d %b %Y')} ke liye ek time window chunein (IST):",
                ),
                selected_period=state.get("period") if expecting == "time" else None,
            )

    if expecting == "name" and not state.get("name"):
        clean_name = " ".join(user_text.strip().split())
        if len(clean_name) < 2 or any(ch.isdigit() for ch in clean_name):
            state["expecting"] = "name"
            return FlowResponse(
                reply=_msg(
                    lang,
                    "Please share your full name.",
                    "Please apna poora naam bataye.",
                ),
                new_pending_state=state,
                intent="booking",
                send_exit_button=True,
            )
        state["name"] = clean_name

    if expecting == "phone" or (state.get("name") and not state.get("phone")):
        phone = _extract_phone_candidate(user_text)
        if phone:
            state["phone"] = phone
        elif expecting == "phone":
            state["expecting"] = "phone"
            return FlowResponse(
                reply=_msg(
                    lang,
                    "Please enter a valid phone number (e.g., +919876543210 or 10-digit mobile).",
                    "Please ek valid phone number bataye (jaise +919876543210 ya 10-digit mobile).",
                ),
                new_pending_state=state,
                intent="booking",
                send_exit_button=True,
            )

    # Ask strictly ONE missing question at a time.
    if not state.get("service"):
        state["expecting"] = "service"
        if platform == "instagram":
            prompt_text = build_instagram_service_names_prompt()
        else:
            prompt_text = _msg(
                lang,
                "Which service would you like to book?",
                "Kis service ke liye consultation book karni hai?",
            )
        return FlowResponse(
            reply=prompt_text,
            new_pending_state=state,
            intent="booking",
            send_service_menu=(platform == "whatsapp"),
        )

    if not state.get("date"):
        avail_dates = await booking_service.get_available_dates(limit=7)
        return _build_date_selection_response(
            platform,
            lang,
            state,
            avail_dates,
            _msg(
                lang,
                f"Great, {state['service']}. Please choose an available date:",
                f"Badhiya, {state['service']}. Please ek available date chunein:",
            ),
        )

    if not state.get("time"):
        target_d = date.fromisoformat(state["date"])
        available_slots = await booking_service.get_available_slots_for_date(target_d)
        if not available_slots:
            state.pop("date", None)
            avail_dates = await booking_service.get_available_dates(limit=7)
            return _build_date_selection_response(
                platform, lang, state, avail_dates, _fully_booked_reply(target_d, lang)
            )
        return _build_time_or_period_response(
            platform,
            lang,
            state,
            target_d,
            available_slots,
            rules.timezone,
            _msg(
                lang,
                f"Please select a time slot on {target_d.strftime('%a, %d %b %Y')} (IST):",
                f"{target_d.strftime('%a, %d %b %Y')} ke liye ek time slot chunein (IST):",
            ),
            _msg(
                lang,
                f"Please choose a time window on {target_d.strftime('%a, %d %b %Y')} (IST):",
                f"{target_d.strftime('%a, %d %b %Y')} ke liye ek time window chunein (IST):",
            ),
        )

    if not state.get("name"):
        state["expecting"] = "name"
        return FlowResponse(
            reply=_msg(
                lang,
                "May I have your full name?",
                "Kya aap apna poora naam bata sakte hain?",
            ),
            new_pending_state=state,
            intent="booking",
            send_exit_button=True,
        )

    if not state.get("phone"):
        state["expecting"] = "phone"
        return FlowResponse(
            reply=_msg(
                lang,
                "What's the best phone number for this booking?",
                "Is booking ke liye aapka phone number kya hai?",
            ),
            new_pending_state=state,
            intent="booking",
            send_exit_button=True,
        )

    # All fields collected — validate & insert into Google Calendar under lock.
    target_d = date.fromisoformat(state["date"])
    target_t = time.fromisoformat(state["time"])
    outcome = await booking_service.create_booking(
        platform=platform,
        chat_id=chat_id,
        service=state["service"],
        target_date=target_d,
        target_time=target_t,
        customer_name=state["name"],
        phone=state["phone"],
    )

    if not outcome.ok or outcome.booking is None:
        if outcome.error_code in ("invalid_slot", "slot_busy"):
            target_d = date.fromisoformat(state["date"])
            remaining = await booking_service.get_available_slots_for_date(target_d)
            if not remaining:
                state.pop("time", None)
                state.pop("date", None)
                avail_dates = await booking_service.get_available_dates(limit=7)
                return _build_date_selection_response(
                    platform, lang, state, avail_dates, _fully_booked_reply(target_d, lang)
                )
            state.pop("time", None)
            return _build_time_or_period_response(
                platform,
                lang,
                state,
                target_d,
                remaining,
                rules.timezone,
                f"{outcome.message} "
                + _msg(
                    lang,
                    "Which time would you like instead?",
                    "Iske badle kaunsa time chahiye?",
                ),
                f"{outcome.message} "
                + _msg(
                    lang,
                    "Please choose a time window:",
                    "Please ek time window chunein:",
                ),
            )
        if outcome.error_code == "invalid_phone":
            state.pop("phone", None)
            state["expecting"] = "phone"
            return FlowResponse(
                reply=outcome.message,
                new_pending_state=state,
                intent="booking",
                send_exit_button=True,
            )
        return FlowResponse(
            reply=outcome.message,
            new_pending_state=state,
            intent="booking",
        )

    rec = outcome.booking
    slot_str = format_slot(rec.start_dt, rules.timezone)
    confirmation = _msg(
        lang,
        f"Thank you! Your booking is confirmed.\n"
        f"• Booking ID: {rec.booking_id}\n"
        f"• Service: {rec.service}\n"
        f"• Slot: {slot_str}\n"
        f"• Name: {rec.customer_name}",
        f"Shukriya! Aapki booking confirm ho gayi hai.\n"
        f"• Booking ID: {rec.booking_id}\n"
        f"• Service: {rec.service}\n"
        f"• Slot: {slot_str}\n"
        f"• Name: {rec.customer_name}",
    )
    # Ask Instagram customers for explicit WhatsApp consent before messaging them on WhatsApp.
    next_pending: dict[str, Any] | None = None
    if platform == "instagram" and on_whatsapp_consent is not None:
        consent_q = _msg(
            lang,
            f"\n\nWould you also like booking confirmations and reminders on WhatsApp at {rec.customer_phone}? Reply Yes or No.",
            f"\n\nKya aap booking confirmations aur reminders WhatsApp ({rec.customer_phone}) par bhi chahte hain? Yes ya No reply karein.",
        )
        confirmation += consent_q
        next_pending = {
            "action": "wa_consent",
            "booking_id": rec.booking_id,
            "phone": rec.customer_phone,
        }
    return FlowResponse(
        reply=confirmation,
        new_pending_state=next_pending,
        intent="booking",
        is_sales_lead=True,
        send_welcome_after=(next_pending is None),
    )


async def _handle_reschedule_step(
    booking_service: BookingService,
    platform: str,
    chat_id: str,
    user_text: str,
    lang: LanguageCode,
    pending_state: dict[str, Any] | None,
    rules: Any,
    today: date,
    interactive_id: str | None = None,
) -> FlowResponse:
    state: dict[str, Any] = dict(pending_state) if pending_state else {"action": "reschedule"}
    expecting = state.get("expecting")

    inline_id = extract_booking_id(user_text)
    if inline_id:
        state["booking_id"] = inline_id
    elif expecting == "booking_id" and not state.get("booking_id"):
        return FlowResponse(
            reply=_msg(
                lang,
                "Please share a valid Booking ID (e.g., LR-B7B8AD).",
                "Please ek valid Booking ID bataye (jaise LR-B7B8AD).",
            ),
            new_pending_state=state,
            intent="booking",
            is_sales_lead=False,
            send_exit_button=True,
        )

    if expecting == "date" or not state.get("date"):
        parsed_date = _resolve_date_from_input(
            user_text,
            today,
            interactive_id,
            state.get("offered_dates") if expecting == "date" else None,
        )
        if parsed_date is not None:
            ok_date, reason, _ = await booking_service.check_date(parsed_date)
            if not ok_date:
                avail_dates = await booking_service.get_available_dates(limit=7)
                return _build_date_selection_response(
                    platform,
                    lang,
                    state,
                    avail_dates,
                    f"{reason} "
                    + _msg(lang, "Please pick an available date:", "Please ek available date chunein:"),
                    is_sales_lead=False,
                )
            state["date"] = parsed_date.isoformat()
            state.pop("offered_dates", None)

    if expecting in ("time_period", "time") or not state.get("time"):
        if expecting == "time" and (interactive_id == _PERIOD_BACK_ID or _BACK_RE.match(user_text)):
            target_d = date.fromisoformat(state["date"])
            existing = await booking_service.find_customer_booking_by_id(
                platform, chat_id, state["booking_id"]
            )
            available_slots = await booking_service.get_available_slots_for_date(
                target_d,
                exclude_event_id=existing.event_id if existing else None,
                exclude_booking_id=existing.booking_id if existing else None,
            )
            if not available_slots:
                state.pop("date", None)
                state.pop("period", None)
                avail_dates = await booking_service.get_available_dates(
                    limit=7,
                    exclude_event_id=existing.event_id if existing else None,
                    exclude_booking_id=existing.booking_id if existing else None,
                )
                return _build_date_selection_response(
                    platform,
                    lang,
                    state,
                    avail_dates,
                    _fully_booked_reply(target_d, lang),
                    is_sales_lead=False,
                )
            return _build_time_or_period_response(
                platform,
                lang,
                state,
                target_d,
                available_slots,
                rules.timezone,
                _msg(
                    lang,
                    f"Please select a new time slot on {target_d.strftime('%a, %d %b %Y')} (IST):",
                    f"{target_d.strftime('%a, %d %b %Y')} ke liye naya time slot chunein (IST):",
                ),
                _msg(
                    lang,
                    f"Please choose a time window on {target_d.strftime('%a, %d %b %Y')} (IST):",
                    f"{target_d.strftime('%a, %d %b %Y')} ke liye ek time window chunein (IST):",
                ),
                is_sales_lead=False,
                selected_period=None,
            )

        if expecting == "time_period":
            picked_period = _resolve_period_from_input(user_text, interactive_id)
            if picked_period is not None:
                target_d = date.fromisoformat(state["date"])
                existing = await booking_service.find_customer_booking_by_id(
                    platform, chat_id, state["booking_id"]
                )
                available_slots = await booking_service.get_available_slots_for_date(
                    target_d,
                    exclude_event_id=existing.event_id if existing else None,
                    exclude_booking_id=existing.booking_id if existing else None,
                )
                if not available_slots:
                    state.pop("date", None)
                    state.pop("period", None)
                    avail_dates = await booking_service.get_available_dates(
                        limit=7,
                        exclude_event_id=existing.event_id if existing else None,
                        exclude_booking_id=existing.booking_id if existing else None,
                    )
                    return _build_date_selection_response(
                        platform,
                        lang,
                        state,
                        avail_dates,
                        _fully_booked_reply(target_d, lang),
                        is_sales_lead=False,
                    )
                return _build_time_or_period_response(
                    platform,
                    lang,
                    state,
                    target_d,
                    available_slots,
                    rules.timezone,
                    _msg(
                        lang,
                        f"Please select a new time slot on {target_d.strftime('%a, %d %b %Y')} (IST):",
                        f"{target_d.strftime('%a, %d %b %Y')} ke liye naya time slot chunein (IST):",
                    ),
                    _msg(
                        lang,
                        f"Please choose a time window on {target_d.strftime('%a, %d %b %Y')} (IST):",
                        f"{target_d.strftime('%a, %d %b %Y')} ke liye ek time window chunein (IST):",
                    ),
                    is_sales_lead=False,
                    selected_period=picked_period,
                )

        parsed_time = _resolve_time_from_input(
            user_text,
            interactive_id,
            state.get("offered_slots") if expecting == "time" else None,
        )
        if parsed_time is not None:
            state["time"] = parsed_time.strftime("%H:%M")
            state.pop("offered_slots", None)
            state.pop("period", None)

    # Resolve booking ID strictly among THIS customer's own bookings.
    if not state.get("booking_id"):
        bookings = await booking_service.list_customer_bookings(platform, chat_id)
        if not bookings:
            return FlowResponse(
                reply=_msg(
                    lang,
                    "You don't have any upcoming bookings to reschedule.",
                    "Reschedule karne ke liye aapki koi upcoming booking nahi hai.",
                ),
                new_pending_state=None,
                intent="booking",
                is_sales_lead=False,
            )
        if len(bookings) == 1:
            state["booking_id"] = bookings[0].booking_id
        else:
            state["expecting"] = "booking_id"
            listing = _format_bookings_list(bookings, rules.timezone, lang)
            return FlowResponse(
                reply=listing
                + "\n"
                + _msg(
                    lang,
                    "Which Booking ID would you like to reschedule?",
                    "Kaunsi Booking ID reschedule karni hai?",
                ),
                new_pending_state=state,
                intent="booking",
                is_sales_lead=False,
                send_exit_button=True,
            )

    if not state.get("date"):
        existing = await booking_service.find_customer_booking_by_id(
            platform, chat_id, state["booking_id"]
        )
        avail_dates = await booking_service.get_available_dates(
            limit=7,
            exclude_event_id=existing.event_id if existing else None,
            exclude_booking_id=existing.booking_id if existing else None,
        )
        return _build_date_selection_response(
            platform,
            lang,
            state,
            avail_dates,
            _msg(
                lang,
                f"Please select a new date for {state['booking_id']}:",
                f"{state['booking_id']} ke liye nayi date chunein:",
            ),
            is_sales_lead=False,
        )

    if not state.get("time"):
        target_d = date.fromisoformat(state["date"])
        existing = await booking_service.find_customer_booking_by_id(
            platform, chat_id, state["booking_id"]
        )
        available_slots = await booking_service.get_available_slots_for_date(
            target_d,
            exclude_event_id=existing.event_id if existing else None,
            exclude_booking_id=existing.booking_id if existing else None,
        )
        if not available_slots:
            state.pop("date", None)
            avail_dates = await booking_service.get_available_dates(
                limit=7,
                exclude_event_id=existing.event_id if existing else None,
                exclude_booking_id=existing.booking_id if existing else None,
            )
            return _build_date_selection_response(
                platform,
                lang,
                state,
                avail_dates,
                _fully_booked_reply(target_d, lang),
                is_sales_lead=False,
            )
        return _build_time_or_period_response(
            platform,
            lang,
            state,
            target_d,
            available_slots,
            rules.timezone,
            _msg(
                lang,
                f"Please select a new time slot on {target_d.strftime('%a, %d %b %Y')} (IST):",
                f"{target_d.strftime('%a, %d %b %Y')} ke liye naya time slot chunein (IST):",
            ),
            _msg(
                lang,
                f"Please choose a time window on {target_d.strftime('%a, %d %b %Y')} (IST):",
                f"{target_d.strftime('%a, %d %b %Y')} ke liye ek time window chunein (IST):",
            ),
            is_sales_lead=False,
        )

    outcome = await booking_service.reschedule_booking(
        platform=platform,
        chat_id=chat_id,
        booking_id=state["booking_id"],
        new_date=date.fromisoformat(state["date"]),
        new_time=time.fromisoformat(state["time"]),
    )
    if not outcome.ok or outcome.booking is None:
        if outcome.error_code == "not_found":
            return FlowResponse(
                reply=outcome.message,
                new_pending_state=None,
                intent="booking",
                is_sales_lead=False,
            )
        target_d = date.fromisoformat(state["date"])
        existing = await booking_service.find_customer_booking_by_id(
            platform, chat_id, state["booking_id"]
        )
        remaining = await booking_service.get_available_slots_for_date(
            target_d,
            exclude_event_id=existing.event_id if existing else None,
            exclude_booking_id=existing.booking_id if existing else None,
        )
        if not remaining:
            state.pop("time", None)
            state.pop("date", None)
            avail_dates = await booking_service.get_available_dates(
                limit=7,
                exclude_event_id=existing.event_id if existing else None,
                exclude_booking_id=existing.booking_id if existing else None,
            )
            return _build_date_selection_response(
                platform,
                lang,
                state,
                avail_dates,
                _fully_booked_reply(target_d, lang),
                is_sales_lead=False,
            )
        state.pop("time", None)
        return _build_time_or_period_response(
            platform,
            lang,
            state,
            target_d,
            remaining,
            rules.timezone,
            f"{outcome.message} "
            + _msg(lang, "Which time works instead?", "Iske badle kaunsa time chahiye?"),
            f"{outcome.message} "
            + _msg(lang, "Please choose a time window:", "Please ek time window chunein:"),
            is_sales_lead=False,
        )

    rec = outcome.booking
    return FlowResponse(
        reply=_msg(
            lang,
            f"Rescheduled! Your booking is updated.\n"
            f"• Booking ID: {rec.booking_id}\n"
            f"• Service: {rec.service}\n"
            f"• New Slot: {format_slot(rec.start_dt, rules.timezone)}",
            f"Reschedule ho gaya! Aapki booking update ho gayi hai.\n"
            f"• Booking ID: {rec.booking_id}\n"
            f"• Service: {rec.service}\n"
            f"• Naya Slot: {format_slot(rec.start_dt, rules.timezone)}",
        ),
        new_pending_state=None,
        intent="booking",
        is_sales_lead=False,
        send_welcome_after=True,
    )


async def _handle_cancel_step(
    booking_service: BookingService,
    platform: str,
    chat_id: str,
    user_text: str,
    lang: LanguageCode,
    pending_state: dict[str, Any] | None,
    rules: Any,
) -> FlowResponse:
    state: dict[str, Any] = dict(pending_state) if pending_state else {"action": "cancel"}
    expecting = state.get("expecting")

    inline_id = extract_booking_id(user_text)
    if inline_id:
        state["booking_id"] = inline_id
    elif expecting == "booking_id" and not state.get("booking_id"):
        return FlowResponse(
            reply=_msg(
                lang,
                "Please share a valid Booking ID (e.g., LR-B7B8AD).",
                "Please ek valid Booking ID bataye (jaise LR-B7B8AD).",
            ),
            new_pending_state=state,
            intent="booking",
            is_sales_lead=False,
            send_exit_button=True,
        )

    if expecting == "confirm" and state.get("booking_id"):
        if _NO_RE.match(user_text):
            return FlowResponse(
                reply=_msg(
                    lang,
                    f"Okay, I've kept your booking {state['booking_id']}.",
                    f"Theek hai, aapki booking {state['booking_id']} active rahegi.",
                ),
                new_pending_state=None,
                intent="booking",
                is_sales_lead=False,
                send_welcome_after=True,
            )
        if _YES_RE.match(user_text):
            outcome = await booking_service.cancel_booking(
                platform=platform,
                chat_id=chat_id,
                booking_id=state["booking_id"],
            )
            if not outcome.ok or outcome.booking is None:
                return FlowResponse(
                    reply=outcome.message,
                    new_pending_state=None,
                    intent="booking",
                    is_sales_lead=False,
                )
            rec = outcome.booking
            return FlowResponse(
                reply=_msg(
                    lang,
                    f"Cancelled! Booking {rec.booking_id} ({rec.service} on "
                    f"{format_slot(rec.start_dt, rules.timezone)}) has been removed.",
                    f"Cancel ho gaya! Booking {rec.booking_id} ({rec.service} — "
                    f"{format_slot(rec.start_dt, rules.timezone)}) remove kar di gayi hai.",
                ),
                new_pending_state=None,
                intent="booking",
                is_sales_lead=False,
                send_welcome_after=True,
            )
        return FlowResponse(
            reply=_msg(
                lang,
                f"Please reply Yes to cancel {state['booking_id']}, or No to keep it.",
                f"{state['booking_id']} cancel karne ke liye Yes likhein, ya rakhne ke liye No.",
            ),
            new_pending_state=state,
            intent="booking",
            is_sales_lead=False,
        )

    if not state.get("booking_id"):
        bookings = await booking_service.list_customer_bookings(platform, chat_id)
        if not bookings:
            return FlowResponse(
                reply=_msg(
                    lang,
                    "You don't have any upcoming bookings to cancel.",
                    "Cancel karne ke liye aapki koi upcoming booking nahi hai.",
                ),
                new_pending_state=None,
                intent="booking",
                is_sales_lead=False,
            )
        if len(bookings) == 1:
            target = bookings[0]
            state["booking_id"] = target.booking_id
            state["expecting"] = "confirm"
            return FlowResponse(
                reply=_msg(
                    lang,
                    f"Please reply Yes to cancel {target.booking_id} ({target.service} on "
                    f"{format_slot(target.start_dt, rules.timezone)}), or No to keep it.",
                    f"{target.booking_id} ({target.service} — {format_slot(target.start_dt, rules.timezone)}) "
                    f"cancel karne ke liye Yes likhein, ya rakhne ke liye No.",
                ),
                new_pending_state=state,
                intent="booking",
                is_sales_lead=False,
            )
        state["expecting"] = "booking_id"
        listing = _format_bookings_list(bookings, rules.timezone, lang)
        return FlowResponse(
                reply=listing
                + "\n"
                + _msg(
                    lang,
                    "Which Booking ID would you like to cancel?",
                    "Kaunsi Booking ID cancel karni hai?",
                ),
                new_pending_state=state,
                intent="booking",
                is_sales_lead=False,
                send_exit_button=True,
            )

    target = await booking_service.find_customer_booking_by_id(
        platform, chat_id, state["booking_id"]
    )
    if target is None:
        return FlowResponse(
            reply=_msg(
                lang,
                "I couldn't find an upcoming booking with that ID for your chat.",
                "Mujhe aapki chat ke liye is ID ki koi upcoming booking nahi mili.",
            ),
            new_pending_state=None,
            intent="booking",
            is_sales_lead=False,
        )

    state["expecting"] = "confirm"
    return FlowResponse(
        reply=_msg(
            lang,
            f"Please reply Yes to cancel {target.booking_id} ({target.service} on "
            f"{format_slot(target.start_dt, rules.timezone)}), or No to keep it.",
            f"{target.booking_id} ({target.service} — {format_slot(target.start_dt, rules.timezone)}) "
            f"cancel karne ke liye Yes likhein, ya rakhne ke liye No.",
        ),
        new_pending_state=state,
        intent="booking",
        is_sales_lead=False,
    )
