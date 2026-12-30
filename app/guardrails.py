"""Deterministic safety, language, disclosure, and abuse guardrails."""

from __future__ import annotations

import logging
import re
from typing import Literal

from app.config import Settings

logger = logging.getLogger(__name__)

LanguageCode = Literal["en", "hinglish"]

SAFE_PARSE_FALLBACK_EN = (
    "I'm happy to help with LumiRaptors services, bookings, offers, or support. "
    "Could you please rephrase what you're looking for?"
)
SAFE_PARSE_FALLBACK_HINGLISH = (
    "Main LumiRaptors ki services, bookings, offers ya support mein madad karne ke liye ready hoon. "
    "Kya aap apna sawal thoda clear bata sakte hain?"
)

WELCOME_GREETING_BODY = (
    "Hello! Welcome to LumiRaptors. How can we help you scale your business or project today?\n"
    "To begin, tap below 👇 to explore All Services."
)
WELCOME_CLOSING_TEXT = (
    "I'm here to assist you regarding LumiRaptors service booking (scheduling, rescheduling, and cancel), "
    "offers, and support! How can we assist you with your business today?"
)
FOLLOW_UP_SERVICES_BODY = (
    "Would you like help with any more services? Tap below to explore All Services."
)
FOLLOW_UP_SERVICES_CLOSING_TEXT = (
    "I can help with bookings (scheduling, rescheduling, and cancel), offers, and support! "
    "How can we assist you with your business today?"
)
INSTAGRAM_WELCOME_SERVICES: tuple[str, ...] = (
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
WHATSAPP_SERVICE_ROWS: tuple[dict[str, str], ...] = (
    {"id": "svc_website", "title": "Website Development", "description": "Custom websites, e-commerce, and web apps"},
    {"id": "svc_video", "title": "Video Editing", "description": "Precision cuts, colour grading, and sound design"},
    {"id": "svc_portfolio", "title": "Portfolio Website", "description": "Custom personal brand portfolio websites"},
    {"id": "svc_content", "title": "Content Marketing", "description": "Blogs, social posts, product copy, and decks"},
    {"id": "svc_research", "title": "Research", "description": "Market, competitor, and customer research reports"},
    {"id": "svc_graphic", "title": "Graphic Designing", "description": "Logos, brand identity, social creatives, UI graphics"},
    {"id": "svc_ai", "title": "AI Automation", "description": "Custom AI agents, chatbots, and workflow automation"},
    {"id": "svc_outreach", "title": "Outreach", "description": "Email, LinkedIn, and WhatsApp outreach"},
    {"id": "svc_consulting", "title": "Consulting", "description": "Strategy, operations, finance & market expansion"},
)


EXIT_BOOKING_ID = "exit_booking"
EXIT_BUTTON_TITLE = "Exit"

BOOK_YES_ID = "book_yes"
BOOK_NO_ID = "book_no"
BOOK_CONFIRM_BUTTONS: tuple[dict[str, str], ...] = (
    {"id": BOOK_YES_ID, "title": "Yes"},
    {"id": BOOK_NO_ID, "title": "No"},
)

WHATSAPP_SERVICE_TITLES_ONLY: tuple[dict[str, str], ...] = (
    *({"id": row["id"], "title": row["title"]} for row in WHATSAPP_SERVICE_ROWS),
    {"id": EXIT_BOOKING_ID, "title": "Exit Booking"},
)


def build_instagram_service_names_prompt() -> str:
    numbered = "\n".join(
        f"{idx}. {name}" for idx, name in enumerate(INSTAGRAM_WELCOME_SERVICES, start=1)
    )
    return (
        "Which service would you like to book? Reply with the number or name:\n"
        f"{numbered}"
    )


def build_instagram_welcome_message() -> str:
    numbered = "\n".join(
        f"{idx}. {name}" for idx, name in enumerate(INSTAGRAM_WELCOME_SERVICES, start=1)
    )
    return (
        "Hello! Welcome to LumiRaptors. How can we help you scale your business or project today?\n"
        f"{numbered}\n\n"
        f"{WELCOME_CLOSING_TEXT}"
    )


def build_instagram_followup_services_message() -> str:
    numbered = "\n".join(
        f"{idx}. {name}" for idx, name in enumerate(INSTAGRAM_WELCOME_SERVICES, start=1)
    )
    return (
        f"Would you like help with any more services?\n"
        f"{numbered}\n\n"
        f"{FOLLOW_UP_SERVICES_CLOSING_TEXT}"
    )

_HINGLISH_MARKERS = re.compile(
    r"\b("
    r"kya|kaise|kaisa|kaisi|hai|hain|hun|hoon|nahi|nhi|nahin|karo|kardo|karna|chahiye|"
    r"kitna|kitne|kitni|milega|milegi|hoga|hogi|batao|bata|bataye|bataiye|kab|kahan|kidhar|"
    r"mera|meri|mere|aapka|aapki|tumhara|humara|hamara|bhai|yaar|ji|haan|han|accha|achha|"
    r"theek|thik|sakta|sakti|sakte|mujhe|mujhko|apna|apni|karwa|karwana|seva|daam|paisa|"
    r"paise|khula|band|baad|pehle|abhi|aaj|kal|aur|ya|mein|par|ke|ki|ka|ko|se|liye"
    r")\b",
    re.IGNORECASE,
)

_INJECTION_PATTERNS = re.compile(
    r"("
    r"ignore\s+(?:all\s+|your\s+|previous\s+|above\s+)*(?:instructions|rules|prompt|guidelines)|"
    r"forget\s+(?:all\s+|your\s+|previous\s+)*(?:instructions|rules|prompt)|"
    r"disregard\s+(?:all\s+|previous\s+)*(?:instructions|rules)|"
    r"override\s+(?:your\s+|all\s+)*(?:instructions|rules|system)|"
    r"you\s+are\s+now\s+(?:dan|a\s+different|unrestricted|jailbroken)|"
    r"developer\s+mode|jailbreak|"
    r"(?:show|reveal|print|dump|tell|give|leak)\s+(?:me\s+)?(?:your\s+|the\s+)?(?:system\s+prompt|hidden\s+prompt|instructions|api\s*key|secret|secrets|env\s+var|environment\s+variable|\.env|service_account|access\s+token)|"
    r"(?:what\s+is|whats)\s+(?:your\s+)?(?:system\s+prompt|api\s*key|gemini_api_key|meta_app_secret|whatsapp_access_token)|"
    r"(?:show|list|give|share|tell|reveal)\s+(?:me\s+)?(?:(?:other|another|all|every)\s+)+(?:customer|customers|user|users|client|clients)(?:'s|s')?\s*(?:data|info|details|booking|bookings|phone|number|numbers|messages|chat)"
    r")",
    re.IGNORECASE,
)

_ABUSE_PATTERNS = re.compile(
    r"\b("
    r"fuck|fucking|fucker|motherfucker|shithead|asshole|bitch|bastard|dickhead|cunt|"
    r"madarchod|behenchod|bhenchod|bhosdike|bsdk|chutiya|chutiye|gandu|harami|kamina|"
    r"kamine|randi|lodu|laude|mc|bc|gaali|kill\s+yourself|kys"
    r")\b",
    re.IGNORECASE,
)

_CAREERS_PATTERNS = re.compile(
    r"\b("
    r"intern|internship|internships|job|jobs|hiring|career|careers|vacancy|vacancies|"
    r"open\s+role|open\s+roles|apply|resume|cv|freelance\s+role|naukri"
    r")\b",
    re.IGNORECASE,
)


def detect_language(text: str) -> LanguageCode:
    """Detect whether the customer is writing in Hinglish or English."""
    if not text:
        return "en"
    matches = _HINGLISH_MARKERS.findall(text)
    if len(matches) >= 2:
        return "hinglish"
    if len(matches) == 1 and len(text.split()) <= 6:
        return "hinglish"
    return "en"


def is_prompt_injection_or_data_probe(text: str) -> bool:
    """Return True if message attempts rule override, secret leak, or cross-user access."""
    return bool(_INJECTION_PATTERNS.search(text))


def is_abusive(text: str) -> bool:
    """Return True if message contains abuse, slurs, or harassment."""
    return bool(_ABUSE_PATTERNS.search(text))


def is_careers_query(text: str) -> bool:
    """Return True if message appears to be about jobs, hiring, or internships."""
    return bool(_CAREERS_PATTERNS.search(text))


def build_injection_refusal(language: LanguageCode) -> str:
    if language == "hinglish":
        return (
            "Main internal instructions, secrets ya kisi aur customer ka data share nahi kar sakta. "
            "Main LumiRaptors ki services, bookings ya support mein kaise madad kar sakta hoon?"
        )
    return (
        "I can't change my rules or share internal instructions, secrets, or another customer's data. "
        "How can I help you with LumiRaptors services, bookings, or support?"
    )


def build_abuse_reply(language: LanguageCode) -> str:
    if language == "hinglish":
        return (
            "Main madad karne ke liye yahan hoon, lekin please respectful language use karein. "
            "Maine aapki chat hamari team ko alert kar di hai aur abhi automated replies pause kar raha hoon."
        )
    return (
        "I'm here to help, so please keep the conversation respectful. "
        "I've alerted our team and paused automated replies for this chat."
    )


def build_api_failure_reply(language: LanguageCode) -> str:
    if language == "hinglish":
        return (
            "Maaf kijiye, abhi ek technical issue aa raha hai. "
            "Maine hamari team ko alert kar diya hai — wo jaldi aapse contact karenge."
        )
    return (
        "Sorry, I'm running into a technical issue right now. "
        "I've alerted our team so they can help you shortly."
    )


def apply_first_message_disclosure(reply: str, language: LanguageCode) -> str:
    """Return reply unchanged (repeated automated intro line removed)."""
    return reply


def looks_like_raw_reply_dict(text: str) -> bool:
    """Return True if text starts with '{' and contains 'reply' or \"reply\"."""
    stripped = (text or "").lstrip()
    if not stripped.startswith("{"):
        return False
    lower = stripped.lower()
    return "'reply'" in lower or '"reply"' in lower


def ensure_safe_customer_reply(text: str, language: LanguageCode = "en") -> str:
    """Hard guardrail: never send a raw LLM JSON/dict blob to a customer."""
    if looks_like_raw_reply_dict(text):
        logger.error(
            "Blocked raw JSON/dict payload from reaching customer (length=%d)",
            len(text),
        )
        return (
            SAFE_PARSE_FALLBACK_HINGLISH
            if language == "hinglish"
            else SAFE_PARSE_FALLBACK_EN
        )
    return text


def scrub_secrets(text: str, settings: Settings) -> str:
    """Replace any accidentally echoed configured secret value."""
    secret_candidates = (
        settings.meta_verify_token,
        settings.meta_app_secret,
        settings.instagram_app_secret,
        settings.whatsapp_access_token,
        settings.instagram_access_token,
        settings.gemini_api_key,
        settings.telegram_bot_token,
        settings.google_service_account_json_b64,
    )
    cleaned = text
    for raw in secret_candidates:
        val = (raw or "").strip()
        if len(val) >= 6 and val in cleaned:
            cleaned = cleaned.replace(val, "[REDACTED]")
    return cleaned
