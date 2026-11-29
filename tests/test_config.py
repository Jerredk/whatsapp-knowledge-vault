"""Configuration parsing, startup, and probes."""

import base64
import json
import logging
from collections.abc import Iterator
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from pydantic import ValidationError

import app.main as main_module
from app.config import Settings, clear_settings_cache, load_settings
from app.exceptions import ConfigurationError
from app.main import app
from app.sheets import build_sheets_client
from app.state import ensure_sqlite_parent

_VALID_ENV = {
    "WHATSAPP_VERIFY_TOKEN": "verify-token",
    "WHATSAPP_ACCESS_TOKEN": "access-token",
    "WHATSAPP_PHONE_NUMBER_ID": "phone-number-id",
    "WHATSAPP_APP_SECRET": "app-secret",
    "ALLOWED_PHONE_NUMBER": "15551234567",
    "ANTHROPIC_API_KEY": "anthropic-key",
    "CLAUDE_MODEL": "claude-sonnet-4-6",
    "GOOGLE_SHEET_URL_OR_ID": "1AbC-def_123",
    "GOOGLE_WORKSHEET_NAME": "",
    "GOOGLE_SERVICE_ACCOUNT_JSON_PATH": "./credentials.json",
    "GOOGLE_SERVICE_ACCOUNT_JSON_B64": "",
    "USER_TIMEZONE": "UTC",
    "SQLITE_DB_PATH": "./data/state.db",
    "DEFAULT_PRIORITY": "3",
}


def _encode(info: dict[str, str]) -> str:
    return base64.b64encode(json.dumps(info).encode()).decode()


def _apply_env(monkeypatch: pytest.MonkeyPatch, **overrides: str) -> None:
    values = dict(_VALID_ENV)
    values.update(overrides)
    for key, value in values.items():
        monkeypatch.setenv(key, value)
    clear_settings_cache()


def _settings(**overrides: object) -> Settings:
    values: dict[str, object] = {
        "whatsapp_verify_token": "verify-token",
        "whatsapp_access_token": "access-token",
        "whatsapp_phone_number_id": "phone-number-id",
        "whatsapp_app_secret": "app-secret",
        "allowed_phone_number": "15551234567",
        "anthropic_api_key": "anthropic-key",
        "google_sheet_url_or_id": "1AbC-def_123",
    }
    values.update(overrides)
    return Settings(**values)  # type: ignore[arg-type]


def test_spreadsheet_id_from_url() -> None:
    settings = _settings(
        google_sheet_url_or_id=(
            "https://docs.google.com/spreadsheets/d/1AbC-def_123/edit?usp=sharing"
        )
    )
    assert settings.google_spreadsheet_id == "1AbC-def_123"


def test_spreadsheet_id_from_published_url() -> None:
    settings = _settings(
        google_sheet_url_or_id=("https://docs.google.com/spreadsheets/d/e/2PACX-1a2b3c/pubhtml")
    )
    assert settings.google_spreadsheet_id == "2PACX-1a2b3c"


def test_spreadsheet_id_from_raw_value() -> None:
    settings = _settings(google_sheet_url_or_id="  1AbC-def_123  ")
    assert settings.google_spreadsheet_id == "1AbC-def_123"


@pytest.mark.parametrize(
    "raw",
    [
        "",
        "   ",
        "https://example.com/not-a-sheet",
        "not an id",
        "https://docs.google.com/spreadsheets/d/e",
    ],
)
def test_spreadsheet_id_rejects_empty_or_malformed(raw: str) -> None:
    settings = _settings(google_sheet_url_or_id=raw)
    with pytest.raises(ValueError):
        _ = settings.google_spreadsheet_id


def test_phone_normalization_strips_formatting() -> None:
    settings = _settings(allowed_phone_number="+61 412-345-678")
    assert settings.normalized_allowed_phone == "61412345678"


def test_phone_normalization_strips_parentheses() -> None:
    settings = _settings(allowed_phone_number="+1 (555) 123-4567")
    assert settings.normalized_allowed_phone == "15551234567"


def test_phone_normalization_strips_international_prefix() -> None:
    settings = _settings(allowed_phone_number="00 61 412-345-678")
    assert settings.normalized_allowed_phone == "61412345678"


@pytest.mark.parametrize("length", [7, 15])
def test_phone_accepts_e164_bounds(length: int) -> None:
    number = "1" * length
    assert _settings(allowed_phone_number=number).normalized_allowed_phone == number


@pytest.mark.parametrize("raw", ["", "12345", "+61 412", "not-a-phone", "1234567x", "1" * 16])
def test_phone_normalization_rejects_invalid(raw: str) -> None:
    settings = _settings(allowed_phone_number=raw)
    with pytest.raises(ValueError):
        _ = settings.normalized_allowed_phone


def test_timezone_accepts_iana_names() -> None:
    assert _settings(user_timezone="UTC").user_timezone == "UTC"
    assert _settings(user_timezone=" Australia/Sydney ").user_timezone == "Australia/Sydney"


def test_default_priority_is_three() -> None:
    assert _settings().default_priority == 3


@pytest.mark.parametrize("priority", [1, 5])
def test_default_priority_accepts_bounds(priority: int) -> None:
    assert _settings(default_priority=priority).default_priority == priority


@pytest.mark.parametrize("priority", [0, 6])
def test_default_priority_rejects_out_of_range(priority: int) -> None:
    with pytest.raises(ValidationError) as exc_info:
        _settings(default_priority=priority)
    assert "default_priority" in str(exc_info.value)


