"""Environment-backed settings. No account-specific values live in this module."""

import base64
import json
import re
from functools import lru_cache
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from cryptography.hazmat.primitives.serialization import load_pem_private_key
from pydantic import Field, SecretStr, ValidationError, field_serializer, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

from app.exceptions import ConfigurationError

_PHONE_FORMATTING = re.compile(r"[+\-()\s]")
_SHEETS_PUBLISHED_ID = re.compile(r"/spreadsheets/d/e/([a-zA-Z0-9-_]+)")
_SHEETS_URL_ID = re.compile(r"/spreadsheets/d/([a-zA-Z0-9-_]+)")
_RAW_SHEET_ID = re.compile(r"^[a-zA-Z0-9-_]+$")
_MIN_PHONE_DIGITS = 7
_MAX_PHONE_DIGITS = 15
_SERVICE_ACCOUNT_KEYS = ("type", "client_email", "private_key", "token_uri")
_SECRET_FIELDS = (
    "whatsapp_verify_token",
    "whatsapp_access_token",
    "whatsapp_app_secret",
    "anthropic_api_key",
    "google_service_account_json_b64",
)


def normalize_phone_number(raw: str) -> str:
    """Strip formatting and a leading 00 prefix. The result is 7 to 15 digits."""
    digits = _PHONE_FORMATTING.sub("", raw.strip())
    if digits.isdigit() and digits.startswith("00"):
        digits = digits[2:]
    if not digits.isdigit() or not _MIN_PHONE_DIGITS <= len(digits) <= _MAX_PHONE_DIGITS:
        raise ValueError(
            "Phone number must contain 7 to 15 digits after removing +, spaces, dashes, "
            "and parentheses. A leading 00 prefix is removed."
        )
    return digits


def format_settings_errors(exc: ValidationError) -> str:
    """Turn a pydantic validation error into a list of environment variables to fix."""
    lines = [
        "Invalid configuration. Set the variables below in the environment or in .env:"
    ]
    for error in exc.errors():
        location = [str(part) for part in error["loc"] if part != "__root__"]
        name = "_".join(location).upper() if location else "SETTINGS"
        lines.append(f"- {name}: {error['msg']}")
    return "\n".join(lines)


def _require_service_account(parsed: object, source: str) -> dict[str, Any]:
    if not isinstance(parsed, dict):
        raise ValueError(f"{source} must be a JSON object.")
    missing = [key for key in _SERVICE_ACCOUNT_KEYS if not parsed.get(key)]
    if missing:
        raise ValueError(f"{source} is missing {', '.join(missing)}.")
    if parsed.get("type") != "service_account":
        raise ValueError(f"{source} type must be service_account.")
    private_key = parsed["private_key"]
    if not isinstance(private_key, str):
        raise ValueError(f"{source} private_key must be a string.")
    try:
        load_pem_private_key(private_key.encode(), password=None)
    except (ValueError, TypeError) as exc:
        raise ValueError(f"{source} private_key is not a PEM private key.") from exc
    return parsed


