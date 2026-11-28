"""Shared fixtures. The service-account key exists only in memory for tests."""

import base64
import json
import os
from collections.abc import AsyncIterator
from pathlib import Path

import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from httpx import ASGITransport, AsyncClient

os.environ["TESTING"] = "true"


@pytest.fixture(scope="session")
def service_account_info() -> dict[str, str]:
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    private_key = key.private_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PrivateFormat.PKCS8,
        encryption_algorithm=serialization.NoEncryption(),
    ).decode()
    return {
        "type": "service_account",
        "project_id": "test-project",
        "private_key_id": "test-key",
        "private_key": private_key,
        "client_email": "sheets-test@example.com",
        "client_id": "1234567890",
        "token_uri": "https://oauth2.googleapis.com/token",
    }


def _test_env(
    sqlite_path: Path,
    service_account: dict[str, str],
    credential_path: Path,
) -> dict[str, str]:
    encoded = base64.b64encode(json.dumps(service_account).encode()).decode()
    return {
        "WHATSAPP_VERIFY_TOKEN": "verify-token",
        "WHATSAPP_ACCESS_TOKEN": "access-token",
        "WHATSAPP_PHONE_NUMBER_ID": "phone-number-id",
        "WHATSAPP_APP_SECRET": "app-secret",
        "ALLOWED_PHONE_NUMBER": "15551234567",
        "ANTHROPIC_API_KEY": "anthropic-key",
        "CLAUDE_MODEL": "claude-sonnet-4-6",
        "GOOGLE_SHEET_URL_OR_ID": "1AbC-def_123",
        "GOOGLE_WORKSHEET_NAME": "",
        "GOOGLE_SERVICE_ACCOUNT_JSON_PATH": str(credential_path),
        "GOOGLE_SERVICE_ACCOUNT_JSON_B64": encoded,
        "USER_TIMEZONE": "UTC",
        "SQLITE_DB_PATH": str(sqlite_path),
        "SESSION_TTL_HOURS": "8",
    }


@pytest.fixture
async def sqlite_db(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    service_account_info: dict[str, str],
) -> AsyncIterator[Path]:
    """Open an isolated SQLite file and attach it to the app."""
    from app.config import clear_settings_cache, get_settings
    from app.database import close_database, connect_database
    from app.main import app

    database_path = tmp_path / "webhook" / "state.db"
    environment = _test_env(database_path, service_account_info, tmp_path / "missing.json")
    for key, value in environment.items():
        monkeypatch.setenv(key, value)
    clear_settings_cache()
    connection = await connect_database(str(database_path))
    app.state.settings = get_settings()
    app.state.db = connection
    try:
        yield database_path
    finally:
        await close_database()
        app.state.db = None
        clear_settings_cache()


@pytest.fixture
async def client(sqlite_db: Path) -> AsyncIterator[AsyncClient]:
    """HTTP client for the app. Lifespan is managed by sqlite_db."""
    from app.main import app

    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as async_client:
        yield async_client
