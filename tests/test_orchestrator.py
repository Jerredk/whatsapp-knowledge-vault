"""Session routing: per-entry resources, same replies, and saved bookmarks."""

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
SECOND = "Stocks and flows are the two kinds of variables."
CONCEPT = "Feedback loops, not single events, drive the outcome."
BOOK = "Thinking in Systems"
START = datetime(2026, 1, 1, 12, 0, tzinfo=UTC)
LINKEDIN_URL = "https://www.linkedin.com/posts/jane-doe-framework"
YOUTUBE_URL = "https://www.youtube.com/watch?v=abc123"
_NO_PREVIOUS = (
    "No previous resource found in this session. Please enter the book title, source name, or URL."
)
_RESOURCE_ONLY = "Which resource is this from? (Reply with the book title, source name, or URL)"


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
        "page_or_link": 12,
        "cleaned_snippet": SNIPPET,
        "core_concept": CONCEPT,
        "action_item": "None",
        "priority": 3,
        "use_previous_resource": False,
    }
    payload.update(overrides)
    if payload.get("resource_type") == "book" and "author" not in overrides:
        payload["author"] = "Donella H. Meadows"
    return ExtractionResult.model_validate(payload)


def _same_prompt(resource: str) -> str:
    return (
        "Which resource is this from? (Reply with the book/source/URL, "
        f"or reply 'same' for '{resource}')"
    )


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


def _merge_reply(kwargs: Any) -> ExtractionResult:
    return finalize_extraction(
        {
            "resource": None,
            "resource_type": "unknown",
            "page_or_link": None,
            "cleaned_snippet": "dropped",
            "core_concept": "dropped",
            "action_item": "Remember",
            "priority": 5,
        },
        text=kwargs["text"],
        last_completed_resource=kwargs["last_completed_resource"],
        last_completed_resource_type=kwargs["last_completed_resource_type"],
        pending_draft=kwargs["pending_draft"],
    )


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
        if kwargs["pending_draft"] is None:
            return _note(page_or_link=None)
        return _merge_reply(kwargs)

    _patch_extract(monkeypatch, extract)
    await process_incoming_message(_event(SNIPPET, START, message_id="book-1"))
    waiting = await get_session(PHONE)
    assert waiting is not None
    assert waiting["pending_draft"]["snippet"] == SNIPPET
    assert waiting["pending_draft"]["resource"] == BOOK
    assert waiting["pending_draft"]["page_or_link"] is None
    assert waiting["pending_draft"]["date"] == "2026-01-01 12:00"
    assert f"Which page of '{BOOK}'" in whatsapp.sent[-1][1]
    assert saved == []

    later = START + timedelta(minutes=5)
    await process_incoming_message(_event(reply, later, message_id="book-2"))
    assert len(saved) == 1
    assert saved[0].page_or_link == page
    assert saved[0].resource == BOOK
    assert saved[0].snippet == SNIPPET
    assert saved[0].core_concept == CONCEPT
    assert saved[0].action_item == "None"
    assert saved[0].priority == 3
    assert saved[0].date == "2026-01-01 12:00"
    finished = await get_session(PHONE)
    assert finished is not None
    assert finished["pending_draft"] is None
    assert finished["last_completed_resource"] == BOOK
    assert finished["last_completed_resource_type"] == "book"


