from datetime import UTC, date, datetime, timedelta, timezone

import pytest
from orders_api.time_utils import ensure_utc, to_iso_utc, utc_day_bounds


def test_day_bounds_are_half_open() -> None:
    start, end = utc_day_bounds(date(2026, 1, 10))
    assert start == datetime(2026, 1, 10, tzinfo=UTC)
    assert end == datetime(2026, 1, 11, tzinfo=UTC)
    assert start <= datetime(2026, 1, 10, 23, 59, 59, 999999, tzinfo=UTC) < end


def test_offsets_normalize_to_utc() -> None:
    plus_two = timezone(timedelta(hours=2))
    assert ensure_utc(datetime(2026, 1, 1, 1, tzinfo=plus_two)) == datetime(
        2025, 12, 31, 23, tzinfo=UTC
    )
    with pytest.raises(ValueError):
        ensure_utc(datetime(2026, 1, 1))


def test_iso_rendering() -> None:
    assert to_iso_utc(datetime(2026, 1, 2, 3, 4, 5, tzinfo=UTC)) == "2026-01-02T03:04:05Z"
