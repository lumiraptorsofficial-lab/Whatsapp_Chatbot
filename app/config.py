"""Application configuration loaded from environment variables.

Never log or expose secret values from Settings.
"""

from __future__ import annotations

from functools import lru_cache
from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    """Runtime settings populated from environment variables or local .env."""

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
        case_sensitive=False,
    )

    # Meta / WhatsApp / Instagram webhooks & tokens
    meta_verify_token: str = Field(default="")
    meta_app_secret: str = Field(default="")
    instagram_app_secret: str = Field(default="")

    whatsapp_access_token: str = Field(default="")
    whatsapp_phone_number_id: str = Field(default="")

    instagram_access_token: str = Field(default="")
    instagram_user_id: str = Field(default="")
    instagram_graph_base_url: str = Field(default="https://graph.instagram.com")

    meta_graph_api_version: str = Field(default="v27.0")

    # LLM settings (used starting Milestone 2)
    gemini_api_key: str = Field(default="")
    llm_provider: str = Field(default="google_genai")
    llm_model: str = Field(default="gemini-3.5-flash-lite")

    # Support contact details (defaults match knowledge/faq.md)
    support_phone: str = Field(default="+91 9196047377")
    support_email: str = Field(default="support@lumiraptors.com")

    # Handover settings (used for staff-reply / manual pause auto-resume)
    handover_auto_resume_hours: float = Field(default=12.0)

    # Telegram alerts & team commands (Milestone 5)
    telegram_bot_token: str = Field(default="")
    telegram_chat_id: str = Field(default="")
    telegram_webhook_secret: str = Field(default="")

    # Google integrations (used starting Milestones 3–4)
    google_application_credentials: str = Field(default="")
    google_service_account_json_b64: str = Field(default="")
    google_sheet_id: str = Field(default="")
    google_calendar_id: str = Field(default="")

    # Database (used starting Milestone 4)
    database_url: str = Field(default="sqlite:///bot.db")

    # WhatsApp Utility templates & reminders (Milestone 6)
    whatsapp_template_lang: str = Field(default="en")
    whatsapp_reminder_template_name: str = Field(default="lumiraptors_booking_reminder")
    whatsapp_reminder_template_lang: str = Field(default="en")
    wa_tpl_booking_confirmed: str = Field(default="lumiraptors_booking_confirmed")
    wa_tpl_booking_reminder: str = Field(default="lumiraptors_booking_reminder")
    wa_tpl_booking_rescheduled: str = Field(default="lumiraptors_booking_rescheduled")
    wa_tpl_booking_cancelled: str = Field(default="lumiraptors_booking_cancelled")
    reminder_hours_before: str = Field(default="1")
    reminder_repeat_hours: float = Field(default=24.0)

    # Server
    port: int = Field(default=8000)
    http_timeout_seconds: float = Field(default=15.0)
    dedup_max_entries: int = Field(default=10_000)
    dedup_ttl_seconds: int = Field(default=86_400)


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    """Return cached Settings instance."""
    return Settings()
