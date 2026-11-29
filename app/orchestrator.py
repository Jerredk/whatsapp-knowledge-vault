"""Turn a WhatsApp message into a sheet row, a clarification, or a session command."""

import logging
import re
from datetime import UTC, datetime
from typing import Any
from zoneinfo import ZoneInfo

from app.claude_service import ClaudeService, restore_draft_copy
from app.config import get_settings, normalize_phone_number
from app.database import (
    clear_pending_draft,
    get_session,
    reset_session,
    save_pending_draft,
    set_last_completed_resource,
)
from app.exceptions import ExternalServiceError
from app.schemas import (
    ExtractionResult,
    IncomingMessageEvent,
    SheetEntry,
    format_sheet_timestamp,
)
from app.sheets_service import append_entry as write_sheet_entry
from app.whatsapp_client import WhatsAppClient

logger = logging.getLogger("whatsapp_notetaker")

_CANCEL_REPLY = "Pending bookmark discarded."
_RESET_REPLY = "Session reset: pending bookmark and previous resource cleared."
_UNSUPPORTED_REPLY = "Only text, links, and images are supported."
_NO_PREVIOUS_REPLY = (
    "No previous resource found in this session. Please enter the book title, source name, or URL."
)
_FAILURE_REPLY = "I couldn't save that note. Please try again."
_ACTION_PROMPT = (
    "What Action Item (To read / To watch / To listen / Remember / None) "
    "and Priority (1-5, default 3) should I set?"
)
_RESOURCE_TYPES = frozenset({"book", "linkedin", "video", "article", "other", "unknown"})
_ACTION_ITEMS = frozenset({"None", "To read", "To watch", "To listen", "Remember"})
_SAME_REPLIES = frozenset(
    {
        "same",
        "same as before",
        "same resource",
        "same as last",
        "same book",
        "previous",
        "ditto",
    }
)
_HTTP_URL = re.compile(r"https?://\S+", re.IGNORECASE)


async def process_incoming_message(event: IncomingMessageEvent) -> None:
    """Route one queued message. Failures are logged and answered on WhatsApp."""
    try:
        await _handle_message(event)
    except ExternalServiceError:
        logger.exception(
            "note processing failed message_id=%s type=%s",
            event.message_id,
            event.message_type,
        )
        await _alert(event)
    except Exception:
        logger.exception(
            "note processing failed message_id=%s type=%s",
            event.message_id,
            event.message_type,
        )
        await _alert(event)


async def append_sheet_entry(entry: SheetEntry) -> None:
    """Append one completed bookmark to the configured worksheet."""
    await write_sheet_entry(entry)


async def _handle_message(event: IncomingMessageEvent) -> None:
    phone = normalize_phone_number(event.sender_phone)
    moment = _message_time(event)
    command = _command_text(event)
    if command == "cancel":
        await clear_pending_draft(phone)
        await _send(phone, _CANCEL_REPLY)
        return
    if command == "reset":
        await reset_session(phone)
        await _send(phone, _RESET_REPLY)
        return
    if event.message_type == "unsupported":
        await _send(phone, _UNSUPPORTED_REPLY)
        return

    session = await get_session(phone)
    last_resource = session["last_completed_resource"] if session else None
    last_type = session["last_completed_resource_type"] if session else None
    last_author = session["last_completed_author"] if session else None
    stored_draft = session["pending_draft"] if session else None
    if (
        event.message_type == "text"
        and _is_same_reply(event.text_body)
        and _resource_missing(stored_draft)
    ):
        await _apply_same_reply(phone, moment, stored_draft, last_resource, last_type, last_author)
        return

    image_bytes: bytes | None = None
    image_mime: str | None = None
    note_text = event.text_body
    if event.message_type == "image":
        if not event.media_id:
            raise ExternalServiceError("WhatsApp image did not include a media id.")
        image_bytes, image_mime = await _whatsapp().download_media(event.media_id)
        caption = event.caption
        note_text = caption if isinstance(caption, str) and caption.strip() else None

    result = await ClaudeService().extract_note_data(
        text=note_text,
        image_bytes=image_bytes,
        image_mime_type=image_mime,
        last_completed_resource=last_resource,
        last_completed_resource_type=last_type,
        pending_draft=_claude_draft(stored_draft),
        last_completed_author=last_author,
    )
    capture = _capture_from_result(result)
    capture["from_image"] = event.message_type == "image"
    await _route_capture(phone, moment, stored_draft, capture, last_resource)


