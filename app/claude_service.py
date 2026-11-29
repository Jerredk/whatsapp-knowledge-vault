"""Extract a structured bookmark from text or a screenshot with Claude."""

import base64
import json
import logging
import re
from typing import Any
from urllib.parse import urlparse

from anthropic import APIError, APIStatusError, AsyncAnthropic, RateLimitError
from pydantic import ValidationError

from app.config import get_settings
from app.exceptions import ExternalServiceError
from app.schemas import ExtractionResult

logger = logging.getLogger("whatsapp_notetaker")

TOOL_NAME = "record_extracted_note"
SUPPORTED_IMAGE_MIME_TYPES = frozenset({"image/jpeg", "image/png", "image/webp", "image/gif"})
_RESOURCE_TYPES = frozenset({"book", "linkedin", "video", "article", "other", "unknown"})
_ONLINE_TYPES = frozenset({"linkedin", "video", "article", "other"})
_ACTION_ITEMS = frozenset({"None", "To read", "To watch", "To listen", "Remember"})
_PAGE_REPLY = re.compile(r"\d+")
_PAGE_PHRASE = re.compile(r"(?:(?:page|pg|p\.)\s*#?\s*(\d+)|p\s+#?\s*(\d+))", re.IGNORECASE)
_STATED_PAGE = re.compile(
    r"\b(?:(?:page|pg|p\.)\s*#?\s*(\d+)|p\s+#?\s*(\d+))\b",
    re.IGNORECASE,
)
_URL = re.compile(r"https?://[^\s<>\"']+", re.IGNORECASE)
_SAME = re.compile(
    r"\b(?:same(?:\s+as\s+last|\s+resource|\s+book)?|previous|ditto)\b",
    re.IGNORECASE,
)
_PRIORITY_NUMBER = re.compile(r"\b(?:p\s*([1-5])|priority\s*([1-5]))\b", re.IGNORECASE)
_BARE_PRIORITY = re.compile(r"(?:,\s*|\s+)([1-5])\s*$")
_DEFAULT_ACTION_REPLY = re.compile(r"(?i)^(?:ok|default|none)$")
_PRIORITY_HIGH = re.compile(r"\b(?:urgent|must\s+read|top\s+priority)\b", re.IGNORECASE)
_PRIORITY_LOW = re.compile(r"\blow\s+priority\b", re.IGNORECASE)
_ACTION_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"\b(?:continue watching|watch later|to watch)\b", re.IGNORECASE), "To watch"),
    (re.compile(r"\b(?:read this weekend|must\s+read|to read)\b", re.IGNORECASE), "To read"),
    (re.compile(r"\b(?:podcast to listen|to listen|listen to)\b", re.IGNORECASE), "To listen"),
    (re.compile(r"\b(?:remember this|to remember)\b", re.IGNORECASE), "Remember"),
)
_ACTION_LABEL = re.compile(r"\b(?:to read|to watch|to listen|remember|none)\b", re.IGNORECASE)
_KNOWN_AUTHORS = {
    "atomic habits": "James Clear",
    "thinking in systems": "Donella H. Meadows",
}
_BY_AUTHOR = re.compile(r"\bby\s+(.+)$", re.IGNORECASE)
_AUTHOR_STOP = re.compile(r"\b(?:page|pg|p\.|priority)\b", re.IGNORECASE)
_CUE_TEXT = re.compile(
    r"\b(?:p\s*[1-5]|priority\s*[1-5]|urgent|must\s+read|top\s+priority|low\s+priority|"
    r"continue watching|watch later|read this weekend|podcast to listen|listen to|"
    r"remember this|to remember|to read|to watch|to listen|"
    r"same(?:\s+as\s+last|\s+resource|\s+book)?|"
    r"previous|ditto|none)\b",
    re.IGNORECASE,
)


