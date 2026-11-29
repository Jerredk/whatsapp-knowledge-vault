"""Session rows remember the last completed resource and an open draft."""

import sqlite3
from pathlib import Path

import pytest

from app.database import (
    clear_pending_draft,
    close_database,
    connect_database,
    get_session,
    reset_session,
    save_pending_draft,
    set_last_completed_resource,
)

PHONE = "15551234567"
DRAFT = {
    "date": "2026-01-01 12:00",
    "resource": "Thinking in Systems",
    "resource_type": "book",
    "page_or_link": None,
    "snippet": "A system is more than the sum of its parts.",
    "core_concept": "Feedback loops drive the outcome.",
    "action_item": "To read",
    "priority": 4,
}


@pytest.mark.asyncio
async def test_set_last_completed_resource_is_readable(sqlite_db: object) -> None:
    assert await get_session(PHONE) is None

    await set_last_completed_resource(PHONE, "Thinking in Systems", "book", "Donella H. Meadows")

    session = await get_session(PHONE)
    assert session is not None
    assert session["last_completed_resource"] == "Thinking in Systems"
    assert session["last_completed_resource_type"] == "book"
    assert session["last_completed_author"] == "Donella H. Meadows"
    assert session["pending_draft"] is None
    assert session["updated_at"]


@pytest.mark.asyncio
async def test_save_pending_draft_keeps_the_last_completed_resource(sqlite_db: object) -> None:
    await set_last_completed_resource(PHONE, "Thinking in Systems", "book")
    await save_pending_draft(PHONE, DRAFT)

    session = await get_session(PHONE)
    assert session is not None
    assert session["last_completed_resource"] == "Thinking in Systems"
    assert session["pending_draft"] == DRAFT


@pytest.mark.asyncio
async def test_clear_pending_draft_preserves_last_completed_resource(sqlite_db: object) -> None:
    await set_last_completed_resource(PHONE, "https://example.com/article", "article")
    await save_pending_draft(PHONE, DRAFT)
    await clear_pending_draft(PHONE)

    session = await get_session(PHONE)
    assert session is not None
    assert session["pending_draft"] is None
    assert session["last_completed_resource"] == "https://example.com/article"
    assert session["last_completed_resource_type"] == "article"
    assert session["last_completed_author"] is None


@pytest.mark.asyncio
async def test_reset_session_clears_resource_and_draft(sqlite_db: object) -> None:
    await set_last_completed_resource(PHONE, "Thinking in Systems", "book", "Donella H. Meadows")
    await save_pending_draft(PHONE, DRAFT)
    await reset_session(PHONE)

    session = await get_session(PHONE)
    assert session is not None
    assert session["last_completed_resource"] is None
    assert session["last_completed_resource_type"] is None
    assert session["last_completed_author"] is None
    assert session["pending_draft"] is None


@pytest.mark.asyncio
async def test_old_session_table_is_read_as_last_completed_resource(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app.config import clear_settings_cache

    database_path = tmp_path / "legacy.db"
    legacy = sqlite3.connect(database_path)
    legacy.execute(
        """
        CREATE TABLE user_sessions (
            phone_number TEXT PRIMARY KEY,
            active_resource TEXT,
            active_resource_type TEXT,
            last_activity_at TEXT,
            pending_draft_json TEXT
        )
        """
    )
    legacy.execute(
        """
        INSERT INTO user_sessions (
            phone_number,
            active_resource,
            active_resource_type,
            last_activity_at,
            pending_draft_json
        ) VALUES (?, ?, ?, ?, ?)
        """,
        (PHONE, "Old Book", "book", "2026-01-01T00:00:00+00:00", None),
    )
    legacy.commit()
    legacy.close()

    monkeypatch.setenv("SQLITE_DB_PATH", str(database_path))
    clear_settings_cache()
    await connect_database(str(database_path))
    try:
        session = await get_session(PHONE)
    finally:
        await close_database()
        clear_settings_cache()

    assert session is not None
    assert session["last_completed_resource"] == "Old Book"
    assert session["last_completed_resource_type"] == "book"
    assert session["last_completed_author"] is None
    assert session["updated_at"] == "2026-01-01T00:00:00+00:00"


@pytest.mark.asyncio
async def test_existing_session_table_gains_an_author_column(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app.config import clear_settings_cache

    database_path = tmp_path / "current.db"
    current = sqlite3.connect(database_path)
    current.execute(
        """
        CREATE TABLE user_sessions (
            phone_number TEXT PRIMARY KEY,
            last_completed_resource TEXT,
            last_completed_resource_type TEXT,
            pending_draft_json TEXT,
            updated_at TEXT NOT NULL
        )
        """
    )
    current.execute(
        """
        INSERT INTO user_sessions (
            phone_number,
            last_completed_resource,
            last_completed_resource_type,
            pending_draft_json,
            updated_at
        ) VALUES (?, ?, ?, ?, ?)
        """,
        (PHONE, "Thinking in Systems", "book", None, "2026-01-01T00:00:00+00:00"),
    )
    current.commit()
    current.close()

    monkeypatch.setenv("SQLITE_DB_PATH", str(database_path))
    clear_settings_cache()
    await connect_database(str(database_path))
    try:
        session = await get_session(PHONE)
        assert session is not None
        assert session["last_completed_resource"] == "Thinking in Systems"
        assert session["last_completed_author"] is None
        await set_last_completed_resource(
            PHONE, "Thinking in Systems", "book", "Donella H. Meadows"
        )
        updated = await get_session(PHONE)
    finally:
        await close_database()
        clear_settings_cache()

    assert updated is not None
    assert updated["last_completed_author"] == "Donella H. Meadows"
    assert updated["pending_draft"] is None
