"""UTC helpers. Every stored timestamp is timezone-aware and normalized to UTC."""

from __future__ import annotations

from datetime import UTC, date, datetime, time, timedelta


def ensure_utc(moment: datetime) -> datetime:
    """Return ``moment`` in UTC. Naive datetimes are rejected rather than guessed."""
    if moment.tzinfo is None or moment.utcoffset() is None:
        raise ValueError("Timestamps must be timezone-aware")
    return moment.astimezone(UTC)


def utc_day_start(day: date) -> datetime:
    """Midnight at the start of ``day`` in UTC."""
    return datetime.combine(day, time.min, tzinfo=UTC)


def utc_day_bounds(day: date) -> tuple[datetime, datetime]:
    """Half-open ``[start, next_start)`` bounds covering one UTC calendar day.

    Compare with ``start <= moment < next_start`` so fractional seconds just
    before midnight still belong to ``day``.
    """
    start = utc_day_start(day)
    return start, start + timedelta(days=1)


def to_iso_utc(moment: datetime) -> str:
    """Render a timestamp as ISO 8601 with a ``Z`` suffix."""
    return ensure_utc(moment).isoformat().replace("+00:00", "Z")
