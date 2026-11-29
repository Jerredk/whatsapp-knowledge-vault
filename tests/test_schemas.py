"""Schema constraints that the sheet and extractor depend on."""

from datetime import datetime
from zoneinfo import ZoneInfo

import pytest
from pydantic import ValidationError

from app.schemas import (
    SHEET_COLUMNS,
    ExtractionResult,
    IncomingMessageEvent,
    SheetEntry,
    format_sheet_timestamp,
)


def test_sheet_columns_match_the_contract() -> None:
    assert SHEET_COLUMNS == (
        "Date",
        "Resource",
        "Author",
        "Page/Link",
        "Snippet",
        "Core Concept",
        "Action Item",
        "Priority",
    )


def test_sheet_entry_accepts_page_zero() -> None:
    entry = SheetEntry(
        date="2026-01-01 00:00",
        resource="https://example.com/article",
        page_or_link=0,
        snippet="A sentence worth keeping.",
        core_concept="One idea.",
    )
    assert entry.as_row() == [
        "2026-01-01 00:00",
        "https://example.com/article",
        "Unknown",
        "0",
        "A sentence worth keeping.",
        "One idea.",
        "None",
        "3",
    ]


def test_sheet_timestamp_uses_the_configured_zone() -> None:
    moment = datetime(2026, 1, 1, 0, 30, tzinfo=ZoneInfo("UTC"))
    formatted = format_sheet_timestamp(moment, ZoneInfo("Australia/Sydney"))
    assert formatted == "2026-01-01 11:30"
    entry = SheetEntry(
        date=formatted,
        resource="Example",
        page_or_link=0,
        snippet="snippet",
        core_concept="concept",
    )
    assert entry.date == formatted


def test_sheet_timestamp_rejects_naive_datetime() -> None:
    with pytest.raises(ValueError):
        format_sheet_timestamp(datetime(2026, 1, 1, 0, 30), ZoneInfo("UTC"))


@pytest.mark.parametrize("raw", ["2026-13-01 00:00", "2026-01-01", "2026-01-01 00:00:00"])
def test_sheet_entry_rejects_bad_dates(raw: str) -> None:
    with pytest.raises(ValidationError):
        SheetEntry(
            date=raw,
            resource="Example",
            page_or_link=0,
            snippet="snippet",
            core_concept="concept",
        )


def test_sheet_entry_rejects_negative_page() -> None:
    with pytest.raises(ValidationError):
        SheetEntry(
            date="2026-01-01 00:00",
            resource="Example Book",
            page_or_link=-1,
            snippet="snippet",
            core_concept="concept",
        )


def test_incoming_event_ignores_unknown_fields() -> None:
    event = IncomingMessageEvent.model_validate(
        {
            "message_id": "wamid.1",
            "sender_phone": "15551234567",
            "timestamp": "1710000000",
            "message_type": "text",
            "text_body": "hello",
            "profile_name": "ignored",
        }
    )
    assert event.text_body == "hello"
    assert event.media_id is None


def test_extraction_allows_missing_resource_and_page() -> None:
    result = ExtractionResult(
        resource=None,
        resource_type="unknown",
        page_or_link=None,
        cleaned_snippet="partial",
        core_concept="pending",
    )
    assert result.resource is None
    assert result.page_or_link is None
    assert result.action_item == "None"
    assert result.action_item_explicit is False
    assert result.priority == 3
    assert result.use_previous_resource is False
