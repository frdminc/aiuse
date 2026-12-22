import math
from datetime import datetime, timezone
from typing import Any

import pytest

from aiuse.analysis.history import window_series_key
from aiuse.analysis.ranking import _Pricing
from aiuse.analysis.selfdescribe import available_pools, enrich_snapshot
from aiuse.collectors import copilot
from aiuse.collectors.base import CollectorError
from aiuse.collectors.runner import _select_and_cross_check
from aiuse.models import AccountUsage, QuotaWindow, Snapshot
from aiuse.report import render_clock_matrix

NOW = datetime(2026, 12, 19, 16, tzinfo=timezone.utc)
RESET = "2027-01-01T00:00:00+00:00"


def _collect(monkeypatch, usage: dict[str, Any], *, sku: str = "free_limited_copilot") -> list[AccountUsage]:
    monkeypatch.setattr(copilot, "which", lambda _: "gh")
    monkeypatch.setattr(copilot, "utcnow", lambda: NOW)

    def run(argv: list[str], *, timeout: float) -> dict[str, Any]:
        assert argv == ["gh", "api", "--hostname", "github.com", "copilot_internal/user"]
        assert timeout == 15
        return {
            "login": "example-user",
            "copilot_plan": "individual",
            "access_type_sku": sku,
            "quota_reset_date_utc": RESET,
            "quota_snapshots": usage,
        }

    monkeypatch.setattr(copilot, "run_json", run)
    return copilot.collect_copilot()


def test_free_chat_and_exhausted_completions_are_separate(monkeypatch):
    (account,) = _collect(
        monkeypatch,
        {
            "chat": {"token_based_billing": True, "entitlement": 200, "percent_remaining": 75},
            "completions": {"entitlement": 2000, "quota_remaining": 0},
            "premium_interactions": {"entitlement": 0, "has_quota": False, "percent_remaining": 0},
        },
    )
    assert account.plan == "Free"
    assert account.collected_at == NOW
    chat, completions = account.windows
    assert (chat.remaining_percent, chat.refill_capacity, chat.refill_capacity_unit) == (75, 200, "credits")
    assert (completions.remaining_percent, completions.refill_capacity) == (0, 2000)
    assert chat.resets_at == completions.resets_at == datetime.fromisoformat(RESET)
    series = {window_series_key("copilot", w.label, w.window_minutes, w.window_id) for w in account.windows}
    assert len(series) == 2

    snapshot = Snapshot(NOW, [account])
    cfg = {"plans": {"copilot": {"monthly_price": 10}}}
    assert (
        _Pricing.from_config(cfg).window_at_risk_usd("copilot", account.account, chat, NOW, reported_plan="Free") == 0
    )
    data = enrich_snapshot(snapshot.to_dict(), now=NOW, config=cfg)
    (reported,) = data["accounts"]
    assert reported["usable_now"] is True
    assert reported["monthly_price"] == 0
    assert reported["windows"][1]["quota_scope"] == "informational"
    (pool,) = available_pools(data)
    assert pool["binding_window"] == "GitHub Copilot Free chat credits"
    assert pool["headroom_percent"] == 75
    assert "0/2000 completions left" in render_clock_matrix([], snapshot=snapshot, width=140)


def test_completion_only_reading_is_visible_without_an_agent_pool(monkeypatch):
    accounts = _collect(
        monkeypatch,
        {
            "chat": {"entitlement": 0, "has_quota": False},
            "completions": {"entitlement": 2000, "remaining": 1500},
        },
    )
    snapshot = Snapshot(NOW, accounts)
    data = enrich_snapshot(snapshot.to_dict(), now=NOW)
    assert data["accounts"][0]["usable_now"] is False
    assert available_pools(data) == []
    assert "1500/2000 completions left" in render_clock_matrix([], snapshot=snapshot, width=140)


