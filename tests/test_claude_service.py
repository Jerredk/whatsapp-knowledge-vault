"""Claude extraction payload, merge rules, and error mapping."""

import base64
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
from anthropic import APIStatusError

from app.claude_service import (
    TOOL_NAME,
    ClaudeService,
    build_system_prompt,
    build_user_content,
    extraction_tool,
    finalize_extraction,
)
from app.exceptions import ExternalServiceError

SNIPPET = "A system is more than the sum of its parts."
CONCEPT = "Feedback loops, not single events, drive the outcome."
BOOK = "Thinking in Systems"
LINKEDIN_URL = "https://www.linkedin.com/posts/jane-doe-framework"
VIDEO_URL = "https://www.youtube.com/watch?v=abc123"


def _tool_payload(**overrides: Any) -> dict[str, Any]:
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
    return payload


def _message(payload: dict[str, Any]) -> SimpleNamespace:
    block = SimpleNamespace(type="tool_use", name=TOOL_NAME, input=payload)
    return SimpleNamespace(content=[block])


class _Messages:
    def __init__(self, payload: dict[str, Any] | None = None, error: Exception | None = None):
        self.payload = payload or _tool_payload()
        self.error = error
        self.kwargs: dict[str, Any] | None = None

    async def create(self, **kwargs: Any) -> SimpleNamespace:
        self.kwargs = kwargs
        if self.error is not None:
            raise self.error
        return _message(self.payload)


class _Client:
    def __init__(self, payload: dict[str, Any] | None = None, error: Exception | None = None):
        self.messages = _Messages(payload, error)


def _service(
    payload: dict[str, Any] | None = None,
    error: Exception | None = None,
) -> ClaudeService:
    client = _Client(payload, error)
    return ClaudeService(client=client, model="claude-sonnet-4-6")  # type: ignore[arg-type]


def _draft(**overrides: Any) -> dict[str, Any]:
    draft: dict[str, Any] = {
        "resource": None,
        "resource_type": "book",
        "page_or_link": None,
        "cleaned_snippet": SNIPPET,
        "core_concept": CONCEPT,
        "action_item": "None",
        "priority": 3,
    }
    draft.update(overrides)
    return draft


def test_image_block_is_base64_and_prompt_includes_context() -> None:
    image = b"\x89PNG page"
    blocks = build_user_content("see page 4", image, "image/png")
    assert blocks[0] == {
        "type": "image",
        "source": {
            "type": "base64",
            "media_type": "image/png",
            "data": base64.b64encode(image).decode("ascii"),
        },
    }
    assert "see page 4" in blocks[1]["text"]
    prompt = build_system_prompt(BOOK, "book", _draft())
    assert "Last completed resource:" in prompt
    assert BOOK in prompt
    assert SNIPPET in prompt
    assert "Pending draft:" in prompt
    assert "Do not assign last completed resource unless" in prompt


def test_tool_schema_describes_action_and_priority() -> None:
    schema = extraction_tool()["input_schema"]
    assert schema["properties"]["action_item"]["enum"] == [
        "None",
        "To read",
        "To watch",
        "To listen",
        "Remember",
    ]
    assert "1 to 5" in schema["properties"]["priority"]["description"]
    concept = schema["properties"]["core_concept"]["description"]
    assert "Unknown" in concept
    assert "Needs summary — bare link without text" in concept
    assert "same" in schema["properties"]["use_previous_resource"]["description"]


@pytest.mark.asyncio
async def test_request_uses_forced_tool_and_parses_extraction() -> None:
    service = _service()
    client = service._client
    result = await service.extract_note_data(
        "highlight from page 12",
        None,
        None,
        BOOK,
        "book",
        None,
    )
    kwargs = client.messages.kwargs
    assert kwargs is not None
    assert kwargs["model"] == "claude-sonnet-4-6"
    assert kwargs["tool_choice"] == {"type": "tool", "name": TOOL_NAME}
    assert BOOK in kwargs["system"]
    assert result.cleaned_snippet == SNIPPET
    assert result.page_or_link == 12
    assert result.resource is None
    assert result.use_previous_resource is False


