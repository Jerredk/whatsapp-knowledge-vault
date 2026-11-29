"""Append completed bookmarks to Google Sheets without blocking the event loop."""

import asyncio
import logging
from typing import Any
from urllib.parse import urlparse

import gspread
from google.auth.exceptions import GoogleAuthError
from google.oauth2.service_account import Credentials

from app.config import get_settings
from app.exceptions import ConfigurationError, ExternalServiceError
from app.schemas import SheetEntry

logger = logging.getLogger("whatsapp_notetaker")

_SCOPES = ["https://www.googleapis.com/auth/spreadsheets"]
EXPECTED_HEADERS = [
    "Date",
    "Resource",
    "Author",
    "Page/Link",
    "Snippet",
    "Core Concept",
    "Action Item",
    "Priority",
]
_FORMULA_PREFIXES = ("=", "+", "-", "@")


def load_service_account_credentials() -> Credentials:
    """Build Sheets credentials from base64 JSON or the service-account file."""
    try:
        info = get_settings().google_service_account_info()
        return Credentials.from_service_account_info(info, scopes=_SCOPES)
    except ConfigurationError:
        raise
    except (ValueError, GoogleAuthError, OSError) as exc:
        raise ConfigurationError(
            "Google Sheets credentials could not be loaded. Set "
            "GOOGLE_SERVICE_ACCOUNT_JSON_B64 to the base64-encoded service-account "
            "JSON, or set GOOGLE_SERVICE_ACCOUNT_JSON_PATH to a readable JSON file. "
            "Then share the spreadsheet with that account's client_email as an Editor."
        ) from exc


async def ensure_headers(worksheet: Any | None = None) -> None:
    """Insert the bookmark headers on an empty sheet, or warn when row 1 differs."""
    try:
        if worksheet is None:
            await asyncio.to_thread(_ensure_headers_sync)
            return
        await asyncio.to_thread(_verify_or_insert_headers, worksheet)
    except gspread.exceptions.APIError as exc:
        raise _sheets_error(exc) from exc


async def append_entry(entry: SheetEntry, worksheet: Any | None = None) -> None:
    """Append one bookmark. Pages stay integers and values use USER_ENTERED."""
    row = [
        entry.date,
        _literal_text(entry.resource),
        _literal_text(entry.author),
        entry.page_or_link,
        _literal_text(entry.snippet),
        entry.core_concept,
        entry.action_item,
        entry.priority,
    ]
    try:
        if worksheet is None:
            await asyncio.to_thread(_append_sync, row)
            return
        await asyncio.to_thread(_append_row, worksheet, row)
    except gspread.exceptions.APIError as exc:
        raise _sheets_error(exc) from exc


def _ensure_headers_sync() -> None:
    _verify_or_insert_headers(_open_worksheet())


def _append_sync(row: list[Any]) -> None:
    _append_row(_open_worksheet(), row)


def _open_worksheet() -> gspread.Worksheet:
    credentials = load_service_account_credentials()
    client = gspread.authorize(credentials)
    settings = get_settings()
    try:
        spreadsheet = client.open_by_key(settings.google_spreadsheet_id)
        name = settings.google_worksheet_name
        if name:
            return spreadsheet.worksheet(name)
        return spreadsheet.sheet1
    except gspread.exceptions.APIError as exc:
        raise _sheets_error(exc) from exc
    except (gspread.exceptions.SpreadsheetNotFound, gspread.exceptions.WorksheetNotFound) as exc:
        email = _service_account_email()
        raise ExternalServiceError(
            "Google Sheets worksheet could not be opened. Share the spreadsheet with "
            f"{email} as an Editor, and set GOOGLE_WORKSHEET_NAME when the notes "
            "are not on the first tab."
        ) from exc


def _verify_or_insert_headers(worksheet: Any) -> None:
    headers = worksheet.row_values(1)
    if _row_is_empty(headers):
        worksheet.insert_row(list(EXPECTED_HEADERS), index=1)
        return
    actual = list(headers)
    if actual != EXPECTED_HEADERS:
        logger.warning(
            "worksheet headers do not match the bookmark columns. expected=%s actual=%s. "
            "Update row 1 before relying on Page/Link, Action Item, and Priority. "
            "Rows still append in the expected order.",
            EXPECTED_HEADERS,
            actual,
        )


def _append_row(worksheet: Any, row: list[Any]) -> None:
    worksheet.append_row(row, value_input_option="USER_ENTERED")


def _row_is_empty(headers: list[Any]) -> bool:
    return not any(str(cell).strip() for cell in headers)


def _literal_text(value: str) -> str:
    """Keep a quote or title from being evaluated as a Sheets formula."""
    if _is_http_url(value):
        return value
    if value.startswith(_FORMULA_PREFIXES):
        return f"'{value}"
    return value


def _is_http_url(value: str) -> bool:
    parsed = urlparse(value.strip())
    return parsed.scheme.casefold() in {"http", "https"} and bool(parsed.netloc)


def _sheets_error(exc: gspread.exceptions.APIError) -> ExternalServiceError:
    email = _service_account_email()
    detail = ""
    message = exc.error.get("message") if isinstance(exc.error, dict) else None
    if isinstance(message, str) and message:
        detail = f" {message[:200]}"
    if exc.code == 403:
        return ExternalServiceError(
            "Google Sheets denied access (403 Permission Denied)."
            f"{detail} Share the spreadsheet with {email} as an Editor."
        )
    return ExternalServiceError(
        f"Google Sheets request failed ({exc.code}).{detail} "
        f"If this is a permissions error, share the spreadsheet with {email} as an Editor."
    )


def _service_account_email() -> str:
    try:
        email = get_settings().google_service_account_info().get("client_email")
    except (ConfigurationError, ValueError, OSError):
        return "the service account client_email"
    if isinstance(email, str) and email:
        return email
    return "the service account client_email"
