"""aiuse suggest — single winner (issue #2)."""

from __future__ import annotations

import json
import math
from types import MappingProxyType, SimpleNamespace
from typing import Any

import pytest

from aiuse.analysis.suggest import format_suggestion_line, pick_suggestion, suggestion_to_dict
from aiuse.models import Urgency, UseOrLoseAlert


def _burn(score: float, rem: float = 80.0, provider: str = "claude") -> UseOrLoseAlert:
    return UseOrLoseAlert(
        urgency=Urgency.HIGH,
        provider=provider,
        account="a@x.com",
        window_label=f"{provider} weekly",
        remaining_percent=rem,
        days_until_reset=2.0,
        plan=None,
        message=f"burn {provider}",
        source="test",
        score=score,
        kind="burn",
    )


def test_pick_suggestion_prefers_highest_burn_score():
    # Same plan price, window and remaining% (equal dollars at risk): the analyzer score breaks the tie.
    alerts = [
        _burn(40, provider="codex"),
        _burn(90, provider="claude"),
        UseOrLoseAlert(
            urgency=Urgency.HIGH,
            provider="cursor",
            account=None,
            window_label="included",
            remaining_percent=5.0,
            days_until_reset=1.0,
            plan=None,
            message="slow down",
            source="test",
            score=99.0,
            kind="conserve",
        ),
    ]
    winner = pick_suggestion(alerts)
    assert winner is not None
    assert winner.provider == "claude"
    assert winner.score == 90


def _alert(
    provider: str,
    account: str | None,
    label: str,
    remaining: float,
    days: float,
    *,
    kind: str,
    score: float,
    urgency: Urgency = Urgency.HIGH,
    minutes: int | None = None,
) -> UseOrLoseAlert:
    return UseOrLoseAlert(
        urgency=urgency,
        provider=provider,
        account=account,
        window_label=label,
        remaining_percent=remaining,
        days_until_reset=days,
        plan=None,
        message=f"{kind} {label}",
        source="test",
        score=score,
        kind=kind,
        window_minutes=minutes,
    )


def test_a_burn_masked_by_a_conserve_sibling_is_not_suggested():
    # aiuse-57n: a Codex 5h burn next to its own pool's weekly conserve.  The board collapses the
    # pool onto the conserve (the stronger attention), so suggest must not offer the burn it hides.
    burn = _alert("codex", "g@x.com", "5h", 20.0, 0.2, kind="burn", score=80.0, minutes=300)
    conserve = _alert("codex", "g@x.com", "weekly", 30.0, 5.0, kind="conserve", score=90.0, minutes=10080)
    assert pick_suggestion([burn, conserve]) is None
    # The sibling is the cause: alone, the burn is the answer.
    assert pick_suggestion([burn]) is burn


def test_a_burn_survives_a_weaker_sibling_and_a_conserve_in_another_pool():
    burn = _alert("codex", "g@x.com", "5h", 20.0, 0.2, kind="burn", score=80.0, minutes=300)
    # A mid-band sibling carries less attention than the use-band burn: nothing is masked.
    mid = _alert("codex", "g@x.com", "weekly", 70.0, 5.0, kind="burn", score=30.0, urgency=Urgency.NONE, minutes=10080)
    assert pick_suggestion([burn, mid]) is burn
    # A conserve in a different account is a different pool: it does not hide this burn.
    other = _alert("codex", "h@x.com", "weekly", 30.0, 5.0, kind="conserve", score=99.0, minutes=10080)
    assert pick_suggestion([burn, other]) is burn


def test_pick_suggestion_none_when_only_conserve():
    alerts = [
        UseOrLoseAlert(
            urgency=Urgency.MEDIUM,
            provider="claude",
            account=None,
            window_label="5h",
            remaining_percent=2.0,
            days_until_reset=0.1,
            plan=None,
            message="conserve",
            source="test",
            score=80.0,
            kind="conserve",
        )
    ]
    assert pick_suggestion(alerts) is None
    assert suggestion_to_dict(None) is None
    assert "nothing urgent" in format_suggestion_line(None)


def test_format_and_dict_shape():
    alert = _burn(75, rem=91)
    d = suggestion_to_dict(alert)
    assert d is not None
    assert d["kind"] == "burn"
    assert d["score"] == 75
    assert d["remaining_percent"] == 91
    assert "reason" in d
    line = format_suggestion_line(alert)
    assert line.startswith("suggest:")
    assert "91%" in line


def test_pick_suggestion_materializes_generator_once_for_pool_masking():
    burn = _alert("codex", "g@x.com", "5h", 20.0, 0.2, kind="burn", score=80.0, minutes=300)
    conserve = _alert("codex", "g@x.com", "weekly", 30.0, 5.0, kind="conserve", score=90.0, minutes=10080)
    empty = _alert("codex", "g@x.com", "weekly", 0.0, 5.0, kind="conserve", score=10.0, minutes=10080)
    empty_info = _alert(
        "codex", "g@x.com", "weekly", 0.0, 5.0, kind="burn", score=10.0, urgency=Urgency.INFO, minutes=10080
    )
    other = _alert("codex", "h@x.com", "weekly", 30.0, 5.0, kind="conserve", score=99.0, minutes=10080)

    assert pick_suggestion(a for a in [burn, conserve]) is None
    assert pick_suggestion(a for a in [burn, empty]) is None
    assert pick_suggestion(a for a in [burn, empty_info]) is None
    assert pick_suggestion(a for a in [burn, other]) is burn


