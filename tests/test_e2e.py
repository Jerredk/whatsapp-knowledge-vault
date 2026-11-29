"""HTTP webhook through extraction, Sheets, and the WhatsApp reply."""

import hashlib
import hmac
import json
import shutil
import subprocess
import sys
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx

from app.claude_service import TOOL_NAME, ClaudeService
from app.database import get_session
from app.schemas import SHEET_DATETIME_FORMAT

_SECRET = "app-secret"
_PHONE = "15551234567"
_BOOK = "Thinking in Systems"
_QUOTE = "A system is more than the sum of its parts."
_URL = "https://example.com/notes"
_URL_TIME = 1_735_689_600
_BOOK_TIME = _URL_TIME + 60
_PAGE_TIME = _BOOK_TIME + 60
_IMAGE_TIME = _PAGE_TIME + 60
_ROOT = Path(__file__).resolve().parents[1]


def _sign(body: bytes) -> dict[str, str]:
    digest = hmac.new(_SECRET.encode(), body, hashlib.sha256).hexdigest()
    return {"X-Hub-Signature-256": f"sha256={digest}"}


def _envelope(message: dict[str, Any]) -> bytes:
    payload = {
        "object": "whatsapp_business_account",
        "entry": [{"changes": [{"value": {"messages": [message]}}]}],
    }
    return json.dumps(payload).encode()


def _text(message_id: str, text: str, timestamp: int) -> bytes:
    return _envelope(
        {
            "from": _PHONE,
            "id": message_id,
            "timestamp": str(timestamp),
            "type": "text",
            "text": {"body": text},
        }
    )


def _image(message_id: str, media_id: str, timestamp: int) -> bytes:
    return _envelope(
        {
            "from": _PHONE,
            "id": message_id,
            "timestamp": str(timestamp),
            "type": "image",
            "image": {"id": media_id, "mime_type": "image/jpeg"},
        }
    )


def _sheet_date(timestamp: int) -> str:
    moment = datetime.fromtimestamp(timestamp, tz=UTC)
    return moment.strftime(SHEET_DATETIME_FORMAT)


def _text_blocks(content: Any) -> tuple[bool, str]:
    if isinstance(content, str):
        return False, content
    saw_image = False
    parts: list[str] = []
    for block in content:
        if not isinstance(block, dict):
            continue
        if block.get("type") == "image":
            saw_image = True
        if block.get("type") == "text" and isinstance(block.get("text"), str):
            parts.append(block["text"])
    return saw_image, "\n".join(parts)


def _tool_message(payload: dict[str, Any]) -> SimpleNamespace:
    block = SimpleNamespace(type="tool_use", name=TOOL_NAME, input=payload)
    return SimpleNamespace(content=[block])


def _extraction_for(content: Any) -> dict[str, Any]:
    saw_image, text = _text_blocks(content)
    if saw_image:
        return {
            "resource": None,
            "resource_type": "unknown",
            "page": 12,
            "cleaned_snippet": "Highlighted lines about stocks and flows.",
            "core_concept": "Stocks change through flows.",
            "is_new_resource": False,
        }
    stripped = text.strip()
    if stripped == "0":
        return {
            "resource": None,
            "resource_type": "unknown",
            "page": None,
            "cleaned_snippet": "dropped",
            "core_concept": "dropped",
            "is_new_resource": False,
        }
    if "http://" in text or "https://" in text:
        return {
            "resource": _URL,
            "resource_type": "url",
            "page": None,
            "cleaned_snippet": "A short web note about loops.",
            "core_concept": "Loops compound.",
            "is_new_resource": True,
        }
    return {
        "resource": _BOOK,
        "resource_type": "book",
        "page": None,
        "cleaned_snippet": _QUOTE,
        "core_concept": "Feedback loops drive the outcome.",
        "is_new_resource": True,
    }


class _Messages:
    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []

    async def create(self, **kwargs: Any) -> SimpleNamespace:
        self.calls.append(kwargs)
        content = kwargs["messages"][0]["content"]
        return _tool_message(_extraction_for(content))


class _WhatsApp:
    def __init__(self) -> None:
        self.sent: list[tuple[str, str]] = []
        self.downloads: list[str] = []

    async def send_text_message(self, to_phone: str, text: str) -> None:
        self.sent.append((to_phone, text))

    async def download_media(self, media_id: str) -> tuple[bytes, str]:
        self.downloads.append(media_id)
        return b"\xff\xd8fake-jpeg", "image/jpeg"