def test_caption_page_overrides_the_printed_page() -> None:
    prompt = build_system_prompt(None, None, None)
    assert "overrides a page printed on the photograph" in prompt
    result = finalize_extraction(
        _tool_payload(page_or_link=7),
        text="page 42",
        last_completed_resource=BOOK,
        last_completed_resource_type="book",
        pending_draft=None,
        has_image=True,
    )
    assert result.page_or_link == 42
    assert result.resource == BOOK
    preface = finalize_extraction(
        _tool_payload(page_or_link=7),
        text="p. 0",
        last_completed_resource=BOOK,
        last_completed_resource_type="book",
        pending_draft=None,
        has_image=True,
    )
    assert preface.page_or_link == 0


def test_printed_page_is_kept_when_the_caption_states_none() -> None:
    result = finalize_extraction(
        _tool_payload(page_or_link=7),
        text="The highlighted passage about feedback.",
        last_completed_resource=BOOK,
        last_completed_resource_type="book",
        pending_draft=None,
        has_image=True,
    )
    assert result.page_or_link == 7
    assert result.resource == BOOK


def test_book_quote_without_a_page_leaves_page_or_link_empty() -> None:
    result = finalize_extraction(
        _tool_payload(page_or_link=12),
        text=SNIPPET,
        last_completed_resource=None,
        last_completed_resource_type=None,
        pending_draft=None,
    )
    assert result.resource == BOOK
    assert result.resource_type == "book"
    assert result.page_or_link is None


def test_linkedin_url_sets_link_action_and_priority() -> None:
    result = finalize_extraction(
        _tool_payload(
            resource="LinkedIn - Jane Doe",
            resource_type="book",
            page_or_link=None,
            action_item="None",
            priority=3,
        ),
        text=f"Read this weekend. priority 4. {LINKEDIN_URL}",
        last_completed_resource=BOOK,
        last_completed_resource_type="book",
        pending_draft=None,
    )
    assert result.resource == "LinkedIn - Jane Doe"
    assert result.resource_type == "linkedin"
    assert result.page_or_link == LINKEDIN_URL
    assert result.action_item == "To read"
    assert result.priority == 4
    assert result.author == "Unknown"
    assert result.use_previous_resource is False


def test_continue_watching_marks_a_video_to_watch() -> None:
    result = finalize_extraction(
        _tool_payload(
            resource="YouTube - Feedback loops",
            resource_type="unknown",
            page_or_link=None,
            action_item="None",
        ),
        text=f"continue watching this video {VIDEO_URL}",
        last_completed_resource=BOOK,
        last_completed_resource_type="book",
        pending_draft=None,
    )
    assert result.resource == "YouTube - Feedback loops"
    assert result.resource_type == "video"
    assert result.page_or_link == VIDEO_URL
    assert result.action_item == "To watch"
    assert result.priority == 3
    assert result.author == "Unknown"


def test_quote_without_commentary_does_not_keep_an_unknown_concept() -> None:
    result = finalize_extraction(
        _tool_payload(core_concept="Unknown", cleaned_snippet=SNIPPET, page_or_link=None),
        text=SNIPPET,
        last_completed_resource=None,
        last_completed_resource_type=None,
        pending_draft=None,
    )
    assert result.cleaned_snippet == SNIPPET
    assert result.core_concept.strip()
    assert result.core_concept.casefold() not in {"unknown", "n/a", "none"}


@pytest.mark.parametrize("reply", ["42", "same"])
def test_clarification_reply_keeps_the_draft_concept(reply: str) -> None:
    result = finalize_extraction(
        _tool_payload(
            resource=None,
            resource_type="unknown",
            page_or_link=None,
            cleaned_snippet="Unknown",
            core_concept="None",
        ),
        text=reply,
        last_completed_resource=BOOK,
        last_completed_resource_type="book",
        last_completed_author="Donella H. Meadows",
        pending_draft=_draft(resource=BOOK, cleaned_snippet=SNIPPET, core_concept=CONCEPT),
    )
    assert result.core_concept == CONCEPT
    assert result.cleaned_snippet == SNIPPET


