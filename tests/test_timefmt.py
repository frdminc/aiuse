"""Unit tests for aiuse.timefmt formatting and defensive guards."""

from __future__ import annotations

import math
from datetime import date, datetime, timedelta, timezone
from typing import Any

import pytest

from aiuse.timefmt import (
    exhaustion_lead_seconds,
    format_as_of,
    format_clock,
    format_lead,
    format_stamp,
    lead_phrase,
)


class _FailingAstimezoneDatetime(datetime):
    """datetime subclass whose astimezone() raises a configured exception."""

    _error: type[Exception] = OverflowError

    def astimezone(self, tz: Any = None) -> _FailingAstimezoneDatetime:
        raise self._error("timezone conversion failed")


def _make_failing_dt(error: type[Exception]) -> datetime:
    cls = type(
        f"_Failing_{error.__name__}",
        (_FailingAstimezoneDatetime,),
        {"_error": error},
    )
    return cls(2026, 10, 3, 21, 2, 7, tzinfo=timezone.utc)


def test_format_clock_variants() -> None:
    evening = datetime(2026, 10, 3, 21, 2, 7).astimezone()
    midnight = datetime(2026, 10, 3, 0, 5, 0).astimezone()
    noon = datetime(2026, 10, 3, 12, 0, 0).astimezone()

    assert format_clock(evening) == "9:02pm"
    assert format_clock(evening, seconds=True) == "9:02:07pm"
    assert format_clock(evening, weekday=True) == "Sat 9:02pm"
    assert format_clock(evening, date=True) == "Sat Oct 3 9:02pm"
    assert format_clock(evening, date=True, weekday=True, seconds=True) == "Sat Oct 3 9:02:07pm"
    assert format_clock(midnight) == "12:05am"
    assert format_clock(midnight, weekday=True) == "Sat 12:05am"
    assert format_clock(noon) == "12:00pm"
    assert format_clock(noon, weekday=True) == "Sat 12:00pm"


def test_format_stamp_and_as_of_normal() -> None:
    evening = datetime(2026, 10, 3, 21, 2, 7).astimezone()
    early = datetime(2026, 1, 5, 0, 5, 0).astimezone()

    assert format_stamp(evening) == "10/03 9:02pm"
    assert format_as_of(evening) == "(as of 10/03 9:02pm)"
    assert format_stamp(early) == "01/05 12:05am"
    assert format_as_of(early) == "(as of 01/05 12:05am)"


@pytest.mark.parametrize(
    ("when", "expected_clock", "expected_stamp", "expected_date"),
    [
        (
            (datetime.min + timedelta(hours=1)).replace(tzinfo=timezone(timedelta(hours=14))),
            "1:00am",
            "01/01 1:00am",
            "Mon Jan 1 1:00am",
        ),
        (
            (datetime.max - timedelta(hours=1)).replace(tzinfo=timezone(timedelta(hours=-14))),
            "10:59pm",
            "12/31 10:59pm",
            "Fri Dec 31 10:59pm",
        ),
    ],
)
def test_format_clock_stamp_and_as_of_extreme_offset_overflow_fallback(
    when: datetime,
    expected_clock: str,
    expected_stamp: str,
    expected_date: str,
) -> None:
    # Ensure the test input genuinely overflows astimezone() in the current host TZ (including UTC).
    with pytest.raises(OverflowError):
        when.astimezone()

    assert format_clock(when) == expected_clock
    assert format_clock(when, date=True) == expected_date
    assert format_stamp(when) == expected_stamp
    assert format_as_of(when) == f"(as of {expected_stamp})"


@pytest.mark.parametrize("error", [OverflowError, OSError, ValueError])
def test_format_clock_and_stamp_fallback_on_tz_conversion_errors(error: type[Exception]) -> None:
    when = _make_failing_dt(error)
    assert format_clock(when, seconds=True) == "9:02:07pm"
    assert format_stamp(when) == "10/03 9:02pm"
    assert format_as_of(when) == "(as of 10/03 9:02pm)"