class _Sheets:
    def __init__(self) -> None:
        self.rows: list[Any] = []

    async def append(self, entry: Any) -> None:
        self.rows.append(entry)


def _ruff_executable() -> str:
    sibling = Path(sys.executable).with_name("ruff")
    if sibling.is_file():
        return str(sibling)
    found = shutil.which("ruff")
    if found is None:
        raise AssertionError("ruff is not installed")
    return found


async def _post(client: httpx.AsyncClient, body: bytes) -> httpx.Response:
    return await client.post("/webhook", content=body, headers=_sign(body))


async def test_webhook_lifecycle_writes_url_book_and_image(
    client: httpx.AsyncClient,
    monkeypatch,
) -> None:
    from app.main import app

    messages = _Messages()
    whatsapp = _WhatsApp()
    sheets = _Sheets()

    def _init(self: ClaudeService, client: Any = None, model: str | None = None) -> None:
        self._client = SimpleNamespace(messages=messages)
        self._model = "claude-sonnet-4-6"

    monkeypatch.setattr(ClaudeService, "__init__", _init)
    monkeypatch.setattr("app.orchestrator.write_sheet_entry", sheets.append)
    app.state.whatsapp = whatsapp
    try:
        url_body = _text("wamid.e2e.url", f"See {_URL} for the loop note.", _URL_TIME)
        url_response = await _post(client, url_body)
        assert url_response.status_code == 200
        assert url_response.json() == {"status": "accepted"}
        assert len(sheets.rows) == 1
        assert sheets.rows[0].resource == _URL
        assert sheets.rows[0].page == 0
        assert sheets.rows[0].date == _sheet_date(_URL_TIME)
        assert "Page: 0" in whatsapp.sent[-1][1]
        assert whatsapp.sent[-1][0] == _PHONE

        replay = await _post(client, url_body)
        assert replay.status_code == 200
        assert replay.json() == {"status": "ok"}
        assert len(sheets.rows) == 1
        assert len(messages.calls) == 1

        book_body = _text("wamid.e2e.book", _QUOTE, _BOOK_TIME)
        book_response = await _post(client, book_body)
        assert book_response.status_code == 200
        assert book_response.json() == {"status": "accepted"}
        assert len(sheets.rows) == 1
        assert f"Which page of '{_BOOK}'" in whatsapp.sent[-1][1]
        assert "Reply 0 if unnumbered" in whatsapp.sent[-1][1]

        page_body = _text("wamid.e2e.page", "0", _PAGE_TIME)
        page_response = await _post(client, page_body)
        assert page_response.status_code == 200
        assert len(sheets.rows) == 2
        assert sheets.rows[1].resource == _BOOK
        assert sheets.rows[1].page == 0
        assert sheets.rows[1].snippet == _QUOTE
        assert sheets.rows[1].date == _sheet_date(_BOOK_TIME)
        assert "Page: 0" in whatsapp.sent[-1][1]

        image_body = _image("wamid.e2e.image", "media-9", _IMAGE_TIME)
        image_response = await _post(client, image_body)
        assert image_response.status_code == 200
        assert image_response.json() == {"status": "accepted"}
        assert whatsapp.downloads == ["media-9"]
        image_call = messages.calls[-1]
        assert f"Active resource: {_BOOK}" in image_call["system"]
        saw_image, _image_text = _text_blocks(image_call["messages"][0]["content"])
        assert saw_image is True
        assert len(sheets.rows) == 3
        assert sheets.rows[2].resource == _BOOK
        assert sheets.rows[2].page == 12
        assert sheets.rows[2].snippet == "Highlighted lines about stocks and flows."
        assert _BOOK in whatsapp.sent[-1][1]

        session = await get_session(_PHONE, datetime.fromtimestamp(_IMAGE_TIME, tz=UTC))
        assert session is not None
        assert session["active_resource"] == _BOOK
        assert session["active_resource_type"] == "book"
        assert session["pending_draft"] is None
    finally:
        app.state.whatsapp = None


def test_ruff_check_and_format() -> None:
    ruff = _ruff_executable()
    for args in (["check", "."], ["format", "--check", "."]):
        completed = subprocess.run(
            [ruff, *args],
            cwd=_ROOT,
            capture_output=True,
            text=True,
            check=False,
        )
        assert completed.returncode == 0, completed.stdout + completed.stderr
