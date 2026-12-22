"""Unit tests for caut collector parsing (no live CLI required)."""

import math
from typing import Any

import pytest

from aiuse.collectors.base import CollectorError
from aiuse.collectors.caut import (
    _account_from_row,
    _finite_float,
    _from_row,
    _row_has_live_quota,
    _safe_timeout,
    collect_caut,
)
from aiuse.models import BillingKind


def test_caut_claude_windows():
    acc = _from_row(
        {
            "provider": "claude",
            "account": "user@example.com",
            "source": "oauth",
            "usage": {
                "primary": {
                    "usedPercent": 78.0,
                    "windowMinutes": 300,
                    "resetsAt": "2026-07-25T14:10:00Z",
                },
                "secondary": {
                    "usedPercent": 8.0,
                    "windowMinutes": 10080,
                    "resetsAt": "2026-07-31T10:00:00Z",
                },
                "identity": {"accountEmail": "user@example.com"},
            },
        }
    )
    assert acc.source == "caut"
    assert acc.provider == "claude"
    assert acc.account == "user@example.com"
    assert acc.billing_kind == BillingKind.SUBSCRIPTION_WINDOW
    assert len(acc.windows) == 2
    assert acc.windows[0].remaining() == 22.0
    assert acc.windows[1].remaining() == 92.0
    assert _row_has_live_quota(acc)


def test_caut_auth_warning_with_windows_notes_quirk():
    acc = _from_row(
        {
            "provider": "claude",
            "source": "oauth",
            "authWarning": "Auth missing! Run: claude auth login",
            "usage": {
                "primary": {
                    "usedPercent": 10.0,
                    "windowMinutes": 300,
                    "resetsAt": "2026-07-25T14:10:00Z",
                },
            },
        }
    )
    assert any("quirk" in n.lower() or "windows were returned" in n for n in acc.notes)


def test_caut_error_row():
    acc = _from_row({"provider": "gemini", "error": "unsupported source"})
    assert acc.source == "caut"
    assert acc.error == "unsupported source"
    assert not acc.windows
    assert not _row_has_live_quota(acc)


def test_collect_caut_retries_when_identity_only(monkeypatch):
    """One automatic retry when first fetch has no live windows."""
    empty = {
        "schemaVersion": "caut.v1",
        "data": [
            {
                "provider": "claude",
                "source": "oauth",
                "authWarning": "Auth missing! Run: claude auth login",
                "usage": {"primary": None, "secondary": None},
            }
        ],
        "errors": [],
    }
    filled = {
        "schemaVersion": "caut.v1",
        "data": [
            {
                "provider": "claude",
                "source": "oauth",
                "authWarning": "Auth missing! Run: claude auth login",
                "usage": {
                    "primary": {
                        "usedPercent": 50.0,
                        "windowMinutes": 300,
                        "resetsAt": "2026-07-25T14:10:00Z",
                    }
                },
            }
        ],
        "errors": [],
    }
    calls = {"n": 0}

    def fake_run_json(argv, *, timeout=90.0):
        calls["n"] += 1
        return empty if calls["n"] == 1 else filled

    monkeypatch.setattr("aiuse.collectors.caut.which", lambda _c: "/usr/bin/caut")
    monkeypatch.setattr("aiuse.collectors.caut.run_json", fake_run_json)
    accounts = collect_caut()
    assert calls["n"] == 2
    assert len(accounts) == 1
    assert accounts[0].windows[0].remaining() == 50.0


@pytest.mark.parametrize(
    "value",
    [
        True,
        False,
        None,
        "abc",
        "",
        b"12.5",
        [],
        {},
        float("nan"),
        float("inf"),
        float("-inf"),
        "nan",
        "inf",
        "-inf",
        "1e400",
        10**400,
        -(10**400),
    ],
)
def test_finite_float_and_credits_reject_invalid_values(value: Any):
    assert _finite_float(value) is None
    acc = _from_row({"provider": "openrouter", "credits": {"remaining": value}})
    assert acc.credits_remaining is None
    assert acc.balance_usd is None


@pytest.mark.parametrize("value", [-0.0, "-0.0", 0, 0.0])
def test_finite_float_normalizes_negative_zero(value: Any):
    result = _finite_float(value)
    assert result == 0.0
    assert math.copysign(1.0, result) == 1.0
    acc = _from_row({"provider": "openrouter", "credits": {"remaining": value}})
    assert acc.credits_remaining == 0.0
    assert math.copysign(1.0, acc.credits_remaining) == 1.0
    assert acc.balance_usd == 0.0
    assert math.copysign(1.0, acc.balance_usd) == 1.0


