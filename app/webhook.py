"""Webhook signature checks and defensive Meta payload parsing."""

import hashlib
import hmac
import json
import logging
from typing import Literal

from app.schemas import IncomingMessageEvent

logger = logging.getLogger("whatsapp_notetaker")

MessageType = Literal["text", "image", "unsupported"]


def signature_is_valid(body: bytes, header: str | None, secret: str) -> bool:
    """Return True when X-Hub-Signature-256 matches the app secret."""
    if header is None or not header.startswith("sha256="):
        return False
    provided = header.removeprefix("sha256=")
    expected = hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()
    if len(provided) != len(expected):
        return False
    return hmac.compare_digest(provided, expected)


def secrets_equal(provided: str | None, expected: str) -> bool:
    """Constant-time compare that rejects a missing or different-length value."""
    if provided is None or len(provided) != len(expected):
        return False
    return hmac.compare_digest(provided, expected)


def parse_incoming_messages(body: bytes) -> list[IncomingMessageEvent]:
    """Extract message events. Status updates and malformed nodes are ignored."""
    if not body:
        return []
    try:
        payload = json.loads(body)
    except json.JSONDecodeError:
        return []
    if not isinstance(payload, dict):
        return []
    events: list[IncomingMessageEvent] = []
    entries = payload.get("entry")
    if not isinstance(entries, list):
        return []
    for entry in entries:
        if not isinstance(entry, dict):
            continue
        changes = entry.get("changes")
        if not isinstance(changes, list):
            continue
        for change in changes:
            if not isinstance(change, dict):
                continue
            value = change.get("value")
            if not isinstance(value, dict):
                continue
            messages = value.get("messages")
            if not isinstance(messages, list):
                continue
            for message in messages:
                event = _message_event(message)
                if event is not None:
                    events.append(event)
    return events


def _message_event(message: object) -> IncomingMessageEvent | None:
    if not isinstance(message, dict):
        return None
    sender = message.get("from")
    if not isinstance(sender, str) or not sender:
        return None
    timestamp = message.get("timestamp")
    if isinstance(timestamp, str):
        timestamp_text = timestamp
    elif timestamp is None:
        timestamp_text = ""
    else:
        timestamp_text = str(timestamp)
    kind = message.get("type")
    text_body: str | None = None
    media_id: str | None = None
    caption: str | None = None
    message_type: MessageType = "unsupported"
    if kind == "text":
        message_type = "text"
        text = message.get("text")
        if isinstance(text, dict) and isinstance(text.get("body"), str):
            text_body = text["body"]
    elif kind == "image":
        message_type = "image"
        image = message.get("image")
        if isinstance(image, dict):
            if isinstance(image.get("id"), str):
                media_id = image["id"]
            if isinstance(image.get("caption"), str):
                caption = image["caption"]
    raw_id = message.get("id")
    if isinstance(raw_id, str) and raw_id:
        message_id = raw_id
    else:
        message_id = _fallback_message_id(
            sender,
            timestamp_text,
            message_type,
            text_body,
            media_id,
            caption,
        )
        logger.warning("webhook message had no id; using a content hash")
    return IncomingMessageEvent(
        message_id=message_id,
        sender_phone=sender,
        timestamp=timestamp_text,
        message_type=message_type,
        text_body=text_body,
        media_id=media_id,
        caption=caption,
    )


def _fallback_message_id(
    sender: str,
    timestamp_text: str,
    message_type: str,
    text_body: str | None,
    media_id: str | None,
    caption: str | None,
) -> str:
    material = "\n".join(
        (sender, timestamp_text, message_type, text_body or "", media_id or "", caption or "")
    )
    digest = hashlib.sha256(material.encode()).hexdigest()
    return f"missing:{digest}"
