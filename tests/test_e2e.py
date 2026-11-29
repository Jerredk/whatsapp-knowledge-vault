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
from app.schemas import SHEET_COLUMNS, SHEET_DATETIME_FORMAT

_SECRET = "app-secret"
_PHONE = "15551234567"
_BOOK = "Thinking in Systems"
_BOOK_AUTHOR = "Donella H. Meadows"
_QUOTE = "A system is more than the sum of its parts."
_SECOND = "Stocks and flows are the two kinds of variables."
_OBSCURE = "The Quiet Ledger"
_OBSCURE_AUTHOR = "Mira Solano"
_OBSCURE_QUOTE = "A ledger is a promise written down."
_OBSCURE_SECOND = "Margins are where the real terms hide."
_OBSCURE_NOTE = f"{_OBSCURE}, page 17. {_OBSCURE_QUOTE}"
_LINKEDIN_URL = "https://www.linkedin.com/posts/jane-doe-gtm-alignment"
_YOUTUBE_URL = "https://www.youtube.com/watch?v=abc123"
_LINKEDIN_NOTE = f"Great breakdown on GTM alignment, to read later, priority 5 {_LINKEDIN_URL}"
_YOUTUBE_NOTE = f"Continue watching from 14:20, action: to watch, p4 {_YOUTUBE_URL}"
_BOOK_NOTE = f"{_BOOK}, page 42. {_QUOTE}"
_PHOTO_CAPTION = "To read, priority 5, page 18"
_PHOTO_SNIPPET = "A photographed highlight."
_PHOTO_CONCEPT = "The photo still has a takeaway."
_ACTION_PROMPT = (
    "What Action Item (To read / To watch / To listen / Remember / None) "
    "and Priority (1-5, default 3) should I set?"
)
_ROOT = Path(__file__).resolve().parents[1]
_BASE_TIME = 1_735_689_600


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


def _sheet_date(timestamp: int) -> str:
    moment = datetime.fromtimestamp(timestamp, tz=UTC)
    return moment.strftime(SHEET_DATETIME_FORMAT)


def _text_blocks(content: Any) -> str:
    if isinstance(content, str):
        return content
    parts: list[str] = []
    for block in content:
        if isinstance(block, dict) and block.get("type") == "text":
            text = block.get("text")
            if isinstance(text, str):
                parts.append(text)
    return "\n".join(parts)


def _tool_message(payload: dict[str, Any]) -> SimpleNamespace:
    block = SimpleNamespace(type="tool_use", name=TOOL_NAME, input=payload)
    return SimpleNamespace(content=[block])


def _payload(**overrides: Any) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "resource": None,
        "resource_type": "unknown",
        "page_or_link": None,
        "cleaned_snippet": "dropped",
        "core_concept": "dropped",
        "action_item": "None",
        "priority": 3,
        "use_previous_resource": False,
    }
    payload.update(overrides)
    return payload


def _assert_sheet_row(row: Any, cells: list[str]) -> None:
    assert list(SHEET_COLUMNS) == [
        "Date",
        "Resource",
        "Author",
        "Page/Link",
        "Snippet",
        "Core Concept",
        "Action Item",
        "Priority",
    ]
    assert len(cells) == 8
    assert row.as_row() == cells


def _image(message_id: str, timestamp: int, caption: str | None = None) -> bytes:
    image: dict[str, Any] = {"id": "media-e2e"}
    if caption is not None:
        image["caption"] = caption
    return _envelope(
        {
            "from": _PHONE,
            "id": message_id,
            "timestamp": str(timestamp),
            "type": "image",
            "image": image,
        }
    )


def _extraction_for(content: Any) -> dict[str, Any]:
    text = _text_blocks(content)
    if text.strip() == "Extract the bookmark from the image." or _PHOTO_CAPTION in text:
        return _payload(
            resource=_BOOK,
            resource_type="book",
            page_or_link=18 if _PHOTO_CAPTION in text else 12,
            cleaned_snippet=_PHOTO_SNIPPET,
            core_concept=_PHOTO_CONCEPT,
        )
    if _OBSCURE in text and _OBSCURE_QUOTE in text:
        return _payload(
            resource=_OBSCURE,
            resource_type="book",
            page_or_link=17,
            cleaned_snippet=_OBSCURE_QUOTE,
            core_concept="A written promise is still a system constraint.",
        )
    if _OBSCURE_SECOND in text:
        return _payload(
            cleaned_snippet=_OBSCURE_SECOND,
            core_concept="The binding terms sit in the margin.",
        )
    if "linkedin.com" in text:
        return _payload(
            resource="LinkedIn - GTM alignment",
            resource_type="linkedin",
            cleaned_snippet="Great breakdown on GTM alignment.",
            core_concept="GTM alignment is a shared plan, not a handoff.",
        )
    if "youtube.com" in text or "youtu.be" in text:
        return _payload(
            resource="YouTube - GTM teardown",
            resource_type="video",
            cleaned_snippet="Continue watching from 14:20.",
            core_concept="The useful part of the video starts at 14:20.",
        )
    if _BOOK in text:
        return _payload(
            resource=_BOOK,
            resource_type="book",
            page_or_link=42,
            cleaned_snippet=_QUOTE,
            core_concept="Feedback loops drive the outcome.",
        )
    if text.strip() in {"118", "0", "same"}:
        return _payload()
    return _payload(
        cleaned_snippet=_SECOND,
        core_concept="Stocks and flows are the measurable parts of a system.",
    )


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

    async def send_text_message(self, to_phone: str, text: str) -> None:
        self.sent.append((to_phone, text))

    async def download_media(self, media_id: str) -> tuple[bytes, str]:
        return b"\x89PNG\r\n\x1a\n", "image/png"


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


