from datetime import UTC, datetime

import pytest
from orders_api.repository import OrderRepository
from orders_api.schemas import Order


def _at(day: int, hour: int = 12, minute: int = 0, second: int = 0, micro: int = 0) -> datetime:
    return datetime(2026, 1, day, hour, minute, second, micro, tzinfo=UTC)


SAMPLE_ORDERS = (
    Order(1, "ada", 1250, _at(3, 9)),
    Order(2, "grace", 9900, _at(5, 14)),
    Order(3, "linus", 450, _at(7, 0)),
    Order(4, "ada", 5000, _at(10, 23, 59, 59, 999999)),
    Order(5, "barbara", 7425, _at(11, 0)),
    Order(6, "grace", 300, _at(11, 0)),
    Order(7, "ken", 12000, _at(20, 18, 30)),
)


@pytest.fixture
def orders() -> OrderRepository:
    return OrderRepository(SAMPLE_ORDERS)
