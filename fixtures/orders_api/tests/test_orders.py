from datetime import UTC, datetime

import pytest
from orders_api.repository import OrderRepository
from orders_api.schemas import Order, PageRequest
from orders_api.service import list_orders


def test_unfiltered_listing(orders: OrderRepository) -> None:
    page = list_orders(orders, PageRequest(page=1, page_size=100))
    assert [order.id for order in page.items] == [1, 2, 3, 4, 5, 6, 7]
    assert page.total == 7
    assert not page.has_next


def test_pagination(orders: OrderRepository) -> None:
    pages = [list_orders(orders, PageRequest(page=n, page_size=3)) for n in (1, 2, 3)]
    assert [[order.id for order in page.items] for page in pages] == [[1, 2, 3], [4, 5, 6], [7]]
    assert [page.has_next for page in pages] == [True, True, False]
    assert all(page.total == 7 for page in pages)


def test_ties_are_ordered_by_id(orders: OrderRepository) -> None:
    # Orders 5 and 6 share a timestamp; the id keeps page boundaries stable.
    page = list_orders(orders, PageRequest(page=3, page_size=2))
    assert [order.id for order in page.items] == [5, 6]


@pytest.mark.parametrize(("page", "size"), [(0, 10), (1, 0), (1, 101)])
def test_page_request_validation(page: int, size: int) -> None:
    with pytest.raises(ValueError):
        PageRequest(page=page, page_size=size)


def test_naive_timestamps_rejected() -> None:
    with pytest.raises(ValueError, match="timezone-aware"):
        Order(99, "x", 1, datetime(2026, 1, 1))


def test_duplicate_ids_rejected() -> None:
    order = Order(1, "x", 1, datetime(2026, 1, 1, tzinfo=UTC))
    with pytest.raises(ValueError, match="Duplicate"):
        OrderRepository([order, order])