def test_finite_float_accepts_finite_numbers():
    assert _finite_float(12) == 12.0
    assert _finite_float("12.5") == 12.5
    acc = _from_row({"provider": "openrouter", "credits": {"remaining": "12.5"}})
    assert acc.credits_remaining == 12.5
    assert acc.balance_usd == 12.5


@pytest.mark.parametrize(
    ("raw_timeout", "expected"),
    [
        (None, 90.0),
        (True, 90.0),
        (False, 90.0),
        (0, 90.0),
        (-0.0, 90.0),
        (-5.0, 90.0),
        (float("nan"), 90.0),
        (float("inf"), 90.0),
        (float("-inf"), 90.0),
        (10**400, 90.0),
        ("bad", 90.0),
        (99999.0, 3600.0),
        (30, 30.0),
    ],
)
def test_safe_timeout_sanitizes_and_caps(raw_timeout: Any, expected: float):
    assert _safe_timeout(raw_timeout) == expected


def test_safe_timeout_respects_custom_bounds():
    assert _safe_timeout(-1, default=15.0, maximum=60.0) == 15.0
    assert _safe_timeout(120.0, default=15.0, maximum=60.0) == 60.0


def test_collect_caut_passes_sanitized_timeout(monkeypatch):
    seen_timeouts: list[float] = []

    def fake_run_json(argv, *, timeout=90.0):
        seen_timeouts.append(timeout)
        return {
            "data": [
                {
                    "provider": "claude",
                    "credits": {"remaining": 5.0},
                }
            ],
            "errors": [],
        }

    monkeypatch.setattr("aiuse.collectors.caut.which", lambda _c: "/usr/bin/caut")
    monkeypatch.setattr("aiuse.collectors.caut.run_json", fake_run_json)

    bad_timeout: Any = float("inf")
    collect_caut(timeout=bad_timeout)
    collect_caut(timeout=99999.0)
    assert seen_timeouts == [90.0, 3600.0]


@pytest.mark.parametrize("providers", [None, 123, True, ["claude"], "", "   ", "  both  "])
def test_collect_caut_non_str_or_default_providers_uses_default(monkeypatch, providers: Any):
    seen_argv: list[list[str]] = []

    def fake_run_json(argv, *, timeout=90.0):
        seen_argv.append(argv)
        return {"data": [{"provider": "claude", "credits": {"remaining": 1.0}}]}

    monkeypatch.setattr("aiuse.collectors.caut.which", lambda _c: "/usr/bin/caut")
    monkeypatch.setattr("aiuse.collectors.caut.run_json", fake_run_json)
    collect_caut(providers=providers)
    assert seen_argv == [["caut", "usage", "--json"]]


def test_collect_caut_strips_valid_providers(monkeypatch):
    seen_argv: list[list[str]] = []

    def fake_run_json(argv, *, timeout=90.0):
        seen_argv.append(argv)
        return {"data": [{"provider": "codex", "credits": {"remaining": 1.0}}]}

    monkeypatch.setattr("aiuse.collectors.caut.which", lambda _c: "/usr/bin/caut")
    monkeypatch.setattr("aiuse.collectors.caut.run_json", fake_run_json)
    collect_caut(providers="  codex  ")
    assert seen_argv == [["caut", "usage", "--json", "--provider", "codex"]]


@pytest.mark.parametrize(
    "providers",
    [
        "-a",
        "--help",
        "  --provider=all",
        "claude\x00",
        "claude\n--evil",
        "claude\r",
        "\tclaude",
        "claude\x1b[31m",
        "claude\x7f",
        "claude\x85",
        "claude\u2028",
        "claude\u2029",
        "claude\ud800",
    ],
)
def test_collect_caut_rejects_unsafe_providers(monkeypatch, providers: str):
    called = False

    def fake_run_json(argv, *, timeout=90.0):
        nonlocal called
        called = True
        return {"data": []}

    monkeypatch.setattr("aiuse.collectors.caut.which", lambda _c: "/usr/bin/caut")
    monkeypatch.setattr("aiuse.collectors.caut.run_json", fake_run_json)
    with pytest.raises(CollectorError):
        collect_caut(providers=providers)
    assert not called


@pytest.mark.parametrize(
    "errors_value", [42, True, False, None, "\x00\x07\u2028", {}, {"message": ""}, {"message": True}]
)
def test_collect_caut_ignores_invalid_or_scalar_errors(monkeypatch, errors_value: Any):
    def fake_run_json(argv, *, timeout=90.0):
        return {"data": [], "errors": errors_value}

    monkeypatch.setattr("aiuse.collectors.caut.which", lambda _c: "/usr/bin/caut")
    monkeypatch.setattr("aiuse.collectors.caut.run_json", fake_run_json)
    assert collect_caut() == []


