"""Session routing: sheets, clarification, the rolling TTL, and failure alerts."""

from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from app.claude_service import ClaudeService, finalize_extraction
from app.database import get_session
from app.exceptions import ExternalServiceError
from app.orchestrator import process_incoming_message
from app.schemas import ExtractionResult, IncomingMessageEvent

PHONE = "15551234567"
SNIPPET = "A system is more than the sum of its parts."
CONCEPT = "Feedback loops, not single events, drive the outcome."
BOOK = "Thinking in Systems"
START = datetime(2026, 1, 1, 12, 0, tzinfo=UTC)


class FakeWhatsApp:
    def __init__(self) -> None:
        self.sent: list[tuple[str, str]] = []
        self.downloads: list[str] = []
        self.media = (b"page-bytes", "image/jpeg")

    async def send_text_message(self, to_phone: str, text: str) -> None:
        self.sent.append((to_phone, text))

    async def download_media(self, media_id: str) -> tuple[bytes, str]:
        self.downloads.append(media_id)
        return self.media


def _event(
    text: str | None,
    moment: datetime,
    *,
    message_id: str = "m1",
    message_type: str = "text",
    media_id: str | None = None,
    caption: str | None = None,
) -> IncomingMessageEvent:
    return IncomingMessageEvent(
        message_id=message_id,
        sender_phone=PHONE,
        timestamp=str(int(moment.timestamp())),
        message_type=message_type,  # type: ignore[arg-type]
        text_body=text if message_type == "text" else None,
        media_id=media_id,
        caption=caption,
    )


def _note(**overrides: Any) -> ExtractionResult:
    payload: dict[str, Any] = {
        "resource": BOOK,
        "resource_type": "book",
        "page": 12,
        "cleaned_snippet": SNIPPET,
        "core_concept": CONCEPT,
        "is_new_resource": True,
    }
    payload.update(overrides)
    return ExtractionResult.model_validate(payload)


@pytest.fixture
def whatsapp(sqlite_db: object, monkeypatch: pytest.MonkeyPatch) -> FakeWhatsApp:
    from app.main import app

    client = FakeWhatsApp()
    app.state.whatsapp = client
    return client


@pytest.fixture
def saved(monkeypatch: pytest.MonkeyPatch) -> list[Any]:
    rows: list[Any] = []

    async def append(entry: Any) -> None:
        rows.append(entry)

    monkeypatch.setattr("app.orchestrator.append_sheet_entry", append)
    return rows


def _patch_extract(monkeypatch: pytest.MonkeyPatch, extract: Any) -> None:
    monkeypatch.setattr(ClaudeService, "extract_note_data", extract)


