import math

import pytest

from aiuse.collectors.qwencloud import (
    _billing_limit,
    _coding_plan_account,
    _finite_float,
    _payg_account,
    _token_plan_account,
    collect_qwencloud,
)
from aiuse.models import BillingKind


def _summary_payload(
    *,
    coding_plan: dict | None = None,
    token_plan: dict | None = None,
    pay_as_you_go: dict | None = None,
) -> dict:
    return {
        "period": {"from": "2026-08-01", "to": "2026-08-22"},
        "free_tier": [],
        "coding_plan": coding_plan or {"subscribed": False},
        "token_plan": token_plan
        or {"subscribed": False, "planName": "Token Plan", "totalCredits": 0, "remainingCredits": 0, "usedPct": 0},
        "pay_as_you_go": pay_as_you_go or {"models": [], "total": {"cost": 0, "currency": "USD"}},
    }


def test_coding_plan_windows_parse():
    account = _coding_plan_account(
        {
            "subscribed": True,
            "plan": "pro",
            "windows": {
                "per_5h": {
                    "remaining": 480,
                    "total": 600,
                    "used_pct": 20.0,
                    "next_reset_at": "2026-08-22T18:00:00.000Z",
                },
                "weekly": {
                    "remaining": 8000,
                    "total": 10000,
                    "used_pct": 20.0,
                    "next_reset_at": "2026-08-25T00:00:00.000Z",
                },
                "monthly": {
                    "remaining": 9000,
                    "total": 12000,
                    "used_pct": 25.0,
                    "next_reset_at": "2026-09-01T00:00:00.000Z",
                },
            },
        }
    )
    assert account is not None
    assert account.provider == "qwencloud"
    assert account.plan == "pro"
    assert account.billing_kind == BillingKind.SUBSCRIPTION_WINDOW
    assert [w.label for w in account.windows] == ["qwen 5-hour", "qwen weekly", "qwen monthly"]
    assert [w.window_minutes for w in account.windows] == [300, 10080, 43800]
    assert account.windows[0].used_percent == 20.0
    assert account.windows[0].refill_capacity == 600.0
    assert account.windows[0].refill_capacity_unit == "credits"
    assert account.windows[0].resets_at is not None
    assert account.windows[0].resets_at.year == 2026


def test_coding_plan_missing_fields_derive_used_from_remaining():
    account = _coding_plan_account(
        {
            "subscribed": True,
            "windows": {"per_5h": {"remaining": 300, "total": 600}},
        }
    )
    assert account is not None
    assert account.windows[0].used_percent == 50.0
    # A window with no usable numbers is dropped rather than crashing.
    assert len(_coding_plan_account({"subscribed": True, "windows": {"per_5h": {}}}).windows) == 0


def test_coding_plan_not_subscribed_is_none():
    assert _coding_plan_account({"subscribed": False}) is None
    assert _coding_plan_account(None) is None


def test_token_plan_credits_parse():
    account = _token_plan_account(
        {"subscribed": True, "planName": "Token Plan Team Edition", "totalCredits": 2500, "remainingCredits": 1500}
    )
    assert account is not None
    assert account.billing_kind == BillingKind.PREPAID_BALANCE
    assert account.credits_remaining == 1500.0
    assert account.windows[0].label == "qwen token plan credits"
    assert account.windows[0].used_percent == 40.0
    assert account.windows[0].refill_capacity == 2500.0


def test_collect_reports_absence_when_nothing_active(monkeypatch):
    monkeypatch.setattr("aiuse.collectors.qwencloud.which", lambda _cmd: "/usr/local/bin/qwencloud")
    monkeypatch.setattr(
        "aiuse.collectors.qwencloud.run_json",
        lambda argv, **_kwargs: _summary_payload(),
    )
    accounts = collect_qwencloud()
    assert len(accounts) == 1
    assert accounts[0].error is not None
    assert "No active QwenCloud" in accounts[0].error


def test_collect_quiet_when_cli_absent(monkeypatch):
    monkeypatch.setattr("aiuse.collectors.qwencloud.which", lambda _cmd: None)
    assert collect_qwencloud() == []


def test_collect_unauthenticated_error_row(monkeypatch):
    from aiuse.collectors.base import CollectorError

    def fail(argv, **_kwargs):
        raise CollectorError("no JSON from qwencloud usage summary: Not authenticated. Run: qwencloud auth login")

    monkeypatch.setattr("aiuse.collectors.qwencloud.which", lambda _cmd: "/usr/local/bin/qwencloud")
    monkeypatch.setattr("aiuse.collectors.qwencloud.run_json", fail)
    accounts = collect_qwencloud()
    assert len(accounts) == 1
    assert "qwencloud auth login" in accounts[0].error


