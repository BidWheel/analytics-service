import json
import re
import uuid
from datetime import datetime, timezone

from pydantic import (
    AwareDatetime, BaseModel, ConfigDict, Field, computed_field, field_validator,
)

from app.core.config import get_settings
from app.models import EventStatus

MAX_FIELD_LENGTH = 100  # matches the String(100) columns
_ERROR_TYPE_RE = re.compile(r"^[A-Za-z_][\w.]*$")


def error_type_of(last_error: str | None) -> str | None:
    """Exception class name from a stored ``ExcType: message`` string; never the message."""
    if not last_error:
        return None
    name = last_error.split(":", 1)[0].strip()
    return name if _ERROR_TYPE_RE.match(name) else "Error"


class EventCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    # Client-supplied idempotency key: re-sending the same event_id never creates a duplicate.
    event_id: uuid.UUID | None = None
    event_type: str = Field(min_length=1, max_length=MAX_FIELD_LENGTH)
    source: str = Field(min_length=1, max_length=MAX_FIELD_LENGTH)
    user_id: str | None = Field(default=None, min_length=1, max_length=MAX_FIELD_LENGTH)
    session_id: str | None = Field(default=None, min_length=1, max_length=MAX_FIELD_LENGTH)
    payload: dict = Field(default_factory=dict)
    occurred_at: AwareDatetime  # naive datetimes are rejected: the timezone must be explicit

    @field_validator("payload")
    @classmethod
    def limit_payload_size(cls, value: dict) -> dict:
        limit = get_settings().max_payload_bytes
        size = len(json.dumps(value, separators=(",", ":"), ensure_ascii=False).encode())
        if size > limit:
            raise ValueError(f"payload is too large: {size} bytes (maximum is {limit})")
        return value


class EventRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    event_type: str
    source: str
    user_id: str | None
    session_id: str | None
    payload: dict
    occurred_at: datetime
    received_at: datetime
    status: EventStatus
    attempts: int
    # Only the exception class name is exposed. The message (SQL, parameters, paths, ...) stays
    # in the database (`events.last_error`) and the logs, never in API responses.
    last_error_type: str | None = Field(default=None, validation_alias="last_error")
    # Time of the next attempt while a retry is scheduled; never a worker's lease.
    next_retry_at: datetime | None
    lease_expires_at: datetime | None = Field(default=None, exclude=True)

    @computed_field
    @property
    def processing(self) -> bool:
        """True while a worker holds a live lease on the event (it is being processed now)."""
        if self.status != EventStatus.pending or self.lease_expires_at is None:
            return False
        return self.lease_expires_at > datetime.now(timezone.utc)

    @field_validator("last_error_type", mode="before")
    @classmethod
    def hide_error_message(cls, value: str | None) -> str | None:
        return error_type_of(value)
