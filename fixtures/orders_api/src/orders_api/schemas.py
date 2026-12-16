"""Request and response models for the orders API."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime

from orders_api.time_utils import ensure_utc

MAX_PAGE_SIZE = 100


@dataclass(frozen=True, slots=True)
class Order:
    id: int
    customer: str
    total_cents: int
    created_at: datetime

    def __post_init__(self) -> None:
        if self.total_cents < 0:
            raise ValueError("total_cents cannot be negative")
        object.__setattr__(self, "created_at", ensure_utc(self.created_at))


@dataclass(frozen=True, slots=True)
class PageRequest:
    page: int = 1
    page_size: int = 20

    def __post_init__(self) -> None:
        if self.page < 1:
            raise ValueError("page must be at least 1")
        if not 1 <= self.page_size <= MAX_PAGE_SIZE:
            raise ValueError(f"page_size must be between 1 and {MAX_PAGE_SIZE}")

    @property
    def offset(self) -> int:
        return (self.page - 1) * self.page_size


@dataclass(frozen=True, slots=True)
class Page:
    items: tuple[Order, ...]
    page: int
    page_size: int
    total: int

    @property
    def has_next(self) -> bool:
        return self.page * self.page_size < self.total
