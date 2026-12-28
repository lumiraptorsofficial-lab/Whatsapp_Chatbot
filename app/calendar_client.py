"""Google Calendar API v3 async wrapper (thread-offloaded for FastAPI).

Uses official endpoints and fields:
- events.list (singleEvents=True, orderBy="startTime", privateExtendedProperty)
- events.insert
- events.patch
- events.delete
"""

from __future__ import annotations

import asyncio
import logging
from typing import Any, Protocol

from googleapiclient.discovery import build
from googleapiclient.errors import HttpError

from app.config import Settings
from app.google_auth import GoogleConfigError, load_service_account_credentials

logger = logging.getLogger(__name__)

CALENDAR_SCOPES = ("https://www.googleapis.com/auth/calendar",)


class CalendarAPIError(RuntimeError):
    """Raised when Google Calendar API calls fail or are misconfigured."""


class CalendarClientProtocol(Protocol):
    """Interface implemented by GoogleCalendarClient and test fakes."""

    async def list_events(
        self,
        time_min: str,
        time_max: str | None = None,
        private_extended_properties: list[str] | None = None,
    ) -> list[dict[str, Any]]: ...

    async def insert_event(self, body: dict[str, Any]) -> dict[str, Any]: ...

    async def patch_event(
        self, event_id: str, body: dict[str, Any]
    ) -> dict[str, Any]: ...

    async def delete_event(self, event_id: str) -> None: ...


class GoogleCalendarClient:
    """Thread-safe lazy Google Calendar API v3 client using a service account."""

    def __init__(self, settings: Settings) -> None:
        self._settings = settings
        self._calendar_id = (settings.google_calendar_id or "").strip()
        self._service: Any | None = None

    def _get_service(self) -> Any:
        if not self._calendar_id:
            raise CalendarAPIError("GOOGLE_CALENDAR_ID is not configured.")
        if self._service is None:
            try:
                creds = load_service_account_credentials(
                    self._settings, scopes=CALENDAR_SCOPES
                )
            except GoogleConfigError as exc:
                raise CalendarAPIError(str(exc)) from exc
            self._service = build(
                "calendar", "v3", credentials=creds, cache_discovery=False
            )
        return self._service

    def _list_events_sync(
        self,
        time_min: str,
        time_max: str | None,
        private_extended_properties: list[str] | None,
    ) -> list[dict[str, Any]]:
        service = self._get_service()
        items: list[dict[str, Any]] = []
        page_token: str | None = None

        while True:
            kwargs: dict[str, Any] = {
                "calendarId": self._calendar_id,
                "singleEvents": True,
                "orderBy": "startTime",
                "timeMin": time_min,
            }
            if time_max:
                kwargs["timeMax"] = time_max
            if private_extended_properties:
                kwargs["privateExtendedProperty"] = private_extended_properties
            if page_token:
                kwargs["pageToken"] = page_token

            resp = service.events().list(**kwargs).execute()
            items.extend(resp.get("items") or [])
            page_token = resp.get("nextPageToken")
            if not page_token:
                break
        return items

    async def list_events(
        self,
        time_min: str,
        time_max: str | None = None,
        private_extended_properties: list[str] | None = None,
    ) -> list[dict[str, Any]]:
        try:
            return await asyncio.to_thread(
                self._list_events_sync,
                time_min,
                time_max,
                private_extended_properties,
            )
        except CalendarAPIError:
            raise
        except HttpError as exc:
            logger.error("Google Calendar list_events HTTP error status=%s", exc.resp.status)
            raise CalendarAPIError(f"Calendar API HTTP {exc.resp.status}") from exc
        except Exception as exc:
            logger.error("Google Calendar list_events error=%s", type(exc).__name__)
            raise CalendarAPIError(f"Calendar API error: {type(exc).__name__}") from exc

    async def insert_event(self, body: dict[str, Any]) -> dict[str, Any]:
        def _run() -> dict[str, Any]:
            return (
                self._get_service()
                .events()
                .insert(calendarId=self._calendar_id, body=body)
                .execute()
            )

        try:
            return await asyncio.to_thread(_run)
        except CalendarAPIError:
            raise
        except HttpError as exc:
            logger.error("Google Calendar insert_event HTTP error status=%s", exc.resp.status)
            raise CalendarAPIError(f"Calendar API HTTP {exc.resp.status}") from exc
        except Exception as exc:
            logger.error("Google Calendar insert_event error=%s", type(exc).__name__)
            raise CalendarAPIError(f"Calendar API error: {type(exc).__name__}") from exc

    async def patch_event(self, event_id: str, body: dict[str, Any]) -> dict[str, Any]:
        def _run() -> dict[str, Any]:
            return (
                self._get_service()
                .events()
                .patch(calendarId=self._calendar_id, eventId=event_id, body=body)
                .execute()
            )

        try:
            return await asyncio.to_thread(_run)
        except CalendarAPIError:
            raise
        except HttpError as exc:
            logger.error("Google Calendar patch_event HTTP error status=%s", exc.resp.status)
            raise CalendarAPIError(f"Calendar API HTTP {exc.resp.status}") from exc
        except Exception as exc:
            logger.error("Google Calendar patch_event error=%s", type(exc).__name__)
            raise CalendarAPIError(f"Calendar API error: {type(exc).__name__}") from exc

    async def delete_event(self, event_id: str) -> None:
        def _run() -> None:
            self._get_service().events().delete(
                calendarId=self._calendar_id, eventId=event_id
            ).execute()

        try:
            await asyncio.to_thread(_run)
        except CalendarAPIError:
            raise
        except HttpError as exc:
            logger.error("Google Calendar delete_event HTTP error status=%s", exc.resp.status)
            raise CalendarAPIError(f"Calendar API HTTP {exc.resp.status}") from exc
        except Exception as exc:
            logger.error("Google Calendar delete_event error=%s", type(exc).__name__)
            raise CalendarAPIError(f"Calendar API error: {type(exc).__name__}") from exc
