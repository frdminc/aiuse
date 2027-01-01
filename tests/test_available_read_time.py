"""Stale short-window readings in `aiuse --available` (aiuse-o7n).

2026-12-19: opencode-go/dclark read 47% used 17 minutes into its 5-hour
window (12:59:04Z). A self-check at 13:10Z routed it as +33 above floor from
that cached reading, and the provider answered GoUsageLimitError at about
13:15:44Z. Burst samples taken in between never reached `--available`, and
nothing projected the window's burn to read time.
"""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone

from aiuse import cli
from aiuse.analysis import history
from aiuse.analysis.selfdescribe import (
    available_pools,
    enrich_snapshot,
    project_window,
    unavailable_pools,
    window_depleted,
)
from aiuse.models import AccountUsage, BillingKind, QuotaWindow, Snapshot, parse_dt, utcnow

READ_AT = datetime(2026, 12, 19, 12, 59, 4, tzinfo=timezone.utc)
RESETS = datetime(2026, 12, 19, 17, 41, 44, tzinfo=timezone.utc)


def _five_hour(used: float, *, resets: datetime = RESETS, minutes: int = 300) -> dict:
    return {
        "label": "OpenCode Go 5-hour",
        "used_percent": used,
        "remaining_percent": 100.0 - used,
        "window_minutes": minutes,
        "resets_at": resets.isoformat(),
    }


def _dclark(used: float, read_at: datetime = READ_AT, **kw) -> dict:
    return {
        "provider": "opencode-go",
        "source": "opencode_go",
        "account": "dclark",
        "billing_kind": "subscription_window",
        "collected_at": read_at.isoformat(),
        "windows": [_five_hour(used, **kw)],
    }


# ── project_window ──────────────────────────────────────────────────────────


def test_projection_carries_the_window_average_burn_to_read_time():
    window = _five_hour(47.0)
    project_window(window, read_at=READ_AT, now=READ_AT + timedelta(minutes=11))
    # 47% over 17m20s is 2.71%/min, so 11 more minutes leave about 23%.
    assert window["projected_remaining_percent"] == 23.2
    exhausted = parse_dt(window["projected_exhausted_at"])
    assert exhausted is not None
    assert datetime(2026, 12, 19, 13, 18, tzinfo=timezone.utc) < exhausted < RESETS
    assert not window_depleted(window)


def test_projection_marks_the_window_depleted_once_it_crosses_near_empty():
    window = _five_hour(47.0)
    project_window(window, read_at=READ_AT, now=datetime(2026, 12, 19, 13, 18, tzinfo=timezone.utc))
    assert window["projected_remaining_percent"] < 5
    assert window_depleted(window)


def test_no_projection_for_long_windows_young_readings_early_windows_or_after_reset():
    cases = [
        (_five_hour(47.0, minutes=10080), READ_AT + timedelta(minutes=30)),  # weekly window
        (_five_hour(47.0), READ_AT + timedelta(seconds=60)),  # reading under 2 minutes old
        (_five_hour(47.0, resets=READ_AT + timedelta(minutes=290)), READ_AT + timedelta(minutes=30)),  # 10m in
        (_five_hour(47.0, resets=READ_AT + timedelta(minutes=20)), READ_AT + timedelta(minutes=30)),  # reset
        (_five_hour(0.0), READ_AT + timedelta(minutes=30)),  # idle
    ]
    for window, now in cases:
        project_window(window, read_at=READ_AT, now=now)
        assert "projected_remaining_percent" not in window, window
        assert "projected_exhausted_at" not in window, window


def test_projection_is_recomputed_not_carried_over_from_a_stored_value():
    window = _five_hour(47.0)
    window["projected_remaining_percent"] = 1.0
    project_window(window, read_at=READ_AT, now=READ_AT + timedelta(seconds=30))
    assert "projected_remaining_percent" not in window


def test_projection_normalizes_equivalent_read_and_reset_timezones():
    now = READ_AT + timedelta(minutes=11)
    expected = _five_hour(47.0)
    project_window(expected, read_at=READ_AT, now=now)
    offset = timezone(timedelta(hours=-5))
    for read_at, current, reset in (
        (READ_AT.replace(tzinfo=None), now.replace(tzinfo=None), RESETS.replace(tzinfo=None)),
        (READ_AT.astimezone(offset), now.astimezone(offset), RESETS.astimezone(offset)),
    ):
        window = _five_hour(47.0, resets=reset)
        project_window(window, read_at=read_at, now=current)
        assert window["projected_remaining_percent"] == expected["projected_remaining_percent"]
        assert window["projected_exhausted_at"] == expected["projected_exhausted_at"]


def test_projection_invalid_input_clears_stale_values():
    now = READ_AT + timedelta(minutes=11)
    for field, value in (
        ("remaining_percent", float("nan")),
        ("remaining_percent", True),
        ("remaining_percent", "53"),
        ("remaining_percent", 10**400),
        ("window_minutes", float("inf")),
        ("window_minutes", 10**400),
        ("resets_at", "0001-01-01T00:00:00+01:00"),
    ):
        window = _five_hour(47.0)
        window.update({field: value, "projected_remaining_percent": 5, "projected_exhausted_at": "stale"})
        project_window(window, read_at=READ_AT, now=now)
        assert "projected_remaining_percent" not in window
        assert "projected_exhausted_at" not in window