@pytest.mark.parametrize(
    "bad_alerts",
    [None, "burn", b"burn", bytearray(b"burn"), memoryview(b"burn"), 42],
)
def test_pick_suggestion_rejects_invalid_alerts_container(bad_alerts: Any):
    assert pick_suggestion(bad_alerts) is None


def test_pick_suggestion_ignores_malformed_elements():
    burn = _burn(70.0)
    partial_burn_stub = SimpleNamespace(kind="burn", urgency=Urgency.HIGH)
    partial_conserve_stub = SimpleNamespace(kind="conserve", urgency=Urgency.HIGH)
    missing_remaining_stub = SimpleNamespace(
        kind="burn",
        urgency=Urgency.HIGH,
        provider="claude",
        account="a@x.com",
        window_label="claude weekly",
        days_until_reset=2.0,
        score=99.0,
        window_minutes=None,
        plan=None,
        pace=None,
    )
    missing_sort_stub = SimpleNamespace(
        kind="burn",
        urgency=Urgency.HIGH,
        provider="claude",
        account="a@x.com",
        window_label="claude weekly",
        remaining_percent=80.0,
        days_until_reset=2.0,
    )
    mixed: list[Any] = [
        None,
        object(),
        "bad",
        partial_burn_stub,
        partial_conserve_stub,
        missing_remaining_stub,
        missing_sort_stub,
        burn,
    ]
    assert pick_suggestion(mixed) is burn
    assert pick_suggestion([partial_burn_stub]) is None


@pytest.mark.parametrize("bad_config", ["bad", 123, ["not", "a", "mapping"]])
def test_pick_suggestion_falls_back_on_non_mapping_config(bad_config: Any):
    claude = _burn(50.0, rem=50.0, provider="claude")
    copilot = _burn(50.0, rem=50.0, provider="copilot")
    assert pick_suggestion([claude, copilot], bad_config) is claude


def test_pick_suggestion_accepts_non_dict_mapping_config():
    claude = _burn(50.0, rem=50.0, provider="claude")
    copilot = _burn(50.0, rem=50.0, provider="copilot")
    cfg = MappingProxyType({"plans": {"copilot": {"monthly_price": 500}}})
    assert pick_suggestion([claude, copilot], cfg) is copilot


@pytest.mark.parametrize(
    ("days", "expected"),
    [
        (float("-inf"), "reset time unknown"),
        (float("inf"), "reset time unknown"),
        (float("nan"), "reset time unknown"),
        (10**400, "reset time unknown"),
        (True, "reset time unknown"),
        (-0.0, "within ~1h"),
        (0.0, "within ~1h"),
    ],
)
def test_format_suggestion_line_guards_days_until_reset(days: Any, expected: str):
    alert: Any = _burn(50.0, rem=60.0)
    alert.days_until_reset = days
    line = format_suggestion_line(alert)
    assert expected in line
    assert "nan days" not in line.lower()
    assert "inf days" not in line.lower()


@pytest.mark.parametrize(
    ("bad_num", "expected_usage", "expected_score"),
    [
        (float("-inf"), "?% used / ?% left", "score ?"),
        (float("inf"), "?% used / ?% left", "score ?"),
        (float("nan"), "?% used / ?% left", "score ?"),
        (10**400, "?% used / ?% left", "score ?"),
        (True, "?% used / ?% left", "score ?"),
        (-0.0, "100% used / 0% left", "score 0"),
    ],
)
def test_format_suggestion_line_guards_remaining_and_score(
    bad_num: Any,
    expected_usage: str,
    expected_score: str,
):
    alert: Any = _burn(bad_num, rem=bad_num)
    line = format_suggestion_line(alert)
    assert expected_usage in line
    assert expected_score in line
    assert "-0%" not in line
    assert "score -0" not in line
    assert "nan%" not in line.lower()
    assert "inf%" not in line.lower()


def test_format_suggestion_line_sanitizes_control_chars_to_single_line():
    alert = _burn(50.0, rem=40.0)
    alert.account = "\n\r\t\x1b[31muser\x7f\nname\t"
    alert.window_label = "5h\x1b[0m\r\nwindow\x07label"
    line = format_suggestion_line(alert)
    assert "\n" not in line
    assert "\r" not in line
    assert "\x1b" not in line
    assert "\x7f" not in line
    assert "\x07" not in line
    assert "[31muser name" in line
    assert "5h [0m window label" in line

    blank_alert = _burn(50.0, rem=40.0)
    blank_alert.account = "\r\n\t\x1b"
    blank_alert.window_label = "\x00\x7f  \n"
    blank_line = format_suggestion_line(blank_alert)
    assert "· default · window:" in blank_line


@pytest.mark.parametrize("bad_num", [float("-inf"), float("inf"), float("nan"), 10**400, True])
def test_suggestion_to_dict_is_strict_json_safe_for_non_finite_values(bad_num: Any):
    alert: Any = _burn(bad_num, rem=bad_num)
    alert.days_until_reset = bad_num
    d = suggestion_to_dict(alert)
    assert d is not None
    assert d["remaining_percent"] is None
    assert d["days_until_reset"] is None
    assert d["score"] is None
    json.dumps(d, allow_nan=False)


def test_suggestion_to_dict_normalizes_negative_zero_and_non_enum_urgency():
    alert: Any = _burn(-0.0, rem=-0.0)
    alert.days_until_reset = -0.0
    alert.urgency = "custom"
    d = suggestion_to_dict(alert)
    assert d is not None
    assert d["urgency"] == "custom"
    for field in ("remaining_percent", "days_until_reset", "score"):
        assert d[field] == 0.0
        assert math.copysign(1.0, d[field]) == 1.0
    json.dumps(d, allow_nan=False)