class Settings(BaseSettings):
    """Runtime configuration loaded from the environment."""

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    whatsapp_verify_token: SecretStr = Field(min_length=1)
    whatsapp_access_token: SecretStr = Field(min_length=1)
    whatsapp_phone_number_id: str = Field(min_length=1)
    whatsapp_app_secret: SecretStr = Field(min_length=1)
    allowed_phone_number: str
    anthropic_api_key: SecretStr = Field(min_length=1)
    claude_model: str = "claude-sonnet-4-6"
    google_sheet_url_or_id: str
    google_worksheet_name: str | None = None
    google_service_account_json_path: str = "./credentials.json"
    google_service_account_json_b64: SecretStr | None = None
    user_timezone: str = "UTC"
    sqlite_db_path: str = "./data/state.db"
    session_ttl_hours: int = Field(default=8, ge=1)

    @field_serializer(*_SECRET_FIELDS)
    def hide_secrets(self, value: SecretStr | None) -> str | None:
        if value is None:
            return None
        return "**********"

    @field_validator(
        "whatsapp_verify_token",
        "whatsapp_access_token",
        "whatsapp_phone_number_id",
        "whatsapp_app_secret",
        "anthropic_api_key",
        "claude_model",
        "google_service_account_json_path",
        "sqlite_db_path",
        mode="before",
    )
    @classmethod
    def strip_required_text(cls, value: object) -> object:
        if isinstance(value, SecretStr):
            value = value.get_secret_value()
        if not isinstance(value, str):
            return value
        stripped = value.strip()
        if not stripped:
            raise ValueError("must not be empty")
        return stripped

    @field_validator("google_worksheet_name", mode="before")
    @classmethod
    def blank_worksheet_is_none(cls, value: object) -> object:
        if value is None:
            return None
        if isinstance(value, str):
            stripped = value.strip()
            return stripped or None
        return value

    @field_validator("google_service_account_json_b64", mode="before")
    @classmethod
    def blank_b64_is_none(cls, value: object) -> object:
        if value is None:
            return None
        if isinstance(value, SecretStr):
            value = value.get_secret_value()
        if isinstance(value, str):
            stripped = "".join(value.split())
            return stripped or None
        return value

    @field_validator("user_timezone")
    @classmethod
    def timezone_must_be_iana(cls, value: str) -> str:
        name = value.strip()
        if not name:
            raise ValueError(
                "USER_TIMEZONE is empty. Use an IANA name such as UTC or Australia/Sydney."
            )
        try:
            ZoneInfo(name)
        except ZoneInfoNotFoundError as exc:
            raise ValueError(
                f"USER_TIMEZONE {name!r} is not a valid IANA timezone. "
                "Use a name such as UTC or Australia/Sydney."
            ) from exc
        return name

    @property
    def normalized_allowed_phone(self) -> str:
        """Return ALLOWED_PHONE_NUMBER as 7 to 15 digits."""
        try:
            return normalize_phone_number(self.allowed_phone_number)
        except ValueError as exc:
            raise ValueError(
                "ALLOWED_PHONE_NUMBER must contain 7 to 15 digits after removing +, "
                "spaces, dashes, and parentheses. A leading 00 prefix is removed. "
                f"Received {self.allowed_phone_number!r}."
            ) from exc

    @property
    def google_spreadsheet_id(self) -> str:
        """Return the spreadsheet ID from a raw ID or a Google Sheets browser URL."""
        raw = self.google_sheet_url_or_id.strip()
        if not raw:
            raise ValueError(
                "GOOGLE_SHEET_URL_OR_ID is empty. Paste a Google Sheets URL "
                "or the spreadsheet ID."
            )
        published = _SHEETS_PUBLISHED_ID.search(raw)
        if published:
            return published.group(1)
        url_match = _SHEETS_URL_ID.search(raw)
        if url_match:
            sheet_id = url_match.group(1)
            if sheet_id == "e":
                raise ValueError(
                    "GOOGLE_SHEET_URL_OR_ID is a published Google Sheets link without "
                    "a document id after /spreadsheets/d/e/."
                )
            return sheet_id
        if "://" in raw or "/" in raw:
            raise ValueError(
                "GOOGLE_SHEET_URL_OR_ID is not a Google Sheets URL or a spreadsheet ID. "
                "Use https://docs.google.com/spreadsheets/d/<id> or the raw ID."
            )
        if _RAW_SHEET_ID.fullmatch(raw) is None:
            raise ValueError(
                "GOOGLE_SHEET_URL_OR_ID contains characters that cannot appear in a "
                "spreadsheet ID. Use the value between /spreadsheets/d/ and the next slash."
            )
        return raw

    def google_service_account_info(self) -> dict[str, Any]:
        """Load the service account from base64 JSON, or from the file when base64 is unset."""
        encoded = self.google_service_account_json_b64
        if encoded is not None:
            try:
                raw = base64.b64decode(encoded.get_secret_value(), validate=True)
                parsed = json.loads(raw)
            except (ValueError, json.JSONDecodeError) as exc:
                raise ValueError(
                    "GOOGLE_SERVICE_ACCOUNT_JSON_B64 is not valid base64-encoded JSON."
                ) from exc
            return _require_service_account(parsed, "GOOGLE_SERVICE_ACCOUNT_JSON_B64")

        path = Path(self.google_service_account_json_path)
        if path.is_dir():
            raise ValueError(
                f"{path} is a directory. Provide a service-account JSON file or set "
                "GOOGLE_SERVICE_ACCOUNT_JSON_B64."
            )
        if not path.is_file():
            raise ValueError(
                "Google service account JSON was not found at "
                f"{path}. Create that file or set GOOGLE_SERVICE_ACCOUNT_JSON_B64."
            )
        try:
            parsed = json.loads(path.read_text(encoding="utf-8"))
        except json.JSONDecodeError as exc:
            raise ValueError(f"{path} does not contain JSON.") from exc
        return _require_service_account(parsed, "GOOGLE_SERVICE_ACCOUNT_JSON_PATH")


def load_settings() -> Settings:
    """Load settings and fail with an actionable ConfigurationError when they are invalid."""
    try:
        settings = Settings()
    except ValidationError as exc:
        raise ConfigurationError(format_settings_errors(exc)) from exc
    try:
        _phone = settings.normalized_allowed_phone
        _spreadsheet_id = settings.google_spreadsheet_id
        _service_account = settings.google_service_account_info()
    except ValueError as exc:
        raise ConfigurationError(str(exc)) from exc
    return settings


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    """Return the process-wide settings object."""
    return load_settings()


def clear_settings_cache() -> None:
    """Drop the cached settings so tests can reload the environment."""
    get_settings.cache_clear()