@pytest.mark.parametrize(
    ("seconds", "expected"),
    [
        (0, "under a minute"),
        (-0.0, "under a minute"),
        (-120, "under a minute"),
        (59.9, "under a minute"),
        (60, "1 minute"),
        (89, "1 minute"),
        (91, "2 minutes"),
        (3599, "60 minutes"),
        (3600, "1 hour"),
        (5 * 3600 + 600, "5 hours"),
        (86399, "24 hours"),
        (86400, "1 day"),
        (3 * 86400 + 3600, "3 days"),
        (13 * 86400, "13 days"),
        (14 * 86400, "2 weeks"),
        (22 * 86400, "3 weeks"),
        (math.nan, "under a minute"),
        (math.inf, "under a minute"),
        (-math.inf, "under a minute"),
        (10**400, "under a minute"),
        (True, "under a minute"),
        (False, "under a minute"),
    ],
)
def test_format_lead_scales_and_guards(seconds: Any, expected: str) -> None:
    assert format_lead(seconds) == expected


def test_format_lead_huge_finite_float() -> None:
    result = format_lead(1e308)
    assert result.endswith(" weeks")
    magnitude = int(result.split()[0])
    assert magnitude == round(1e308 / (7 * 86400))


def test_exhaustion_lead_seconds_normal_and_non_positive() -> None:
    base = datetime(2026, 10, 3, 12, 0, tzinfo=timezone.utc)
    assert exhaustion_lead_seconds(base, base + timedelta(days=3)) == pytest.approx(3 * 86400)
    assert exhaustion_lead_seconds(base, base) is None
    assert exhaustion_lead_seconds(base + timedelta(days=4), base + timedelta(days=3)) is None


def test_exhaustion_lead_seconds_mixed_naive_and_aware() -> None:
    naive = datetime(2026, 10, 3, 12, 0)
    aware_plus2 = datetime(2026, 10, 3, 16, 0, tzinfo=timezone(timedelta(hours=2)))
    assert exhaustion_lead_seconds(naive, aware_plus2) == pytest.approx(2 * 3600)
    assert exhaustion_lead_seconds(aware_plus2, naive + timedelta(hours=3)) == pytest.approx(3600)
    assert exhaustion_lead_seconds(aware_plus2, naive + timedelta(hours=2)) is None


def test_exhaustion_lead_seconds_extreme_overflow_and_invalid_inputs() -> None:
    normal = datetime(2026, 10, 3, 12, 0, tzinfo=timezone.utc)
    min_overflow = (datetime.min + timedelta(hours=1)).replace(tzinfo=timezone(timedelta(hours=14)))
    max_overflow = (datetime.max - timedelta(hours=1)).replace(tzinfo=timezone(timedelta(hours=-14)))

    assert exhaustion_lead_seconds(min_overflow, normal) is None
    assert exhaustion_lead_seconds(normal, max_overflow) is None
    assert exhaustion_lead_seconds(_make_failing_dt(OSError), normal) is None
    assert exhaustion_lead_seconds(normal, _make_failing_dt(ValueError)) is None
    assert exhaustion_lead_seconds(None, normal) is None
    assert exhaustion_lead_seconds(normal, None) is None

    invalid: Any
    for invalid in ("2026-10-03T12:00:00Z", 12345, date(2026, 10, 3), object()):
        assert exhaustion_lead_seconds(invalid, normal) is None
        assert exhaustion_lead_seconds(normal, invalid) is None


@pytest.mark.parametrize(
    ("seconds", "expected"),
    [
        (3 * 86400, ", 3 days before reset"),
        (30, ", under a minute before reset"),
        (None, ""),
        (0, ""),
        (-0.0, ""),
        (-5, ""),
        (math.nan, ""),
        (math.inf, ""),
        (-math.inf, ""),
        (10**400, ""),
        (True, ""),
        (False, ""),
    ],
)
def test_lead_phrase_guards(seconds: Any, expected: str) -> None:
    assert lead_phrase(seconds) == expected
