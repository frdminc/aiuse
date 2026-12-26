"""Unit tests for runtime guards and input coercion in aiuse.tui.builders."""

from __future__ import annotations

import math
from datetime import timedelta
from types import MappingProxyType
from typing import Any

import pytest

from aiuse.models import (
    AccountUsage,
    BillingKind,
    QuotaWindow,
    Snapshot,
    Urgency,
    UseOrLoseAlert,
    utcnow,
)
from aiuse.report import ACTION_PLAN_WIDTH
from aiuse.tui import builders
from aiuse.tui.builders import alert_headline, build_report_sections


def _snap_with_account() -> Snapshot:
    return Snapshot(
        collected_at=utcnow(),
        accounts=[
            AccountUsage(
                source="codexbar",
                provider="codex",
                billing_kind=BillingKind.SUBSCRIPTION_WINDOW,
                windows=[
                    QuotaWindow(
                        label="Codex weekly quota",
                        used_percent=10,
                        remaining_percent=90,
                        resets_at=utcnow() + timedelta(days=3),
                        window_minutes=10080,
                    )
                ],
            )
        ],
    )


def _burn_alert(**overrides: Any) -> UseOrLoseAlert:
    data: dict[str, Any] = {
        "urgency": Urgency.HIGH,
        "provider": "codex",
        "account": "user@example.com",
        "window_label": "Codex weekly quota",
        "remaining_percent": 90.0,
        "days_until_reset": 3.0,
        "plan": None,
        "message": "burn it",
        "source": "codexbar",
        "score": 80.0,
        "kind": "burn",
    }
    data.update(overrides)
    return UseOrLoseAlert(**data)


def test_generator_alerts_not_exhausted_brief_mode():
    gen = (a for a in [_burn_alert()])
    sections = build_report_sections(_snap_with_account(), gen, full=False)
    header = next(s for s in sections if s.kind == "header")
    assert any("1 alert" in line for line in header.lines)
    capacity = next(s for s in sections if s.title == "Capacity")
    assert any("1 window with unused capacity" in line for line in capacity.lines)
    glance = next(s for s in sections if s.kind == "plan-glance")
    assert glance.lines
    assert any("openai" in line or "Codex" in line for line in glance.lines)


def test_generator_alerts_not_exhausted_full_single_plan():
    gen = (a for a in [_burn_alert()])
    sections = build_report_sections(_snap_with_account(), gen, full=True)
    header = next(s for s in sections if s.kind == "header")
    assert any("1 alert" in line for line in header.lines)
    plan = next(s for s in sections if s.kind == "plan")
    assert any("openai" in line or "Codex" in line for line in plan.lines)


def test_generator_alerts_not_exhausted_full_detailed_and_glance():
    many_alerts = (
        _burn_alert(
            account=f"acct-{idx}@example.com",
            window_label=f"Window {idx}",
            score=float(100 - idx),
        )
        for idx in range(30)
    )
    sections = build_report_sections(_snap_with_account(), many_alerts, full=True)
    header = next(s for s in sections if s.kind == "header")
    assert any("30 alerts" in line for line in header.lines)
    plan = next(s for s in sections if s.kind == "plan")
    assert plan.title == "Action plan (detailed)"
    assert plan.lines
    glance = next(s for s in sections if s.kind == "plan-glance")
    assert glance.lines
    assert any("openai" in line or "Window" in line for line in glance.lines)


@pytest.mark.parametrize(
    "bad_alerts",
    [None, "abc", b"abc", bytearray(b"abc"), memoryview(b"abc"), 42, object()],
)
def test_non_alert_iterables_treated_as_empty(bad_alerts: Any):
    sections = build_report_sections(_snap_with_account(), bad_alerts, full=False)
    header = next(s for s in sections if s.kind == "header")
    assert any("no burn/conserve alerts" in line for line in header.lines)
    assert not any(s.title == "Capacity" for s in sections)


@pytest.mark.parametrize("bad_config", ["bad", 123, ["a"], object()])
def test_non_mapping_config_ignored(bad_config: Any):
    sections = build_report_sections(_snap_with_account(), [_burn_alert()], config=bad_config, full=True)
    assert any(s.kind == "plan" for s in sections)