async def test_two_step_clarification_asks_for_resource_then_page(
    whatsapp: FakeWhatsApp,
    saved: list[Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def extract(self: Any, **kwargs: Any) -> ExtractionResult:
        if kwargs["pending_draft"] is None:
            return _note(resource=None, resource_type="unknown", page_or_link=None)
        return _merge_reply(kwargs)

    _patch_extract(monkeypatch, extract)
    await process_incoming_message(_event(SNIPPET, START, message_id="step-1"))
    assert whatsapp.sent[-1][1] == _RESOURCE_ONLY
    first = await get_session(PHONE)
    assert first is not None
    assert first["pending_draft"]["resource"] is None
    assert first["pending_draft"]["snippet"] == SNIPPET

    titled = START + timedelta(minutes=1)
    await process_incoming_message(_event(BOOK, titled, message_id="step-2"))
    assert f"Which page of '{BOOK}'" in whatsapp.sent[-1][1]
    second = await get_session(PHONE)
    assert second is not None
    assert second["pending_draft"]["resource"] == BOOK
    assert second["pending_draft"]["date"] == "2026-01-01 12:00"
    assert saved == []

    paged = START + timedelta(minutes=2)
    await process_incoming_message(_event("42", paged, message_id="step-3"))
    assert len(saved) == 1
    assert saved[0].resource == BOOK
    assert saved[0].page_or_link == 42
    assert saved[0].snippet == SNIPPET
    done = await get_session(PHONE)
    assert done is not None
    assert done["pending_draft"] is None
    assert done["last_completed_resource"] == BOOK


async def test_second_quote_asks_for_resource_and_same_asks_for_the_page(
    whatsapp: FakeWhatsApp,
    saved: list[Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[str | None] = []

    async def extract(self: Any, **kwargs: Any) -> ExtractionResult:
        calls.append(kwargs["text"])
        if len(calls) == 1:
            return _note(page_or_link=8, action_item="Remember", priority=4)
        assert kwargs["last_completed_resource"] == BOOK
        return _note(
            resource=None,
            resource_type="unknown",
            page_or_link=None,
            cleaned_snippet=SECOND,
            core_concept="Stocks and flows describe a system.",
            action_item="To read",
            priority=2,
        )

    _patch_extract(monkeypatch, extract)
    await process_incoming_message(_event(SNIPPET, START, message_id="pair-1"))
    later = START + timedelta(minutes=5)
    await process_incoming_message(_event(SECOND, later, message_id="pair-2"))

    assert whatsapp.sent[-1][1] == _same_prompt(BOOK)
    waiting = await get_session(PHONE)
    assert waiting is not None
    assert waiting["pending_draft"]["resource"] is None
    assert waiting["pending_draft"]["snippet"] == SECOND
    assert waiting["last_completed_resource"] == BOOK
    assert len(saved) == 1

    await process_incoming_message(_event("same", later, message_id="pair-3"))
    assert calls == [SNIPPET, SECOND]
    assert f"Which page of '{BOOK}'" in whatsapp.sent[-1][1]
    resolved = await get_session(PHONE)
    assert resolved is not None
    assert resolved["pending_draft"]["resource"] == BOOK
    assert resolved["pending_draft"]["resource_type"] == "book"
    assert resolved["pending_draft"]["page_or_link"] is None
    assert resolved["pending_draft"]["snippet"] == SECOND
    assert resolved["pending_draft"]["action_item"] == "To read"
    assert resolved["pending_draft"]["author"] == "Donella H. Meadows"
    assert resolved["last_completed_resource"] == BOOK
    assert resolved["last_completed_author"] == "Donella H. Meadows"
    assert len(saved) == 1


async def test_unknown_book_author_is_requested_before_the_page(
    whatsapp: FakeWhatsApp,
    saved: list[Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    title = "Workshop Notes"

    async def extract(self: Any, **kwargs: Any) -> ExtractionResult:
        draft = kwargs["pending_draft"]
        if draft is None:
            return _note(resource=title, page_or_link=None, author=None)
        return _merge_reply(kwargs)

    _patch_extract(monkeypatch, extract)
    await process_incoming_message(_event(title, START, message_id="author-1"))
    assert whatsapp.sent[-1][1] == f"Who is the author of '{title}'?"
    waiting = await get_session(PHONE)
    assert waiting is not None
    assert waiting["pending_draft"]["resource"] == title
    assert waiting["pending_draft"]["author"] is None
    assert saved == []

    named = START + timedelta(minutes=1)
    await process_incoming_message(_event("Ada Lovelace", named, message_id="author-2"))
    assert f"Which page of '{title}'" in whatsapp.sent[-1][1]
    authored = await get_session(PHONE)
    assert authored is not None
    assert authored["pending_draft"]["author"] == "Ada Lovelace"
    assert authored["pending_draft"]["resource"] == title
    assert saved == []


@pytest.mark.parametrize("reply", ["42", "same"])
async def test_clarification_reply_keeps_the_original_concept(
    reply: str,
    whatsapp: FakeWhatsApp,
    saved: list[Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def extract(self: Any, **kwargs: Any) -> ExtractionResult:
        if kwargs["pending_draft"] is None:
            return _note(page_or_link=None)
        return _note(
            page_or_link=42 if reply == "42" else None,
            cleaned_snippet="Unknown",
            core_concept="Unknown",
        )

    _patch_extract(monkeypatch, extract)
    await process_incoming_message(_event("first quote", START, message_id=f"{reply}-1"))
    assert saved == []
    assert f"Which page of '{BOOK}'" in whatsapp.sent[-1][1]

    await process_incoming_message(_event(reply, START, message_id=f"{reply}-2"))
    session = await get_session(PHONE)
    assert session is not None
    draft = session["pending_draft"]
    if reply == "42":
        assert saved[0].core_concept == CONCEPT
        assert saved[0].snippet == SNIPPET
        assert draft is None
    else:
        assert saved == []
        assert draft["core_concept"] == CONCEPT
        assert draft["snippet"] == SNIPPET


async def test_same_without_a_previous_resource_asks_for_a_name(
    whatsapp: FakeWhatsApp,
    saved: list[Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[str | None] = []

    async def extract(self: Any, **kwargs: Any) -> ExtractionResult:
        calls.append(kwargs["text"])
        return _note(resource=None, resource_type="unknown", page_or_link=None)

    _patch_extract(monkeypatch, extract)
    await process_incoming_message(_event(SNIPPET, START, message_id="same-none-1"))
    await process_incoming_message(_event(" same as before ", START, message_id="same-none-2"))

    assert calls == [SNIPPET]
    assert whatsapp.sent[-1][1] == _NO_PREVIOUS
    assert saved == []
    session = await get_session(PHONE)
    assert session is not None
    assert session["pending_draft"]["resource"] is None
    assert session["pending_draft"]["snippet"] == SNIPPET
    assert session["last_completed_resource"] is None


@pytest.mark.parametrize(
    ("resource", "resource_type", "link", "action", "priority"),
    [
        ("LinkedIn - Jane Doe", "linkedin", LINKEDIN_URL, "To read", 4),
        ("YouTube - Feedback loops", "video", YOUTUBE_URL, "To watch", 5),
        ("Essay - Leverage points", "article", "https://example.com/essay", "Remember", 2),
        ("LinkedIn - Jane Doe", "linkedin", "N/A", "None", 1),
    ],
)
async def test_online_bookmarks_save_action_and_priority(
    resource: str,
    resource_type: str,
    link: str,
    action: str,
    priority: int,
    whatsapp: FakeWhatsApp,
    saved: list[Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def extract(self: Any, **kwargs: Any) -> ExtractionResult:
        return _note(
            resource=resource,
            resource_type=resource_type,
            page_or_link=link,
            action_item=action,
            priority=priority,
        )

    _patch_extract(monkeypatch, extract)
    await process_incoming_message(_event("bookmark", START, message_id=f"online-{action}"))

    assert len(saved) == 1
    assert saved[0].resource == resource
    assert saved[0].page_or_link == link
    assert saved[0].author == "Unknown"
    assert saved[0].action_item == action
    assert saved[0].priority == priority
    assert saved[0].snippet == SNIPPET
    confirmation = whatsapp.sent[-1][1]
    assert f"Resource: {resource}" in confirmation
    assert f"Page/Link: {link}" in confirmation
    assert "Author: Unknown" in confirmation
    assert f"Action Item: {action}" in confirmation
    assert f"Priority: {priority}" in confirmation
    assert f"Core concept: {CONCEPT}" in confirmation
    session = await get_session(PHONE)
    assert session is not None
    assert session["last_completed_resource"] == resource
    assert session["last_completed_resource_type"] == resource_type
    assert session["pending_draft"] is None


async def test_cancel_keeps_the_last_resource_and_reset_clears_it(
    whatsapp: FakeWhatsApp,
    saved: list[Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def extract(self: Any, **kwargs: Any) -> ExtractionResult:
        if kwargs["text"] == "needs a page":
            return _note(page_or_link=None, action_item="To read", priority=5)
        return _note(page_or_link=9, action_item="Remember", priority=4)

    _patch_extract(monkeypatch, extract)
    await process_incoming_message(_event("complete note", START, message_id="cancel-1"))
    await process_incoming_message(_event("needs a page", START, message_id="cancel-2"))
    await process_incoming_message(_event(" Cancel ", START, message_id="cancel-3"))

    assert whatsapp.sent[-1][1] == "Pending bookmark discarded."
    cancelled = await get_session(PHONE)
    assert cancelled is not None
    assert cancelled["pending_draft"] is None
    assert cancelled["last_completed_resource"] == BOOK
    assert cancelled["last_completed_resource_type"] == "book"
    assert len(saved) == 1

    await process_incoming_message(_event("needs a page", START, message_id="reset-1"))
    await process_incoming_message(_event("RESET", START, message_id="reset-2"))
    assert whatsapp.sent[-1][1] == (
        "Session reset: pending bookmark and previous resource cleared."
    )
    reset = await get_session(PHONE)
    assert reset is not None
    assert reset["pending_draft"] is None
    assert reset["last_completed_resource"] is None
    assert reset["last_completed_resource_type"] is None
    assert len(saved) == 1


async def test_image_downloads_media_and_saves_the_highlight(
    whatsapp: FakeWhatsApp,
    saved: list[Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def extract(self: Any, **kwargs: Any) -> ExtractionResult:
        assert kwargs["image_bytes"] == b"page-bytes"
        assert kwargs["image_mime_type"] == "image/jpeg"
        assert kwargs["text"] == "page 4"
        assert kwargs["last_completed_resource"] is None
        return _note(
            page_or_link=4,
            cleaned_snippet="Highlighted lines.",
            core_concept="Limits matter.",
            action_item="To read",
            priority=5,
        )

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
    assert saved == []
    assert whatsapp.sent[-1][1] == (
        "What Action Item (To read / To watch / To listen / Remember / None) "
        "and Priority (1-5, default 3) should I set?"
    )
    waiting = await get_session(PHONE)
    assert waiting is not None
    assert waiting["pending_draft"]["page_or_link"] == 4
    assert waiting["pending_draft"]["action_item"] == "None"
    assert waiting["pending_draft"]["priority"] == 3


async def test_captioned_image_saves_action_and_priority(
    whatsapp: FakeWhatsApp,
    saved: list[Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    caption = "To read, priority 5, page 18"

    async def extract(self: Any, **kwargs: Any) -> ExtractionResult:
        assert kwargs["text"] == caption
        assert kwargs["image_bytes"] == b"page-bytes"
        return finalize_extraction(
            {
                "resource": BOOK,
                "resource_type": "book",
                "page_or_link": None,
                "cleaned_snippet": SNIPPET,
                "core_concept": CONCEPT,
                "action_item": "None",
                "priority": 3,
            },
            text=kwargs["text"],
            last_completed_resource=None,
            last_completed_resource_type=None,
            pending_draft=None,
            has_image=True,
        )

    _patch_extract(monkeypatch, extract)
    await process_incoming_message(
        _event(
            None,
            START,
            message_id="image-caption",
            message_type="image",
            media_id="media-caption",
            caption=caption,
        )
    )

    assert len(saved) == 1
    assert saved[0].action_item == "To read"
    assert saved[0].priority == 5
    assert saved[0].page_or_link == 18
    assert "Action Item: To read" in whatsapp.sent[-1][1]
    assert "Priority: 5" in whatsapp.sent[-1][1]


async def test_uncaptioned_image_asks_for_action_then_saves_the_reply(
    whatsapp: FakeWhatsApp,
    saved: list[Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def extract(self: Any, **kwargs: Any) -> ExtractionResult:
        if kwargs["image_bytes"] is not None:
            assert kwargs["text"] is None
            return _note(
                page_or_link=18,
                cleaned_snippet="Highlighted lines.",
                core_concept="Limits matter.",
            )
        return _merge_reply(kwargs)

    _patch_extract(monkeypatch, extract)
    await process_incoming_message(
        _event(
            None,
            START,
            message_id="image-plain",
            message_type="image",
            media_id="media-plain",
        )
    )
    assert saved == []
    assert whatsapp.sent[-1][1] == (
        "What Action Item (To read / To watch / To listen / Remember / None) "
        "and Priority (1-5, default 3) should I set?"
    )

    await process_incoming_message(_event("Remember, 4", START, message_id="image-action"))
    assert len(saved) == 1
    assert saved[0].action_item == "Remember"
    assert saved[0].priority == 4
    assert saved[0].page_or_link == 18
    assert saved[0].snippet == "Highlighted lines."
    assert "Action Item: Remember" in whatsapp.sent[-1][1]
    assert "Priority: 4" in whatsapp.sent[-1][1]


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
    assert await get_session(PHONE) is None


async def test_sheets_failure_sends_an_error_reply(
    whatsapp: FakeWhatsApp,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def extract(self: Any, **kwargs: Any) -> ExtractionResult:
        return _note(page_or_link=3)

    async def append(entry: Any) -> None:
        raise ExternalServiceError("sheet append failed")

    _patch_extract(monkeypatch, extract)
    monkeypatch.setattr("app.orchestrator.append_sheet_entry", append)
    await process_incoming_message(_event("a note", START, message_id="fail-sheet"))

    assert whatsapp.sent == [(PHONE, "I couldn't save that note. Please try again.")]
    assert await get_session(PHONE) is None