async def _apply_same_reply(
    phone: str,
    moment: datetime,
    stored_draft: dict[str, Any] | None,
    last_resource: str | None,
    last_type: str | None,
    last_author: str | None,
) -> None:
    """Fill the open draft from the last saved resource without calling Claude."""
    if not isinstance(stored_draft, dict):
        return
    if not isinstance(last_resource, str) or not last_resource.strip():
        await _send(phone, _NO_PREVIOUS_REPLY)
        return
    resource_type = last_type if last_type in _RESOURCE_TYPES else "unknown"
    draft_author = stored_draft.get("author")
    author = draft_author if _author_text(draft_author) else _author_text(last_author)
    capture = {
        "resource": last_resource.strip(),
        "resource_type": resource_type,
        "author": author,
        "page_or_link": stored_draft.get("page_or_link"),
        "snippet": _text(stored_draft.get("snippet"), stored_draft.get("cleaned_snippet")),
        "core_concept": _text(stored_draft.get("core_concept")),
        "action_item": _action_item(stored_draft.get("action_item")),
        "action_item_explicit": bool(stored_draft.get("action_item_explicit")),
        "priority": _priority(stored_draft.get("priority")),
    }
    restore_draft_copy(capture, stored_draft)
    await _route_capture(phone, moment, stored_draft, capture, last_resource)


async def _route_capture(
    phone: str,
    moment: datetime,
    stored_draft: dict[str, Any] | None,
    capture: dict[str, Any],
    last_resource: str | None,
) -> None:
    restore_draft_copy(capture, stored_draft)
    date = _sheet_date(moment, stored_draft)
    resource = capture["resource"].strip() if isinstance(capture["resource"], str) else ""
    resource_type = (
        capture["resource_type"] if capture["resource_type"] in _RESOURCE_TYPES else "unknown"
    )
    draft = _draft_payload(date, resource or None, resource_type, capture)
    if resource == "":
        await _ask(phone, _resource_reply(last_resource), draft, capture, stored_draft)
        return
    author = _author_text(capture.get("author"))
    if resource_type == "book" and author is None:
        draft["author"] = None
        await _ask(phone, _author_reply(resource), draft, capture, stored_draft)
        return
    if resource_type != "book":
        author = author or "Unknown"
    if resource_type == "book":
        page = _book_page(capture["page_or_link"])
        if page is None:
            draft["author"] = author
            draft["page_or_link"] = None
            await _ask(phone, _page_reply(resource), draft, capture, stored_draft)
            return
        page_or_link: str | int = page
    else:
        page_or_link = _online_link(capture["page_or_link"], resource)
    if _needs_action_prompt(capture, stored_draft):
        draft["author"] = author
        draft["page_or_link"] = page_or_link
        await _ask(phone, _ACTION_PROMPT, draft, capture, stored_draft)
        return
    entry = SheetEntry(
        date=date,
        resource=resource,
        author=author or "Unknown",
        page_or_link=page_or_link,
        snippet=capture["snippet"],
        core_concept=capture["core_concept"],
        action_item=_action_item(capture["action_item"]),
        priority=_priority(capture["priority"]),
    )
    await append_sheet_entry(entry)
    await set_last_completed_resource(phone, entry.resource, resource_type, entry.author)
    await clear_pending_draft(phone)
    await _send(phone, _saved_reply(entry))


def _capture_from_result(result: ExtractionResult) -> dict[str, Any]:
    return {
        "resource": result.resource,
        "author": result.author,
        "resource_type": result.resource_type,
        "page_or_link": result.page_or_link,
        "snippet": result.cleaned_snippet,
        "core_concept": result.core_concept,
        "action_item": result.action_item,
        "action_item_explicit": result.action_item_explicit,
        "priority": result.priority,
    }


def _draft_payload(
    date: str,
    resource: str | None,
    resource_type: str,
    capture: dict[str, Any],
) -> dict[str, Any]:
    return {
        "date": date,
        "resource": resource,
        "author": capture.get("author"),
        "resource_type": resource_type,
        "page_or_link": capture["page_or_link"],
        "snippet": capture["snippet"],
        "core_concept": capture["core_concept"],
        "action_item": _action_item(capture["action_item"]),
        "action_item_explicit": bool(capture.get("action_item_explicit")),
        "awaiting_action": _needs_action_prompt(capture, None),
        "priority": _priority(capture["priority"]),
    }


def _claude_draft(draft: dict[str, Any] | None) -> dict[str, Any] | None:
    """Map the stored draft onto the keys the extractor merges."""
    if draft is None:
        return None
    resource_type = draft.get("resource_type")
    if resource_type not in _RESOURCE_TYPES:
        resource_type = "unknown"
    return {
        "date": draft.get("date"),
        "resource": draft.get("resource"),
        "author": draft.get("author"),
        "resource_type": resource_type,
        "page_or_link": draft.get("page_or_link", draft.get("page")),
        "cleaned_snippet": _text(draft.get("cleaned_snippet"), draft.get("snippet")),
        "core_concept": _text(draft.get("core_concept")),
        "action_item": _action_item(draft.get("action_item")),
        "action_item_explicit": bool(draft.get("action_item_explicit")),
        "awaiting_action": bool(draft.get("awaiting_action")),
        "priority": _priority(draft.get("priority")),
    }