def test_mapping_proxy_config_and_analysis_accepted(monkeypatch: pytest.MonkeyPatch):
    captured: dict[str, Any] = {}

    def fake_compute_learned_burn_rates(*, current: Snapshot, retention_days: int) -> dict[str, tuple[float, int]]:
        del current
        captured["retention_days"] = retention_days
        return {}

    def fake_render_action_plan(
        alerts: list[UseOrLoseAlert],
        s: Any,
        *,
        width: int,
        waking_hours_per_day: float = 16.0,
    ) -> list[str]:
        del alerts, s
        captured["width"] = width
        captured["waking_hours_per_day"] = waking_hours_per_day
        return ["ok"]

    monkeypatch.setattr(builders, "compute_learned_burn_rates", fake_compute_learned_burn_rates)
    monkeypatch.setattr(builders, "_render_action_plan", fake_render_action_plan)

    cfg = MappingProxyType(
        {
            "analysis": MappingProxyType(
                {
                    "learn_from_history": True,
                    "waking_hours_per_day": "14.5",
                    "snapshot_retention_days": "30",
                }
            )
        }
    )
    build_report_sections(_snap_with_account(), [_burn_alert()], config=cfg, full=True, glance_width=120)
    assert captured == {"retention_days": 30, "width": 120, "waking_hours_per_day": 14.5}


def test_non_mapping_analysis_ignored(monkeypatch: pytest.MonkeyPatch):
    captured: dict[str, Any] = {}

    def fake_render_action_plan(
        alerts: list[UseOrLoseAlert],
        s: Any,
        *,
        width: int,
        waking_hours_per_day: float = 16.0,
    ) -> list[str]:
        del alerts, s, width
        captured["waking_hours_per_day"] = waking_hours_per_day
        return ["ok"]

    monkeypatch.setattr(builders, "_render_action_plan", fake_render_action_plan)
    build_report_sections(_snap_with_account(), [_burn_alert()], config={"analysis": ["bad"]}, full=True)
    assert captured["waking_hours_per_day"] == 16.0


@pytest.mark.parametrize(
    "raw_value",
    [
        "abc",
        "",
        "1e400",
        "nan",
        "inf",
        True,
        False,
        math.nan,
        math.inf,
        -math.inf,
        0,
        0.0,
        -0.0,
        -1,
        25,
        10**400,
        None,
    ],
)
def test_invalid_waking_hours_defaults_to_16(monkeypatch: pytest.MonkeyPatch, raw_value: object):
    captured: dict[str, float] = {}

    def fake_render_action_plan(
        alerts: list[UseOrLoseAlert],
        s: Any,
        *,
        width: int,
        waking_hours_per_day: float = 16.0,
    ) -> list[str]:
        del alerts, s, width
        captured["waking_hours"] = waking_hours_per_day
        return ["ok"]

    monkeypatch.setattr(builders, "_render_action_plan", fake_render_action_plan)
    cfg = {"analysis": {"waking_hours_per_day": raw_value}}
    build_report_sections(_snap_with_account(), [_burn_alert()], config=cfg, full=True)
    assert captured["waking_hours"] == 16.0


@pytest.mark.parametrize("raw_value,expected", [("14.5", 14.5), (" 12 ", 12.0), (24, 24.0)])
def test_valid_waking_hours_accepted(monkeypatch: pytest.MonkeyPatch, raw_value: object, expected: float):
    captured: dict[str, float] = {}

    def fake_render_action_plan(
        alerts: list[UseOrLoseAlert],
        s: Any,
        *,
        width: int,
        waking_hours_per_day: float = 16.0,
    ) -> list[str]:
        del alerts, s, width
        captured["waking_hours"] = waking_hours_per_day
        return ["ok"]

    monkeypatch.setattr(builders, "_render_action_plan", fake_render_action_plan)
    cfg = {"analysis": {"waking_hours_per_day": raw_value}}
    build_report_sections(_snap_with_account(), [_burn_alert()], config=cfg, full=True)
    assert captured["waking_hours"] == expected


@pytest.mark.parametrize(
    "raw_value",
    [True, False, -5, 0, 3651, 10**9, "bad", "", "0", "3651", None, 30.5],
)
def test_invalid_snapshot_retention_days_defaults_to_90(monkeypatch: pytest.MonkeyPatch, raw_value: object):
    captured: dict[str, int] = {}

    def fake_compute_learned_burn_rates(*, current: Snapshot, retention_days: int) -> dict[str, tuple[float, int]]:
        del current
        captured["retention_days"] = retention_days
        return {}

    monkeypatch.setattr(builders, "compute_learned_burn_rates", fake_compute_learned_burn_rates)
    cfg = {"analysis": {"learn_from_history": True, "snapshot_retention_days": raw_value}}
    build_report_sections(_snap_with_account(), [_burn_alert()], config=cfg, full=True)
    assert captured["retention_days"] == 90


