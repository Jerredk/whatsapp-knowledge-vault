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
_PRIORITY_HIGH = re.compile(r"\b(?:urgent|must\s+read|top\s+priority)\b", re.IGNORECASE)
_PRIORITY_LOW = re.compile(r"\blow\s+priority\b", re.IGNORECASE)
_ACTION_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"\b(?:continue watching|watch later|to watch)\b", re.IGNORECASE), "To watch"),
    (re.compile(r"\b(?:read this weekend|must\s+read|to read)\b", re.IGNORECASE), "To read"),
    (re.compile(r"\b(?:podcast to listen|to listen|listen to)\b", re.IGNORECASE), "To listen"),
    (re.compile(r"\b(?:remember this|to remember)\b", re.IGNORECASE), "Remember"),
)
_ACTION_LABEL = re.compile(r"\b(?:to read|to watch|to listen|remember|none)\b", re.IGNORECASE)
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
            "core_concept is one or two crisp sentences: the takeaway to remember.",
            "When an image is present, OCR it accurately. Prefer highlighted, underlined,",
            "or bracketed passages. Otherwise use the primary coherent passage. Strip",
            "running page headers, footers, and end-of-line word hyphenation.",
            "Do not assign last completed resource unless the user explicitly says same,",
            "same resource, same book, same as last, previous, or ditto.",
            "When they do, set use_previous_resource true and copy resource and",
            "resource_type from the last completed resource. If that resource is missing,",
            "set use_previous_resource true and resource null.",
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
            'A screenshot of a known online source with no visible URL uses page_or_link "N/A".',
            'action_item is exactly "None", "To read", "To watch", "To listen", or "Remember".',
            'Use "To watch" for watch later or continue watching, "To read" for a reading',
            'plan, "To listen" for audio, and "Remember" for a framework to retain.',
            'When no action is stated or implied, action_item is "None".',
            "priority is an integer from 1 to 5, where 5 is highest. p5, priority 5,",
            "urgent, must read, and top priority are 5. low priority and p1 are 1.",
            f"When the user does not specify a priority, set priority to {default_priority}.",
            "When a pending draft is present, merge this reply into that draft. The reply",
            "may supply a source name, same, a page, 0, an action item, or a priority.",
            "Keep the draft cleaned_snippet and core_concept. Do not replace them.",
            f"Last completed resource: {last_completed_resource or 'none'}",
            f"Last completed resource type: {last_completed_resource_type or 'none'}",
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
    _describe(schema, "core_concept", "One or two sentence takeaway.")
    _describe(
        schema,
        "action_item",
        'Exactly "None", "To read", "To watch", "To listen", or "Remember".',
    )
    _describe(schema, "priority", "Integer 1 to 5. 5 is highest. Use the default when unspecified.")
    _describe(
        schema,
        "use_previous_resource",
        "True only for same, same resource, same book, same as last, previous, or ditto.",
    )
    return {
        "name": TOOL_NAME,
        "description": "Record one bookmark with its source, page or link, action, and priority.",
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
        )
    else:
        result = _merge_clarification(
            text,
            pending_draft,
            result,
            last_completed_resource=last_completed_resource,
            last_completed_resource_type=last_completed_resource_type,
            default_priority=default_priority,
        )
    return result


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
    ) -> ExtractionResult:
        """Extract one bookmark. Unsupported images and empty input fail before the API call."""
        user_content = build_user_content(text, image_bytes, image_mime_type)
        system = build_system_prompt(
            last_completed_resource,
            last_completed_resource_type,
            pending_draft,
            self._default_priority,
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
) -> ExtractionResult:
    urls = _urls(text)
    if urls:
        result = _apply_url(result, urls[0], last_completed_resource)
    elif _mentions_same(text):
        result = _apply_same(result, last_completed_resource, last_completed_resource_type)
    else:
        result = result.model_copy(update={"use_previous_resource": False})
        result = _reject_copied_resource(
            text,
            result,
            last_completed_resource=last_completed_resource,
            has_image=has_image,
        )
    result = _apply_page_or_link(text, result, has_image=has_image, urls=urls)
    return _apply_action_and_priority(
        text,
        result,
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
    return result.model_copy(
        update={
            "resource": last_completed_resource,
            "resource_type": resource_type,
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
    priority_omitted: bool,
    default_priority: int,
) -> ExtractionResult:
    updates: dict[str, Any] = {}
    action = _action_from_text(text)
    if action is not None:
        updates["action_item"] = action
    priority = _priority_from_text(text)
    if priority is not None:
        updates["priority"] = priority
    elif priority_omitted:
        updates["priority"] = default_priority
    if not updates:
        return result
    return result.model_copy(update=updates)


def _merge_clarification(
    text: str | None,
    pending_draft: dict[str, Any],
    result: ExtractionResult,
    *,
    last_completed_resource: str | None,
    last_completed_resource_type: str | None,
    default_priority: int,
) -> ExtractionResult:
    """Keep the draft passage and fill whatever this reply supplies."""
    updates: dict[str, Any] = {}
    snippet = _draft_text(pending_draft, "cleaned_snippet", "snippet")
    concept = _draft_text(pending_draft, "core_concept")
    if snippet is not None:
        updates["cleaned_snippet"] = snippet
    if concept is not None:
        updates["core_concept"] = concept
    reply = text.strip() if isinstance(text, str) else ""
    page = _clarification_page(reply)
    urls = _urls(reply)
    if urls:
        updates["resource"] = result.resource or urls[0]
        updates["resource_type"] = _resource_type_for_url(urls[0])
        updates["page_or_link"] = urls[0]
        updates["use_previous_resource"] = False
    elif _mentions_same(reply):
        filled = _apply_same(result, last_completed_resource, last_completed_resource_type)
        updates["resource"] = filled.resource
        updates["resource_type"] = filled.resource_type
        updates["use_previous_resource"] = True
        _keep_draft_page(pending_draft, updates)
    elif page is not None:
        updates["page_or_link"] = page
        updates["use_previous_resource"] = False
        _keep_draft_resource(pending_draft, result, updates)
    elif reply and not _reply_is_only_cue(reply):
        updates["resource"] = reply
        updates["resource_type"] = "book"
        updates["use_previous_resource"] = False
        _keep_draft_page(pending_draft, updates)
    else:
        updates["use_previous_resource"] = False
        _keep_draft_resource(pending_draft, result, updates)
        _keep_draft_page(pending_draft, updates)
    _keep_draft_meta(pending_draft, reply, updates, default_priority)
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
    if result.resource_type == "unknown" and resource_type in _RESOURCE_TYPES:
        updates["resource_type"] = resource_type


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
    if action is None:
        draft_action = pending_draft.get("action_item")
        action = draft_action if draft_action in _ACTION_ITEMS else "None"
    updates["action_item"] = action
    priority = _priority_from_text(reply)
    if priority is None:
        draft_priority = pending_draft.get("priority")
        priority = draft_priority if isinstance(draft_priority, int) else default_priority
    updates["priority"] = priority


def _draft_text(pending_draft: dict[str, Any], *keys: str) -> str | None:
    for key in keys:
        value = pending_draft.get(key)
        if isinstance(value, str):
            return value
    return None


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
    if match is None:
        return None
    return _matched_int(match)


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
