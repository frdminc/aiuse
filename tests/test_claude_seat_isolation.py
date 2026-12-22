"""Isolation between two named Claude seats sharing identical window labels."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from aiuse.analysis.selfdescribe import available_pools, enrich_snapshot, unavailable_pools
from aiuse.analysis.suggest import pick_suggestion
from aiuse.analysis.use_or_lose import analyze_use_or_lose
from aiuse.models import AccountUsage, BillingKind, QuotaWindow, Snapshot, parse_dt

NOW = datetime(2026, 7, 25, 12, 0, tzinfo=timezone.utc)
LABEL_5H = "Claude Code 5-hour"
LABEL_WEEKLY = "Claude Code weekly"
LABEL_FABLE = "Claude Code weekly — Claude Fable"


def _window(label: str, remaining: float, reset: datetime, minutes: int) -> dict:
    return {
        "label": label,
        "used_percent": 100.0 - remaining,
        "remaining_percent": remaining,
        "resets_at": reset.isoformat(),
        "window_minutes": minutes,
    }


def _claude_account_dict(name: str, *windows: dict) -> dict:
    return {
        "source": "cswap",
        "provider": "claude",
        "account": name,
        "billing_kind": "subscription_window",
        "collected_at": NOW.isoformat(),
        "windows": list(windows),
    }


def _same_dt(actual: str | None, expected: datetime) -> bool:
    return actual is not None and parse_dt(actual) == expected


@pytest.mark.parametrize("exhausted_first", [True, False])
def test_exhausted_and_healthy_seats_stay_isolated_in_pool_lists(exhausted_first: bool):
    exhausted_reset = NOW + timedelta(days=3)
    healthy_reset = NOW + timedelta(days=5)
    exhausted_seat = _claude_account_dict(
        "primary@example.com",
        _window(LABEL_5H, 90.0, NOW + timedelta(hours=4), 300),
        _window(LABEL_WEEKLY, 0.0, exhausted_reset, 10080),
    )
    healthy_seat = _claude_account_dict(
        "backup@example.com",
        _window(LABEL_5H, 85.0, NOW + timedelta(hours=3), 300),
        _window(LABEL_WEEKLY, 80.0, healthy_reset, 10080),
    )
    ordered = [exhausted_seat, healthy_seat] if exhausted_first else [healthy_seat, exhausted_seat]
    snap = enrich_snapshot({"collected_at": NOW.isoformat(), "accounts": ordered}, now=NOW)

    by_account = {a["account"]: a for a in snap["accounts"]}
    assert by_account["primary@example.com"]["usable_now"] is False
    assert _same_dt(by_account["primary@example.com"]["available_at"], exhausted_reset)
    primary_windows = {w["label"]: w for w in by_account["primary@example.com"]["windows"]}
    assert primary_windows[LABEL_5H]["state"] == "ok"
    assert primary_windows[LABEL_WEEKLY]["state"] == "exhausted"
    assert primary_windows[LABEL_WEEKLY]["headroom_percent"] == 0.0

    assert by_account["backup@example.com"]["usable_now"] is True
    assert by_account["backup@example.com"]["available_at"] is None
    backup_windows = {w["label"]: w for w in by_account["backup@example.com"]["windows"]}
    assert backup_windows[LABEL_5H]["state"] == "ok"
    assert backup_windows[LABEL_WEEKLY]["state"] == "ok"
    assert backup_windows[LABEL_WEEKLY]["headroom_percent"] == 80.0

    (avail,) = available_pools(snap)
    assert avail["provider"] == "claude"
    assert avail["account"] == "backup@example.com"
    assert avail["pool_id"] == "anthropic:subscription"
    assert avail["headroom_percent"] == 80.0

    (unavail,) = unavailable_pools(snap, now=NOW)
    assert unavail["provider"] == "claude"
    assert unavail["account"] == "primary@example.com"
    assert unavail["pool_id"] == "anthropic:subscription"
    assert unavail["reason"] == "exhausted"
    assert unavail["binding_window"] == LABEL_WEEKLY
    assert unavail["headroom_percent"] == 0.0
    assert _same_dt(unavail["available_at"], exhausted_reset)


def test_exhausted_five_hour_on_one_seat_does_not_block_sibling_seat():
    reset_5h = NOW + timedelta(hours=2)
    seat_a = _claude_account_dict(
        "primary@example.com",
        _window(LABEL_5H, 0.0, reset_5h, 300),
        _window(LABEL_WEEKLY, 70.0, NOW + timedelta(days=4), 10080),
    )
    seat_b = _claude_account_dict(
        "backup@example.com",
        _window(LABEL_5H, 90.0, NOW + timedelta(hours=4), 300),
        _window(LABEL_WEEKLY, 80.0, NOW + timedelta(days=4), 10080),
    )
    snap = enrich_snapshot({"collected_at": NOW.isoformat(), "accounts": [seat_a, seat_b]}, now=NOW)

    (avail,) = available_pools(snap)
    assert avail["account"] == "backup@example.com"
    assert avail["headroom_percent"] == 80.0

    (unavail,) = unavailable_pools(snap, now=NOW)
    assert unavail["account"] == "primary@example.com"
    assert unavail["reason"] == "exhausted"
    assert unavail["binding_window"] == LABEL_5H
    assert unavail["headroom_percent"] == 0.0
    assert _same_dt(unavail["available_at"], reset_5h)


def test_analyze_use_or_lose_keeps_alert_and_suggestion_isolated_per_seat(monkeypatch):
    monkeypatch.setattr("aiuse.analysis.use_or_lose.utcnow", lambda: NOW)
    monkeypatch.setattr("aiuse.models.utcnow", lambda: NOW)

    exhausted = AccountUsage(
        source="cswap",
        provider="claude",
        account="primary@example.com",
        billing_kind=BillingKind.SUBSCRIPTION_WINDOW,
        windows=[
            QuotaWindow(
                label=LABEL_5H,
                used_percent=10.0,
                remaining_percent=90.0,
                resets_at=NOW + timedelta(hours=4),
                window_minutes=300,
            ),
            QuotaWindow(
                label=LABEL_WEEKLY,
                used_percent=100.0,
                remaining_percent=0.0,
                resets_at=NOW + timedelta(days=3),
                window_minutes=10080,
            ),
        ],
    )
    healthy = AccountUsage(
        source="cswap",
        provider="claude",
        account="backup@example.com",
        billing_kind=BillingKind.SUBSCRIPTION_WINDOW,
        windows=[
            QuotaWindow(
                label=LABEL_5H,
                used_percent=5.0,
                remaining_percent=95.0,
                resets_at=NOW + timedelta(hours=4),
                window_minutes=300,
            ),
            QuotaWindow(
                label=LABEL_WEEKLY,
                used_percent=5.0,
                remaining_percent=95.0,
                resets_at=NOW + timedelta(days=1),
                window_minutes=10080,
            ),
        ],
    )
    config = {
        "analysis": {
            "scoring_mode": "pace",
            "learn_from_history": False,
            "min_value_at_risk_usd": 0,
            "min_value_fraction": 0,
            "provider_overrides": {"claude": {"shared_allotment": True}},
            "pace": {
                "waste_alert_fraction": 0.3,
                "min_elapsed_fraction": 0.15,
                "conserve_min_lead_hours": 4.0,
            },
        },
        "plans": {"claude": {"monthly_price": 20}},
    }

    alerts = analyze_use_or_lose(Snapshot(collected_at=NOW, accounts=[exhausted, healthy]), config)
    by_account = {a.account: a for a in alerts}
    assert set(by_account) == {"primary@example.com", "backup@example.com"}
    assert by_account["primary@example.com"].kind == "conserve"
    assert by_account["primary@example.com"].window_label == LABEL_WEEKLY
    assert by_account["primary@example.com"].remaining_percent == 0.0

    assert by_account["backup@example.com"].kind == "burn"
    assert by_account["backup@example.com"].window_label == LABEL_WEEKLY
    assert by_account["backup@example.com"].remaining_percent == 95.0
    assert not any(a.window_label == LABEL_5H for a in alerts)

    winner = pick_suggestion(alerts)
    assert winner is not None
    assert winner.account == "backup@example.com"
    assert winner.window_label == LABEL_WEEKLY


def test_model_sublimit_exhaustion_is_isolated_to_its_seat():
    fable_reset = NOW + timedelta(days=2)
    seat_a = _claude_account_dict(
        "primary@example.com",
        _window(LABEL_5H, 90.0, NOW + timedelta(hours=4), 300),
        _window(LABEL_WEEKLY, 60.0, NOW + timedelta(days=5), 10080),
        _window(LABEL_FABLE, 0.0, fable_reset, 10080),
    )
    seat_b = _claude_account_dict(
        "backup@example.com",
        _window(LABEL_5H, 90.0, NOW + timedelta(hours=4), 300),
        _window(LABEL_WEEKLY, 60.0, NOW + timedelta(days=5), 10080),
        _window(LABEL_FABLE, 80.0, NOW + timedelta(days=5), 10080),
    )
    snap = enrich_snapshot({"collected_at": NOW.isoformat(), "accounts": [seat_a, seat_b]}, now=NOW)

    avail = {p["account"]: p for p in available_pools(snap) if p["pool_family"] == "default"}
    assert set(avail) == {"primary@example.com", "backup@example.com"}

    (cap_a,) = avail["primary@example.com"]["model_sublimits"]
    assert cap_a["pool_family"] == "fable"
    assert cap_a["usable_now"] is False
    assert cap_a["reason"] == "cap exhausted"
    assert _same_dt(cap_a["available_at"], fable_reset)
    assert "not usable now" in avail["primary@example.com"]["models_hint"]

    (cap_b,) = avail["backup@example.com"]["model_sublimits"]
    assert cap_b["pool_family"] == "fable"
    assert cap_b["usable_now"] is True
    assert "reason" not in cap_b
    assert cap_b["headroom_percent"] == pytest.approx(40.0)  # min(60, 0.5 * 80)
    assert "not usable now" not in avail["backup@example.com"]["models_hint"]