def test_collect_emits_all_three_accounts(monkeypatch):
    def fake_run_json(argv, **_kwargs):
        if "summary" in argv:
            return _summary_payload(
                coding_plan={
                    "subscribed": True,
                    "plan": "lite",
                    "windows": {
                        "per_5h": {"remaining": 560, "total": 700, "used_pct": 20.0},
                        "weekly": {"remaining": 2000, "total": 2500, "used_pct": 20.0},
                    },
                },
                token_plan={"subscribed": True, "planName": "Token Plan", "totalCredits": 100, "remainingCredits": 90},
                pay_as_you_go={"models": [], "total": {"cost": 1.5, "currency": "USD"}},
            )
        assert argv[:3] == ["qwencloud", "billing", "limit"]
        return {"status": "active", "limitAmount": "5.00", "currency": "USD", "alertThreshold": "80"}

    monkeypatch.setattr("aiuse.collectors.qwencloud.which", lambda _cmd: "/usr/local/bin/qwencloud")
    monkeypatch.setattr("aiuse.collectors.qwencloud.run_json", fake_run_json)

    accounts = collect_qwencloud()
    assert [a.plan for a in accounts] == ["lite", "Token Plan", "PAYG"]
    payg = accounts[2]
    assert payg.billing_kind == BillingKind.PAYG_API
    assert payg.usage_credits is not None
    assert payg.usage_credits.used == 1.5
    assert payg.usage_credits.limit == 5.0
    assert payg.usage_credits.used_percent == 30.0


def test_billing_limit_requires_active_status(monkeypatch):
    monkeypatch.setattr(
        "aiuse.collectors.qwencloud.run_json",
        lambda argv, **_kwargs: {"status": "inactive", "limitAmount": "5.00", "currency": "USD"},
    )
    assert _billing_limit(0.1) is None


def test_billing_limit_parse(monkeypatch):
    monkeypatch.setattr(
        "aiuse.collectors.qwencloud.run_json",
        lambda argv, **_kwargs: {"status": "active", "limitAmount": "5.00", "currency": "USD"},
    )
    assert _billing_limit(0.1) == (5.0, "USD")


@pytest.mark.parametrize(
    "bad_value",
    [None, True, False, float("nan"), float("inf"), float("-inf"), "NaN", "inf", "-inf", 10**400, "9" * 5000],
)
def test_finite_float_rejects_invalid_and_non_finite_values(bad_value):
    assert _finite_float(bad_value) is None


def test_finite_float_normalizes_negative_zero():
    for value in (-0.0, "-0.0"):
        result = _finite_float(value)
        assert result == 0.0
        assert math.copysign(1.0, result) == 1.0


@pytest.mark.parametrize("bad_used_pct", [float("nan"), float("inf"), float("-inf"), True, False, -5.0, 10**400])
def test_coding_plan_rejects_bad_used_pct_and_falls_back_or_drops(bad_used_pct):
    account = _coding_plan_account(
        {
            "subscribed": True,
            "windows": {
                "per_5h": {"used_pct": bad_used_pct, "remaining": 300, "total": 600},
                "weekly": {"used_pct": bad_used_pct},
            },
        }
    )
    assert account is not None
    assert [w.label for w in account.windows] == ["qwen 5-hour"]
    assert account.windows[0].used_percent == 50.0
    assert account.windows[0].remaining_percent == 50.0


def test_coding_plan_large_finite_ratio_and_non_finite_total():
    account = _coding_plan_account(
        {
            "subscribed": True,
            "windows": {
                "per_5h": {"remaining": -1e308, "total": 1e308},
                "weekly": {"remaining": 5e307, "total": 1e308},
                "monthly": {"used_pct": 25.0, "total": float("inf")},
            },
        }
    )
    assert account is not None
    by_label = {w.label: w for w in account.windows}
    assert by_label["qwen 5-hour"].used_percent == 200.0
    assert math.isfinite(by_label["qwen 5-hour"].used_percent)
    assert by_label["qwen 5-hour"].remaining_percent == 0.0
    assert by_label["qwen weekly"].used_percent == 50.0
    assert by_label["qwen weekly"].remaining_percent == 50.0
    assert by_label["qwen monthly"].used_percent == 25.0
    assert by_label["qwen monthly"].refill_capacity is None

    dropped = _coding_plan_account({"subscribed": True, "windows": {"per_5h": {"remaining": -1e308, "total": 1.0}}})
    assert dropped is not None
    assert dropped.windows == []


