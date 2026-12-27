from pydantic import BaseModel


class PageMeta(BaseModel):
    page: int
    page_size: int
    total: int
    pages: int

    @classmethod
    def build(cls, page: int, page_size: int, total: int) -> "PageMeta":
        return cls(page=page, page_size=page_size, total=total, pages=-(-total // page_size))


class EventPageMeta(PageMeta):
    """Offset pagination plus the cursor that continues after this page (``null`` on the last)."""

    next_cursor: str | None = None


class CursorMeta(BaseModel):
    """Keyset pagination: no ``total`` (it would need a full count on every request)."""

    page_size: int
    has_more: bool
    next_cursor: str | None
