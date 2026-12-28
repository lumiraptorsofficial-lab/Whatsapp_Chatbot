"""Swappable LangChain chat model initialization.

Configured via LLM_PROVIDER, LLM_MODEL, and GEMINI_API_KEY (for google_genai).
Avoids forcing sampling params like temperature because models such as
gemini-3.5-flash-lite restrict custom sampling arguments.
"""

from __future__ import annotations

import logging
from typing import Any, Literal

from langchain.chat_models import init_chat_model
from pydantic import BaseModel, Field

from app.config import Settings

logger = logging.getLogger(__name__)


class StructuredBotReply(BaseModel):
    """Strict structured JSON schema enforced on LLM responses."""

    reply: str = Field(description="Short customer-facing reply message.")
    intent: str = Field(
        default="faq",
        description=(
            "One of: faq, services, hours, offer, careers, pricing, booking, "
            "contact, collaboration, off_topic, complaint, handover, unknown."
        ),
    )
    needs_handover: bool = Field(
        default=False,
        description="Always false under current routing policy.",
    )
    language: Literal["en", "hinglish"] = Field(
        default="en",
        description="Reply language matching the customer message.",
    )


def build_chat_model(settings: Settings) -> Any:
    """Instantiate a LangChain chat model from Settings.

    Swap providers by changing LLM_PROVIDER and LLM_MODEL (e.g. google_genai,
    openai, anthropic) with the provider's standard API key env var.
    """
    provider = settings.llm_provider.strip()
    model_name = settings.llm_model.strip()
    if not provider or not model_name:
        raise ValueError("LLM_PROVIDER and LLM_MODEL must be configured.")

    kwargs: dict[str, Any] = {
        "model": model_name,
        "model_provider": provider,
    }
    if provider == "google_genai":
        api_key = settings.gemini_api_key.strip()
        if api_key:
            kwargs["api_key"] = api_key

    logger.info("Initializing chat model provider=%s model=%s", provider, model_name)
    return init_chat_model(**kwargs)


def extract_message_text(content: Any) -> str:
    """Normalize LangChain AIMessage.content (str or list of blocks) into text."""
    if isinstance(content, str):
        return content.strip()
    if isinstance(content, list):
        parts: list[str] = []
        for item in content:
            if isinstance(item, str):
                parts.append(item)
            elif isinstance(item, dict) and item.get("type") == "text":
                parts.append(str(item.get("text") or ""))
        return "\n".join(p for p in parts if p).strip()
    return str(content or "").strip()
