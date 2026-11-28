"""Google Sheets credentials, headers, and row appends."""

import base64
import json
from pathlib import Path
from typing import Any

import pytest
import requests
from gspread.exceptions import APIError

from app.config import clear_settings_cache
from app.exceptions import ConfigurationError, ExternalServiceError
from app.schemas import SHEET_COLUMNS, SheetEntry
from app.sheets_service import append_entry, ensure_headers, load_service_account_credentials

_SCOPES = ["https://www.googleapis.com/auth/spreadsheets"]
_ENV = {
    "WHATSAPP_VERIFY_TOKEN": "verify-token",
    "WHATSAPP_ACCESS_TOKEN": "access-token",
    "WHATSAPP_PHONE_NUMBER_ID": "phone-number-id",
    "WHATSAPP_APP_SECRET": "app-secret",
    "ALLOWED_PHONE_NUMBER": "15551234567",
    "ANTHROPIC_API_KEY": "anthropic-key",
    "CLAUDE_MODEL": "claude-sonnet-4-6",
    "GOOGLE_SHEET_URL_OR_ID": "1AbC-def_123",
    "GOOGLE_WORKSHEET_NAME": "",
    "USER_TIMEZONE": "UTC",
    "SQLITE_DB_PATH": "./data/state.db",
    "SESSION_TTL_HOURS": "8",
}


def _apply_env(monkeypatch: pytest.MonkeyPatch, **overrides: str) -> None:
    values = dict(_ENV)
    values.update(overrides)
    for key, value in values.items():
        monkeypatch.setenv(key, value)
    clear_settings_cache()


def _encode(info: dict[str, str]) -> str:
    return base64.b64encode(json.dumps(info).encode()).decode()


class _Worksheet:
    def __init__(self, row: list[str] | None = None) -> None:
        self.row = list(row or [])
        self.inserted: list[list[str]] = []
        self.appended: list[tuple[list[Any], str | None]] = []

    def row_values(self, index: int) -> list[str]:
        assert index == 1
        return list(self.row)

    def insert_row(self, values: list[str], index: int = 1, **kwargs: Any) -> None:
        assert index == 1
        self.inserted.append(list(values))
        self.row = list(values)

    def append_row(self, values: list[Any], value_input_option: str | None = None) -> None:
        self.appended.append((list(values), value_input_option))


class _FailingWorksheet:
    def append_row(self, values: list[Any], value_input_option: str | None = None) -> None:
        response = requests.Response()
        response.status_code = 403
        response.encoding = "utf-8"
        response._content = json.dumps(
            {
                "error": {
                    "code": 403,
                    "message": "The caller does not have permission",
                    "status": "PERMISSION_DENIED",
                }
            }
        ).encode()
        raise APIError(response)


def _entry() -> SheetEntry:
    return SheetEntry(
        date="2026-01-01 12:00",
        resource="Thinking in Systems",
        page=0,
        snippet="A system is more than the sum of its parts.",
        core_concept="Feedback loops drive the outcome.",
    )


def test_credentials_load_from_base64(
    monkeypatch: pytest.MonkeyPatch,
    service_account_info: dict[str, str],
    tmp_path: Path,
) -> None:
    _apply_env(
        monkeypatch,
        GOOGLE_SERVICE_ACCOUNT_JSON_B64=_encode(service_account_info),
        GOOGLE_SERVICE_ACCOUNT_JSON_PATH=str(tmp_path / "missing.json"),
    )
    credentials = load_service_account_credentials()
    assert credentials.service_account_email == service_account_info["client_email"]
    assert credentials.scopes == _SCOPES


def test_credentials_load_from_file(
    monkeypatch: pytest.MonkeyPatch,
    service_account_info: dict[str, str],
    tmp_path: Path,
) -> None:
    path = tmp_path / "credentials.json"
    path.write_text(json.dumps(service_account_info), encoding="utf-8")
    _apply_env(
        monkeypatch,
        GOOGLE_SERVICE_ACCOUNT_JSON_B64="",
        GOOGLE_SERVICE_ACCOUNT_JSON_PATH=str(path),
    )
    credentials = load_service_account_credentials()
    assert credentials.service_account_email == service_account_info["client_email"]
    assert credentials.scopes == _SCOPES


def test_missing_credentials_raise_configuration_error(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    _apply_env(
        monkeypatch,
        GOOGLE_SERVICE_ACCOUNT_JSON_B64="",
        GOOGLE_SERVICE_ACCOUNT_JSON_PATH=str(tmp_path / "missing.json"),
    )
    with pytest.raises(ConfigurationError, match="GOOGLE_SERVICE_ACCOUNT_JSON_B64"):
        load_service_account_credentials()


@pytest.mark.asyncio
async def test_ensure_headers_inserts_once_on_an_empty_sheet() -> None:
    worksheet = _Worksheet()
    await ensure_headers(worksheet)
    assert worksheet.inserted == [list(SHEET_COLUMNS)]
    await ensure_headers(worksheet)
    assert worksheet.inserted == [list(SHEET_COLUMNS)]


@pytest.mark.asyncio
async def test_ensure_headers_leaves_an_existing_header_row() -> None:
    worksheet = _Worksheet(["Date", "Resource", "Page", "Snippet", "Core Concept"])
    await ensure_headers(worksheet)
    assert worksheet.inserted == []


@pytest.mark.asyncio
async def test_append_entry_uses_column_order_and_user_entered() -> None:
    worksheet = _Worksheet(list(SHEET_COLUMNS))
    entry = _entry()
    await append_entry(entry, worksheet)
    assert worksheet.appended == [
        (
            [entry.date, entry.resource, entry.page, entry.snippet, entry.core_concept],
            "USER_ENTERED",
        )
    ]
    assert worksheet.appended[0][0][2] == 0


@pytest.mark.asyncio
async def test_permission_denied_becomes_external_service_error(
    monkeypatch: pytest.MonkeyPatch,
    service_account_info: dict[str, str],
    tmp_path: Path,
) -> None:
    _apply_env(
        monkeypatch,
        GOOGLE_SERVICE_ACCOUNT_JSON_B64=_encode(service_account_info),
        GOOGLE_SERVICE_ACCOUNT_JSON_PATH=str(tmp_path / "missing.json"),
    )
    with pytest.raises(ExternalServiceError, match="403 Permission Denied") as caught:
        await append_entry(_entry(), _FailingWorksheet())
    message = str(caught.value)
    assert service_account_info["client_email"] in message
    assert "Editor" in message
