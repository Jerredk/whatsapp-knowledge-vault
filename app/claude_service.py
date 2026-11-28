"""Extract a structured note from text or a page photo with Claude."""

import base64
import json
import logging
import re
from typing import Any

from anthropic import APIError, APIStatusError, AsyncAnthropic, RateLimitError
from pydantic import ValidationError

from app.config import get_settings
from app.exceptions import ExternalServiceError
from app.schemas import ExtractionResult

logger = logging.getLogger("whatsapp_notetaker")

TOOL_NAME = "record_extracted_note"
SUPPORTED_IMAGE_MIME_TYPES = frozenset(
    {"image/jpeg", "image/png", "image/webp", "image/gif"}
)
_PAGE_REPLY = re.compile(r"\d+")
_PAGE_PHRASE = re.compile(r"(?:page|pg|p)\.?\s*#?\s*(\d+)", re.IGNORECASE)
_STATED_PAGE = re.compile(r"\b(?:page|pg|p)\.?\s*#?\s*(\d+)\b", re.IGNORECASE)
_URL_REPLY = re.compile(r"https?://", re.IGNORECASE)


def build_system_prompt(
    active_resource: str | None,
    active_resource_type: str | None,
    pending_draft: dict[str, Any] | None,
) -> str:
    """Instructions plus the current resource and any draft waiting for a reply."""
    draft_text = "none"
    if pending_draft is not None:
        draft_text = json.dumps(pending_draft, ensure_ascii=False, default=str)
    return "\n".join(
        [
            "You extract one personal reading note and call record_extracted_note.",
            "Fix obvious OCR artifacts and typing errors. Keep the author's phrasing,",
            "voice, and terminology. cleaned_snippet is the passage, not a paraphrase.",
            "core_concept is one or two sentences: the insight the user wants to remember.",
            "When the image is present, OCR it accurately. Prefer highlighted, underlined,",
            "or bracketed passages. Otherwise use the primary coherent passage. Strip",
            "running page headers, footers, and end-of-line word hyphenation.",
            "If the user includes a URL or explicitly names a new book or article, put it",
            "in resource, set resource_type to url or book, and set is_new_resource true.",
            "If no new resource is mentioned, inherit the active resource and its type and",
            "set is_new_resource false.",
            "A url resource always has page 0. For a book, a page stated in the",
            "caption or typed note wins, including page 42, p. 42, and pg 42.",
            "Use a page printed on the photograph only when that text states no page.",
            "If neither source states a page, page is null. Page 0 is a valid page.",
            "When a pending draft is present, the user message supplies the missing",
            "resource and/or page. A reply that is only 42, 0, page 42, p. 42, or",
            "pg 42 sets the page and keeps the draft resource. Keep that draft's",
            "cleaned_snippet and core_concept. Do not replace the draft with a new quote.",
            f"Active resource: {active_resource or 'none'}",
            f"Active resource type: {active_resource_type or 'none'}",
            f"Pending draft: {draft_text}",
        ]
    )


def build_user_content(
    text: str | None,
    image_bytes: bytes | None,
    image_mime_type: str | None,
) -> list[dict[str, Any]]:
    """Validate the input and build the user content blocks, including base64 images."""
    _require_extractable_input(text, image_bytes, image_mime_type)
    blocks: list[dict[str, Any]] = []
    if image_bytes:
        encoded = base64.b64encode(image_bytes).decode("ascii")
        blocks.append(
            {
                "type": "image",
                "source": {
                    "type": "base64",
                    "media_type": image_mime_type,
                    "data": encoded,
                },
            }
        )
    note = text.strip() if isinstance(text, str) else ""
    if image_bytes and note:
        instruction = (
            "Caption or typed note:\n"
            f"{note}\n"
            "A page number in this text overrides a page number printed on the image."
        )
    elif image_bytes:
        instruction = "Extract the note from the image."
    else:
        instruction = note
    blocks.append({"type": "text", "text": instruction})
    return blocks


