"""Turn a WhatsApp message into a sheet row, a clarification, or a session command."""

import importlib
import logging
from datetime import UTC, datetime
from typing import Any
from zoneinfo import ZoneInfo

from app.claude_service import ClaudeService
from app.config import get_settings, normalize_phone_number
from app.database import (
    clear_pending_draft,
    get_session,
    reset_active_resource,
    save_pending_draft,
    touch_session_activity,
    update_active_resource,
)
from app.exceptions import ExternalServiceError
from app.schemas import (
    ExtractionResult,
    IncomingMessageEvent,
    SheetEntry,
    format_sheet_timestamp,
)
from app.whatsapp_client import WhatsAppClient

logger = logging.getLogger("whatsapp_notetaker")

_CANCEL_REPLY = "Pending snippet discarded."
_RESET_REPLY = "Active resource and pending draft cleared."
_UNSUPPORTED_REPLY = "Only text, links, and images are supported."
_RESOURCE_REPLY = "What book title or URL is this note from?"
_FAILURE_REPLY = "I couldn't save that note. Please try again."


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
    """Append one row when the sheet writer is installed."""
    if importlib.util.find_spec("app.sheets_service") is None:
        logger.info("sheet append skipped; sheets writer is not installed")
        return
    module = importlib.import_module("app.sheets_service")
    append = getattr(module, "append_entry", None)
    if append is None:
        logger.info("sheet append skipped; append_entry is missing")
        return
    await append(entry)


async def _handle_message(event: IncomingMessageEvent) -> None:
    phone = normalize_phone_number(event.sender_phone)
    moment = _message_time(event)
    command = _command_text(event)
    if command == "cancel":
        await clear_pending_draft(phone)
        await touch_session_activity(phone, moment)
        await _send(phone, _CANCEL_REPLY)
        return
    if command == "reset":
        await reset_active_resource(phone)
        await touch_session_activity(phone, moment)
        await _send(phone, _RESET_REPLY)
        return
    if event.message_type == "unsupported":
        await _send(phone, _UNSUPPORTED_REPLY)
        return

    image_bytes: bytes | None = None
    image_mime: str | None = None
    note_text = event.text_body
    if event.message_type == "image":
        if not event.media_id:
            raise ExternalServiceError("WhatsApp image did not include a media id.")
        image_bytes, image_mime = await _whatsapp().download_media(event.media_id)
        note_text = event.caption

    session = await get_session(phone, moment)
    active_resource = session["active_resource"] if session else None
    active_type = session["active_resource_type"] if session else None
    stored_draft = session["pending_draft"] if session else None
    result = await ClaudeService().extract_note_data(
        text=note_text,
        image_bytes=image_bytes,
        image_mime_type=image_mime,
        active_resource=active_resource,
        active_resource_type=active_type,
        pending_draft=_claude_draft(stored_draft),
    )
    await _route_extraction(phone, moment, stored_draft, result)


async def _route_extraction(
    phone: str,
    moment: datetime,
    stored_draft: dict[str, Any] | None,
    result: ExtractionResult,
) -> None:
    date = _sheet_date(moment, stored_draft)
    resource = result.resource.strip() if isinstance(result.resource, str) else ""
    if resource == "":
        await save_pending_draft(phone, _draft_payload(date, None, result))
        await touch_session_activity(phone, moment)
        await _send(phone, _RESOURCE_REPLY)
        return
    if result.page is None and result.resource_type != "url":
        await save_pending_draft(phone, _draft_payload(date, resource, result))
        await touch_session_activity(phone, moment)
        await _send(phone, _page_reply(resource))
        return

    page = 0 if result.resource_type == "url" else result.page
    if not isinstance(page, int):
        await save_pending_draft(phone, _draft_payload(date, resource, result))
        await touch_session_activity(phone, moment)
        await _send(phone, _page_reply(resource))
        return
    entry = SheetEntry(
        date=date,
        resource=resource,
        page=page,
        snippet=result.cleaned_snippet,
        core_concept=result.core_concept,
    )
    await append_sheet_entry(entry)
    if result.resource_type in {"book", "url"}:
        await update_active_resource(phone, resource, result.resource_type, moment)
    else:
        await touch_session_activity(phone, moment)
    await clear_pending_draft(phone)
    await _send(
        phone,
        f"Saved.\nResource: {resource}\nPage: {page}\nCore concept: {result.core_concept}",
    )


def _draft_payload(date: str, resource: str | None, result: ExtractionResult) -> dict[str, Any]:
    return {
        "date": date,
        "resource": resource,
        "resource_type": result.resource_type,
        "page": result.page,
        "snippet": result.cleaned_snippet,
        "core_concept": result.core_concept,
    }


def _claude_draft(draft: dict[str, Any] | None) -> dict[str, Any] | None:
    """Map the stored draft onto the keys the extractor merges."""
    if draft is None:
        return None
    snippet = draft.get("snippet")
    if not isinstance(snippet, str):
        snippet = draft.get("cleaned_snippet")
    concept = draft.get("core_concept")
    resource_type = draft.get("resource_type")
    if resource_type not in {"book", "url", "unknown"}:
        resource_type = "unknown"
    return {
        "date": draft.get("date"),
        "resource": draft.get("resource"),
        "resource_type": resource_type,
        "page": draft.get("page"),
        "cleaned_snippet": snippet if isinstance(snippet, str) else "",
        "core_concept": concept if isinstance(concept, str) else "",
        "is_new_resource": False,
    }


def _sheet_date(moment: datetime, draft: dict[str, Any] | None) -> str:
    if draft is not None:
        existing = draft.get("date")
        if isinstance(existing, str) and existing:
            return existing
    zone = ZoneInfo(get_settings().user_timezone)
    return format_sheet_timestamp(moment, zone)


def _page_reply(resource: str) -> str:
    return f"Which page of '{resource}' is this from? (Reply 0 if unnumbered)"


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
