"""Partial-failure and malformed-response handling for the QwenCloud collector."""

from __future__ import annotations

import pytest

from aiuse.collectors.base import CollectorError
from aiuse.collectors.qwencloud import (
    _billing_limit,
    _coding_plan_account,
    _payg_account,
    _token_plan_account,
    _window,
    collect_qwencloud,
)
from aiuse.models import BillingKind


def _summary_payload(
    *,
    coding_plan: object = None,
    token_plan: object = None,
    pay_as_you_go: object = None,
) -> dict:
    return {
        "period": {"from": "2026-08-01", "to": "2026-08-22"},
        "free_tier": [],
        "coding_plan": coding_plan,
        "token_plan": token_plan,
        "pay_as_you_go": pay_as_you_go,
    }


def test_billing_limit_error_drops_only_payg_and_keeps_other_plans(monkeypatch):
    def fake_run_json(argv, **_kwargs):
        if "summary" in argv:
            return _summary_payload(
                coding_plan={
                    "subscribed": True,
                    "plan": "pro",
                    "windows": {
                        "per_5h": {"remaining": 480, "total": 600, "used_pct": 20.0},
                    },
                },
                token_plan={
                    "subscribed": True,
                    "planName": "Token Plan",
                    "totalCredits": 1000,
                    "remainingCredits": 750,
                },
                pay_as_you_go={"total": {"cost": 3.5, "currency": "USD"}},
            )
        raise CollectorError("qwencloud billing limit timed out")

    monkeypatch.setattr("aiuse.collectors.qwencloud.which", lambda _cmd: "/usr/local/bin/qwencloud")
    monkeypatch.setattr("aiuse.collectors.qwencloud.run_json", fake_run_json)

    accounts = collect_qwencloud()
    assert [(a.plan, a.billing_kind) for a in accounts] == [
        ("pro", BillingKind.SUBSCRIPTION_WINDOW),
        ("Token Plan", BillingKind.PREPAID_BALANCE),
    ]
    assert accounts[0].windows[0].used_percent == 20.0
    assert accounts[1].credits_remaining == 750.0


def test_non_dict_summary_payload_raises_collector_error(monkeypatch):
    monkeypatch.setattr("aiuse.collectors.qwencloud.which", lambda _cmd: "/usr/local/bin/qwencloud")
    monkeypatch.setattr("aiuse.collectors.qwencloud.run_json", lambda argv, **_kwargs: ["unexpected"])

    with pytest.raises(CollectorError, match="unexpected JSON shape"):
        collect_qwencloud()


def test_non_auth_summary_error_propagates(monkeypatch):
    def fail(argv, **_kwargs):
        raise CollectorError("qwencloud usage summary exited 1: upstream 503")

    monkeypatch.setattr("aiuse.collectors.qwencloud.which", lambda _cmd: "/usr/local/bin/qwencloud")
    monkeypatch.setattr("aiuse.collectors.qwencloud.run_json", fail)

    with pytest.raises(CollectorError, match="upstream 503"):
        collect_qwencloud()


def test_coding_plan_subscribed_with_no_valid_windows_emits_error_row_alongside_token_plan(monkeypatch):
    def fake_run_json(argv, **_kwargs):
        if "summary" in argv:
            return _summary_payload(
                coding_plan={"subscribed": True, "plan": "lite", "windows": "not-a-dict"},
                token_plan={"subscribed": True, "totalCredits": 500, "remainingCredits": 250},
                pay_as_you_go=None,
            )
        raise AssertionError("billing limit should not be called when pay_as_you_go is not a dict")

    monkeypatch.setattr("aiuse.collectors.qwencloud.which", lambda _cmd: "/usr/local/bin/qwencloud")
    monkeypatch.setattr("aiuse.collectors.qwencloud.run_json", fake_run_json)

    accounts = collect_qwencloud()
    assert len(accounts) == 2
    coding, token = accounts
    assert coding.plan == "lite"
    assert coding.windows == []
    assert coding.error == "Coding plan subscribed but no quota windows returned"
    assert token.plan == "Token Plan"
    assert token.credits_remaining == 250.0


def test_coding_plan_keeps_valid_window_when_sibling_windows_are_malformed():
    account = _coding_plan_account(
        {
            "subscribed": True,
            "windows": {
                "per_5h": "malformed",
                "weekly": {"remaining": 250, "total": 1000, "next_reset_at": "not-a-timestamp"},
                "monthly": {"remaining": 10, "total": 0},
            },
        }
    )
    assert account is not None
    assert account.error is None
    assert account.plan == "Coding Plan"
    assert len(account.windows) == 1
    weekly = account.windows[0]
    assert weekly.label == "qwen weekly"
    assert weekly.window_minutes == 10080
    assert weekly.used_percent == 75.0
    assert weekly.remaining_percent == 25.0
    assert weekly.resets_at is None


