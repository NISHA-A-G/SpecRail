import csv
import io

from orders_api.repository import OrderRepository
from orders_api.service import CSV_COLUMNS, export_csv, format_cents


def _rows(text: str) -> list[list[str]]:
    return list(csv.reader(io.StringIO(text)))


def test_header(orders: OrderRepository) -> None:
    assert _rows(export_csv(orders))[0] == ["id", "customer", "total", "created_at"]
    assert CSV_COLUMNS == ("id", "customer", "total", "created_at")


def test_export_spans_every_page(orders: OrderRepository) -> None:
    rows = _rows(export_csv(orders, batch_size=2))
    assert [row[0] for row in rows[1:]] == ["1", "2", "3", "4", "5", "6", "7"]


def test_row_format(orders: OrderRepository) -> None:
    rows = _rows(export_csv(orders))
    assert rows[4] == ["4", "ada", "50.00", "2026-01-10T23:59:59.999999Z"]


def test_empty_export() -> None:
    assert export_csv(OrderRepository()) == "id,customer,total,created_at\n"


def test_format_cents() -> None:
    assert [format_cents(c) for c in (0, 5, 1250, 12000)] == ["0.00", "0.05", "12.50", "120.00"]