def extraction_tool() -> dict[str, Any]:
    """Tool schema matching ExtractionResult."""
    schema = ExtractionResult.model_json_schema()
    schema.pop("title", None)
    return {
        "name": TOOL_NAME,
        "description": "Record the extracted reading note.",
        "input_schema": schema,
    }


def parse_tool_result(message: Any) -> dict[str, Any]:
    """Return the record_extracted_note input from a Claude message."""
    content = getattr(message, "content", None)
    if not isinstance(content, list):
        raise ExternalServiceError("Claude response did not include a note.")
    for block in content:
        if isinstance(block, dict):
            block_type = block.get("type")
            name = block.get("name")
            raw = block.get("input")
        else:
            block_type = getattr(block, "type", None)
            name = getattr(block, "name", None)
            raw = getattr(block, "input", None)
        if block_type == "tool_use" and name == TOOL_NAME and isinstance(raw, dict):
            return raw
    raise ExternalServiceError("Claude response did not include a note.")


def finalize_extraction(
    raw: dict[str, Any],
    *,
    text: str | None,
    active_resource: str | None,
    active_resource_type: str | None,
    pending_draft: dict[str, Any] | None,
) -> ExtractionResult:
    """Validate the tool payload and apply page, inheritance, and draft rules."""
    try:
        result = ExtractionResult.model_validate(_coerce_tool_input(raw))
    except ValidationError as exc:
        logger.exception("Claude extraction did not match the note schema")
        raise ExternalServiceError("Claude extraction did not match the note schema.") from exc
    if pending_draft is None:
        result = _inherit_active_resource(result, active_resource, active_resource_type)
        result = _apply_stated_page(text, result)
    else:
        result = _merge_clarification(text, pending_draft, result)
    if result.resource_type == "url":
        result = result.model_copy(update={"page": 0})
    return result


class ClaudeService:
    """Async Claude extractor. Pass a client in tests; otherwise use settings."""

    def __init__(
        self,
        client: AsyncAnthropic | None = None,
        model: str | None = None,
    ) -> None:
        if client is not None and model is not None:
            self._client = client
            self._model = model
            return
        settings = get_settings()
        self._model = model or settings.claude_model
        self._client = client or AsyncAnthropic(
            api_key=settings.anthropic_api_key.get_secret_value()
        )

    async def extract_note_data(
        self,
        text: str | None,
        image_bytes: bytes | None,
        image_mime_type: str | None,
        active_resource: str | None,
        active_resource_type: str | None,
        pending_draft: dict[str, Any] | None,
    ) -> ExtractionResult:
        """Extract one note. Unsupported images and empty input fail before the API call."""
        user_content = build_user_content(text, image_bytes, image_mime_type)
        system = build_system_prompt(active_resource, active_resource_type, pending_draft)
        try:
            message = await self._client.messages.create(
                model=self._model,
                max_tokens=1024,
                system=system,
                tools=[extraction_tool()],
                tool_choice={"type": "tool", "name": TOOL_NAME},
                messages=[{"role": "user", "content": user_content}],
            )
        except RateLimitError as exc:
            logger.exception("Claude rate limit")
            raise ExternalServiceError("Claude rate limit reached.") from exc
        except APIStatusError as exc:
            logger.exception("Claude request failed status=%s", exc.status_code)
            raise ExternalServiceError(
                f"Claude request failed with HTTP {exc.status_code}."
            ) from exc
        except APIError as exc:
            logger.exception("Claude request failed")
            raise ExternalServiceError("Claude request failed.") from exc
        raw = parse_tool_result(message)
        return finalize_extraction(
            raw,
            text=text,
            active_resource=active_resource,
            active_resource_type=active_resource_type,
            pending_draft=pending_draft,
        )