def test_window_clamps_percentages_and_drops_unusable_inputs():
    assert _window(None, "qwen 5-hour", 300) is None
    assert _window({"used_pct": "n/a", "remaining": 10}, "qwen 5-hour", 300) is None

    over_remaining = _window({"remaining": 120, "total": 100}, "qwen 5-hour", 300)
    assert over_remaining is not None
    assert over_remaining.used_percent == 0.0
    assert over_remaining.remaining_percent == 100.0

    over_used = _window({"used_pct": 135.0, "total": 100}, "qwen weekly", 10080)
    assert over_used is not None
    assert over_used.used_percent == 135.0
    assert over_used.remaining_percent == 0.0


def test_token_plan_handles_missing_total_and_missing_usage_fields():
    no_total = _token_plan_account({"subscribed": True, "totalCredits": 0, "remainingCredits": 40})
    assert no_total is not None
    assert no_total.billing_kind == BillingKind.PREPAID_BALANCE
    assert no_total.credits_remaining == 40.0
    assert no_total.windows == []

    no_usage = _token_plan_account({"subscribed": True, "totalCredits": 1000})
    assert no_usage is not None
    assert len(no_usage.windows) == 1
    assert no_usage.windows[0].used_percent is None
    assert no_usage.windows[0].remaining_percent is None
    assert no_usage.windows[0].refill_capacity == 1000.0


@pytest.mark.parametrize(
    "payload",
    [
        None,
        ["not-a-dict"],
        {"status": "active", "limitAmount": 0, "currency": "USD"},
        {"status": "active", "limitAmount": -5, "currency": "USD"},
        {"status": "active", "limitAmount": "invalid", "currency": "USD"},
    ],
)
def test_billing_limit_rejects_malformed_or_non_positive_amounts(monkeypatch, payload):
    monkeypatch.setattr("aiuse.collectors.qwencloud.run_json", lambda argv, **_kwargs: payload)
    assert _billing_limit(0.1) is None


def test_billing_limit_defaults_empty_currency_to_usd(monkeypatch):
    monkeypatch.setattr(
        "aiuse.collectors.qwencloud.run_json",
        lambda argv, **_kwargs: {"status": "active", "limitAmount": "12.50", "currency": ""},
    )
    assert _billing_limit(0.1) == (12.5, "USD")


def test_payg_account_skips_missing_cost_and_clamps_overspend_remaining(monkeypatch):
    monkeypatch.setattr(
        "aiuse.collectors.qwencloud.run_json",
        lambda argv, **_kwargs: {"status": "active", "limitAmount": "10.00", "currency": "EUR"},
    )
    assert _payg_account({"total": "not-a-dict"}, timeout=0.1) is None
    assert _payg_account({"total": {"cost": "n/a"}}, timeout=0.1) is None

    overspent = _payg_account({"total": {"cost": 12.5}}, timeout=0.1)
    assert overspent is not None
    assert overspent.usage_credits is not None
    assert overspent.usage_credits.currency == "EUR"
    assert overspent.usage_credits.used == 12.5
    assert overspent.usage_credits.limit == 10.0
    assert overspent.usage_credits.remaining == 0.0
    assert overspent.usage_credits.used_percent == 125.0


def test_collect_returns_payg_alone_when_other_plans_absent_or_malformed(monkeypatch):
    def fake_run_json(argv, **_kwargs):
        if "summary" in argv:
            return _summary_payload(
                coding_plan="bad",
                token_plan={"subscribed": False},
                pay_as_you_go={"total": {"cost": 2.0, "currency": "USD"}},
            )
        return {"status": "active", "limitAmount": "8.00", "currency": "USD"}

    monkeypatch.setattr("aiuse.collectors.qwencloud.which", lambda _cmd: "/usr/local/bin/qwencloud")
    monkeypatch.setattr("aiuse.collectors.qwencloud.run_json", fake_run_json)

    accounts = collect_qwencloud()
    assert len(accounts) == 1
    assert accounts[0].plan == "PAYG"
    assert accounts[0].billing_kind == BillingKind.PAYG_API
    assert accounts[0].usage_credits is not None
    assert accounts[0].usage_credits.used_percent == 25.0
