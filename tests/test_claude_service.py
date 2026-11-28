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
    finalize_extraction,
)
from app.exceptions import ExternalServiceError

SNIPPET = "A system is more than the sum of its parts."
CONCEPT = "Feedback loops, not single events, drive the outcome."


def _tool_payload(**overrides: Any) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "resource": "Thinking in Systems",
        "resource_type": "book",
        "page": 12,
        "cleaned_snippet": SNIPPET,
        "core_concept": CONCEPT,
        "is_new_resource": True,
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
        "page": None,
        "cleaned_snippet": SNIPPET,
        "core_concept": CONCEPT,
        "is_new_resource": False,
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
    draft = _draft()
    prompt = build_system_prompt("Draft Book", "book", draft)
    assert "Draft Book" in prompt
    assert SNIPPET in prompt
    assert "Pending draft:" in prompt


@pytest.mark.asyncio
async def test_request_uses_forced_tool_and_parses_extraction() -> None:
    service = _service()
    client = service._client
    result = await service.extract_note_data(
        "highlight from page 12",
        None,
        None,
        "Thinking in Systems",
        "book",
        None,
    )
    kwargs = client.messages.kwargs
    assert kwargs is not None
    assert kwargs["model"] == "claude-sonnet-4-6"
    assert kwargs["tool_choice"] == {"type": "tool", "name": TOOL_NAME}
    assert "Thinking in Systems" in kwargs["system"]
    assert result.cleaned_snippet == SNIPPET
    assert result.page == 12
    assert result.resource_type == "book"


def test_caption_page_overrides_the_printed_page() -> None:
    prompt = build_system_prompt(None, None, None)
    assert "caption or typed note wins" in prompt
    assert "printed on the photograph only when" in prompt
    result = finalize_extraction(
        _tool_payload(page=7),
        text="page 42",
        active_resource="Thinking in Systems",
        active_resource_type="book",
        pending_draft=None,
    )
    assert result.page == 42
    preface = finalize_extraction(
        _tool_payload(page=7),
        text="p. 0",
        active_resource="Thinking in Systems",
        active_resource_type="book",
        pending_draft=None,
    )
    assert preface.page == 0


def test_printed_page_is_kept_when_the_caption_states_none() -> None:
    result = finalize_extraction(
        _tool_payload(page=7),
        text="The highlighted passage about feedback.",
        active_resource="Thinking in Systems",
        active_resource_type="book",
        pending_draft=None,
    )
    assert result.page == 7


def test_url_page_is_zero_when_the_model_omits_it() -> None:
    result = finalize_extraction(
        _tool_payload(resource="https://example.com/note", resource_type="url", page=None),
        text="https://example.com/note",
        active_resource=None,
        active_resource_type=None,
        pending_draft=None,
    )
    assert result.page == 0
    assert result.resource_type == "url"
    caption = finalize_extraction(
        _tool_payload(resource="https://example.com/note", resource_type="url", page=7),
        text="page 42",
        active_resource=None,
        active_resource_type=None,
        pending_draft=None,
    )
    assert caption.page == 0


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("reply", "field", "expected"),
    [
        ("42", "page", 42),
        ("0", "page", 0),
        ("page 42", "page", 42),
        ("p. 42", "page", 42),
        ("pg 42", "page", 42),
        ("Thinking in Systems", "resource", "Thinking in Systems"),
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
            page=None,
            cleaned_snippet="model dropped the passage",
            core_concept="model dropped the concept",
            is_new_resource=False,
        )
    )
    result = await service.extract_note_data(reply, None, None, None, None, _draft())
    assert result.cleaned_snippet == SNIPPET
    assert result.core_concept == CONCEPT
    assert getattr(result, field) == expected
    if field == "page":
        assert result.resource is None
        assert result.is_new_resource is False
    if field == "resource":
        assert result.resource_type == "book"
        assert result.is_new_resource is True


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