def test_free_collector_takes_precedence_over_a_monthly_premium_placeholder(monkeypatch):
    (free,) = _collect(monkeypatch, {"chat": {"entitlement": 50, "remaining": 30}})
    monkeypatch.setattr("aiuse.collectors.runner.utcnow", lambda: NOW)
    other = AccountUsage(
        provider="copilot",
        source="tokscale",
        account=free.account,
        windows=[QuotaWindow("GitHub Copilot premium requests", remaining_percent=0, window_minutes=43200)],
    )
    selected, checks = _select_and_cross_check([free, other], cswap_authoritative=False)
    assert selected == [free]
    assert selected[0].windows[0].label == "GitHub Copilot Free chat messages"
    assert selected[0].windows[0].remaining_percent == 60
    assert not any("differs by" in check.message for check in checks)


@pytest.mark.parametrize("meter", [{"unlimited": True}, {"has_quota": False}, {"entitlement": 0}])
def test_free_without_a_measurable_allowance_stays_quiet(monkeypatch, meter):
    assert _collect(monkeypatch, {"chat": meter, "completions": meter}) == []


def test_paid_plan_keeps_its_existing_sources(monkeypatch):
    assert _collect(monkeypatch, {"premium_interactions": {"percent_remaining": 70}}, sku="paid") == []


@pytest.mark.parametrize(
    "message",
    [
        "To get started with GitHub CLI, please run: gh auth login",
        "To use GitHub CLI in a GitHub Actions workflow, set the GH_TOKEN environment variable.",
    ],
)
def test_missing_or_signed_out_cli_stays_quiet(monkeypatch, message):
    monkeypatch.setattr(copilot, "which", lambda _: None)
    assert copilot.collect_copilot() == []
    monkeypatch.setattr(copilot, "which", lambda _: "gh")

    def unauthenticated(*_args, **_kwargs):
        raise CollectorError(message)

    monkeypatch.setattr(copilot, "run_json", unauthenticated)
    assert copilot.collect_copilot() == []


def _collect_payload(monkeypatch, payload: dict[str, Any], *, timeout: Any = 15.0) -> tuple[list[AccountUsage], float]:
    monkeypatch.setattr(copilot, "which", lambda _: "gh")
    monkeypatch.setattr(copilot, "utcnow", lambda: NOW)
    seen: list[float] = []

    def run(argv: list[str], *, timeout: float) -> dict[str, Any]:
        assert argv == ["gh", "api", "--hostname", "github.com", "copilot_internal/user"]
        seen.append(timeout)
        return payload

    monkeypatch.setattr(copilot, "run_json", run)
    accounts = copilot.collect_copilot(timeout=timeout)
    assert len(seen) == 1
    return accounts, seen[0]


@pytest.mark.parametrize(
    ("raw_timeout", "expected"),
    [
        (None, 15.0),
        ("15", 15.0),
        ([], 15.0),
        ({}, 15.0),
        (True, 15.0),
        (False, 15.0),
        (float("nan"), 15.0),
        (float("inf"), 15.0),
        (float("-inf"), 15.0),
        (0, 15.0),
        (0.0, 15.0),
        (-0.0, 15.0),
        (-5.0, 15.0),
        (10**400, 15.0),
        (-(10**400), 15.0),
        (3600.1, 3600.0),
        (99999.0, 3600.0),
        (30, 30.0),
        (2.5, 2.5),
    ],
)
def test_safe_timeout_sanitizes_values(monkeypatch, raw_timeout, expected):
    assert copilot._safe_timeout(raw_timeout) == expected
    accounts, seen_timeout = _collect_payload(
        monkeypatch,
        {
            "login": "example-user",
            "access_type_sku": "free_limited_copilot",
            "quota_snapshots": {"chat": {"entitlement": 50, "remaining": 30}},
        },
        timeout=raw_timeout,
    )
    assert seen_timeout == expected
    assert len(accounts) == 1


def test_safe_timeout_custom_bounds():
    assert copilot._safe_timeout(-1.0, default=10.0, maximum=20.0) == 10.0
    assert copilot._safe_timeout(15.0, default=10.0, maximum=20.0) == 15.0
    assert copilot._safe_timeout(25.0, default=10.0, maximum=20.0) == 20.0


