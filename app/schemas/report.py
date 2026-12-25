from datetime import date

from pydantic import BaseModel, ConfigDict


class DailyStatRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    day: date
    event_type: str
    count: int


class DailyReportTotals(BaseModel):
    count: int
    by_event_type: dict[str, int]
