"""SQLite setup, message-id deduplication, and rolling session state."""

import asyncio
import json
import logging
from datetime import UTC, datetime, timedelta
from typing import Any

import aiosqlite

from app.config import get_settings
from app.exceptions import StateError
from app.state import ensure_sqlite_parent

logger = logging.getLogger("whatsapp_notetaker")

_connection: aiosqlite.Connection | None = None
_lock = asyncio.Lock()

_CREATE_PROCESSED_MESSAGES = """
CREATE TABLE IF NOT EXISTS processed_messages (
    message_id TEXT PRIMARY KEY,
    processed_at TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'pending'
)
"""

_CREATE_USER_SESSIONS = """
CREATE TABLE IF NOT EXISTS user_sessions (
    phone_number TEXT PRIMARY KEY,
    active_resource TEXT,
    active_resource_type TEXT,
    last_activity_at TEXT,
    pending_draft_json TEXT
)
"""


async def connect_database(db_path: str) -> aiosqlite.Connection:
    """Open SQLite, enable WAL, and create the dedupe and session tables."""
    global _connection
    path = ensure_sqlite_parent(db_path)
    connection = await aiosqlite.connect(path)
    await connection.execute("PRAGMA journal_mode=WAL;")
    await connection.execute("PRAGMA busy_timeout=5000;")
    await _ensure_processed_messages(connection)
    await connection.execute(_CREATE_USER_SESSIONS)
    await connection.commit()
    _connection = connection
    return connection


async def close_database() -> None:
    """Close the process connection."""
    global _connection
    connection = _connection
    _connection = None
    if connection is not None:
        await connection.close()


async def is_duplicate_message(message_id: str) -> bool:
    """Claim message_id. Return True when a claim or a finished row already exists."""
    connection = _require_connection()
    processed_at = datetime.now(UTC).isoformat()
    async with _lock:
        cursor = await connection.execute(
            """
            INSERT OR IGNORE INTO processed_messages (message_id, processed_at, status)
            VALUES (?, ?, 'pending')
            """,
            (message_id, processed_at),
        )
        await connection.commit()
        return cursor.rowcount == 0


async def mark_message_done(message_id: str) -> None:
    """Keep the claim after processing succeeds."""
    connection = _connection
    if connection is None:
        return
    processed_at = datetime.now(UTC).isoformat()
    async with _lock:
        await connection.execute(
            """
            UPDATE processed_messages
            SET status = 'done', processed_at = ?
            WHERE message_id = ?
            """,
            (processed_at, message_id),
        )
        await connection.commit()


async def release_message(message_id: str) -> None:
    """Drop an unfinished claim so a later delivery can be processed."""
    connection = _connection
    if connection is None:
        return
    async with _lock:
        await connection.execute(
            "DELETE FROM processed_messages WHERE message_id = ? AND status = 'pending'",
            (message_id,),
        )
        await connection.commit()


async def get_session(phone: str, now: datetime | None = None) -> dict[str, Any] | None:
    """Load one session. Expire the active resource when the rolling TTL has passed.

    `now` is the clock for the comparison. The stored `last_activity_at` stays
    unchanged, so a later read with the same clock still sees the expiry.
    """
    connection = _require_connection()
    moment = _coerce_utc(now)
    async with _lock:
        cursor = await connection.execute(
            """
            SELECT active_resource, active_resource_type, last_activity_at, pending_draft_json
            FROM user_sessions
            WHERE phone_number = ?
            """,
            (phone,),
        )
        row = await cursor.fetchone()
        if row is None:
            return None
        active_resource, active_type, last_activity_at, draft_json = row
        if _session_expired(last_activity_at, moment) and (
            active_resource is not None or active_type is not None
        ):
            await connection.execute(
                """
                UPDATE user_sessions
                SET active_resource = NULL, active_resource_type = NULL
                WHERE phone_number = ?
                """,
                (phone,),
            )
            await connection.commit()
            active_resource = None
            active_type = None
        return {
            "phone_number": phone,
            "active_resource": active_resource,
            "active_resource_type": active_type,
            "last_activity_at": last_activity_at,
            "pending_draft": _parse_draft(draft_json),
        }


