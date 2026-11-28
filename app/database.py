"""SQLite setup and message-id deduplication."""

import asyncio
from datetime import UTC, datetime

import aiosqlite

from app.exceptions import StateError
from app.state import ensure_sqlite_parent

_connection: aiosqlite.Connection | None = None
_lock = asyncio.Lock()

_CREATE_PROCESSED_MESSAGES = """
CREATE TABLE IF NOT EXISTS processed_messages (
    message_id TEXT PRIMARY KEY,
    processed_at TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'pending'
)
"""


async def connect_database(db_path: str) -> aiosqlite.Connection:
    """Open SQLite, enable WAL, and create the deduplication table."""
    global _connection
    path = ensure_sqlite_parent(db_path)
    connection = await aiosqlite.connect(path)
    await connection.execute("PRAGMA journal_mode=WAL;")
    await connection.execute("PRAGMA busy_timeout=5000;")
    await _ensure_processed_messages(connection)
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
