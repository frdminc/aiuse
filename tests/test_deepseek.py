"""Issue #16: a second, native DeepSeek prepaid-balance source."""

from __future__ import annotations

import math
import subprocess
from types import SimpleNamespace

import pytest
import requests

from aiuse.collectors import deepseek as deepseek_mod
from aiuse.collectors.base import CollectorError
from aiuse.collectors.deepseek import _SECRETSPEC_TIMEOUT, _finite_float, _resolve_key, collect_deepseek
from aiuse.collectors.runner import _consolidate_accounts
from aiuse.config import SINGLE_PROVIDER_COLLECTORS, validate_config
from aiuse.models import AccountUsage, BillingKind

KEY_ENV = {"AIUSE_DEEPSEEK_API_KEY": "sk-deepseek-example"}


class FakeResponse:
    def __init__(self, payload, status_code=200):
        self._payload = payload
        self.status_code = status_code

    def json(self):
        if isinstance(self._payload, Exception):
            raise self._payload
        return self._payload

    def raise_for_status(self):
        if self.status_code >= 400:
            raise requests.HTTPError(response=self)


def _serve(monkeypatch, payload, status_code=200):
    calls: list[tuple[str, dict, float]] = []

    def fake_get(url, timeout, headers):
        calls.append((url, headers, timeout))
        return FakeResponse(payload, status_code)

    monkeypatch.setattr(requests, "get", fake_get)
    return calls


def test_quiet_until_a_key_is_supplied(monkeypatch):
    monkeypatch.setattr(requests, "get", lambda *a, **k: pytest.fail("no request without a key"))
    assert collect_deepseek(environ={}) == []


def test_usd_balance_is_a_prepaid_account(monkeypatch):
    calls = _serve(
        monkeypatch,
        {
            "is_available": True,
            "balance_infos": [
                {
                    "currency": "USD",
                    "total_balance": "110.00",
                    "granted_balance": "10.00",
                    "topped_up_balance": "100.00",
                }
            ],
        },
    )
    [account] = collect_deepseek(timeout=12, environ=KEY_ENV)
    assert calls == [
        (
            "https://api.deepseek.com/user/balance",
            {
                "Authorization": "Bearer sk-deepseek-example",
                "Accept": "application/json",
                "User-Agent": "aiuse DeepSeek collector",
            },
            12,
        )
    ]
    assert (account.source, account.provider) == ("deepseek", "deepseek")
    assert account.billing_kind == BillingKind.PREPAID_BALANCE
    assert account.balance_usd == 110.0
    assert account.credits_remaining is None
    assert "DeepSeek balance: 110.00 USD total, 100.00 topped up, 10.00 granted." in account.notes
    assert "sk-deepseek-example" not in str(account)


def test_cny_balance_is_not_converted_to_usd(monkeypatch):
    _serve(
        monkeypatch,
        {"is_available": False, "balance_infos": [{"currency": "CNY", "total_balance": "0.50"}]},
    )
    [account] = collect_deepseek(environ=KEY_ENV)
    assert account.balance_usd is None
    assert account.credits_remaining == 0.5
    assert any("0.50 CNY total" in note for note in account.notes)
    assert any("is_available: false" in note for note in account.notes)


def test_rejected_key_is_an_error_row(monkeypatch):
    _serve(monkeypatch, {"error": "unauthorized"}, status_code=401)
    [account] = collect_deepseek(environ=KEY_ENV)
    assert account.error is not None and "HTTP 401" in account.error
    assert "sk-deepseek-example" not in account.error


@pytest.mark.parametrize(
    ("payload", "status", "message"),
    [
        ({}, 200, "missing 'balance_infos'"),
        ({"balance_infos": [{"currency": "USD", "total_balance": "n/a"}]}, 200, "no numeric total_balance"),
        (ValueError("bad json"), 200, "invalid JSON"),
        ({}, 500, "HTTP 500"),
    ],
)
def test_bad_answers_raise(monkeypatch, payload, status, message):
    _serve(monkeypatch, payload, status_code=status)
    with pytest.raises(CollectorError, match=message):
        collect_deepseek(environ=KEY_ENV)


def test_registered_as_a_single_provider_collector():
    assert SINGLE_PROVIDER_COLLECTORS["deepseek"] == "deepseek"
    assert not [i for i in validate_config({"collectors": {"deepseek": {"enabled": False}}}) if "deepseek" in i]


def test_native_source_is_selected_over_codexbar():
    rows = [
        AccountUsage(source="codexbar", provider="deepseek", billing_kind=BillingKind.PREPAID_BALANCE, balance_usd=9.0),
        AccountUsage(source="deepseek", provider="deepseek", billing_kind=BillingKind.PREPAID_BALANCE, balance_usd=9.0),
    ]
    selected = _consolidate_accounts(rows, cswap_authoritative=True)
    assert [a.source for a in selected] == ["deepseek"]


@pytest.mark.parametrize(
    "value",
    [
        None,
        True,
        False,
        "NaN",
        "inf",
        "-inf",
        float("nan"),
        float("inf"),
        float("-inf"),
        10**400,
        "9" * 5000,
        "n/a",
    ],
)
def test_finite_float_rejects_invalid_and_non_finite_values(value):
    assert _finite_float(value) is None


@pytest.mark.parametrize("value", [-0.0, "-0.0", "-0.00", 0, 0.0])
def test_finite_float_normalizes_negative_zero(value):
    result = _finite_float(value)
    assert result == 0.0
    assert math.copysign(1.0, result) == 1.0


