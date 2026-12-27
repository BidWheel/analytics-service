"""Query-string schemas for the read endpoints (validated like request bodies -> 422)."""
import base64
import binascii
import json
import uuid
from datetime import date, datetime, timezone

from pydantic import (
    AwareDatetime, BaseModel, ConfigDict, Field, field_validator, model_validator,
)

from app.models import EventStatus

MAX_PAGE_SIZE = 200


def encode_cursor(occurred_at: datetime, event_id: uuid.UUID) -> str:
    """Opaque cursor: the sort key ``(occurred_at, id)`` of the last event of a page."""
    raw = json.dumps({"t": occurred_at.astimezone(timezone.utc).isoformat(), "i": str(event_id)})
    return base64.urlsafe_b64encode(raw.encode()).decode().rstrip("=")


def decode_cursor(cursor: str) -> tuple[datetime, uuid.UUID]:
    """Inverse of ``encode_cursor``; raises ``ValueError`` for anything that is not a cursor."""
    try:
        data = json.loads(base64.urlsafe_b64decode(cursor + "=" * (-len(cursor) % 4)))
        occurred_at = datetime.fromisoformat(data["t"])
        event_id = uuid.UUID(data["i"])
    except (binascii.Error, ValueError, KeyError, TypeError) as exc:
        raise ValueError("invalid cursor") from exc
    if occurred_at.tzinfo is None:
        raise ValueError("invalid cursor")
    return occurred_at, event_id


class PageParams(BaseModel):
    model_config = ConfigDict(extra="forbid")

    page: int = Field(default=1, ge=1)
    page_size: int = Field(default=50, ge=1, le=MAX_PAGE_SIZE)

    @property
    def offset(self) -> int:
        return (self.page - 1) * self.page_size


class EventFilters(PageParams):
    event_type: str | None = Field(default=None, max_length=100)
    source: str | None = Field(default=None, max_length=100)
    user_id: str | None = Field(default=None, max_length=100)
    session_id: str | None = Field(default=None, max_length=100)
    status: EventStatus | None = None
    occurred_from: AwareDatetime | None = None  # inclusive
    occurred_to: AwareDatetime | None = None  # exclusive
    # Keyset pagination: the `next_cursor` of the previous response; an empty value starts from
    # the newest event. Cannot be combined with `page`.
    cursor: str | None = Field(default=None, max_length=300)

    @field_validator("cursor")
    @classmethod
    def check_cursor(cls, value):
        if value:
            decode_cursor(value)
        return value

    @model_validator(mode="after")
    def check_period(self):
        if self.occurred_from and self.occurred_to and self.occurred_from >= self.occurred_to:
            raise ValueError("occurred_from must be earlier than occurred_to")
        if self.cursor is not None and "page" in self.model_fields_set:
            raise ValueError("cursor cannot be combined with page")
        return self

    @property
    def cursor_key(self) -> tuple[datetime, uuid.UUID] | None:
        """Decoded cursor position (``None`` for no cursor or the empty start cursor)."""
        return decode_cursor(self.cursor) if self.cursor else None


class DailyReportParams(PageParams):
    date_from: date | None = None  # inclusive
    date_to: date | None = None  # inclusive
    event_type: str | None = Field(default=None, max_length=100)

    @model_validator(mode="after")
    def check_period(self):
        if self.date_from and self.date_to and self.date_from > self.date_to:
            raise ValueError("date_from must not be later than date_to")
        return self
