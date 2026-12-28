"""Stateless-safe Google service account credential loader.

Supports either:
- GOOGLE_SERVICE_ACCOUNT_JSON_B64 (base64-encoded JSON; preferred for Render/Docker)
- GOOGLE_APPLICATION_CREDENTIALS (path to service account JSON file)

Never logs, prints, or returns raw credential contents.
"""

from __future__ import annotations

import base64
import binascii
import json
import logging
from pathlib import Path
from typing import Sequence

from google.oauth2 import service_account

from app.config import Settings

logger = logging.getLogger(__name__)


class GoogleConfigError(RuntimeError):
    """Raised when Google service account credentials are missing or invalid."""


def load_service_account_credentials(
    settings: Settings,
    scopes: Sequence[str],
) -> service_account.Credentials:
    """Load service account Credentials from base64 env var or JSON file path."""
    b64_raw = (settings.google_service_account_json_b64 or "").strip()
    if b64_raw:
        try:
            decoded = base64.b64decode(b64_raw, validate=True).decode("utf-8")
            info = json.loads(decoded)
            if not isinstance(info, dict):
                raise ValueError("Decoded credential JSON must be an object")
            creds = service_account.Credentials.from_service_account_info(
                info, scopes=list(scopes)
            )
            logger.info("Loaded Google credentials from GOOGLE_SERVICE_ACCOUNT_JSON_B64")
            return creds
        except (binascii.Error, UnicodeDecodeError, json.JSONDecodeError, ValueError) as exc:
            raise GoogleConfigError(
                "Invalid GOOGLE_SERVICE_ACCOUNT_JSON_B64 value."
            ) from exc

    cred_path_raw = (settings.google_application_credentials or "").strip()
    if cred_path_raw:
        cred_path = Path(cred_path_raw)
        if not cred_path.is_file():
            raise GoogleConfigError(
                f"GOOGLE_APPLICATION_CREDENTIALS file not found: {cred_path_raw}"
            )
        try:
            creds = service_account.Credentials.from_service_account_file(
                str(cred_path), scopes=list(scopes)
            )
            logger.info("Loaded Google credentials from GOOGLE_APPLICATION_CREDENTIALS")
            return creds
        except Exception as exc:
            raise GoogleConfigError(
                "Failed to load credentials from GOOGLE_APPLICATION_CREDENTIALS."
            ) from exc

    raise GoogleConfigError(
        "No Google credentials configured. Set GOOGLE_SERVICE_ACCOUNT_JSON_B64 or "
        "GOOGLE_APPLICATION_CREDENTIALS."
    )