@pytest.mark.parametrize(
    "bad_value",
    [True, False, None, "42", [], {}, 1 + 2j, float("nan"), float("inf"), float("-inf"), 10**400, -(10**400)],
)
def test_finite_float_rejects_invalid_and_overflow(bad_value):
    assert copilot._finite_float(bad_value) is None


def test_finite_float_normalizes_negative_zero():
    result = copilot._finite_float(-0.0)
    assert result == 0.0
    assert result is not None
    assert math.copysign(1.0, result) == 1.0
    assert copilot._finite_float(42) == 42.0
    assert copilot._finite_float(-3.5) == -3.5


@pytest.mark.parametrize(
    "bad_value",
    [True, False, float("nan"), float("inf"), float("-inf"), 10**400, -(10**400)],
)
def test_invalid_numbers_in_quota_fields(monkeypatch, bad_value):
    # Invalid entitlement drops capacity metadata when percent_remaining is valid,
    # and drops the window when a ratio computation is required.
    (account,) = _collect(monkeypatch, {"chat": {"entitlement": bad_value, "percent_remaining": 40}})
    (window,) = account.windows
    assert window.remaining_percent == 40.0
    assert window.used_percent == 60.0
    assert window.refill_capacity is None
    assert window.refill_capacity_unit is None
    assert _collect(monkeypatch, {"chat": {"entitlement": bad_value, "quota_remaining": 40}}) == []

    # Invalid percent_remaining falls back to quota_remaining or drops the window.
    assert _collect(monkeypatch, {"chat": {"entitlement": 100, "percent_remaining": bad_value}}) == []
    (account,) = _collect(
        monkeypatch,
        {"chat": {"entitlement": 100, "percent_remaining": bad_value, "quota_remaining": 25}},
    )
    assert account.windows[0].remaining_percent == 25.0

    # Invalid quota_remaining falls back to remaining or drops the window.
    assert _collect(monkeypatch, {"chat": {"entitlement": 100, "quota_remaining": bad_value}}) == []
    (account,) = _collect(
        monkeypatch,
        {"chat": {"entitlement": 100, "quota_remaining": bad_value, "remaining": 25}},
    )
    assert account.windows[0].remaining_percent == 25.0

    # Invalid remaining drops the window.
    assert _collect(monkeypatch, {"chat": {"entitlement": 100, "remaining": bad_value}}) == []


def test_negative_zero_normalized_across_fields(monkeypatch):
    assert _collect(monkeypatch, {"chat": {"entitlement": -0.0, "percent_remaining": 40}}) == []

    (pct_zero,) = _collect(monkeypatch, {"chat": {"entitlement": 100, "percent_remaining": -0.0}})
    assert math.copysign(1.0, pct_zero.windows[0].remaining_percent) == 1.0
    assert pct_zero.windows[0].used_percent == 100.0

    (used_zero,) = _collect(monkeypatch, {"chat": {"entitlement": 100, "percent_remaining": 100.0}})
    assert used_zero.windows[0].remaining_percent == 100.0
    assert math.copysign(1.0, used_zero.windows[0].used_percent) == 1.0

    # quota_remaining=-0.0 is valid zero and must not fall through to remaining.
    (quota_zero,) = _collect(monkeypatch, {"chat": {"entitlement": 100, "quota_remaining": -0.0, "remaining": 75}})
    assert math.copysign(1.0, quota_zero.windows[0].remaining_percent) == 1.0
    assert quota_zero.windows[0].used_percent == 100.0

    (rem_zero,) = _collect(monkeypatch, {"chat": {"entitlement": 100, "remaining": -0.0}})
    assert math.copysign(1.0, rem_zero.windows[0].remaining_percent) == 1.0
    assert rem_zero.windows[0].used_percent == 100.0


