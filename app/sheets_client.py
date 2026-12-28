"""Google Sheets API v4 client (Leads & Bookings tabs, formula-injection safe).

Uses valueInputOption="RAW" so customer-supplied text starting with =, +, -, or @
is stored literally and can never execute formulas in Google Sheets.
"""

from __future__ import annotations

import asyncio
import logging
from typing import Any, Protocol

from googleapiclient.discovery import build
from googleapiclient.errors import HttpError

from app.booking_rules import normalize_booking_id
from app.config import Settings
from app.google_auth import GoogleConfigError, load_service_account_credentials

logger = logging.getLogger(__name__)

SHEETS_SCOPES = ("https://www.googleapis.com/auth/spreadsheets",)

LEADS_TAB = "Leads"
LEADS_HEADERS = [
    "Updated At (IST)",
    "Platform",
    "Chat ID",
    "Name",
    "Phone",
    "Service Interest",
    "Intent",
    "Status",
    "Inquiry Summary",
]

BOOKINGS_TAB = "Bookings"
BOOKINGS_HEADERS = [
    "Updated At (IST)",
    "Booking ID",
    "Event ID",
    "Platform",
    "Chat ID",
    "Customer Name",
    "Phone",
    "Service",
    "Slot (IST)",
    "Status",
]


class SheetsAPIError(RuntimeError):
    """Raised when Google Sheets API calls fail or are misconfigured."""


class SheetsClientProtocol(Protocol):
    """Interface implemented by GoogleSheetsClient and test fakes."""

    async def upsert_lead_row(
        self, platform: str, chat_id: str, values: list[str]
    ) -> None: ...

    async def upsert_booking_row(
        self, booking_id: str, values: list[str]
    ) -> None: ...


