"""Time handling.

One rule, applied everywhere: timestamps are stored and compared as **naive
UTC**. SQLite silently drops tzinfo, so mixing aware and naive values is the
single most reliable way to get a latency metric that is wrong by hours. Every
timestamp entering the system goes through :func:`to_utc` first.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta, tzinfo
from zoneinfo import ZoneInfo


def utcnow() -> datetime:
    """Current time as naive UTC."""
    return datetime.now(UTC).replace(tzinfo=None)


def to_utc(value: datetime) -> datetime:
    """Normalise any datetime to naive UTC. Naive input is assumed to be UTC."""
    if value.tzinfo is None:
        return value
    return value.astimezone(UTC).replace(tzinfo=None)


def in_zone(value: datetime, zone: str | tzinfo) -> datetime:
    """Render a stored (naive UTC) timestamp in a local zone, tz-aware."""
    tz = ZoneInfo(zone) if isinstance(zone, str) else zone
    return value.replace(tzinfo=UTC).astimezone(tz)


def from_zone(value: datetime, zone: str | tzinfo) -> datetime:
    """Interpret a naive local timestamp in ``zone`` and return naive UTC."""
    tz = ZoneInfo(zone) if isinstance(zone, str) else zone
    return to_utc(value.replace(tzinfo=tz))


def hours(value: float) -> timedelta:
    return timedelta(hours=value)


def humanize_seconds(seconds: float | None) -> str:
    if seconds is None:
        return "—"
    seconds = int(seconds)
    if seconds < 60:
        return f"{seconds}s"
    if seconds < 3600:
        return f"{seconds // 60}m"
    if seconds < 86400:
        return f"{seconds // 3600}h {(seconds % 3600) // 60}m"
    return f"{seconds // 86400}d {(seconds % 86400) // 3600}h"