def _sheet_date(moment: datetime, draft: dict[str, Any] | None) -> str:
    if draft is not None:
        existing = draft.get("date")
        if isinstance(existing, str) and existing:
            return existing
    zone = ZoneInfo(get_settings().user_timezone)
    return format_sheet_timestamp(moment, zone)


def _resource_reply(last_resource: str | None) -> str:
    if isinstance(last_resource, str) and last_resource.strip():
        return (
            "Which resource is this from? (Reply with the book/source/URL, "
            f"or reply 'same' for '{last_resource.strip()}')"
        )
    return "Which resource is this from? (Reply with the book title, source name, or URL)"


def _needs_action_prompt(capture: dict[str, Any], stored_draft: dict[str, Any] | None) -> bool:
    if capture.get("action_item_explicit"):
        return False
    if capture.get("from_image"):
        return True
    return isinstance(stored_draft, dict) and bool(stored_draft.get("awaiting_action"))


async def _ask(
    phone: str,
    prompt: str,
    draft: dict[str, Any],
    capture: dict[str, Any],
    stored_draft: dict[str, Any] | None,
) -> None:
    """Save the draft and ask for the next missing field."""
    if _needs_action_prompt(capture, stored_draft):
        draft["awaiting_action"] = True
        draft["action_item_explicit"] = False
        draft["action_item"] = "None"
        draft["priority"] = get_settings().default_priority
        if prompt != _ACTION_PROMPT:
            prompt = f"{prompt}\n{_ACTION_PROMPT}"
    await save_pending_draft(phone, draft)
    await _send(phone, prompt)


def _author_reply(resource: str) -> str:
    return f"Who is the author of '{resource}'?"


def _page_reply(resource: str) -> str:
    return f"Which page of '{resource}' is this from? (Reply 0 if unnumbered)"


def _saved_reply(entry: SheetEntry) -> str:
    return "\n".join(
        [
            "Saved.",
            f"Resource: {entry.resource}",
            f"Author: {entry.author}",
            f"Page/Link: {entry.page_or_link}",
            f"Action Item: {entry.action_item}",
            f"Priority: {entry.priority}",
            f"Core concept: {entry.core_concept}",
        ]
    )


def _resource_missing(draft: dict[str, Any] | None) -> bool:
    if not isinstance(draft, dict):
        return False
    resource = draft.get("resource")
    return not isinstance(resource, str) or not resource.strip()


def _is_same_reply(text: str | None) -> bool:
    return isinstance(text, str) and text.strip().casefold() in _SAME_REPLIES


def _author_text(value: object) -> str | None:
    if isinstance(value, str) and value.strip():
        return value.strip()
    return None


def _book_page(value: object) -> int | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, int) and value >= 0:
        return value
    if isinstance(value, str) and value.strip().isdigit():
        return int(value.strip())
    return None


def _online_link(value: object, resource: str) -> str:
    if isinstance(value, str) and value.strip():
        return value.strip()
    match = _HTTP_URL.search(resource)
    if match is not None:
        return match.group(0).rstrip(".,);]>'\"")
    return "N/A"


def _action_item(value: object) -> str:
    if isinstance(value, str) and value in _ACTION_ITEMS:
        return value
    return "None"


def _priority(value: object) -> int:
    if isinstance(value, bool):
        return get_settings().default_priority
    if isinstance(value, int) and 1 <= value <= 5:
        return value
    return get_settings().default_priority


def _text(*values: object) -> str:
    for value in values:
        if isinstance(value, str):
            return value
    return ""


def _command_text(event: IncomingMessageEvent) -> str | None:
    raw = event.text_body if event.message_type == "text" else event.caption
    if not isinstance(raw, str):
        return None
    command = raw.strip().casefold()
    if command in {"cancel", "reset"}:
        return command
    return None


def _message_time(event: IncomingMessageEvent) -> datetime:
    raw = event.timestamp.strip()
    try:
        seconds = int(raw)
    except ValueError:
        logger.warning("message timestamp is not unix seconds message_id=%s", event.message_id)
        return datetime.now(UTC)
    if seconds > 10**12:
        seconds = seconds // 1000
    return datetime.fromtimestamp(seconds, tz=UTC)


def _whatsapp() -> WhatsAppClient:
    from app.main import app

    client = getattr(app.state, "whatsapp", None)
    if client is None:
        raise ExternalServiceError("WhatsApp is not available.")
    return client


async def _send(phone: str, text: str) -> None:
    await _whatsapp().send_text_message(phone, text)


async def _alert(event: IncomingMessageEvent) -> None:
    try:
        phone = normalize_phone_number(event.sender_phone)
    except ValueError:
        logger.exception("failure alert skipped; sender could not be normalized")
        return
    try:
        await _send(phone, _FAILURE_REPLY)
    except Exception:
        logger.exception("failure alert could not be sent message_id=%s", event.message_id)