def test_ratio_percent_overflow_returns_none_not_clamped_100(monkeypatch):
    assert copilot._ratio_percent(1e308, 1e-10) is None
    assert copilot._ratio_percent(-1e308, 1e-10) is None
    assert copilot._ratio_percent(1e308, 1e308) == 100.0
    assert copilot._ratio_percent(True, 100) is None
    assert copilot._ratio_percent(10, False) is None
    assert copilot._ratio_percent(10**400, 10) is None
    assert copilot._ratio_percent(10, 0.0) is None
    assert copilot._ratio_percent(10, -0.0) is None
    assert copilot._ratio_percent(10, -5.0) is None

    neg_zero = copilot._ratio_percent(-0.0, 100.0)
    assert neg_zero is not None and math.copysign(1.0, neg_zero) == 1.0
    underflow = copilot._ratio_percent(-1e-308, 1e308)
    assert underflow is not None and math.copysign(1.0, underflow) == 1.0

    assert _collect(monkeypatch, {"chat": {"entitlement": 1e-10, "quota_remaining": 1e308}}) == []
    assert _collect(monkeypatch, {"chat": {"entitlement": 1e-10, "remaining": 1e308}}) == []
    assert _collect(monkeypatch, {"chat": {"entitlement": 1e-10, "quota_remaining": -1e308}}) == []


@pytest.mark.parametrize(
    "extreme_date",
    [
        "9999-12-31T23:59:59-01:00",
        "0001-01-01T00:00:00+01:00",
        "not-a-date",
        "",
        None,
    ],
)
def test_safe_parse_dt_handles_overflow_and_invalid(monkeypatch, extreme_date):
    assert copilot._safe_parse_dt(extreme_date) is None
    accounts, _ = _collect_payload(
        monkeypatch,
        {
            "login": "example-user",
            "access_type_sku": "free_limited_copilot",
            "quota_reset_date_utc": extreme_date,
            "quota_snapshots": {"chat": {"entitlement": 100, "percent_remaining": 50}},
        },
    )
    assert accounts[0].windows[0].resets_at is None


def test_safe_parse_dt_valid_and_value_error(monkeypatch):
    assert copilot._safe_parse_dt("2027-01-01T00:00:00Z") == datetime(2027, 1, 1, tzinfo=timezone.utc)

    def raise_value_error(_value: str | None) -> datetime | None:
        raise ValueError("boom")

    monkeypatch.setattr(copilot, "parse_dt", raise_value_error)
    assert copilot._safe_parse_dt("2027-01-01T00:00:00Z") is None


def test_text_strips_controls_line_separators_and_surrogates(monkeypatch):
    assert copilot._text(None) is None
    assert copilot._text(123) is None
    assert copilot._text("\x00\x1f\x7f\x80\x9f\u2028\u2029\ud800\udfff  ") is None
    assert copilot._text("  café-🙂\x00\x1f\x7f\x85\x9f\u2028\u2029\ud800\udfff  ") == "café-🙂"

    accounts, _ = _collect_payload(
        monkeypatch,
        {
            "login": " \x00\x07\x1fuser\x7f\x80\x9f\u2028\u2029\ud800-name\udfff\n ",
            "copilot_plan": "\x00\x1fFr\x7f\x85ee\x9f\u2028\u2029\ud800\udfff",
            "access_type_sku": "other",
            "quota_reset_date_utc": "\x002027-01-01T00:00:00+00:00\x7f\u2028\ud800",
            "quota_snapshots": {"chat": {"entitlement": 100, "percent_remaining": 50}},
        },
    )
    assert accounts[0].account == "user-name"
    assert accounts[0].plan == "Free"
    assert accounts[0].windows[0].resets_at == datetime(2027, 1, 1, tzinfo=timezone.utc)
    assert accounts[0].windows[0].raw == {"resets_at": "2027-01-01T00:00:00+00:00"}

    only_controls, _ = _collect_payload(
        monkeypatch,
        {
            "login": "\x00\x1f\x7f\x85\x9f\u2028\u2029\ud800\udfff  ",
            "access_type_sku": "free_limited_copilot",
            "quota_snapshots": {"chat": {"entitlement": 100, "percent_remaining": 50}},
        },
    )
    assert only_controls[0].account is None