def build_system_prompt(
    last_completed_resource: str | None,
    last_completed_resource_type: str | None,
    pending_draft: dict[str, Any] | None,
    default_priority: int = 3,
    last_completed_author: str | None = None,
) -> str:
    """Instructions plus the last saved resource and any draft waiting for a reply."""
    draft_text = "none"
    if pending_draft is not None:
        draft_text = json.dumps(pending_draft, ensure_ascii=False, default=str)
    return "\n".join(
        [
            "You extract one bookmark and call record_extracted_note.",
            "Fix obvious OCR artifacts and typing errors. Keep the author's phrasing,",
            "voice, and terminology. cleaned_snippet is the passage, not a paraphrase.",
            "Always synthesize a crisp 1-2 sentence takeaway explaining the central idea, "
            "framework, or reason this item is worth keeping, even if the user provided "
            "zero personal commentary.",
            'Never return "Unknown", "N/A", or an empty core_concept when cleaned_snippet, '
            "image text, or a descriptive URL is present.",
            'Use "Needs summary — bare link without text" only for a raw opaque URL such as '
            "https://lnkd.in/xyz or https://youtu.be/abc with no caption, accompanying text, "
            "or descriptive URL slug.",
            "When an image is present, OCR it accurately. Prefer highlighted, underlined,",
            "or bracketed passages. Otherwise use the primary coherent passage. Strip",
            "running page headers, footers, and end-of-line word hyphenation.",
            "Do not assign last completed resource unless the user explicitly says same,",
            "same resource, same book, same as last, previous, or ditto.",
            "When they do, set use_previous_resource true and copy resource,",
            "resource_type, and author from the last completed resource.",
            "If that resource is missing, set use_previous_resource true and resource null.",
            "A stated author overrides the copied author.",
            "Otherwise extract resource only from this message or image. If no book title,",
            "author, post source, or URL is identifiable, set resource null and",
            'resource_type "unknown". Leave use_previous_resource false.',
            "For a LinkedIn, YouTube, or article URL, set page_or_link to that exact URL.",
            'Use resource_type "linkedin", "video", or "article". resource is a short',
            'human name such as "LinkedIn - <Author or Topic>" or "YouTube - <Title>",',
            "or the URL itself when no title or author is visible.",
            'For a book, resource is the title, resource_type is "book", and page_or_link',
            "is the integer page from the caption, typed note, or photographed page.",
            "A page in the caption or typed note overrides a page printed on the photograph.",
            "If no page is stated or visible, page_or_link is null. Page 0 is unnumbered.",
            "For a book, author is the writer named in the message or image, or the",
            "unambiguous author of a well-known title. Otherwise author is null.",
            "For LinkedIn, video, or an article, author is the creator or channel.",
            'If that person is not visible, author is "Unknown".',
            'A screenshot of a known online source with no visible URL uses page_or_link "N/A".',
            'action_item is exactly "None", "To read", "To watch", "To listen", or "Remember".',
            'Use "To watch" for watch later or continue watching, "To read" for a reading',
            'plan, "To listen" for audio, and "Remember" for a framework to retain.',
            'When no action is stated, action_item is "None".',
            "Set action_item_explicit true only when the text or caption states an action",
            "or a priority, such as to read, to watch, to listen, remember, none, or p1",
            "through p5. Leave it false when the user gave no instruction, including an",
            "uncaptioned photo.",
            "priority is an integer from 1 to 5, where 5 is highest. p5, priority 5,",
            "urgent, must read, and top priority are 5. low priority and p1 are 1.",
            f"When the user does not specify a priority, set priority to {default_priority}.",
            "When a pending draft is present, merge this reply into that draft. The reply",
            "may supply a source name, an author, same, a page, 0, an action, or a priority.",
            "A short reply such as a page, same, ok, or an action keeps the draft",
            "cleaned_snippet and core_concept. Do not replace them with Unknown or None.",
            "Replace that passage only when the reply adds new note commentary.",
            f"Last completed resource: {last_completed_resource or 'none'}",
            f"Last completed resource type: {last_completed_resource_type or 'none'}",
            f"Last completed author: {last_completed_author or 'none'}",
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
        instruction = "Extract the bookmark from the image."
    else:
        instruction = note
    blocks.append({"type": "text", "text": instruction})
    return blocks


def extraction_tool() -> dict[str, Any]:
    """Tool schema matching ExtractionResult, with the bookmark field rules."""
    schema = ExtractionResult.model_json_schema()
    schema.pop("title", None)
    _describe(
        schema,
        "resource",
        "Book title, human-readable source, or URL. Null when this message does not identify one.",
    )
    _describe(
        schema,
        "author",
        'Book author, post creator, or channel. Null for an unknown book. "Unknown" online.',
    )
    _describe(
        schema,
        "resource_type",
        'One of "book", "linkedin", "video", "article", "other", or "unknown".',
    )
    _describe(
        schema,
        "page_or_link",
        'Book page as an integer, the exact URL, "N/A" for an online screenshot, or null.',
    )
    _describe(
        schema,
        "cleaned_snippet",
        "Passage with OCR and typing errors fixed, not paraphrased.",
    )
    _describe(
        schema,
        "core_concept",
        (
            "Crisp 1-2 sentence takeaway. Never Unknown, N/A, or empty when a passage, "
            "image text, or descriptive link is present. Bare opaque URLs use "
            '"Needs summary — bare link without text".'
        ),
    )
    _describe(
        schema,
        "action_item",
        'Exactly "None", "To read", "To watch", "To listen", or "Remember".',
    )
    _describe(
        schema,
        "action_item_explicit",
        "True only when the user stated an action or a priority. False for an uncaptioned photo.",
    )
    _describe(schema, "priority", "Integer 1 to 5. 5 is highest. Use the default when unspecified.")
    _describe(
        schema,
        "use_previous_resource",
        "True only for same, same resource, same book, same as last, previous, or ditto.",
    )
    return {
        "name": TOOL_NAME,
        "description": "Record one bookmark with its source, author, link, action, and priority.",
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
    last_completed_resource: str | None,
    last_completed_resource_type: str | None,
    pending_draft: dict[str, Any] | None,
    has_image: bool = False,
    default_priority: int = 3,
    last_completed_author: str | None = None,
) -> ExtractionResult:
    """Validate the tool payload and apply source, page, action, and draft rules."""
    priority_omitted = "priority" not in raw
    try:
        result = ExtractionResult.model_validate(_coerce_tool_input(raw))
    except ValidationError as exc:
        logger.exception("Claude extraction did not match the note schema")
        raise ExternalServiceError("Claude extraction did not match the note schema.") from exc
    if pending_draft is None:
        result = _apply_new_capture(
            text,
            result,
            last_completed_resource=last_completed_resource,
            last_completed_resource_type=last_completed_resource_type,
            has_image=has_image,
            priority_omitted=priority_omitted,
            default_priority=default_priority,
            last_completed_author=last_completed_author,
        )
    else:
        result = _merge_clarification(
            text,
            pending_draft,
            result,
            last_completed_resource=last_completed_resource,
            last_completed_resource_type=last_completed_resource_type,
            default_priority=default_priority,
            last_completed_author=last_completed_author,
        )
    return _repair_core_concept(text, result, has_image=has_image)


class ClaudeService:
    """Async Claude extractor. Pass a client in tests; otherwise use settings."""

    def __init__(
        self,
        client: AsyncAnthropic | None = None,
        model: str | None = None,
    ) -> None:
        self._default_priority = 3
        if client is not None and model is not None:
            self._client = client
            self._model = model
            return
        settings = get_settings()
        self._default_priority = settings.default_priority
        self._model = model or settings.claude_model
        self._client = client or AsyncAnthropic(
            api_key=settings.anthropic_api_key.get_secret_value()
        )

    async def extract_note_data(
        self,
        text: str | None,
        image_bytes: bytes | None,
        image_mime_type: str | None,
        last_completed_resource: str | None,
        last_completed_resource_type: str | None,
        pending_draft: dict[str, Any] | None,
        last_completed_author: str | None = None,
    ) -> ExtractionResult:
        """Extract one bookmark. Unsupported images and empty input fail before the API call."""
        user_content = build_user_content(text, image_bytes, image_mime_type)
        system = build_system_prompt(
            last_completed_resource,
            last_completed_resource_type,
            pending_draft,
            self._default_priority,
            last_completed_author,
        )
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
            last_completed_resource=last_completed_resource,
            last_completed_resource_type=last_completed_resource_type,
            pending_draft=pending_draft,
            has_image=bool(image_bytes),
            default_priority=self._default_priority,
            last_completed_author=last_completed_author,
        )


def _describe(schema: dict[str, Any], name: str, text: str) -> None:
    properties = schema.get("properties")
    if not isinstance(properties, dict):
        return
    prop = properties.get(name)
    if isinstance(prop, dict):
        prop["description"] = text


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
    if "page_or_link" not in data and "page" in data:
        data["page_or_link"] = data.pop("page")
    page_or_link = data.get("page_or_link")
    if isinstance(page_or_link, str) and page_or_link.strip().isdigit():
        data["page_or_link"] = int(page_or_link.strip())
    priority = data.get("priority")
    if isinstance(priority, str) and priority.strip().isdigit():
        data["priority"] = int(priority.strip())
    action = data.get("action_item")
    if isinstance(action, str):
        canonical = _canonical_action(action)
        if canonical is not None:
            data["action_item"] = canonical
    return data


def _apply_new_capture(
    text: str | None,
    result: ExtractionResult,
    *,
    last_completed_resource: str | None,
    last_completed_resource_type: str | None,
    has_image: bool,
    priority_omitted: bool,
    default_priority: int,
    last_completed_author: str | None,
) -> ExtractionResult:
    urls = _urls(text)
    if urls:
        result = _apply_url(result, urls[0], last_completed_resource)
    elif _mentions_same(text):
        result = _apply_same(
            result,
            last_completed_resource,
            last_completed_resource_type,
            last_completed_author,
        )
    else:
        result = result.model_copy(update={"use_previous_resource": False})
        result = _reject_copied_resource(
            text,
            result,
            last_completed_resource=last_completed_resource,
            has_image=has_image,
        )
    result = _apply_page_or_link(text, result, has_image=has_image, urls=urls)
    result = _fill_author(text, result, last_completed_author)
    return _apply_action_and_priority(
        text,
        result,
        has_image=has_image,
        priority_omitted=priority_omitted,
        default_priority=default_priority,
    )


def _apply_url(
    result: ExtractionResult,
    url: str,
    last_completed_resource: str | None,
) -> ExtractionResult:
    resource = result.resource
    if not resource or resource == last_completed_resource:
        resource = url
    return result.model_copy(
        update={
            "resource": resource,
            "resource_type": _resource_type_for_url(url),
            "page_or_link": url,
            "use_previous_resource": False,
        }
    )


def _apply_same(
    result: ExtractionResult,
    last_completed_resource: str | None,
    last_completed_resource_type: str | None,
    last_completed_author: str | None = None,
) -> ExtractionResult:
    if not last_completed_resource:
        return result.model_copy(
            update={
                "resource": None,
                "resource_type": "unknown",
                "use_previous_resource": True,
            }
        )
    resource_type = (
        last_completed_resource_type
        if last_completed_resource_type in _RESOURCE_TYPES
        else "unknown"
    )
    author = result.author if _present(result.author) else _present(last_completed_author)
    return result.model_copy(
        update={
            "resource": last_completed_resource,
            "resource_type": resource_type,
            "author": author,
            "use_previous_resource": True,
        }
    )


def _reject_copied_resource(
    text: str | None,
    result: ExtractionResult,
    *,
    last_completed_resource: str | None,
    has_image: bool,
) -> ExtractionResult:
    """Drop a text-only copy of the previous source when this message never names it."""
    if has_image or not last_completed_resource or result.resource != last_completed_resource:
        return result
    if last_completed_resource.casefold() in (text or "").casefold():
        return result
    return result.model_copy(
        update={"resource": None, "resource_type": "unknown", "page_or_link": None}
    )


def _apply_page_or_link(
    text: str | None,
    result: ExtractionResult,
    *,
    has_image: bool,
    urls: list[str],
) -> ExtractionResult:
    if urls:
        return result
    stated = _stated_page(text)
    if stated is not None and result.resource_type in {"book", "unknown"}:
        return result.model_copy(update={"page_or_link": stated})
    if result.resource_type == "book":
        if has_image and isinstance(result.page_or_link, int):
            return result
        if not has_image:
            return result.model_copy(update={"page_or_link": None})
        return result
    if result.resource and result.resource_type in _ONLINE_TYPES and result.page_or_link is None:
        return result.model_copy(update={"page_or_link": "N/A"})
    return result


def _apply_action_and_priority(
    text: str | None,
    result: ExtractionResult,
    *,
    has_image: bool,
    priority_omitted: bool,
    default_priority: int,
) -> ExtractionResult:
    action = _action_from_text(text)
    priority = _priority_from_text(text)
    accepts_default = _accepts_default_action(text)
    explicit = action is not None or priority is not None or accepts_default
    updates: dict[str, Any] = {"action_item_explicit": explicit}
    if accepts_default:
        updates["action_item"] = "None"
        updates["priority"] = default_priority
    else:
        if action is not None:
            updates["action_item"] = action
        elif has_image and not explicit:
            updates["action_item"] = "None"
        if priority is not None:
            updates["priority"] = priority
        elif priority_omitted or (has_image and not explicit):
            updates["priority"] = default_priority
    return result.model_copy(update=updates)


def _merge_clarification(
    text: str | None,
    pending_draft: dict[str, Any],
    result: ExtractionResult,
    *,
    last_completed_resource: str | None,
    last_completed_resource_type: str | None,
    default_priority: int,
    last_completed_author: str | None,
) -> ExtractionResult:
    """Keep the draft passage and fill whatever this reply supplies."""
    updates: dict[str, Any] = {}
    reply = text.strip() if isinstance(text, str) else ""
    lock_passage = _is_field_reply(reply)
    snippet = _choose_passage(
        _draft_text(pending_draft, "cleaned_snippet", "snippet"),
        result.cleaned_snippet,
        lock_draft=lock_passage,
    )
    concept = _choose_passage(
        _draft_text(pending_draft, "core_concept"),
        result.core_concept,
        lock_draft=lock_passage,
    )
    if snippet is not None:
        updates["cleaned_snippet"] = snippet
    if concept is not None:
        updates["core_concept"] = concept
    page = _clarification_page(reply)
    urls = _urls(reply)
    if urls:
        updates["resource"] = result.resource or urls[0]
        updates["resource_type"] = _resource_type_for_url(urls[0])
        updates["page_or_link"] = urls[0]
        updates["use_previous_resource"] = False
    elif _mentions_same(reply):
        filled = _apply_same(
            result,
            last_completed_resource,
            last_completed_resource_type,
            last_completed_author,
        )
        updates["resource"] = filled.resource
        updates["resource_type"] = filled.resource_type
        updates["author"] = filled.author
        updates["use_previous_resource"] = True
        _keep_draft_page(pending_draft, updates)
    elif page is not None:
        updates["page_or_link"] = page
        updates["use_previous_resource"] = False
        _keep_draft_resource(pending_draft, result, updates)
        _keep_draft_author(pending_draft, updates)
    elif _draft_awaits_action(pending_draft) and _answers_action_prompt(reply):
        updates["use_previous_resource"] = False
        _keep_draft_resource(pending_draft, result, updates)
        _keep_draft_author(pending_draft, updates)
        _keep_draft_page(pending_draft, updates)
    elif _draft_needs_author(pending_draft) and reply and not _reply_is_only_cue(reply):
        updates["author"] = reply
        updates["use_previous_resource"] = False
        _keep_draft_resource(pending_draft, result, updates)
        _keep_draft_page(pending_draft, updates)
    elif reply and not _reply_is_only_cue(reply):
        updates["resource"] = reply
        updates["resource_type"] = "book"
        updates["use_previous_resource"] = False
        _keep_draft_page(pending_draft, updates)
    else:
        updates["use_previous_resource"] = False
        _keep_draft_resource(pending_draft, result, updates)
        _keep_draft_page(pending_draft, updates)
        _keep_draft_author(pending_draft, updates)
    _keep_draft_meta(pending_draft, reply, updates, default_priority)
    merged = result.model_copy(update=updates)
    return _fill_author(reply, merged, last_completed_author)


def _keep_draft_resource(
    pending_draft: dict[str, Any],
    result: ExtractionResult,
    updates: dict[str, Any],
) -> None:
    resource = pending_draft.get("resource")
    if result.resource is None and isinstance(resource, str):
        updates["resource"] = resource
    resource_type = pending_draft.get("resource_type")
    if result.resource_type == "unknown" and resource_type in _RESOURCE_TYPES:
        updates["resource_type"] = resource_type


def _keep_draft_author(pending_draft: dict[str, Any], updates: dict[str, Any]) -> None:
    if "author" in updates:
        return
    author = pending_draft.get("author")
    if _present(author if isinstance(author, str) else None):
        updates["author"] = author


def _keep_draft_page(pending_draft: dict[str, Any], updates: dict[str, Any]) -> None:
    if "page_or_link" in updates:
        return
    page_or_link = pending_draft.get("page_or_link", pending_draft.get("page"))
    if isinstance(page_or_link, bool):
        return
    if isinstance(page_or_link, int) and page_or_link >= 0:
        updates["page_or_link"] = page_or_link
    elif isinstance(page_or_link, str) and page_or_link.strip():
        updates["page_or_link"] = page_or_link.strip()


def _keep_draft_meta(
    pending_draft: dict[str, Any],
    reply: str,
    updates: dict[str, Any],
    default_priority: int,
) -> None:
    action = _action_from_text(reply)
    priority = _priority_from_text(reply)
    draft_action = pending_draft.get("action_item")
    kept_action = draft_action if draft_action in _ACTION_ITEMS else "None"
    draft_priority = pending_draft.get("priority")
    kept_priority = draft_priority if isinstance(draft_priority, int) else default_priority
    if _draft_awaits_action(pending_draft) and _accepts_default_action(reply):
        updates["action_item"] = "None"
        updates["priority"] = default_priority
        updates["action_item_explicit"] = True
        return
    if action is not None or priority is not None:
        updates["action_item"] = action if action is not None else kept_action
        updates["priority"] = priority if priority is not None else kept_priority
        updates["action_item_explicit"] = True
        return
    updates["action_item"] = kept_action
    updates["priority"] = kept_priority
    updates["action_item_explicit"] = bool(pending_draft.get("action_item_explicit"))


def _draft_text(pending_draft: dict[str, Any], *keys: str) -> str | None:
    for key in keys:
        value = meaningful_copy(pending_draft.get(key))
        if value is not None:
            return value
    return None


_PLACEHOLDER_COPY = frozenset({"unknown", "n/a", "na", "none", "null", "nil", "-"})
BARE_LINK_CONCEPT = "Needs summary — bare link without text"
_SHORT_LINK_HOSTS = ("lnkd.in", "youtu.be", "bit.ly", "t.co", "tinyurl.com", "goo.gl")
_GENERIC_SLUGS = frozenset(
    {
        "article",
        "articles",
        "clip",
        "embed",
        "feed",
        "in",
        "p",
        "posts",
        "pub",
        "share",
        "shorts",
        "status",
        "video",
        "videos",
        "watch",
    }
)


def meaningful_copy(value: object) -> str | None:
    """Return passage text, ignoring empty values and placeholders such as Unknown."""
    if not isinstance(value, str):
        return None
    text = value.strip()
    if not text or text.casefold() in _PLACEHOLDER_COPY:
        return None
    return text


def restore_draft_copy(capture: dict[str, Any], stored_draft: dict[str, Any] | None) -> None:
    """Keep a saved passage when a clarification returns Unknown, None, or nothing."""
    draft_snippet = None
    draft_concept = None
    if stored_draft is not None:
        draft_snippet = _draft_text(stored_draft, "cleaned_snippet", "snippet")
        draft_concept = _draft_text(stored_draft, "core_concept")
    if draft_snippet and meaningful_copy(capture.get("snippet")) is None:
        capture["snippet"] = draft_snippet
    if draft_concept and meaningful_copy(capture.get("core_concept")) is None:
        capture["core_concept"] = draft_concept
    if meaningful_copy(capture.get("core_concept")) is None:
        passage = meaningful_copy(capture.get("snippet"))
        if passage:
            capture["core_concept"] = _takeaway(passage)


def _choose_passage(
    draft_value: str | None,
    model_value: str | None,
    *,
    lock_draft: bool,
) -> str | None:
    if lock_draft and draft_value:
        return draft_value
    return meaningful_copy(model_value) or draft_value


def _is_field_reply(reply: str) -> bool:
    """True when the reply only fills a missing field and adds no new passage."""
    if not reply:
        return True
    if _clarification_page(reply) is not None or _mentions_same(reply):
        return True
    if _accepts_default_action(reply) or _reply_is_only_cue(reply):
        return True
    if _answers_action_prompt(reply) and len(reply.split()) <= 8:
        return True
    return len(reply.split()) <= 8 and re.search(r"[.!?]", reply) is None


def _repair_core_concept(
    text: str | None,
    result: ExtractionResult,
    *,
    has_image: bool,
) -> ExtractionResult:
    """Replace a placeholder takeaway when the message still has something to summarize."""
    snippet = _passage_text(result.cleaned_snippet)
    concept = meaningful_copy(result.core_concept)
    bare_url = _only_opaque_url(text)
    if concept == BARE_LINK_CONCEPT and bare_url is None:
        concept = None
    if concept:
        return result
    if snippet:
        return result.model_copy(update={"core_concept": _takeaway(snippet)})
    slug = _slug_phrase(text) or _slug_phrase(
        result.page_or_link if isinstance(result.page_or_link, str) else None
    )
    if slug:
        return result.model_copy(
            update={"core_concept": f"This is worth keeping for its point about {slug}."}
        )
    if has_image:
        return result.model_copy(
            update={"core_concept": "The photographed passage is worth keeping."}
        )
    if bare_url:
        return result.model_copy(update={"core_concept": BARE_LINK_CONCEPT})
    commentary = _commentary_text(text)
    if commentary:
        return result.model_copy(update={"core_concept": _takeaway(commentary)})
    return result


def _passage_text(value: object) -> str | None:
    text = meaningful_copy(value)
    if text is None:
        return None
    urls = _urls(text)
    if len(urls) == 1 and not text.replace(urls[0], "").strip(" \t\n\r.,;:()[]<>\"'"):
        return None
    return text


def _takeaway(passage: str) -> str:
    text = " ".join(passage.split())
    parts = [part for part in re.split(r"(?<=[.!?])\s+", text) if part]
    chosen = " ".join(parts[:2]).strip() or text
    if len(chosen) > 360:
        return chosen[:357].rstrip() + "..."
    return chosen


def _commentary_text(text: str | None) -> str | None:
    if not isinstance(text, str) or _is_field_reply(text.strip()):
        return None
    if _only_opaque_url(text):
        return None
    return text.strip()


def _only_opaque_url(text: str | None) -> str | None:
    if not isinstance(text, str):
        return None
    urls = _urls(text)
    if len(urls) != 1:
        return None
    if text.replace(urls[0], "").strip(" \t\n\r.,;:()[]<>\"'"):
        return None
    if _slug_phrase(urls[0]):
        return None
    return urls[0]


def _slug_phrase(url: str | None) -> str | None:
    if not isinstance(url, str) or not url.strip() or _url_is_opaque(url):
        return None
    parsed = urlparse(url)
    words: list[str] = []
    for segment in parsed.path.strip("/").split("/"):
        if not segment or segment.lower() in _GENERIC_SLUGS:
            continue
        piece = [part for part in re.split(r"[-_]+", segment) if part.isalpha() and len(part) > 1]
        if len(piece) >= 2:
            words.extend(piece)
    if not words:
        return None
    return " ".join(words[:12])


def _url_is_opaque(url: str) -> bool:
    parsed = urlparse(url)
    host = (parsed.hostname or "").lower()
    if any(host == name or host.endswith(f".{name}") for name in _SHORT_LINK_HOSTS):
        return True
    segments = [part for part in parsed.path.strip("/").split("/") if part]
    descriptive = any("-" in part or "_" in part for part in segments)
    if descriptive:
        return False
    if segments in ([], ["watch"], ["embed"], ["shorts"]) and parsed.query:
        return True
    return len(segments) == 1 and len(segments[0]) <= 16


def _clarification_page(reply: str) -> int | None:
    """Return a page when the whole reply is 42, 0, page 42, p. 42, or pg 42."""
    if not reply:
        return None
    if _PAGE_REPLY.fullmatch(reply):
        return int(reply)
    match = _PAGE_PHRASE.fullmatch(reply)
    if match is None:
        return None
    return _matched_int(match)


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
    return _matched_int(match)


def _matched_int(match: re.Match[str]) -> int:
    raw = next(group for group in match.groups() if group is not None)
    return int(raw)


def _fill_author(
    text: str | None,
    result: ExtractionResult,
    last_completed_author: str | None,
) -> ExtractionResult:
    """Fill a missing author from the reply, the last note, or a known book title."""
    stated = _author_from_text(text)
    if result.use_previous_resource:
        if stated:
            return result.model_copy(update={"author": stated})
        if _present(result.author):
            return result
        copied = _present(last_completed_author)
        if copied:
            return result.model_copy(update={"author": copied})
        return result
    if stated and result.resource_type == "book":
        return result.model_copy(update={"author": stated})
    if result.resource_type == "book" and not _present(result.author):
        known = _known_author(result.resource)
        if known:
            return result.model_copy(update={"author": known})
        return result
    if result.resource_type in _ONLINE_TYPES and not _present(result.author):
        return result.model_copy(update={"author": "Unknown"})
    return result


def _known_author(resource: str | None) -> str | None:
    if not isinstance(resource, str):
        return None
    return _KNOWN_AUTHORS.get(resource.strip().casefold())


def _author_from_text(text: str | None) -> str | None:
    if not isinstance(text, str):
        return None
    match = _BY_AUTHOR.search(text)
    if match is None:
        return None
    tail = _AUTHOR_STOP.split(match.group(1), maxsplit=1)[0]
    words: list[str] = []
    for word in tail.strip().split():
        cleaned = word.strip(",;:")
        if not cleaned[:1].isupper():
            break
        words.append(cleaned)
    if not words:
        return None
    return " ".join(words)


def _present(value: str | None) -> str | None:
    if isinstance(value, str) and value.strip():
        return value.strip()
    return None


def _draft_awaits_action(pending_draft: dict[str, Any]) -> bool:
    return bool(pending_draft.get("awaiting_action")) and not pending_draft.get(
        "action_item_explicit"
    )


def _answers_action_prompt(reply: str) -> bool:
    return (
        _accepts_default_action(reply)
        or _action_from_text(reply) is not None
        or (_priority_from_text(reply) is not None)
    )


def _accepts_default_action(text: str | None) -> bool:
    return isinstance(text, str) and _DEFAULT_ACTION_REPLY.fullmatch(text.strip()) is not None


def _draft_needs_author(pending_draft: dict[str, Any]) -> bool:
    resource = pending_draft.get("resource")
    if not isinstance(resource, str) or not resource.strip():
        return False
    if pending_draft.get("resource_type") != "book":
        return False
    author = pending_draft.get("author")
    return not isinstance(author, str) or not author.strip()


def _mentions_same(text: str | None) -> bool:
    return isinstance(text, str) and _SAME.search(text) is not None


def _urls(text: str | None) -> list[str]:
    if not isinstance(text, str):
        return []
    return [_clean_url(match) for match in _URL.findall(text)]


def _clean_url(value: str) -> str:
    return value.rstrip(".,);]>\"'")


def _resource_type_for_url(url: str) -> str:
    host = (urlparse(url).hostname or "").lower()
    if _host_is(host, ("linkedin.com", "lnkd.in")):
        return "linkedin"
    if _host_is(host, ("youtube.com", "youtu.be", "vimeo.com")):
        return "video"
    return "article"


def _host_is(host: str, names: tuple[str, ...]) -> bool:
    return any(host == name or host.endswith(f".{name}") for name in names)


def _priority_from_text(text: str | None) -> int | None:
    if not isinstance(text, str) or not text.strip():
        return None
    if _PRIORITY_HIGH.search(text):
        return 5
    if _PRIORITY_LOW.search(text):
        return 1
    match = _PRIORITY_NUMBER.search(text)
    if match is not None:
        return _matched_int(match)
    if _action_from_text(text) is not None and _stated_page(text) is None:
        bare = _BARE_PRIORITY.search(text.strip())
        if bare is not None:
            return int(bare.group(1))
    return None


def _action_from_text(text: str | None) -> str | None:
    if not isinstance(text, str) or not text.strip():
        return None
    stripped = text.strip()
    canonical = _canonical_action(stripped)
    if canonical is not None and _ACTION_LABEL.fullmatch(stripped):
        return canonical
    for pattern, action in _ACTION_PATTERNS:
        if pattern.search(text):
            return action
    if len(stripped.split()) <= 20:
        match = _ACTION_LABEL.search(stripped)
        if match is not None:
            return _canonical_action(match.group(0))
    return None


def _canonical_action(value: str) -> str | None:
    return {
        "none": "None",
        "to read": "To read",
        "to watch": "To watch",
        "to listen": "To listen",
        "remember": "Remember",
    }.get(value.strip().casefold())


def _reply_is_only_cue(reply: str) -> bool:
    leftover = _CUE_TEXT.sub(" ", reply)
    return not leftover.strip(" .,!?:;\"'")
