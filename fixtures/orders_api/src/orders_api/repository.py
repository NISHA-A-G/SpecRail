"""In-memory storage with a stable ordering and offset pagination."""

from __future__ import annotations

from collections.abc import Iterable

from orders_api.schemas import Order


class OrderRepository:
    def __init__(self, orders: Iterable[Order] = ()) -> None:
        self._orders: dict[int, Order] = {}
        for order in orders:
            self.add(order)

    def add(self, order: Order) -> None:
        if order.id in self._orders:
            raise ValueError(f"Duplicate order id {order.id}")
        self._orders[order.id] = order

    def _ordered(self) -> list[Order]:
        # Oldest first; the id breaks ties so pages never overlap.
        return sorted(self._orders.values(), key=lambda order: (order.created_at, order.id))

    def count(self) -> int:
        return len(self._orders)

    def fetch_page(self, offset: int, limit: int) -> list[Order]:
        if offset < 0 or limit < 1:
            raise ValueError("offset must be >= 0 and limit >= 1")
        return self._ordered()[offset : offset + limit]