def test_projection_measurement_precedence_and_fallback():
    now = READ_AT + timedelta(minutes=11)
    expected = _five_hour(47.0)
    project_window(expected, read_at=READ_AT, now=now)
    fallback = _five_hour(47.0)
    del fallback["remaining_percent"]
    contradictory = _five_hour(47.0)
    contradictory["used_percent"] = 99.0
    for window in (fallback, contradictory):
        project_window(window, read_at=READ_AT, now=now)
        assert window["projected_remaining_percent"] == expected["projected_remaining_percent"]
        assert window["projected_exhausted_at"] == expected["projected_exhausted_at"]
    assert "remaining_percent" not in fallback
    assert contradictory["used_percent"] == 99.0
    assert contradictory["remaining_percent"] == 53.0


def test_projection_invalid_used_fallback_clears_stale_output():
    window = _five_hour(47.0)
    del window["remaining_percent"]
    window.update(used_percent=float("inf"), projected_remaining_percent=5, projected_exhausted_at="stale")
    project_window(window, read_at=READ_AT, now=READ_AT + timedelta(minutes=11))
    assert "projected_remaining_percent" not in window
    assert "projected_exhausted_at" not in window


# ── pool entries ────────────────────────────────────────────────────────────


def _enriched(account: dict, now: datetime) -> dict:
    snap = {"collected_at": READ_AT.isoformat(), "accounts": [account]}
    enrich_snapshot(snap, now=now)
    return snap


def test_pool_keeps_measured_headroom_and_adds_the_projection():
    snap = _enriched(_dclark(47.0), READ_AT + timedelta(minutes=11))
    (pool,) = available_pools(snap)
    assert pool["headroom_percent"] == 53.0
    assert pool["projected_headroom_percent"] == 23.2
    assert pool["projected_headroom_above_floor_percent"] == round(23.2 - pool["floor_percent"], 1)
    assert pool["projected_exhausted_at"].startswith("2026-12-19T13:18")


def test_pool_projected_past_near_empty_is_unavailable_until_the_reset():
    now = datetime(2026, 12, 19, 13, 18, tzinfo=timezone.utc)
    snap = _enriched(_dclark(47.0), now)
    assert available_pools(snap) == []
    (item,) = unavailable_pools(snap)
    assert item["reason"] == "projected_empty"
    assert item["binding_window"] == "OpenCode Go 5-hour"
    assert parse_dt(item["available_at"]) == RESETS
    assert snap["accounts"][0]["usable_now"] is False


def test_a_measured_near_empty_window_keeps_reason_near_empty():
    now = READ_AT + timedelta(minutes=30)
    snap = _enriched(_dclark(97.0), now)
    (item,) = unavailable_pools(snap)
    assert item["reason"] == "near_empty"


# ── --available reads burst samples ─────────────────────────────────────────


def _go(used: float, at: datetime) -> AccountUsage:
    return AccountUsage(
        source="opencode_go",
        provider="opencode-go",
        account="dclark",
        collected_at=at,
        billing_kind=BillingKind.SUBSCRIPTION_WINDOW,
        windows=[
            QuotaWindow(
                label="OpenCode Go 5-hour",
                used_percent=used,
                remaining_percent=100.0 - used,
                window_minutes=300,
                resets_at=at + timedelta(hours=4),
            )
        ],
    )


def _available(tmp_path, capsys) -> dict:
    config = tmp_path / "config.toml"
    config.write_text("")
    cli.main(["--available", "--json", "-q", "--config", str(config)])
    return json.loads(capsys.readouterr().out)


def test_available_uses_a_newer_burst_sample_over_latest_json(tmp_path, capsys):
    full_at = utcnow() - timedelta(minutes=10)
    burst_at = full_at + timedelta(minutes=7)
    history.save_snapshot(Snapshot(collected_at=full_at, accounts=[_go(47.0, full_at)]), [])
    history.save_snapshot(
        Snapshot(collected_at=burst_at, accounts=[_go(75.0, burst_at)]), [], partial_providers=["opencode-go"]
    )
    payload = _available(tmp_path, capsys)
    assert payload["source"] == "cache"
    assert payload["burst_overlay"] == ["opencode-go"]
    (pool,) = payload["available"]
    assert pool["headroom_percent"] == 25.0
    assert parse_dt(pool["collected_at"]) == burst_at
    latest = json.loads((history.snapshot_dir() / "latest.json").read_text())
    assert latest["accounts"][0]["windows"][0]["used_percent"] == 47.0, "latest.json is not rewritten"


def test_available_without_burst_samples_reports_an_empty_overlay(tmp_path, capsys):
    full_at = utcnow() - timedelta(minutes=10)
    history.save_snapshot(Snapshot(collected_at=full_at, accounts=[_go(47.0, full_at)]), [])
    payload = _available(tmp_path, capsys)
    assert payload["burst_overlay"] == []
    (pool,) = payload["available"]
    assert pool["headroom_percent"] == 53.0
