"""SQLite setup, message-id deduplication, and explicit capture state."""

import asyncio
import json
import logging
from datetime import UTC, datetime
from typing import Any

import aiosqlite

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
    last_completed_resource TEXT,
    last_completed_resource_type TEXT,
    last_completed_author TEXT,
    pending_draft_json TEXT,
    updated_at TEXT NOT NULL
)
"""
_SESSION_COLUMNS = {
    "phone_number",
    "last_completed_resource",
    "last_completed_resource_type",
    "last_completed_author",
    "pending_draft_json",
    "updated_at",
}


async def connect_database(db_path: str) -> aiosqlite.Connection:
    """Open SQLite, enable WAL, and create the dedupe and session tables."""
    global _connection
    path = ensure_sqlite_parent(db_path)
    connection = await aiosqlite.connect(path)
    await connection.execute("PRAGMA journal_mode=WAL;")
    await connection.execute("PRAGMA busy_timeout=5000;")
    await _ensure_processed_messages(connection)
    await _ensure_user_sessions(connection)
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


async def get_session(phone: str) -> dict[str, Any] | None:
    """Return the last completed resource and any open draft. Nothing expires by time."""
    connection = _require_connection()
    async with _lock:
        cursor = await connection.execute(
            """
            SELECT last_completed_resource, last_completed_resource_type,
                   last_completed_author, pending_draft_json, updated_at
            FROM user_sessions
            WHERE phone_number = ?
            """,
            (phone,),
        )
        row = await cursor.fetchone()
    if row is None:
        return None
    resource, resource_type, author, draft_json, updated_at = row
    return {
        "phone_number": phone,
        "last_completed_resource": resource,
        "last_completed_resource_type": resource_type,
        "last_completed_author": author,
        "pending_draft": _parse_draft(draft_json),
        "updated_at": updated_at,
    }


async def set_last_completed_resource(
    phone: str,
    resource: str,
    resource_type: str,
    author: str | None = None,
) -> None:
    """Remember the resource and author from a note that was written to Google Sheets."""
    connection = _require_connection()
    updated_at = _now()
    async with _lock:
        await connection.execute(
            """
            INSERT INTO user_sessions (
                phone_number,
                last_completed_resource,
                last_completed_resource_type,
                last_completed_author,
                updated_at
            )
            VALUES (?, ?, ?, ?, ?)
            ON CONFLICT(phone_number) DO UPDATE SET
                last_completed_resource = excluded.last_completed_resource,
                last_completed_resource_type = excluded.last_completed_resource_type,
                last_completed_author = excluded.last_completed_author,
                updated_at = excluded.updated_at
            """,
            (phone, resource, resource_type, author, updated_at),
        )
        await connection.commit()


async def save_pending_draft(phone: str, draft: dict[str, Any]) -> None:
    """Save the partial capture. The JSON keeps the sheet fields still being filled."""
    connection = _require_connection()
    payload = json.dumps(draft, ensure_ascii=False)
    updated_at = _now()
    async with _lock:
        await connection.execute(
            """
            INSERT INTO user_sessions (phone_number, pending_draft_json, updated_at)
            VALUES (?, ?, ?)
            ON CONFLICT(phone_number) DO UPDATE SET
                pending_draft_json = excluded.pending_draft_json,
                updated_at = excluded.updated_at
            """,
            (phone, payload, updated_at),
        )
        await connection.commit()


async def clear_pending_draft(phone: str) -> None:
    """Drop the pending draft and leave the last completed resource in place."""
    connection = _require_connection()
    async with _lock:
        await connection.execute(
            """
            UPDATE user_sessions
            SET pending_draft_json = NULL, updated_at = ?
            WHERE phone_number = ?
            """,
            (_now(), phone),
        )
        await connection.commit()


async def reset_session(phone: str) -> None:
    """Clear the last completed resource, its author, and the pending draft."""
    connection = _require_connection()
    async with _lock:
        await connection.execute(
            """
            UPDATE user_sessions
            SET last_completed_resource = NULL,
                last_completed_resource_type = NULL,
                last_completed_author = NULL,
                pending_draft_json = NULL,
                updated_at = ?
            WHERE phone_number = ?
            """,
            (_now(), phone),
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


async def _ensure_user_sessions(connection: aiosqlite.Connection) -> None:
    """Create the session table, or rebuild a file that still uses the rolling TTL columns."""
    cursor = await connection.execute(
        "SELECT name FROM sqlite_master WHERE type = 'table' AND name = 'user_sessions'"
    )
    if await cursor.fetchone() is None:
        await connection.execute(_CREATE_USER_SESSIONS)
        return
    info = await connection.execute("PRAGMA table_info(user_sessions)")
    columns = {str(row[1]) for row in await info.fetchall()}
    if (
        "last_completed_author" not in columns
        and "last_completed_resource" in columns
        and "active_resource" not in columns
    ):
        await connection.execute("ALTER TABLE user_sessions ADD COLUMN last_completed_author TEXT")
        return
    if columns == _SESSION_COLUMNS:
        return
    now = _now()
    await connection.execute("ALTER TABLE user_sessions RENAME TO user_sessions_old")
    await connection.execute(_CREATE_USER_SESSIONS)
    if "active_resource" in columns:
        await connection.execute(
            """
            INSERT INTO user_sessions (
                phone_number,
                last_completed_resource,
                last_completed_resource_type,
                pending_draft_json,
                updated_at
            )
            SELECT
                phone_number,
                active_resource,
                active_resource_type,
                pending_draft_json,
                COALESCE(last_activity_at, ?)
            FROM user_sessions_old
            """,
            (now,),
        )
    elif "last_completed_resource" in columns:
        await connection.execute(
            """
            INSERT INTO user_sessions (
                phone_number,
                last_completed_resource,
                last_completed_resource_type,
                pending_draft_json,
                updated_at
            )
            SELECT
                phone_number,
                last_completed_resource,
                last_completed_resource_type,
                pending_draft_json,
                ?
            FROM user_sessions_old
            """,
            (now,),
        )
    await connection.execute("DROP TABLE user_sessions_old")


def _require_connection() -> aiosqlite.Connection:
    if _connection is None:
        raise StateError("SQLite is not initialized.")
    return _connection


def _now() -> str:
    return datetime.now(UTC).isoformat()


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