class GoogleSheetsClient:
    """Thread-safe lazy Google Sheets API v4 client using a service account."""

    def __init__(self, settings: Settings) -> None:
        self._settings = settings
        self._sheet_id = (settings.google_sheet_id or "").strip()
        self._service: Any | None = None
        self._tabs_ready = False

    def _get_service(self) -> Any:
        if not self._sheet_id:
            raise SheetsAPIError("GOOGLE_SHEET_ID is not configured.")
        if self._service is None:
            try:
                creds = load_service_account_credentials(
                    self._settings, scopes=SHEETS_SCOPES
                )
            except GoogleConfigError as exc:
                raise SheetsAPIError(str(exc)) from exc
            self._service = build(
                "sheets", "v4", credentials=creds, cache_discovery=False
            )
        return self._service

    def _ensure_tabs_sync(self) -> None:
        if self._tabs_ready:
            return
        service = self._get_service()
        meta = (
            service.spreadsheets()
            .get(spreadsheetId=self._sheet_id, fields="sheets.properties.title")
            .execute()
        )
        existing_titles = {
            (sheet.get("properties") or {}).get("title")
            for sheet in meta.get("sheets") or []
        }

        add_requests: list[dict[str, Any]] = []
        for tab_name in (LEADS_TAB, BOOKINGS_TAB):
            if tab_name not in existing_titles:
                add_requests.append(
                    {"addSheet": {"properties": {"title": tab_name}}}
                )

        if add_requests:
            service.spreadsheets().batchUpdate(
                spreadsheetId=self._sheet_id,
                body={"requests": add_requests},
            ).execute()

        # Ensure header rows exist on both tabs (only write if row 1 is empty).
        for tab_name, headers in (
            (LEADS_TAB, LEADS_HEADERS),
            (BOOKINGS_TAB, BOOKINGS_HEADERS),
        ):
            existing_header = (
                service.spreadsheets()
                .values()
                .get(spreadsheetId=self._sheet_id, range=f"{tab_name}!A1:Z1")
                .execute()
                .get("values")
            )
            if not existing_header:
                service.spreadsheets().values().update(
                    spreadsheetId=self._sheet_id,
                    range=f"{tab_name}!A1",
                    valueInputOption="RAW",
                    body={"values": [headers]},
                ).execute()

        self._tabs_ready = True

    def _upsert_lead_sync(self, platform: str, chat_id: str, values: list[str]) -> None:
        self._ensure_tabs_sync()
        service = self._get_service()
        col_data = (
            service.spreadsheets()
            .values()
            .get(spreadsheetId=self._sheet_id, range=f"{LEADS_TAB}!B:C")
            .execute()
            .get("values")
            or []
        )
        target_row_idx: int | None = None
        for idx, row in enumerate(col_data[1:], start=2):
            row_platform = row[0] if len(row) > 0 else ""
            row_chat_id = row[1] if len(row) > 1 else ""
            if row_platform == platform and row_chat_id == chat_id:
                target_row_idx = idx
                break

        if target_row_idx is not None:
            service.spreadsheets().values().update(
                spreadsheetId=self._sheet_id,
                range=f"{LEADS_TAB}!A{target_row_idx}",
                valueInputOption="RAW",
                body={"values": [values]},
            ).execute()
        else:
            service.spreadsheets().values().append(
                spreadsheetId=self._sheet_id,
                range=f"{LEADS_TAB}!A:I",
                valueInputOption="RAW",
                insertDataOption="INSERT_ROWS",
                body={"values": [values]},
            ).execute()

    def _upsert_booking_sync(self, booking_id: str, values: list[str]) -> None:
        self._ensure_tabs_sync()
        service = self._get_service()
        col_data = (
            service.spreadsheets()
            .values()
            .get(spreadsheetId=self._sheet_id, range=f"{BOOKINGS_TAB}!B:B")
            .execute()
            .get("values")
            or []
        )
        normalized_id = normalize_booking_id(booking_id)
        target_row_idx: int | None = None
        for idx, row in enumerate(col_data[1:], start=2):
            if row and normalize_booking_id(row[0]) == normalized_id:
                target_row_idx = idx
                break

        if target_row_idx is not None:
            service.spreadsheets().values().update(
                spreadsheetId=self._sheet_id,
                range=f"{BOOKINGS_TAB}!A{target_row_idx}",
                valueInputOption="RAW",
                body={"values": [values]},
            ).execute()
        else:
            service.spreadsheets().values().append(
                spreadsheetId=self._sheet_id,
                range=f"{BOOKINGS_TAB}!A:J",
                valueInputOption="RAW",
                insertDataOption="INSERT_ROWS",
                body={"values": [values]},
            ).execute()

    async def upsert_lead_row(
        self, platform: str, chat_id: str, values: list[str]
    ) -> None:
        try:
            await asyncio.to_thread(self._upsert_lead_sync, platform, chat_id, values)
            logger.info("Synced lead to Google Sheets platform=%s chat_id=%s", platform, chat_id)
        except SheetsAPIError:
            raise
        except HttpError as exc:
            logger.error("Google Sheets lead sync HTTP error status=%s", exc.resp.status)
            raise SheetsAPIError(f"Sheets API HTTP {exc.resp.status}") from exc
        except Exception as exc:
            logger.error("Google Sheets lead sync error=%s", type(exc).__name__)
            raise SheetsAPIError(f"Sheets API error: {type(exc).__name__}") from exc

    async def upsert_booking_row(self, booking_id: str, values: list[str]) -> None:
        try:
            await asyncio.to_thread(self._upsert_booking_sync, booking_id, values)
            logger.info("Synced booking to Google Sheets booking_id=%s", booking_id)
        except SheetsAPIError:
            raise
        except HttpError as exc:
            logger.error("Google Sheets booking sync HTTP error status=%s", exc.resp.status)
            raise SheetsAPIError(f"Sheets API HTTP {exc.resp.status}") from exc
        except Exception as exc:
            logger.error("Google Sheets booking sync error=%s", type(exc).__name__)
            raise SheetsAPIError(f"Sheets API error: {type(exc).__name__}") from exc
