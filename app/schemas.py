"""Payloads shared by the webhook, the extractor, and the sheet writer."""

from datetime import datetime
from typing import Literal
from zoneinfo import ZoneInfo

from pydantic import BaseModel, ConfigDict, Field, field_validator

SHEET_COLUMNS: tuple[str, ...] = (
    "Date",
    "Resource",
    "Author",
    "Page/Link",
    "Snippet",
    "Core Concept",
    "Action Item",
    "Priority",
)
SHEET_DATETIME_FORMAT = "%Y-%m-%d %H:%M"
ResourceType = Literal["book", "linkedin", "video", "article", "other", "unknown"]
ActionItemType = Literal["None", "To read", "To watch", "To listen", "Remember"]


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
    """One capture. Resource stays null until the message or a clarification supplies it."""

    model_config = ConfigDict(extra="ignore", strict=True)

    resource: str | None
    author: str | None = None
    resource_type: ResourceType
    page_or_link: str | int | None = None
    cleaned_snippet: str
    core_concept: str
    action_item: ActionItemType = "None"
    action_item_explicit: bool = False
    priority: int = Field(default=3, ge=1, le=5)
    use_previous_resource: bool = False

    @field_validator("page_or_link")
    @classmethod
    def page_or_link_is_url_or_page(cls, value: object) -> str | int | None:
        return _validate_page_or_link(value, allow_missing=True)


class SheetEntry(BaseModel):
    """One row in SHEET_COLUMNS order. Book page 0 is a valid Page/Link."""

    model_config = ConfigDict(extra="forbid", strict=True)

    date: str
    resource: str
    author: str = "Unknown"
    page_or_link: str | int
    snippet: str
    core_concept: str
    action_item: ActionItemType = "None"
    priority: int = Field(default=3, ge=1, le=5)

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
            raise ValueError("date must be YYYY-MM-DD HH:mm, for example 2026-01-01 09:30.")
        return value

    @field_validator("page_or_link")
    @classmethod
    def page_or_link_is_present(cls, value: object) -> str | int:
        checked = _validate_page_or_link(value, allow_missing=False)
        if checked is None:
            raise ValueError("page_or_link is required on a saved row.")
        return checked

    def as_row(self) -> list[str]:
        """Return the eight cells in SHEET_COLUMNS order."""
        page_or_link = (
            str(self.page_or_link) if isinstance(self.page_or_link, int) else self.page_or_link
        )
        return [
            self.date,
            self.resource,
            self.author,
            page_or_link,
            self.snippet,
            self.core_concept,
            self.action_item,
            str(self.priority),
        ]


def _validate_page_or_link(value: object, *, allow_missing: bool) -> str | int | None:
    """Accept a book page, a URL, or a missing page while a book is still being clarified."""
    if value is None:
        if allow_missing:
            return None
        raise ValueError("page_or_link is required on a saved row.")
    if isinstance(value, bool) or not isinstance(value, int | str):
        raise ValueError("page_or_link must be a page number or a URL.")
    if isinstance(value, int):
        if value < 0:
            raise ValueError("A book page must be 0 or greater.")
        return value
    stripped = value.strip()
    if not stripped:
        raise ValueError("page_or_link cannot be blank.")
    return stripped
