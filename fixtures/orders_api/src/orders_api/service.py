"""Order listing and CSV export services."""

from __future__ import annotations

import csv
import io

from orders_api.repository import OrderRepository
from orders_api.schemas import Order, Page, PageRequest
from orders_api.time_utils import to_iso_utc

CSV_COLUMNS = ("id", "customer", "total", "created_at")
EXPORT_BATCH_SIZE = 50


def list_orders(repository: OrderRepository, request: PageRequest) -> Page:
    items = repository.fetch_page(request.offset, request.page_size)
    return Page(
        items=tuple(items),
        page=request.page,
        page_size=request.page_size,
        total=repository.count(),
    )


def format_cents(cents: int) -> str:
    return f"{cents // 100}.{cents % 100:02d}"


def _csv_row(order: Order) -> list[str]:
    return [
        str(order.id),
        order.customer,
        format_cents(order.total_cents),
        to_iso_utc(order.created_at),
    ]


def export_csv(repository: OrderRepository, *, batch_size: int = EXPORT_BATCH_SIZE) -> str:
    """Export every order, oldest first, reading the listing one page at a time."""
    buffer = io.StringIO()
    writer = csv.writer(buffer, lineterminator="\n")
    writer.writerow(CSV_COLUMNS)
    page_number = 1
    while True:
        page = list_orders(repository, PageRequest(page=page_number, page_size=batch_size))
        writer.writerows(_csv_row(order) for order in page.items)
        if not page.has_next:
            return buffer.getvalue()
        page_number += 1