def test_known_book_author_is_filled_and_an_unknown_book_stays_blank() -> None:
    known = finalize_extraction(
        _tool_payload(resource="Atomic Habits", page_or_link=None, author=None),
        text="Atomic Habits",
        last_completed_resource=None,
        last_completed_resource_type=None,
        pending_draft=None,
    )
    assert known.author == "James Clear"
    stated = finalize_extraction(
        _tool_payload(resource=BOOK, page_or_link=None, author=None),
        text=f"{BOOK} by Jane Q. Reader",
        last_completed_resource=None,
        last_completed_resource_type=None,
        pending_draft=None,
    )
    assert stated.author == "Jane Q. Reader"
    unknown = finalize_extraction(
        _tool_payload(resource="Workshop Notes", page_or_link=None, author=None),
        text="Workshop Notes",
        last_completed_resource=None,
        last_completed_resource_type=None,
        pending_draft=None,
    )
    assert unknown.author is None


def test_same_uses_last_completed_resource_and_a_new_quote_does_not() -> None:
    same = finalize_extraction(
        _tool_payload(resource=None, resource_type="unknown", page_or_link=None),
        text="same",
        last_completed_resource=BOOK,
        last_completed_resource_type="book",
        last_completed_author="Donella H. Meadows",
        pending_draft=None,
    )
    assert same.use_previous_resource is True
    assert same.resource == BOOK
    assert same.resource_type == "book"
    assert same.author == "Donella H. Meadows"

    omitted = finalize_extraction(
        _tool_payload(),
        text=SNIPPET,
        last_completed_resource=BOOK,
        last_completed_resource_type="book",
        pending_draft=None,
    )
    assert omitted.resource is None
    assert omitted.resource_type == "unknown"
    assert omitted.use_previous_resource is False

    missing_last = finalize_extraction(
        _tool_payload(resource="Some other title", resource_type="book"),
        text="ditto",
        last_completed_resource=None,
        last_completed_resource_type=None,
        pending_draft=None,
    )
    assert missing_last.use_previous_resource is True
    assert missing_last.resource is None


def test_online_screenshot_without_a_url_uses_not_applicable() -> None:
    result = finalize_extraction(
        _tool_payload(
            resource="LinkedIn - Jane Doe",
            resource_type="linkedin",
            page_or_link=None,
        ),
        text="The post about feedback loops.",
        last_completed_resource=None,
        last_completed_resource_type=None,
        pending_draft=None,
        has_image=True,
    )
    assert result.page_or_link == "N/A"
    assert result.resource == "LinkedIn - Jane Doe"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("reply", "field", "expected"),
    [
        ("42", "page_or_link", 42),
        ("0", "page_or_link", 0),
        ("page 42", "page_or_link", 42),
        ("p. 42", "page_or_link", 42),
        ("pg 42", "page_or_link", 42),
        ("Thinking in Systems", "resource", "Thinking in Systems"),
        ("priority 4", "priority", 4),
        ("To watch", "action_item", "To watch"),
    ],
)
async def test_clarification_keeps_snippet_and_merges_reply(
    reply: str,
    field: str,
    expected: int | str,
) -> None:
    service = _service(
        _tool_payload(
            resource=None,
            resource_type="unknown",
            page_or_link=None,
            cleaned_snippet="model dropped the passage",
            core_concept="model dropped the concept",
            action_item="Remember",
            priority=5,
        )
    )
    result = await service.extract_note_data(reply, None, None, None, None, _draft())
    assert result.cleaned_snippet == SNIPPET
    assert result.core_concept == CONCEPT
    assert getattr(result, field) == expected
    if field == "page_or_link":
        assert result.resource is None
        assert result.use_previous_resource is False
    if field == "resource":
        assert result.resource_type == "book"
        assert result.use_previous_resource is False
    if field == "priority":
        assert result.resource is None
        assert result.action_item == "None"
    if field == "action_item":
        assert result.priority == 3


@pytest.mark.asyncio
async def test_api_status_error_becomes_external_service_error() -> None:
    response = httpx.Response(
        500,
        request=httpx.Request("POST", "https://api.anthropic.com/v1/messages"),
    )
    error = APIStatusError("upstream failed", response=response, body={"error": {"message": "no"}})
    service = _service(error=error)
    with pytest.raises(ExternalServiceError, match="HTTP 500"):
        await service.extract_note_data("note", None, None, None, None, None)


@pytest.mark.asyncio
async def test_unsupported_mime_type_is_rejected_before_the_api() -> None:
    service = _service()
    with pytest.raises(ExternalServiceError, match="Unsupported image type"):
        await service.extract_note_data("caption", b"gif89", "image/bmp", None, None, None)
    assert service._client.messages.kwargs is None