def test_collect_caut_wraps_string_and_dict_errors(monkeypatch):
    payloads: list[dict[str, Any]] = [
        {"data": [], "errors": "single\x00 failure\u2028\ud800"},
        {"data": [], "errors": {"message": "dict\x1b failure\x85\u2029"}},
        {"data": [], "errors": {"code": "E_FAIL"}},
        {
            "data": [],
            "errors": [
                "first\nerr",
                42,
                True,
                {},
                {"message": "\x00\x1f"},
                {"message": "second\ud800err"},
            ],
        },
    ]
    idx = 0

    def fake_run_json(argv, *, timeout=90.0):
        nonlocal idx
        p = payloads[idx]
        idx += 1
        return p

    monkeypatch.setattr("aiuse.collectors.caut.which", lambda _c: "/usr/bin/caut")
    monkeypatch.setattr("aiuse.collectors.caut.run_json", fake_run_json)

    with pytest.raises(CollectorError, match=r"^caut: single failure$"):
        collect_caut()
    with pytest.raises(CollectorError, match=r"^caut: dict failure$"):
        collect_caut()
    with pytest.raises(CollectorError, match=r"E_FAIL"):
        collect_caut()
    with pytest.raises(CollectorError, match=r"^caut: firsterr; seconderr$"):
        collect_caut()


def test_from_row_sanitizes_text_fields_and_rejects_non_strings():
    dirty_acc = _from_row(
        {
            "provider": "  Clau\x00de\x7f\x85\u2028\u2029\ud800 ",
            "source": "oa\x1buth\x9f\u2028\ud800",
            "account": "user\x00@example.com\n\u2029\ud800",
            "plan": "Pro\x07\x85\u2028\ud800",
            "authWarning": "Auth\x00 missing\u2028\ud800",
            "usage": {
                "primary": {
                    "usedPercent": 10.0,
                    "windowMinutes": 300,
                    "resetsAt": "2026-07-25T14:10:00Z",
                }
            },
        }
    )
    assert dirty_acc.provider == "claude"
    assert dirty_acc.account == "user@example.com"
    assert dirty_acc.plan == "Pro"
    assert dirty_acc.notes[0] == "Live data fetched by caut via oauth."
    assert dirty_acc.notes[1] == "Auth missing"
    assert any("quirk" in n.lower() for n in dirty_acc.notes)

    non_str_acc = _from_row(
        {
            "provider": True,
            "source": {"bad": 1},
            "account": ["not-a-str"],
            "plan": False,
            "authWarning": 123,
            "error": True,
            "usage": {
                "loginMethod": {},
                "identity": {"loginMethod": True, "accountEmail": 99},
                "accountEmail": {},
            },
        }
    )
    assert non_str_acc.provider == "unknown"
    assert non_str_acc.account is None
    assert non_str_acc.plan is None
    assert non_str_acc.error is None
    assert non_str_acc.notes[0] == "Live data fetched by caut via unknown."
    assert not any("123" in n for n in non_str_acc.notes)


def test_from_row_error_sanitization_and_fallbacks():
    err_str = _from_row({"provider": "gemini", "error": "bad\x00\x7f\x90\u2028\u2029\ud800error"})
    assert err_str.error == "baderror"

    err_dict = _from_row({"provider": "gemini", "error": {"message": "boom\x1b\u2028\ud800"}})
    assert err_dict.error == "boom"

    err_non_str = _from_row({"provider": "gemini", "error": {"message": True}})
    assert err_non_str.error is None

    err_ctrl_only = _from_row({"provider": "gemini", "error": "\x00\x1f\u2028\ud800"})
    assert err_ctrl_only.error is None

    err_empty_dict = _from_row({"provider": "gemini", "error": {}})
    assert err_empty_dict.error is None

    err_dict_ctrl_msg = _from_row({"provider": "gemini", "error": {"message": "\x00\u2028"}})
    assert err_dict_ctrl_msg.error is None

    plan_fallback = _from_row(
        {
            "provider": "claude",
            "plan": "max\x00",
            "usage": {
                "loginMethod": True,
                "identity": {"loginMethod": "\x00\u2028"},
            },
        }
    )
    assert plan_fallback.plan == "max"

    assert (
        _account_from_row(
            {
                "account": True,
                "usage": {
                    "identity": {"accountEmail": "\x00\u2028"},
                    "accountEmail": "fallback\x00@example.com\ud800",
                },
            }
        )
        == "fallback@example.com"
    )
    assert _account_from_row({"account": {}, "usage": {"identity": {"accountEmail": []}}}) is None