def _wire(monkeypatch: Any, messages: _Messages, whatsapp: _WhatsApp, sheets: _Sheets) -> Any:
    from app.main import app

    def _init(self: ClaudeService, client: Any = None, model: str | None = None) -> None:
        self._client = SimpleNamespace(messages=messages)
        self._model = "claude-sonnet-4-6"
        self._default_priority = 3

    monkeypatch.setattr(ClaudeService, "__init__", _init)
    monkeypatch.setattr("app.orchestrator.write_sheet_entry", sheets.append)
    app.state.whatsapp = whatsapp
    return app


async def _post(client: httpx.AsyncClient, body: bytes) -> httpx.Response:
    return await client.post("/webhook", content=body, headers=_sign(body))


async def test_linkedin_bookmark_writes_action_priority_and_link(
    client: httpx.AsyncClient,
    monkeypatch: Any,
) -> None:
    messages = _Messages()
    whatsapp = _WhatsApp()
    sheets = _Sheets()
    app = _wire(monkeypatch, messages, whatsapp, sheets)
    try:
        body = _text("wamid.e2e.linkedin", _LINKEDIN_NOTE, _BASE_TIME)
        response = await _post(client, body)
        assert response.status_code == 200
        assert response.json() == {"status": "accepted"}
        assert len(sheets.rows) == 1
        row = sheets.rows[0]
        _assert_sheet_row(
            row,
            [
                _sheet_date(_BASE_TIME),
                "LinkedIn - GTM alignment",
                "Unknown",
                _LINKEDIN_URL,
                "Great breakdown on GTM alignment.",
                "GTM alignment is a shared plan, not a handoff.",
                "To read",
                "5",
            ],
        )
        confirmation = whatsapp.sent[-1][1]
        assert whatsapp.sent[-1][0] == _PHONE
        assert "Author: Unknown" in confirmation
        assert f"Page/Link: {_LINKEDIN_URL}" in confirmation
        assert "Action Item: To read" in confirmation
        assert "Priority: 5" in confirmation

        replay = await _post(client, body)
        assert replay.status_code == 200
        assert replay.json() == {"status": "ok"}
        assert len(sheets.rows) == 1
        assert len(messages.calls) == 1

        session = await get_session(_PHONE)
        assert session is not None
        assert session["last_completed_resource"] == "LinkedIn - GTM alignment"
        assert session["last_completed_resource_type"] == "linkedin"
        assert session["last_completed_author"] == "Unknown"
    finally:
        app.state.whatsapp = None


async def test_youtube_bookmark_writes_watch_action_and_priority(
    client: httpx.AsyncClient,
    monkeypatch: Any,
) -> None:
    messages = _Messages()
    whatsapp = _WhatsApp()
    sheets = _Sheets()
    app = _wire(monkeypatch, messages, whatsapp, sheets)
    try:
        response = await _post(
            client,
            _text("wamid.e2e.youtube", _YOUTUBE_NOTE, _BASE_TIME + 60),
        )
        assert response.status_code == 200
        assert response.json() == {"status": "accepted"}
        assert len(sheets.rows) == 1
        row = sheets.rows[0]
        _assert_sheet_row(
            row,
            [
                _sheet_date(_BASE_TIME + 60),
                "YouTube - GTM teardown",
                "Unknown",
                _YOUTUBE_URL,
                "Continue watching from 14:20.",
                "The useful part of the video starts at 14:20.",
                "To watch",
                "4",
            ],
        )
        confirmation = whatsapp.sent[-1][1]
        assert "Author: Unknown" in confirmation
        assert "Action Item: To watch" in confirmation
        assert "Priority: 4" in confirmation
        assert f"Page/Link: {_YOUTUBE_URL}" in confirmation
        session = await get_session(_PHONE)
        assert session is not None
        assert session["last_completed_resource_type"] == "video"
        assert session["last_completed_author"] == "Unknown"
    finally:
        app.state.whatsapp = None


