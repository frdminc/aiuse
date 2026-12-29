"""Unit tests for numeric coercion helpers in aiuse.models."""

from __future__ import annotations

import math
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from aiuse.collectors import codexbar
from aiuse.models import coerce_float, coerce_int


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        (0, 0.0),
        (1, 1.0),
        (-7, -7.0),
        (3.5, 3.5),
        (-2.25, -2.25),
        ("0", 0.0),
        ("42", 42.0),
        ("-12.5", -12.5),
        ("  1.25  ", 1.25),
    ],
)
def test_coerce_float_valid_values(value: Any, expected: float) -> None:
    result = coerce_float(value)
    assert result == expected
    assert type(result) is float


@pytest.mark.parametrize("value", [0.0, -0.0, "0.0", "-0.0", "-0", "-1e-400"])
def test_coerce_float_normalizes_negative_zero(value: Any) -> None:
    result = coerce_float(value)
    assert result == 0.0
    assert result is not None
    assert math.copysign(1.0, result) == 1.0


@pytest.mark.parametrize(
    "value",
    [
        None,
        True,
        False,
        float("nan"),
        float("inf"),
        float("-inf"),
        "nan",
        "NaN",
        "inf",
        "-inf",
        "Infinity",
        "-Infinity",
        10**400,
        -(10**400),
        "1e400",
        "-1e400",
        "abc",
        "",
        "   ",
        [],
        {},
        object(),
    ],
)
def test_coerce_float_rejects_invalid_and_non_finite_values(value: Any) -> None:
    assert coerce_float(value) is None


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        (0, 0),
        (1, 1),
        (-7, -7),
        (0.0, 0),
        (-0.0, 0),
        (3.9, 3),
        (-2.9, -2),
        ("0", 0),
        ("-0.0", 0),
        ("42", 42),
        ("42.7", 42),
        ("-12.5", -12),
    ],
)
def test_coerce_int_valid_values(value: Any, expected: int) -> None:
    result = coerce_int(value)
    assert result == expected
    assert type(result) is int


def test_coerce_int_preserves_huge_exact_int() -> None:
    huge = 10**400
    assert coerce_int(huge) == huge
    assert coerce_int(-huge) == -huge
    # Precision beyond IEEE-754 float64 mantissa must stay exact too.
    precise = 2**60 + 1
    assert coerce_int(precise) == precise


@pytest.mark.parametrize(
    "value",
    [
        None,
        True,
        False,
        float("nan"),
        float("inf"),
        float("-inf"),
        "nan",
        "inf",
        "-Infinity",
        "1e400",
        "-1e400",
        "abc",
        "",
        "   ",
        [],
        {},
        object(),
    ],
)
def test_coerce_int_rejects_invalid_and_non_finite_values(value: Any) -> None:
    assert coerce_int(value) is None


@pytest.mark.parametrize("minutes", [10**400, 10**308, 10**307])
def test_without_placeholder_reset_handles_huge_window_minutes(minutes: int) -> None:
    updated_at = datetime(2026, 11, 21, 12, 0, tzinfo=UTC)
    resets_at = (updated_at + timedelta(minutes=300)).isoformat()
    block = {
        "usedPercent": 0.0,
        "windowMinutes": minutes,
        "resetsAt": resets_at,
    }

    result = codexbar._without_placeholder_reset(block, updated_at)

    assert result == block
    assert result["resetsAt"] == resets_at


def test_without_placeholder_reset_drops_placeholder_timestamp() -> None:
    updated_at = datetime(2026, 11, 21, 12, 0, tzinfo=UTC)
    block = {
        "usedPercent": 0.0,
        "windowMinutes": 300,
        "resetsAt": (updated_at + timedelta(minutes=300)).isoformat(),
    }

    result = codexbar._without_placeholder_reset(block, updated_at)

    assert result == {"usedPercent": 0.0, "windowMinutes": 300}
