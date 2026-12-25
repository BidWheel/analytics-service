"""Query-string schemas for the read endpoints (validated like request bodies -> 422)."""
from datetime import date

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, model_validator

from app.models import EventStatus

MAX_PAGE_SIZE = 200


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

    @model_validator(mode="after")
    def check_period(self):
        if self.occurred_from and self.occurred_to and self.occurred_from >= self.occurred_to:
            raise ValueError("occurred_from must be earlier than occurred_to")
        return self


class DailyReportParams(PageParams):
    date_from: date | None = None  # inclusive
    date_to: date | None = None  # inclusive
    event_type: str | None = Field(default=None, max_length=100)

    @model_validator(mode="after")
    def check_period(self):
        if self.date_from and self.date_to and self.date_from > self.date_to:
            raise ValueError("date_from must not be later than date_to")
        return self
