"""Google Sheets credentials, headers, and row appends."""

import base64
import json
import logging
from pathlib import Path
from typing import Any

import pytest
import requests
from gspread.exceptions import APIError

from app.config import clear_settings_cache
from app.exceptions import ConfigurationError, ExternalServiceError
from app.schemas import SHEET_COLUMNS, SheetEntry
from app.sheets_service import (
    EXPECTED_HEADERS,
    append_entry,
    ensure_headers,
    load_service_account_credentials,
)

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


def _entry(**overrides: Any) -> SheetEntry:
    payload: dict[str, Any] = {
        "date": "2026-01-01 12:00",
        "resource": "Thinking in Systems",
        "page_or_link": 0,
        "snippet": "A system is more than the sum of its parts.",
        "core_concept": "Feedback loops drive the outcome.",
        "action_item": "None",
        "priority": 3,
    }
    payload.update(overrides)
    return SheetEntry.model_validate(payload)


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
async def test_ensure_headers_inserts_the_bookmark_columns() -> None:
    assert EXPECTED_HEADERS == list(SHEET_COLUMNS)
    assert EXPECTED_HEADERS == [
        "Date",
        "Resource",
        "Author",
        "Page/Link",
        "Snippet",
        "Core Concept",
        "Action Item",
        "Priority",
    ]
    worksheet = _Worksheet()
    await ensure_headers(worksheet)
    assert worksheet.inserted == [EXPECTED_HEADERS]
    await ensure_headers(worksheet)
    assert worksheet.inserted == [EXPECTED_HEADERS]


@pytest.mark.asyncio
async def test_ensure_headers_warns_when_an_older_row_does_not_match(
    caplog: pytest.LogCaptureFixture,
) -> None:
    actual = ["Date", "Resource", "Page", "Snippet", "Core Concept"]
    worksheet = _Worksheet(actual)
    with caplog.at_level(logging.WARNING, logger="whatsapp_notetaker"):
        await ensure_headers(worksheet)
    assert worksheet.inserted == []
    assert "expected=" in caplog.text
    assert "Page/Link" in caplog.text
    assert "Action Item" in caplog.text
    assert "Priority" in caplog.text
    assert str(actual) in caplog.text


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("page_or_link", "action_item", "priority"),
    [
        (42, "To read", 4),
        (0, "None", 3),
        ("https://www.linkedin.com/posts/jane-doe-framework", "To watch", 5),
    ],
)
async def test_append_entry_writes_page_or_link_action_and_priority(
    page_or_link: str | int,
    action_item: str,
    priority: int,
) -> None:
    worksheet = _Worksheet(EXPECTED_HEADERS)
    entry = _entry(page_or_link=page_or_link, action_item=action_item, priority=priority)
    await append_entry(entry, worksheet)
    assert worksheet.appended == [
        (
            [
                entry.date,
                entry.resource,
                entry.author,
                page_or_link,
                entry.snippet,
                entry.core_concept,
                action_item,
                priority,
            ],
            "USER_ENTERED",
        )
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize("snippet", ["- A system is a set of parts.", '=HYPERLINK("https://x")'])
async def test_append_entry_escapes_formula_text(snippet: str) -> None:
    worksheet = _Worksheet(EXPECTED_HEADERS)
    entry = _entry(resource="- Thinking in Systems", author="=SUM(1,1)", snippet=snippet)
    await append_entry(entry, worksheet)
    row = worksheet.appended[0][0]
    assert row[1] == "'- Thinking in Systems"
    assert row[2] == "'=SUM(1,1)"
    assert row[4] == f"'{snippet}"
    assert row == [
        entry.date,
        "'- Thinking in Systems",
        "'=SUM(1,1)",
        entry.page_or_link,
        f"'{snippet}",
        entry.core_concept,
        entry.action_item,
        entry.priority,
    ]
    assert worksheet.appended[0][1] == "USER_ENTERED"


@pytest.mark.asyncio
async def test_append_entry_leaves_a_url_resource_unchanged() -> None:
    worksheet = _Worksheet(EXPECTED_HEADERS)
    url = "https://www.linkedin.com/posts/jane-doe-framework"
    await append_entry(_entry(resource=url, page_or_link=url), worksheet)
    row = worksheet.appended[0][0]
    assert row[1] == url
    assert row[2] == "Unknown"
    assert row[3] == url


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