async def test_book_quote_then_same_reuses_the_title(
    client: httpx.AsyncClient,
    monkeypatch: Any,
) -> None:
    messages = _Messages()
    whatsapp = _WhatsApp()
    sheets = _Sheets()
    app = _wire(monkeypatch, messages, whatsapp, sheets)
    first_at = _BASE_TIME + 120
    second_at = first_at + 60
    try:
        first = await _post(client, _text("wamid.e2e.book", _BOOK_NOTE, first_at))
        assert first.status_code == 200
        assert first.json() == {"status": "accepted"}
        assert len(sheets.rows) == 1
        _assert_sheet_row(
            sheets.rows[0],
            [
                _sheet_date(first_at),
                _BOOK,
                _BOOK_AUTHOR,
                "42",
                _QUOTE,
                "Feedback loops drive the outcome.",
                "None",
                "3",
            ],
        )
        assert f"Author: {_BOOK_AUTHOR}" in whatsapp.sent[-1][1]
        saved = await get_session(_PHONE)
        assert saved is not None
        assert saved["last_completed_resource"] == _BOOK
        assert saved["last_completed_resource_type"] == "book"
        assert saved["last_completed_author"] == _BOOK_AUTHOR

        second = await _post(client, _text("wamid.e2e.second", _SECOND, second_at))
        assert second.status_code == 200
        assert len(sheets.rows) == 1
        assert (
            "Which resource is this from? (Reply with the book/source/URL, "
            f"or reply 'same' for '{_BOOK}')"
        ) == whatsapp.sent[-1][1]
        assert "Last completed resource: " + _BOOK in messages.calls[-1]["system"]

        same = await _post(client, _text("wamid.e2e.same", "same", second_at + 30))
        assert same.status_code == 200
        assert len(messages.calls) == 2
        assert (
            f"Which page of '{_BOOK}' is this from? (Reply 0 if unnumbered)"
            in (whatsapp.sent[-1][1])
        )
        waiting = await get_session(_PHONE)
        assert waiting is not None
        assert waiting["pending_draft"]["resource"] == _BOOK
        assert waiting["pending_draft"]["author"] == _BOOK_AUTHOR
        assert waiting["pending_draft"]["snippet"] == _SECOND
        assert waiting["pending_draft"]["page_or_link"] is None

        page = await _post(client, _text("wamid.e2e.page", "118", second_at + 60))
        assert page.status_code == 200
        assert len(sheets.rows) == 2
        _assert_sheet_row(
            sheets.rows[1],
            [
                _sheet_date(second_at),
                _BOOK,
                _BOOK_AUTHOR,
                "118",
                _SECOND,
                "Stocks and flows are the measurable parts of a system.",
                "None",
                "3",
            ],
        )
        assert "Resource: " + _BOOK in whatsapp.sent[-1][1]
        assert f"Author: {_BOOK_AUTHOR}" in whatsapp.sent[-1][1]
        assert "Page/Link: 118" in whatsapp.sent[-1][1]
        finished = await get_session(_PHONE)
        assert finished is not None
        assert finished["pending_draft"] is None
        assert finished["last_completed_resource"] == _BOOK
        assert finished["last_completed_author"] == _BOOK_AUTHOR
    finally:
        app.state.whatsapp = None