def test_recursion_error_from_json_raises_invalid_json(monkeypatch):
    _serve(monkeypatch, RecursionError("maximum recursion depth exceeded"))
    with pytest.raises(CollectorError, match="invalid JSON"):
        collect_deepseek(environ=KEY_ENV)


def test_requests_json_decode_error_raises_invalid_json(monkeypatch):
    _serve(monkeypatch, requests.exceptions.JSONDecodeError("bad json", "", 0))
    with pytest.raises(CollectorError, match="invalid JSON"):
        collect_deepseek(environ=KEY_ENV)


@pytest.mark.parametrize(
    "bad_total",
    ["NaN", "inf", "-inf", float("nan"), float("inf"), 10**400, True, False],
)
def test_non_finite_sole_total_balance_raises(monkeypatch, bad_total):
    _serve(monkeypatch, {"balance_infos": [{"currency": "USD", "total_balance": bad_total}]})
    with pytest.raises(CollectorError, match="no numeric total_balance"):
        collect_deepseek(environ=KEY_ENV)


def test_non_finite_total_balance_skips_invalid_entry_and_keeps_sibling(monkeypatch):
    _serve(
        monkeypatch,
        {
            "balance_infos": [
                {"currency": "USD", "total_balance": "NaN"},
                {"currency": "CNY", "total_balance": "12.50"},
                {"currency": "USD", "total_balance": 10**400},
            ]
        },
    )
    [account] = collect_deepseek(environ=KEY_ENV)
    assert account.balance_usd is None
    assert account.credits_remaining == 12.5
    assert any("12.50 CNY total" in note for note in account.notes)
    assert not any("USD" in note for note in account.notes)


@pytest.mark.parametrize("bad_detail", ["NaN", "inf", "-inf", float("nan"), float("inf"), 10**400, True])
def test_non_finite_granted_and_topped_up_balances_omitted_from_notes(monkeypatch, bad_detail):
    _serve(
        monkeypatch,
        {
            "balance_infos": [
                {
                    "currency": "USD",
                    "total_balance": "10.00",
                    "granted_balance": bad_detail,
                    "topped_up_balance": bad_detail,
                }
            ]
        },
    )
    [account] = collect_deepseek(environ=KEY_ENV)
    assert account.balance_usd == 10.0
    assert "DeepSeek balance: 10.00 USD total." in account.notes
    assert not any("granted" in note or "topped up" in note for note in account.notes)


@pytest.mark.parametrize(("currency", "field"), [("USD", "balance_usd"), ("CNY", "credits_remaining")])
def test_negative_zero_balance_normalized_to_positive_zero(monkeypatch, currency, field):
    _serve(
        monkeypatch,
        {
            "balance_infos": [
                {
                    "currency": currency,
                    "total_balance": -0.0,
                    "granted_balance": "-0.0",
                    "topped_up_balance": "-0.00",
                }
            ]
        },
    )
    [account] = collect_deepseek(environ=KEY_ENV)
    value = getattr(account, field)
    assert value == 0.0
    assert math.copysign(1.0, value) == 1.0
    assert all("-0.00" not in note for note in account.notes)
    assert f"DeepSeek balance: 0.00 {currency} total, 0.00 topped up, 0.00 granted." in account.notes


@pytest.mark.parametrize(("currency", "field"), [("USD", "balance_usd"), ("CNY", "credits_remaining")])
def test_negative_finite_balance_clamps_to_zero(monkeypatch, currency, field):
    _serve(monkeypatch, {"balance_infos": [{"currency": currency, "total_balance": "-5.25"}]})
    [account] = collect_deepseek(environ=KEY_ENV)
    value = getattr(account, field)
    assert value == 0.0
    assert math.copysign(1.0, value) == 1.0


@pytest.mark.parametrize(
    ("raw_timeout", "expected"),
    [
        (float("nan"), _SECRETSPEC_TIMEOUT),
        (float("inf"), _SECRETSPEC_TIMEOUT),
        (float("-inf"), _SECRETSPEC_TIMEOUT),
        (-1, _SECRETSPEC_TIMEOUT),
        (0, _SECRETSPEC_TIMEOUT),
        (True, _SECRETSPEC_TIMEOUT),
        (False, _SECRETSPEC_TIMEOUT),
        (10**400, _SECRETSPEC_TIMEOUT),
        ("invalid", _SECRETSPEC_TIMEOUT),
        (0.01, 0.1),
        (2.5, 2.5),
        (45.0, _SECRETSPEC_TIMEOUT),
    ],
)
def test_resolve_key_sanitizes_timeout(monkeypatch, raw_timeout, expected):
    seen_timeouts: list[float] = []
    monkeypatch.setattr(deepseek_mod.shutil, "which", lambda _cmd: "secretspec")
    monkeypatch.setattr(deepseek_mod, "resolve_manifest_path", lambda _env: "secretspec.toml")

    def fake_run(*_args, **kwargs):
        seen_timeouts.append(kwargs["timeout"])
        return SimpleNamespace(returncode=0, stdout="resolved-test-value\n")

    monkeypatch.setattr(subprocess, "run", fake_run)
    assert _resolve_key({}, raw_timeout, allow_secretspec=True) == "resolved-test-value"
    assert seen_timeouts == [expected]