def test_timezone_rejects_unknown_name() -> None:
    with pytest.raises(ValidationError) as exc_info:
        _settings(user_timezone="Not/AZone")
    assert "USER_TIMEZONE" in str(exc_info.value)


def test_settings_hide_secrets() -> None:
    settings = _settings(google_service_account_json_b64="abcd")
    rendered = repr(settings)
    dumped = json.dumps(settings.model_dump())
    for secret in ("verify-token", "access-token", "app-secret", "anthropic-key", "abcd"):
        assert secret not in rendered
        assert secret not in dumped
    assert settings.model_dump()["whatsapp_access_token"] == "**********"


def test_service_account_b64_overrides_file(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    service_account_info: dict[str, str],
) -> None:
    file_info = dict(service_account_info)
    file_info["client_email"] = "file@example.com"
    path = tmp_path / "credentials.json"
    path.write_text(json.dumps(file_info), encoding="utf-8")
    b64_info = dict(service_account_info)
    b64_info["client_email"] = "b64@example.com"
    _apply_env(
        monkeypatch,
        GOOGLE_SERVICE_ACCOUNT_JSON_PATH=str(path),
        GOOGLE_SERVICE_ACCOUNT_JSON_B64=_encode(b64_info),
        SQLITE_DB_PATH=str(tmp_path / "state.db"),
    )
    settings = load_settings()
    assert settings.google_service_account_info()["client_email"] == "b64@example.com"


def test_service_account_file_is_used_when_b64_is_empty(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    service_account_info: dict[str, str],
) -> None:
    path = tmp_path / "credentials.json"
    path.write_text(json.dumps(service_account_info), encoding="utf-8")
    _apply_env(
        monkeypatch,
        GOOGLE_SERVICE_ACCOUNT_JSON_PATH=str(path),
        GOOGLE_SERVICE_ACCOUNT_JSON_B64="",
        SQLITE_DB_PATH=str(tmp_path / "state.db"),
    )
    settings = load_settings()
    assert settings.google_service_account_info()["client_email"] == "sheets-test@example.com"


@pytest.mark.parametrize(
    ("path_suffix", "b64", "match"),
    [
        ("missing.json", "", "not found"),
        ("credentials.json", "%%%", "GOOGLE_SERVICE_ACCOUNT_JSON_B64"),
    ],
)
def test_service_account_errors(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    path_suffix: str,
    b64: str,
    match: str,
) -> None:
    path = tmp_path / path_suffix
    if path_suffix == "credentials.json":
        path.mkdir()
    _apply_env(
        monkeypatch,
        GOOGLE_SERVICE_ACCOUNT_JSON_PATH=str(path),
        GOOGLE_SERVICE_ACCOUNT_JSON_B64=b64,
        SQLITE_DB_PATH=str(tmp_path / "state.db"),
    )
    with pytest.raises(ConfigurationError, match=match):
        load_settings()


def test_service_account_directory_is_rejected(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    directory = tmp_path / "credentials.json"
    directory.mkdir()
    _apply_env(
        monkeypatch,
        GOOGLE_SERVICE_ACCOUNT_JSON_PATH=str(directory),
        GOOGLE_SERVICE_ACCOUNT_JSON_B64="",
        SQLITE_DB_PATH=str(tmp_path / "state.db"),
    )
    with pytest.raises(ConfigurationError, match="directory"):
        load_settings()


def test_build_sheets_client(service_account_info: dict[str, str]) -> None:
    client = build_sheets_client(service_account_info)
    assert client is not None


def test_ensure_sqlite_parent_creates_directory(tmp_path: Path) -> None:
    target = tmp_path / "nested" / "state.db"
    assert ensure_sqlite_parent(str(target)) == target
    assert target.parent.is_dir()
    assert not target.exists()


def test_configure_logging_leaves_root_handlers() -> None:
    root = logging.getLogger()
    sentinel = logging.NullHandler()
    root.addHandler(sentinel)
    previous = main_module._LOGGING_CONFIGURED
    main_module._LOGGING_CONFIGURED = False
    try:
        main_module.configure_logging()
        assert sentinel in root.handlers
    finally:
        root.removeHandler(sentinel)
        main_module._LOGGING_CONFIGURED = previous or True


@pytest.fixture
def configured_env(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    service_account_info: dict[str, str],
) -> Iterator[Path]:
    db_path = tmp_path / "nested" / "state.db"
    _apply_env(
        monkeypatch,
        GOOGLE_SERVICE_ACCOUNT_JSON_B64=_encode(service_account_info),
        GOOGLE_SERVICE_ACCOUNT_JSON_PATH=str(tmp_path / "missing.json"),
        SQLITE_DB_PATH=str(db_path),
    )
    yield db_path
    clear_settings_cache()


def test_health_and_ready(configured_env: Path) -> None:
    db_path = configured_env
    with TestClient(app) as client:
        health = client.get("/health")
        ready = client.get("/ready")
        assert health.status_code == 200
        assert health.json() == {"status": "ok"}
        assert ready.status_code == 200
        assert ready.json() == {"status": "ok"}
        assert db_path.is_file()

        live_db = app.state.db
        app.state.db = None
        missing_db = client.get("/ready")
        app.state.db = live_db

        live_sheets = app.state.sheets
        app.state.sheets = None
        missing_sheets = client.get("/ready")
        app.state.sheets = live_sheets

    assert missing_db.status_code == 503
    assert missing_db.json() == {"status": "not_ready"}
    assert missing_sheets.status_code == 503
    assert missing_sheets.json() == {"status": "not_ready"}