def _require_extractable_input(
    text: str | None,
    image_bytes: bytes | None,
    image_mime_type: str | None,
) -> None:
    has_text = isinstance(text, str) and bool(text.strip())
    has_image = bool(image_bytes)
    if not has_text and not has_image:
        raise ExternalServiceError("Claude extraction needs text or an image.")
    if has_image and image_mime_type not in SUPPORTED_IMAGE_MIME_TYPES:
        raise ExternalServiceError(
            "Unsupported image type. Use image/jpeg, image/png, image/webp, or image/gif."
        )


def _coerce_tool_input(raw: dict[str, Any]) -> dict[str, Any]:
    data = dict(raw)
    page = data.get("page")
    if isinstance(page, str) and page.strip().isdigit():
        data["page"] = int(page.strip())
    return data


def _clarification_page(reply: str) -> int | None:
    """Return a page when the whole reply is 42, 0, page 42, p. 42, or pg 42."""
    if not reply:
        return None
    if _PAGE_REPLY.fullmatch(reply):
        return int(reply)
    match = _PAGE_PHRASE.fullmatch(reply)
    if match is None:
        return None
    return int(match.group(1))


def _stated_page(text: str | None) -> int | None:
    """Return a page the user wrote, such as 42, page 42, p. 42, or pg 42."""
    if not isinstance(text, str):
        return None
    stripped = text.strip()
    if not stripped:
        return None
    if _PAGE_REPLY.fullmatch(stripped):
        return int(stripped)
    match = _STATED_PAGE.search(stripped)
    if match is None:
        return None
    return int(match.group(1))


def _apply_stated_page(text: str | None, result: ExtractionResult) -> ExtractionResult:
    """Let a caption or typed page replace the page printed on a photo."""
    page = _stated_page(text)
    if page is None:
        return result
    return result.model_copy(update={"page": page})


def _inherit_active_resource(
    result: ExtractionResult,
    active_resource: str | None,
    active_resource_type: str | None,
) -> ExtractionResult:
    if result.is_new_resource or not active_resource:
        return result
    updates: dict[str, Any] = {}
    if result.resource is None:
        updates["resource"] = active_resource
    if result.resource_type == "unknown" and active_resource_type in {"book", "url", "unknown"}:
        updates["resource_type"] = active_resource_type
    if not updates:
        return result
    return result.model_copy(update=updates)


def _merge_clarification(
    text: str | None,
    pending_draft: dict[str, Any],
    result: ExtractionResult,
) -> ExtractionResult:
    """Keep the draft passage and fill resource or page from a short reply."""
    updates: dict[str, Any] = {}
    snippet = pending_draft.get("cleaned_snippet")
    concept = pending_draft.get("core_concept")
    if isinstance(snippet, str):
        updates["cleaned_snippet"] = snippet
    if isinstance(concept, str):
        updates["core_concept"] = concept
    reply = text.strip() if isinstance(text, str) else ""
    page = _clarification_page(reply)
    if page is not None:
        updates["page"] = page
        updates["is_new_resource"] = False
        _keep_draft_resource(pending_draft, result, updates)
    elif reply and _URL_REPLY.search(reply):
        updates["resource"] = reply
        updates["resource_type"] = "url"
        updates["page"] = 0
        updates["is_new_resource"] = True
    elif reply:
        updates["resource"] = reply
        updates["resource_type"] = "book"
        updates["is_new_resource"] = True
        if result.page is None and isinstance(pending_draft.get("page"), int):
            updates["page"] = pending_draft["page"]
    else:
        _keep_draft_resource(pending_draft, result, updates)
    return result.model_copy(update=updates)


def _keep_draft_resource(
    pending_draft: dict[str, Any],
    result: ExtractionResult,
    updates: dict[str, Any],
) -> None:
    resource = pending_draft.get("resource")
    if result.resource is None and isinstance(resource, str):
        updates["resource"] = resource
    resource_type = pending_draft.get("resource_type")
    if result.resource_type == "unknown" and resource_type in {"book", "url", "unknown"}:
        updates["resource_type"] = resource_type