async def update_active_resource(
    phone: str,
    resource: str,
    resource_type: str,
    now: datetime | None = None,
) -> None:
    """Store the active book or URL and refresh the rolling activity clock."""
    connection = _require_connection()
    activity_at = _coerce_utc(now).isoformat()
    async with _lock:
        await connection.execute(
            """
            INSERT INTO user_sessions (
                phone_number, active_resource, active_resource_type, last_activity_at
            )
            VALUES (?, ?, ?, ?)
            ON CONFLICT(phone_number) DO UPDATE SET
                active_resource = excluded.active_resource,
                active_resource_type = excluded.active_resource_type,
                last_activity_at = excluded.last_activity_at
            """,
            (phone, resource, resource_type, activity_at),
        )
        await connection.commit()


async def touch_session_activity(phone: str, now: datetime | None = None) -> None:
    """Extend the rolling window without changing the active resource."""
    connection = _require_connection()
    activity_at = _coerce_utc(now).isoformat()
    async with _lock:
        await connection.execute(
            """
            INSERT INTO user_sessions (phone_number, last_activity_at)
            VALUES (?, ?)
            ON CONFLICT(phone_number) DO UPDATE SET
                last_activity_at = excluded.last_activity_at
            """,
            (phone, activity_at),
        )
        await connection.commit()


async def save_pending_draft(phone: str, draft: dict[str, Any]) -> None:
    """Persist the partial note. The JSON keeps date, resource, page, and text."""
    connection = _require_connection()
    payload = json.dumps(draft, ensure_ascii=False)
    async with _lock:
        await connection.execute(
            """
            INSERT INTO user_sessions (phone_number, pending_draft_json)
            VALUES (?, ?)
            ON CONFLICT(phone_number) DO UPDATE SET
                pending_draft_json = excluded.pending_draft_json
            """,
            (phone, payload),
        )
        await connection.commit()


async def clear_pending_draft(phone: str) -> None:
    """Drop the pending draft and leave the active resource in place."""
    connection = _require_connection()
    async with _lock:
        await connection.execute(
            "UPDATE user_sessions SET pending_draft_json = NULL WHERE phone_number = ?",
            (phone,),
        )
        await connection.commit()


async def reset_active_resource(phone: str) -> None:
    """Clear the active resource, its type, and the pending draft."""
    connection = _require_connection()
    async with _lock:
        await connection.execute(
            """
            UPDATE user_sessions
            SET active_resource = NULL,
                active_resource_type = NULL,
                pending_draft_json = NULL
            WHERE phone_number = ?
            """,
            (phone,),
        )
        await connection.commit()


async def _ensure_processed_messages(connection: aiosqlite.Connection) -> None:
    await connection.execute(_CREATE_PROCESSED_MESSAGES)
    cursor = await connection.execute("PRAGMA table_info(processed_messages)")
    columns = {str(row[1]) for row in await cursor.fetchall()}
    if "status" not in columns:
        await connection.execute(
            "ALTER TABLE processed_messages ADD COLUMN status TEXT NOT NULL DEFAULT 'done'"
        )
    await connection.execute("DELETE FROM processed_messages WHERE status = 'pending'")
    await connection.commit()


def _require_connection() -> aiosqlite.Connection:
    if _connection is None:
        raise StateError("SQLite is not initialized.")
    return _connection


def _coerce_utc(now: datetime | None) -> datetime:
    if now is None:
        return datetime.now(UTC)
    if now.tzinfo is None:
        return now.replace(tzinfo=UTC)
    return now.astimezone(UTC)


def _session_expired(last_activity_at: str | None, now: datetime) -> bool:
    if not last_activity_at:
        return True
    try:
        parsed = datetime.fromisoformat(last_activity_at)
    except ValueError:
        return True
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UTC)
    else:
        parsed = parsed.astimezone(UTC)
    ttl = timedelta(hours=get_settings().session_ttl_hours)
    return now - parsed > ttl


def _parse_draft(payload: str | None) -> dict[str, Any] | None:
    if not payload:
        return None
    try:
        parsed = json.loads(payload)
    except json.JSONDecodeError:
        logger.exception("pending draft JSON could not be read")
        return None
    if not isinstance(parsed, dict):
        return None
    return parsed
