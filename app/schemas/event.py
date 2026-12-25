import uuid
from datetime import datetime

from pydantic import BaseModel, ConfigDict, Field


class EventCreate(BaseModel):
    event_type: str = Field(max_length=100)
    source: str = Field(max_length=100)
    user_id: str | None = None
    session_id: str | None = None
    payload: dict = Field(default_factory=dict)
    occurred_at: datetime


class EventRead(EventCreate):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    received_at: datetime
    status: str
