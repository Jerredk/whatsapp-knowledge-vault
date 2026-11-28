"""Payloads shared by the webhook, the extractor, and the sheet writer."""

from datetime import datetime
from typing import Literal
from zoneinfo import ZoneInfo

from pydantic import BaseModel, ConfigDict, Field, field_validator

SHEET_COLUMNS: tuple[str, ...] = ("Date", "Resource", "Page", "Snippet", "Core Concept")
SHEET_DATETIME_FORMAT = "%Y-%m-%d %H:%M"


def format_sheet_timestamp(moment: datetime, zone: ZoneInfo) -> str:
    """Format an aware datetime as YYYY-MM-DD HH:mm in the given IANA zone."""
    if moment.tzinfo is None:
        raise ValueError("Sheet timestamps require a timezone-aware datetime.")
    return moment.astimezone(zone).strftime(SHEET_DATETIME_FORMAT)


class IncomingMessageEvent(BaseModel):
    """One inbound WhatsApp message, already pulled out of the webhook envelope."""

    model_config = ConfigDict(extra="ignore")

    message_id: str
    sender_phone: str
    timestamp: str
    message_type: Literal["text", "image", "unsupported"]
    text_body: str | None = None
    media_id: str | None = None
    caption: str | None = None


class ExtractionResult(BaseModel):
    """Structured note extracted from a message. Missing resource or page stays null."""

    model_config = ConfigDict(extra="ignore", strict=True)

    resource: str | None
    resource_type: Literal["book", "url", "unknown"]
    page: int | None = Field(default=None, ge=0)
    cleaned_snippet: str
    core_concept: str
    is_new_resource: bool


class SheetEntry(BaseModel):
    """One row in Date, Resource, Page, Snippet, Core Concept order. Page 0 is valid."""

    model_config = ConfigDict(extra="forbid", strict=True)

    date: str
    resource: str
    page: int = Field(ge=0)
    snippet: str
    core_concept: str

    @field_validator("date")
    @classmethod
    def date_must_match_sheet_format(cls, value: str) -> str:
        try:
            parsed = datetime.strptime(value, SHEET_DATETIME_FORMAT)
        except ValueError as exc:
            raise ValueError(
                "date must be YYYY-MM-DD HH:mm, for example 2026-01-01 09:30."
            ) from exc
        if parsed.strftime(SHEET_DATETIME_FORMAT) != value:
            raise ValueError(
                "date must be YYYY-MM-DD HH:mm, for example 2026-01-01 09:30."
            )
        return value

    def as_row(self) -> list[str]:
        """Return the five cells in SHEET_COLUMNS order."""
        return [self.date, self.resource, str(self.page), self.snippet, self.core_concept]