async def test_url_note_writes_page_zero_and_becomes_active(
    whatsapp: FakeWhatsApp,
    saved: list[Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def extract(self: Any, **kwargs: Any) -> ExtractionResult:
        return _note(
            resource="https://example.com/note",
            resource_type="url",
            page=None,
            is_new_resource=True,
        )

    _patch_extract(monkeypatch, extract)
    await process_incoming_message(_event("see https://example.com/note", START, message_id="url"))

    assert len(saved) == 1
    assert saved[0].page == 0
    assert saved[0].resource == "https://example.com/note"
    assert saved[0].date == "2026-01-01 12:00"
    session = await get_session(PHONE, START)
    assert session is not None
    assert session["active_resource"] == "https://example.com/note"
    assert session["active_resource_type"] == "url"
    assert session["pending_draft"] is None
    assert "Page: 0" in whatsapp.sent[-1][1]


@pytest.mark.parametrize(
    ("reply", "page"),
    [("0", 0), ("42", 42), ("page 42", 42), ("p. 42", 42), ("pg 42", 42)],
)
async def test_book_highlight_asks_for_page_then_merges_reply(
    reply: str,
    page: int,
    whatsapp: FakeWhatsApp,
    saved: list[Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def extract(self: Any, **kwargs: Any) -> ExtractionResult:
        draft = kwargs["pending_draft"]
        if draft is None:
            return _note(page=None, is_new_resource=True)
        return finalize_extraction(
            {
                "resource": None,
                "resource_type": "unknown",
                "page": None,
                "cleaned_snippet": "dropped",
                "core_concept": "dropped",
                "is_new_resource": False,
            },
            text=kwargs["text"],
            active_resource=kwargs["active_resource"],
            active_resource_type=kwargs["active_resource_type"],
            pending_draft=draft,
        )

    _patch_extract(monkeypatch, extract)
    await process_incoming_message(_event(SNIPPET, START, message_id="book-1"))
    waiting = await get_session(PHONE, START)
    assert waiting is not None
    assert waiting["pending_draft"]["snippet"] == SNIPPET
    assert waiting["pending_draft"]["resource"] == BOOK
    assert waiting["pending_draft"]["page"] is None
    assert waiting["pending_draft"]["date"] == "2026-01-01 12:00"
    assert f"Which page of '{BOOK}'" in whatsapp.sent[-1][1]
    assert saved == []

    later = START + timedelta(minutes=5)
    await process_incoming_message(_event(reply, later, message_id="book-2"))
    assert len(saved) == 1
    assert saved[0].page == page
    assert saved[0].resource == BOOK
    assert saved[0].snippet == SNIPPET
    assert saved[0].core_concept == CONCEPT
    assert saved[0].date == "2026-01-01 12:00"
    finished = await get_session(PHONE, later)
    assert finished is not None
    assert finished["pending_draft"] is None
    assert finished["active_resource"] == BOOK


async def test_two_step_clarification_asks_for_resource_then_page(
    whatsapp: FakeWhatsApp,
    saved: list[Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def extract(self: Any, **kwargs: Any) -> ExtractionResult:
        draft = kwargs["pending_draft"]
        if draft is None:
            return _note(resource=None, resource_type="unknown", page=None, is_new_resource=False)
        return finalize_extraction(
            {
                "resource": None,
                "resource_type": "unknown",
                "page": None,
                "cleaned_snippet": "dropped",
                "core_concept": "dropped",
                "is_new_resource": False,
            },
            text=kwargs["text"],
            active_resource=kwargs["active_resource"],
            active_resource_type=kwargs["active_resource_type"],
            pending_draft=draft,
        )

    _patch_extract(monkeypatch, extract)
    await process_incoming_message(_event(SNIPPET, START, message_id="step-1"))
    assert whatsapp.sent[-1][1] == "What book title or URL is this note from?"
    first = await get_session(PHONE, START)
    assert first is not None
    assert first["pending_draft"]["resource"] is None
    assert first["pending_draft"]["snippet"] == SNIPPET

    titled = START + timedelta(minutes=1)
    await process_incoming_message(_event(BOOK, titled, message_id="step-2"))
    assert f"Which page of '{BOOK}'" in whatsapp.sent[-1][1]
    second = await get_session(PHONE, titled)
    assert second is not None
    assert second["pending_draft"]["resource"] == BOOK
    assert second["pending_draft"]["date"] == "2026-01-01 12:00"
    assert saved == []

    paged = START + timedelta(minutes=2)
    await process_incoming_message(_event("42", paged, message_id="step-3"))
    assert len(saved) == 1
    assert saved[0].resource == BOOK
    assert saved[0].page == 42
    assert saved[0].snippet == SNIPPET
    done = await get_session(PHONE, paged)
    assert done is not None
    assert done["pending_draft"] is None
    assert done["active_resource"] == BOOK


async def test_quote_inside_seven_hours_inherits_book_and_resets_clock(
    whatsapp: FakeWhatsApp,
    saved: list[Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen: list[str | None] = []

    async def extract(self: Any, **kwargs: Any) -> ExtractionResult:
        active = kwargs["active_resource"]
        seen.append(active)
        resource = active or BOOK
        return _note(resource=resource, page=4, is_new_resource=active is None)

    _patch_extract(monkeypatch, extract)
    await process_incoming_message(_event("first highlight", START, message_id="ttl-1"))
    later = START + timedelta(hours=7)
    await process_incoming_message(_event("second highlight", later, message_id="ttl-2"))

    assert seen == [None, BOOK]
    assert len(saved) == 2
    session = await get_session(PHONE, later)
    assert session is not None
    assert session["active_resource"] == BOOK
    assert session["last_activity_at"] == later.isoformat()
    still_active = await get_session(PHONE, later + timedelta(hours=8))
    assert still_active is not None
    assert still_active["active_resource"] == BOOK


async def test_quote_after_eight_hours_expires_the_active_book(
    whatsapp: FakeWhatsApp,
    saved: list[Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen: list[str | None] = []

    async def extract(self: Any, **kwargs: Any) -> ExtractionResult:
        active = kwargs["active_resource"]
        seen.append(active)
        if len(seen) == 1:
            return _note(page=4, is_new_resource=True)
        return _note(resource=None, resource_type="unknown", page=None, is_new_resource=False)

    _patch_extract(monkeypatch, extract)
    await process_incoming_message(_event("first highlight", START, message_id="exp-1"))
    later = START + timedelta(hours=8, minutes=1)
    await process_incoming_message(_event("much later highlight", later, message_id="exp-2"))

    assert seen == [None, None]
    assert len(saved) == 1
    assert whatsapp.sent[-1][1] == "What book title or URL is this note from?"
    session = await get_session(PHONE, later)
    assert session is not None
    assert session["active_resource"] is None
    assert session["pending_draft"]["snippet"] == SNIPPET


async def test_cancel_drops_the_draft_and_keeps_the_book(
    whatsapp: FakeWhatsApp,
    saved: list[Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def extract(self: Any, **kwargs: Any) -> ExtractionResult:
        if kwargs["text"] == "needs a page":
            return _note(page=None)
        return _note(page=9)

    _patch_extract(monkeypatch, extract)
    await process_incoming_message(_event("complete note", START, message_id="cancel-1"))
    await process_incoming_message(_event("needs a page", START, message_id="cancel-2"))
    await process_incoming_message(_event(" Cancel ", START, message_id="cancel-3"))

    assert whatsapp.sent[-1][1] == "Pending snippet discarded."
    session = await get_session(PHONE, START)
    assert session is not None
    assert session["pending_draft"] is None
    assert session["active_resource"] == BOOK
    assert len(saved) == 1


async def test_reset_clears_the_book_and_the_draft(
    whatsapp: FakeWhatsApp,
    saved: list[Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def extract(self: Any, **kwargs: Any) -> ExtractionResult:
        if kwargs["text"] == "needs a page":
            return _note(page=None)
        return _note(page=9)

    _patch_extract(monkeypatch, extract)
    await process_incoming_message(_event("complete note", START, message_id="reset-1"))
    await process_incoming_message(_event("needs a page", START, message_id="reset-2"))
    await process_incoming_message(_event("RESET", START, message_id="reset-3"))

    assert whatsapp.sent[-1][1] == "Active resource and pending draft cleared."
    session = await get_session(PHONE, START)
    assert session is not None
    assert session["active_resource"] is None
    assert session["pending_draft"] is None


async def test_book_command_replaces_the_active_resource_without_a_new_row(
    whatsapp: FakeWhatsApp,
    saved: list[Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def extract(self: Any, **kwargs: Any) -> ExtractionResult:
        if kwargs["text"] == "book Don Quixote":
            raise AssertionError("a resource command must not call Claude")
        return _note(page=9)

    _patch_extract(monkeypatch, extract)
    await process_incoming_message(_event("complete note", START, message_id="overwrite-1"))
    await process_incoming_message(_event("book Don Quixote", START, message_id="overwrite-2"))

    assert len(saved) == 1
    assert whatsapp.sent[-1][1] == "Active resource set to 'Don Quixote'."
    session = await get_session(PHONE, START)
    assert session is not None
    assert session["active_resource"] == "Don Quixote"
    assert session["active_resource_type"] == "book"
    assert session["pending_draft"] is None


async def test_url_command_replaces_a_book(
    whatsapp: FakeWhatsApp,
    saved: list[Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def extract(self: Any, **kwargs: Any) -> ExtractionResult:
        return _note(page=9)

    _patch_extract(monkeypatch, extract)
    await process_incoming_message(_event("complete note", START, message_id="url-overwrite-1"))
    await process_incoming_message(
        _event("URL https://example.com/article", START, message_id="url-overwrite-2")
    )

    assert len(saved) == 1
    session = await get_session(PHONE, START)
    assert session is not None
    assert session["active_resource"] == "https://example.com/article"
    assert session["active_resource_type"] == "url"
    assert whatsapp.sent[-1][1] == "Active resource set to 'https://example.com/article'."


async def test_book_command_keeps_an_open_passage_and_asks_for_the_page(
    whatsapp: FakeWhatsApp,
    saved: list[Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def extract(self: Any, **kwargs: Any) -> ExtractionResult:
        draft = kwargs["pending_draft"]
        if draft is None:
            return _note(page=None, is_new_resource=True)
        return finalize_extraction(
            {
                "resource": None,
                "resource_type": "unknown",
                "page": None,
                "cleaned_snippet": "dropped",
                "core_concept": "dropped",
                "is_new_resource": False,
            },
            text=kwargs["text"],
            active_resource=kwargs["active_resource"],
            active_resource_type=kwargs["active_resource_type"],
            pending_draft=draft,
        )

    _patch_extract(monkeypatch, extract)
    await process_incoming_message(_event(SNIPPET, START, message_id="draft-book-1"))
    await process_incoming_message(_event("resource Other Book", START, message_id="draft-book-2"))
    await process_incoming_message(_event("42", START, message_id="draft-book-3"))

    assert len(saved) == 1
    assert saved[0].resource == "Other Book"
    assert saved[0].page == 42
    assert saved[0].snippet == SNIPPET
    session = await get_session(PHONE, START)
    assert session is not None
    assert session["active_resource"] == "Other Book"
    assert session["pending_draft"] is None


async def test_url_command_saves_an_open_draft_at_page_zero(
    whatsapp: FakeWhatsApp,
    saved: list[Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def extract(self: Any, **kwargs: Any) -> ExtractionResult:
        return _note(page=None, is_new_resource=True)

    _patch_extract(monkeypatch, extract)
    await process_incoming_message(_event(SNIPPET, START, message_id="draft-url-1"))
    await process_incoming_message(
        _event("url https://example.com/note", START, message_id="draft-url-2")
    )

    assert len(saved) == 1
    assert saved[0].resource == "https://example.com/note"
    assert saved[0].page == 0
    assert saved[0].snippet == SNIPPET
    assert "Page: 0" in whatsapp.sent[-1][1]
    session = await get_session(PHONE, START)
    assert session is not None
    assert session["active_resource"] == "https://example.com/note"
    assert session["active_resource_type"] == "url"
    assert session["pending_draft"] is None


async def test_blank_book_command_does_not_clear_the_active_resource(
    whatsapp: FakeWhatsApp,
    saved: list[Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def extract(self: Any, **kwargs: Any) -> ExtractionResult:
        if kwargs["text"] == "book":
            raise AssertionError("a resource command must not call Claude")
        return _note(page=9)

    _patch_extract(monkeypatch, extract)
    await process_incoming_message(_event("complete note", START, message_id="blank-book-1"))
    await process_incoming_message(_event("book", START, message_id="blank-book-2"))

    assert len(saved) == 1
    assert whatsapp.sent[-1][1] == ("Send book and the title, or url and an http or https link.")
    session = await get_session(PHONE, START)
    assert session is not None
    assert session["active_resource"] == BOOK


async def test_image_downloads_media_and_saves_the_highlight(
    whatsapp: FakeWhatsApp,
    saved: list[Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def extract(self: Any, **kwargs: Any) -> ExtractionResult:
        assert kwargs["image_bytes"] == b"page-bytes"
        assert kwargs["image_mime_type"] == "image/jpeg"
        assert kwargs["text"] == "page 4"
        return _note(page=4, cleaned_snippet="Highlighted lines.", core_concept="Limits matter.")

    _patch_extract(monkeypatch, extract)
    await process_incoming_message(
        _event(
            None,
            START,
            message_id="image-1",
            message_type="image",
            media_id="media-1",
            caption="page 4",
        )
    )

    assert whatsapp.downloads == ["media-1"]
    assert len(saved) == 1
    assert saved[0].snippet == "Highlighted lines."
    assert saved[0].page == 4
    assert "Limits matter." in whatsapp.sent[-1][1]


async def test_claude_failure_sends_an_error_reply(
    whatsapp: FakeWhatsApp,
    saved: list[Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def extract(self: Any, **kwargs: Any) -> ExtractionResult:
        raise ExternalServiceError("Claude request failed with HTTP 500.")

    _patch_extract(monkeypatch, extract)
    await process_incoming_message(_event("a note", START, message_id="fail-claude"))

    assert saved == []
    assert whatsapp.sent == [(PHONE, "I couldn't save that note. Please try again.")]
    assert await get_session(PHONE, START) is None


async def test_sheets_failure_sends_an_error_reply(
    whatsapp: FakeWhatsApp,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def extract(self: Any, **kwargs: Any) -> ExtractionResult:
        return _note(page=3)

    async def append(entry: Any) -> None:
        raise ExternalServiceError("sheet append failed")

    _patch_extract(monkeypatch, extract)
    monkeypatch.setattr("app.orchestrator.append_sheet_entry", append)
    await process_incoming_message(_event("a note", START, message_id="fail-sheet"))

    assert whatsapp.sent == [(PHONE, "I couldn't save that note. Please try again.")]
    assert await get_session(PHONE, START) is None
