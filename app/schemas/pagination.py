from pydantic import BaseModel


class PageMeta(BaseModel):
    page: int
    page_size: int
    total: int
    pages: int

    @classmethod
    def build(cls, page: int, page_size: int, total: int) -> "PageMeta":
        return cls(page=page, page_size=page_size, total=total, pages=-(-total // page_size))
