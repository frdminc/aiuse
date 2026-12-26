"""Human-facing time-of-day formatting shared by every renderer."""

from __future__ import annotations

import math
from datetime import datetime, timezone


def _to_local(when: datetime) -> datetime:
    """Convert *when* to local time, falling back on extreme-date overflow."""
    try:
        return when.astimezone()
    except (OverflowError, OSError, ValueError):
        return when


def _to_utc(value: object) -> datetime | None:
    """Normalize a datetime value to UTC, returning ``None`` for invalid or overflowing inputs."""
    if not isinstance(value, datetime):
        return None
    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    try:
        return value.astimezone(timezone.utc)
    except (OverflowError, OSError, ValueError):
        return None


def _finite_seconds(value: object) -> float | None:
    """Coerce a non-bool numeric value to a finite float, or ``None``."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    try:
        num = float(value)
    except OverflowError:
        return None
    return num if math.isfinite(num) else None


def format_clock(
    when: datetime,
    *,
    seconds: bool = False,
    date: bool = False,
    weekday: bool = False,
) -> str:
    """Local 12-hour time as people say it.

    ``9:02pm``, ``9:02:07pm``, ``Mon 9:02pm`` (``weekday``), ``Sat Oct 3 9:02pm`` (``date``,
    which already includes the weekday).
    """
    local = _to_local(when)
    clock = f"{local.hour % 12 or 12}:{local:%M}" + (f":{local:%S}" if seconds else "")
    clock += "am" if local.hour < 12 else "pm"
    if date:
        return f"{local:%a %b} {local.day} {clock}"
    return f"{local:%a} {clock}" if weekday else clock


def format_stamp(when: datetime) -> str:
    """Date and time of a reading, bare: ``10/29 9:02pm``.

    Month and day are zero-padded. The clock matches :func:`format_clock`
    (12-hour, no leading zero on the hour).
    """
    local = _to_local(when)
    clock = f"{local.hour % 12 or 12}:{local:%M}"
    clock += "am" if local.hour < 12 else "pm"
    return f"{local:%m}/{local:%d} {clock}"


def format_as_of(when: datetime) -> str:
    """When a reading was taken, in prose: ``(as of 10/29 9:02pm)``."""
    return f"(as of {format_stamp(when)})"


def format_lead(seconds: float) -> str:
    """How far ahead of a reset something happens, scaled to hours, days or weeks.

    ``"40 minutes"``, ``"5 hours"``, ``"3 days"``, ``"2 weeks"``. Rounds to the
    nearest whole unit; under a minute (or non-finite/invalid input) reads
    ``"under a minute"``.
    """
    parsed = _finite_seconds(seconds)
    if parsed is None:
        return "under a minute"
    secs = max(0.0, parsed)

    def plural(n: int, unit: str) -> str:
        return f"{n} {unit}" + ("" if n == 1 else "s")

    if secs < 60:
        return "under a minute"
    if secs < 3600:
        return plural(max(1, round(secs / 60)), "minute")
    if secs < 86400:
        return plural(max(1, round(secs / 3600)), "hour")
    if secs < 14 * 86400:
        return plural(max(1, round(secs / 86400)), "day")
    return plural(max(2, round(secs / (7 * 86400))), "week")


def exhaustion_lead_seconds(exhaust_at: datetime | None, resets_at: datetime | None) -> float | None:
    """Seconds between a projected exhaustion and the window's reset (None unless it is before the reset)."""
    ex = _to_utc(exhaust_at)
    rs = _to_utc(resets_at)
    if ex is None or rs is None:
        return None
    lead = (rs - ex).total_seconds()
    return lead if math.isfinite(lead) and lead > 0 else None


def lead_phrase(seconds: float | None) -> str:
    """``", 3 days before reset"`` or ``""`` when there is no lead to report."""
    parsed = _finite_seconds(seconds)
    if parsed is None or parsed <= 0:
        return ""
    return f", {format_lead(parsed)} before reset"