@pytest.mark.parametrize("raw_value,expected", [("30", 30), (" 7 ", 7), (1, 1), (3650, 3650)])
def test_valid_snapshot_retention_days_accepted(monkeypatch: pytest.MonkeyPatch, raw_value: object, expected: int):
    captured: dict[str, int] = {}

    def fake_compute_learned_burn_rates(*, current: Snapshot, retention_days: int) -> dict[str, tuple[float, int]]:
        del current
        captured["retention_days"] = retention_days
        return {}

    monkeypatch.setattr(builders, "compute_learned_burn_rates", fake_compute_learned_burn_rates)
    cfg = {"analysis": {"learn_from_history": True, "snapshot_retention_days": raw_value}}
    build_report_sections(_snap_with_account(), [_burn_alert()], config=cfg, full=True)
    assert captured["retention_days"] == expected


@pytest.mark.parametrize("bad_width", [True, False, 0, -5, 1001, "80"])
def test_invalid_glance_width_defaults(monkeypatch: pytest.MonkeyPatch, bad_width: Any):
    captured: dict[str, int] = {}

    def fake_render_brief_action_plan(
        alerts: list[UseOrLoseAlert],
        s: Any,
        *,
        clamp_width: int,
        max_lines: int,
    ) -> list[str]:
        del alerts, s, max_lines
        captured["clamp_width"] = clamp_width
        return ["ok"]

    monkeypatch.setattr(builders, "_render_brief_action_plan", fake_render_brief_action_plan)
    build_report_sections(_snap_with_account(), [_burn_alert()], full=False, glance_width=bad_width)
    assert captured["clamp_width"] == ACTION_PLAN_WIDTH


@pytest.mark.parametrize("good_width", [1, 120, 1000])
def test_valid_glance_width_accepted(monkeypatch: pytest.MonkeyPatch, good_width: int):
    captured: dict[str, int] = {}

    def fake_render_brief_action_plan(
        alerts: list[UseOrLoseAlert],
        s: Any,
        *,
        clamp_width: int,
        max_lines: int,
    ) -> list[str]:
        del alerts, s, max_lines
        captured["clamp_width"] = clamp_width
        return ["ok"]

    monkeypatch.setattr(builders, "_render_brief_action_plan", fake_render_brief_action_plan)
    build_report_sections(_snap_with_account(), [_burn_alert()], full=False, glance_width=good_width)
    assert captured["clamp_width"] == good_width


def test_collector_errors_sanitized():
    snap = _snap_with_account()
    non_str_err: Any = 404
    snap.collector_errors.extend(
        [
            "\x1b[31mboom\nline2\r\t\x07\x7fok\x1b[0m",
            "\n\t\x1b  ",
            non_str_err,
        ]
    )
    sections = build_report_sections(snap, [], full=False)
    errors = next(s for s in sections if s.kind == "errors")
    assert len(errors.lines) == 3

    inners = [line.removeprefix("\x1b[31m").removesuffix("\x1b[0m") for line in errors.lines]
    for inner in inners:
        assert not any(ord(c) < 32 or ord(c) == 127 for c in inner)
    assert inners[0] == "- [31mboom line2 ok [0m"
    assert inners[1] == "- unknown error"
    assert inners[2] == "- unknown error"


@pytest.mark.parametrize(
    "bad_num",
    [math.nan, math.inf, -math.inf, 10**400, True, False, None],
)
def test_alert_headline_invalid_numbers(bad_num: Any):
    line = alert_headline(_burn_alert(remaining_percent=bad_num, days_until_reset=bad_num))
    assert "?% left" in line
    assert "before the next reset (time unknown)" in line
    assert "nan" not in line.lower()
    assert "inf" not in line.lower()


@pytest.mark.parametrize("zero_or_neg", [-0.0, -5.0])
def test_alert_headline_negative_and_negative_zero(zero_or_neg: float):
    line = alert_headline(_burn_alert(remaining_percent=zero_or_neg, days_until_reset=zero_or_neg))
    assert "0% left" in line
    assert "-0%" not in line
    assert "-5%" not in line
    assert "immediately (reset imminent or past)" in line


def test_alert_headline_sanitizes_text_and_handles_invalid_metadata():
    line = alert_headline(
        _burn_alert(
            urgency=["unhashable"],
            provider=123,
            account="alice\n\x1b[31mbob\x07\x7f",
            window_label="weekly\r\n\tquota",
            kind="conserve",
        )
    )
    assert not any(ord(c) < 32 or ord(c) == 127 for c in line)
    assert line.startswith("· unknown · alice [31mbob · weekly quota: 90% left · pace ")

    fallback_line = alert_headline(_burn_alert(provider=None, account=" \n ", window_label=None))
    assert "unknown · default · window: 90% left · use " in fallback_line


def test_alert_headline_prepaid():
    line = alert_headline(
        _burn_alert(
            kind="prepaid",
            urgency=Urgency.INFO,
            provider="openrouter",
            account="team\n1",
            window_label="Credits\x07balance",
            remaining_percent=math.nan,
            days_until_reset=None,
        )
    )
    assert line == "i openrouter · team 1 · Credits balance"
    assert "% left" not in line