async def test_obscure_book_asks_for_the_author_and_same_reuses_it(
    client: httpx.AsyncClient,
    monkeypatch: Any,
) -> None:
    messages = _Messages()
    whatsapp = _WhatsApp()
    sheets = _Sheets()
    app = _wire(monkeypatch, messages, whatsapp, sheets)
    noted_at = _BASE_TIME + 300
    answered_at = noted_at + 30
    second_at = answered_at + 60
    try:
        noted = await _post(client, _text("wamid.e2e.obscure", _OBSCURE_NOTE, noted_at))
        assert noted.status_code == 200
        assert noted.json() == {"status": "accepted"}
        assert sheets.rows == []
        assert whatsapp.sent[-1][1] == f"Who is the author of '{_OBSCURE}'?"
        waiting = await get_session(_PHONE)
        assert waiting is not None
        assert waiting["pending_draft"]["resource"] == _OBSCURE
        assert waiting["pending_draft"]["author"] is None
        assert waiting["pending_draft"]["page_or_link"] == 17

        answered = await _post(
            client,
            _text("wamid.e2e.obscure-author", _OBSCURE_AUTHOR, answered_at),
        )
        assert answered.status_code == 200
        assert len(sheets.rows) == 1
        _assert_sheet_row(
            sheets.rows[0],
            [
                _sheet_date(noted_at),
                _OBSCURE,
                _OBSCURE_AUTHOR,
                "17",
                _OBSCURE_QUOTE,
                "A written promise is still a system constraint.",
                "None",
                "3",
            ],
        )
        assert f"Author: {_OBSCURE_AUTHOR}" in whatsapp.sent[-1][1]
        saved = await get_session(_PHONE)
        assert saved is not None
        assert saved["pending_draft"] is None
        assert saved["last_completed_resource"] == _OBSCURE
        assert saved["last_completed_author"] == _OBSCURE_AUTHOR

        follow = await _post(client, _text("wamid.e2e.obscure-next", _OBSCURE_SECOND, second_at))
        assert follow.status_code == 200
        assert len(sheets.rows) == 1
        assert f"or reply 'same' for '{_OBSCURE}'" in whatsapp.sent[-1][1]

        same = await _post(client, _text("wamid.e2e.obscure-same", "same", second_at + 30))
        assert same.status_code == 200
        assert len(messages.calls) == 3
        assert len(sheets.rows) == 1
        assert f"Which page of '{_OBSCURE}'" in whatsapp.sent[-1][1]
        assert f"Who is the author of '{_OBSCURE}'?" not in whatsapp.sent[-1][1]
        reused = await get_session(_PHONE)
        assert reused is not None
        assert reused["pending_draft"]["resource"] == _OBSCURE
        assert reused["pending_draft"]["author"] == _OBSCURE_AUTHOR
        assert reused["pending_draft"]["snippet"] == _OBSCURE_SECOND

        page = await _post(client, _text("wamid.e2e.obscure-page", "9", second_at + 60))
        assert page.status_code == 200
        assert len(sheets.rows) == 2
        _assert_sheet_row(
            sheets.rows[1],
            [
                _sheet_date(second_at),
                _OBSCURE,
                _OBSCURE_AUTHOR,
                "9",
                _OBSCURE_SECOND,
                "The binding terms sit in the margin.",
                "None",
                "3",
            ],
        )
        finished = await get_session(_PHONE)
        assert finished is not None
        assert finished["last_completed_resource"] == _OBSCURE
        assert finished["last_completed_author"] == _OBSCURE_AUTHOR
    finally:
        app.state.whatsapp = None


async def test_captioned_image_saves_action_and_priority(
    client: httpx.AsyncClient,
    monkeypatch: Any,
) -> None:
    messages = _Messages()
    whatsapp = _WhatsApp()
    sheets = _Sheets()
    app = _wire(monkeypatch, messages, whatsapp, sheets)
    noted_at = _BASE_TIME + 400
    try:
        response = await _post(client, _image("wamid.e2e.caption", noted_at, _PHOTO_CAPTION))
        assert response.status_code == 200
        assert response.json() == {"status": "accepted"}
        assert len(sheets.rows) == 1
        _assert_sheet_row(
            sheets.rows[0],
            [
                _sheet_date(noted_at),
                _BOOK,
                _BOOK_AUTHOR,
                "18",
                _PHOTO_SNIPPET,
                _PHOTO_CONCEPT,
                "To read",
                "5",
            ],
        )
        assert "Action Item: To read" in whatsapp.sent[-1][1]
        assert "Priority: 5" in whatsapp.sent[-1][1]
        assert len(messages.calls) == 1
        assert _PHOTO_CAPTION in _text_blocks(messages.calls[0]["messages"][0]["content"])
    finally:
        app.state.whatsapp = None


async def test_uncaptioned_image_asks_for_action_then_saves_the_reply(
    client: httpx.AsyncClient,
    monkeypatch: Any,
) -> None:
    messages = _Messages()
    whatsapp = _WhatsApp()
    sheets = _Sheets()
    app = _wire(monkeypatch, messages, whatsapp, sheets)
    noted_at = _BASE_TIME + 500
    try:
        photo = await _post(client, _image("wamid.e2e.plain", noted_at))
        assert photo.status_code == 200
        assert sheets.rows == []
        assert whatsapp.sent[-1][1] == _ACTION_PROMPT

        answered = await _post(
            client,
            _text("wamid.e2e.plain-action", "Remember, 4", noted_at + 30),
        )
        assert answered.status_code == 200
        assert len(sheets.rows) == 1
        _assert_sheet_row(
            sheets.rows[0],
            [
                _sheet_date(noted_at),
                _BOOK,
                _BOOK_AUTHOR,
                "12",
                _PHOTO_SNIPPET,
                _PHOTO_CONCEPT,
                "Remember",
                "4",
            ],
        )
        assert "Action Item: Remember" in whatsapp.sent[-1][1]
        assert "Priority: 4" in whatsapp.sent[-1][1]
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
