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
    "Last Daily Reminder At",
    "One Hour Reminder Sent",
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
            elif tab_name == BOOKINGS_TAB and len(existing_header[0]) < len(BOOKINGS_HEADERS):
                # Idempotently add columns K & L headers on existing Bookings sheets.
                start_col = len(existing_header[0])
                missing_headers = BOOKINGS_HEADERS[start_col:]
                start_letter = chr(ord("A") + start_col)
                service.spreadsheets().values().update(
                    spreadsheetId=self._sheet_id,
                    range=f"{BOOKINGS_TAB}!{start_letter}1",
                    valueInputOption="RAW",
                    body={"values": [missing_headers]},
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
            # Write only A:J so reminder tracking columns K & L are preserved.
            service.spreadsheets().values().update(
                spreadsheetId=self._sheet_id,
                range=f"{BOOKINGS_TAB}!A{target_row_idx}:J{target_row_idx}",
                valueInputOption="RAW",
                body={"values": [values[:10]]},
            ).execute()
        else:
            row_with_flags = list(values[:10])
            while len(row_with_flags) < 10:
                row_with_flags.append("")
            row_with_flags.extend(["", "false"])
            service.spreadsheets().values().append(
                spreadsheetId=self._sheet_id,
                range=f"{BOOKINGS_TAB}!A:L",
                valueInputOption="RAW",
                insertDataOption="INSERT_ROWS",
                body={"values": [row_with_flags]},
            ).execute()

    def _fetch_booking_rows_sync(self) -> list[dict[str, str]]:
        self._ensure_tabs_sync()
        service = self._get_service()
        rows = (
            service.spreadsheets()
            .values()
            .get(spreadsheetId=self._sheet_id, range=f"{BOOKINGS_TAB}!A2:L")
            .execute()
            .get("values")
            or []
        )
        results: list[dict[str, str]] = []
        for row in rows:
            def _col(idx: int) -> str:
                return str(row[idx]).strip() if idx < len(row) and row[idx] is not None else ""

            booking_id = _col(1)
            if not booking_id:
                continue
            results.append(
                {
                    "updated_at": _col(0),
                    "booking_id": booking_id,
                    "event_id": _col(2),
                    "platform": _col(3).lower(),
                    "chat_id": _col(4),
                    "customer_name": _col(5),
                    "phone": _col(6),
                    "service": _col(7),
                    "slot_ist": _col(8),
                    "status": _col(9).lower(),
                    "last_daily_reminder_at": _col(10),
                    "one_hour_reminder_sent": _col(11),
                }
            )
        return results

    def _update_booking_reminder_columns_sync(
        self,
        booking_id: str,
        last_daily_reminder_at: str | None = None,
        one_hour_reminder_sent: bool | None = None,
    ) -> bool:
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
        if target_row_idx is None:
            logger.error(
                "Google Sheets reminder flag update failed: booking_id=%s not found in %s tab",
                normalized_id,
                BOOKINGS_TAB,
            )
            return False

        if last_daily_reminder_at is not None:
            service.spreadsheets().values().update(
                spreadsheetId=self._sheet_id,
                range=f"{BOOKINGS_TAB}!K{target_row_idx}",
                valueInputOption="RAW",
                body={"values": [[last_daily_reminder_at]]},
            ).execute()
        if one_hour_reminder_sent is not None:
            service.spreadsheets().values().update(
                spreadsheetId=self._sheet_id,
                range=f"{BOOKINGS_TAB}!L{target_row_idx}",
                valueInputOption="RAW",
                body={"values": [["true" if one_hour_reminder_sent else "false"]]},
            ).execute()
        return True

    async def fetch_booking_rows(self) -> list[dict[str, str]]:
        try:
            return await asyncio.to_thread(self._fetch_booking_rows_sync)
        except SheetsAPIError:
            raise
        except HttpError as exc:
            logger.error("Google Sheets booking read HTTP error status=%s", exc.resp.status)
            raise SheetsAPIError(f"Sheets API HTTP {exc.resp.status}") from exc
        except Exception as exc:
            logger.error("Google Sheets booking read error=%s", type(exc).__name__)
            raise SheetsAPIError(f"Sheets API error: {type(exc).__name__}") from exc

    async def update_booking_reminder_columns(
        self,
        booking_id: str,
        last_daily_reminder_at: str | None = None,
        one_hour_reminder_sent: bool | None = None,
    ) -> bool:
        try:
            return await asyncio.to_thread(
                self._update_booking_reminder_columns_sync,
                booking_id,
                last_daily_reminder_at,
                one_hour_reminder_sent,
            )
        except SheetsAPIError:
            raise
        except HttpError as exc:
            logger.error(
                "Google Sheets reminder flag update HTTP error booking_id=%s status=%s",
                booking_id,
                exc.resp.status,
            )
            raise SheetsAPIError(f"Sheets API HTTP {exc.resp.status}") from exc
        except Exception as exc:
            logger.error(
                "Google Sheets reminder flag update error booking_id=%s error=%s",
                booking_id,
                type(exc).__name__,
            )
            raise SheetsAPIError(f"Sheets API error: {type(exc).__name__}") from exc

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