@pytest.mark.parametrize("bad_value", [float("nan"), float("inf"), float("-inf"), 10**400])
def test_token_plan_rejects_non_finite_fields(bad_value):
    account = _token_plan_account(
        {
            "subscribed": True,
            "totalCredits": bad_value,
            "remainingCredits": bad_value,
            "usedPct": bad_value,
        }
    )
    assert account is not None
    assert account.credits_remaining is None
    assert account.windows == []


def test_token_plan_negative_zero_negative_used_pct_and_large_values():
    neg_zero = _token_plan_account({"subscribed": True, "totalCredits": 100, "remainingCredits": -0.0, "usedPct": -0.0})
    assert neg_zero is not None
    assert neg_zero.credits_remaining == 0.0
    assert math.copysign(1.0, neg_zero.credits_remaining) == 1.0
    assert neg_zero.windows[0].used_percent == 0.0
    assert math.copysign(1.0, neg_zero.windows[0].used_percent) == 1.0
    assert neg_zero.windows[0].remaining_percent == 100.0

    neg_pct = _token_plan_account({"subscribed": True, "totalCredits": 100, "remainingCredits": 40, "usedPct": -10.0})
    assert neg_pct is not None
    assert neg_pct.windows[0].used_percent == 60.0
    assert neg_pct.windows[0].remaining_percent == 40.0

    neg_pct_no_rem = _token_plan_account({"subscribed": True, "totalCredits": 100, "usedPct": -10.0})
    assert neg_pct_no_rem is not None
    assert neg_pct_no_rem.windows[0].used_percent is None
    assert neg_pct_no_rem.windows[0].remaining_percent is None

    large = _token_plan_account({"subscribed": True, "totalCredits": 1e308, "remainingCredits": -1e308})
    assert large is not None
    assert large.windows[0].used_percent == 200.0
    assert math.isfinite(large.windows[0].used_percent)
    assert large.windows[0].remaining_percent == 0.0


@pytest.mark.parametrize("bad_amount", [float("nan"), float("inf"), float("-inf"), 10**400, "9" * 5000, True, False])
def test_billing_limit_rejects_non_finite_and_bool(monkeypatch, bad_amount):
    monkeypatch.setattr(
        "aiuse.collectors.qwencloud.run_json",
        lambda argv, **_kwargs: {"status": "active", "limitAmount": bad_amount, "currency": "USD"},
    )
    assert _billing_limit(0.1) is None


@pytest.mark.parametrize("bad_cost", [float("nan"), float("inf"), float("-inf"), 10**400, -0.01, True, False])
def test_payg_account_rejects_bad_cost(monkeypatch, bad_cost):
    monkeypatch.setattr(
        "aiuse.collectors.qwencloud.run_json",
        lambda argv, **_kwargs: {"status": "active", "limitAmount": "10.00", "currency": "USD"},
    )
    assert _payg_account({"total": {"cost": bad_cost}}, timeout=0.1) is None


def test_payg_account_ratio_overflow_and_large_finite_values(monkeypatch):
    monkeypatch.setattr(
        "aiuse.collectors.qwencloud.run_json",
        lambda argv, **_kwargs: {"status": "active", "limitAmount": 1e307, "currency": "USD"},
    )
    equal_large = _payg_account({"total": {"cost": 1e307}}, timeout=0.1)
    assert equal_large is not None
    assert equal_large.usage_credits is not None
    assert equal_large.usage_credits.used_percent == 100.0
    assert equal_large.usage_credits.remaining == 0.0
    assert math.copysign(1.0, equal_large.usage_credits.remaining) == 1.0

    monkeypatch.setattr(
        "aiuse.collectors.qwencloud.run_json",
        lambda argv, **_kwargs: {"status": "active", "limitAmount": 1e-10, "currency": "USD"},
    )
    overflowed = _payg_account({"total": {"cost": 1e308}}, timeout=0.1)
    assert overflowed is not None
    assert overflowed.usage_credits is not None
    assert overflowed.usage_credits.used_percent is None
    assert overflowed.usage_credits.remaining == 0.0

    monkeypatch.setattr(
        "aiuse.collectors.qwencloud.run_json",
        lambda argv, **_kwargs: {"status": "active", "limitAmount": 10.0, "currency": "USD"},
    )
    overage = _payg_account({"total": {"cost": 15.0}}, timeout=0.1)
    assert overage is not None
    assert overage.usage_credits is not None
    assert overage.usage_credits.used_percent == 150.0
    assert overage.usage_credits.remaining == 0.0
