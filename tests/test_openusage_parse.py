"""Unit tests for OpenUsage limits.v1 parsing (no live app required)."""

import http.client
import json
import math
import subprocess
from typing import Any

import pytest

from aiuse.collectors import openusage
from aiuse.collectors.base import CollectorError
from aiuse.collectors.openusage import (
    DEFAULT_HTTP_TIMEOUT,
    _card_has_quota_reading,
    _clean_text,
    _fetch_limits,
    _fetch_limits_gated,
    _finite_float,
    _from_provider,
    _gated_providers,
    _http_limits,
    _ratio_percent,
    _safe_parse_dt,
    _safe_timeout,
    _try_open_app,
    collect_openusage_ai,
)
from aiuse.collectors.openusage_sh import collect_openusage_sh
from aiuse.models import BillingKind


def test_openusage_http_rejects_non_http_base_url():
    with pytest.raises(CollectorError, match=r"must use http\(s\)"):
        _http_limits(base_url="file:///etc", timeout=1.0)


def test_openusage_claude_session_weekly():
    acc = _from_provider(
        "claude",
        {
            "displayName": "Claude",
            "plan": "Pro",
            "stale": False,
            "resources": {
                "session": {
                    "kind": "consumption",
                    "unit": "percent",
                    "used": 78,
                    "limit": 100,
                    "remaining": 22,
                    "resetsAt": "2026-07-25T14:10:00Z",
                    "windowSeconds": 18000,
                },
                "weekly": {
                    "kind": "consumption",
                    "unit": "percent",
                    "used": 8,
                    "limit": 100,
                    "remaining": 92,
                    "resetsAt": "2026-07-31T10:00:00Z",
                    "windowSeconds": 604800,
                },
            },
        },
        via="http",
    )
    assert acc.source == "openusage_ai"
    assert acc.provider == "claude"
    assert acc.plan == "Pro"
    assert acc.billing_kind == BillingKind.SUBSCRIPTION_WINDOW
    assert len(acc.windows) == 2
    assert any(w.remaining() == 22.0 for w in acc.windows)
    assert any(w.remaining() == 92.0 for w in acc.windows)


def test_openusage_skips_copilot_chat_completions():
    acc = _from_provider(
        "copilot",
        {
            "displayName": "Copilot",
            "resources": {
                "chat": {
                    "kind": "consumption",
                    "unit": "percent",
                    "used": 10,
                    "remaining": 90,
                    "resetsAt": "2026-08-01T00:00:00Z",
                    "windowSeconds": 2592000,
                },
                "premiumCredits": {
                    "kind": "consumption",
                    "unit": "percent",
                    "used": 5,
                    "remaining": 95,
                    "resetsAt": "2026-08-01T00:00:00Z",
                    "windowSeconds": 2592000,
                },
            },
        },
        via="cli",
    )
    assert all("premium" in w.label.lower() for w in acc.windows)
    assert not any("chat" in w.label.lower() for w in acc.windows)


def test_openusage_balance_resource():
    acc = _from_provider(
        "openrouter",
        {
            "displayName": "OpenRouter",
            "resources": {
                "balance": {"kind": "balance", "unit": "usd", "available": 12.5},
            },
        },
        via="http",
    )
    assert acc.billing_kind == BillingKind.PREPAID_BALANCE
    assert acc.balance_usd == 12.5


def test_openusage_opencode_estimated_resources_get_local_cap_note():
    """OpenUsage marks OpenCode Go windows estimated (same $12/$30/$60 heuristic)."""
    acc = _from_provider(
        "opencode",
        {
            "displayName": "OpenCode",
            "plan": "Go",
            "resources": {
                "session": {
                    "kind": "consumption",
                    "unit": "usd",
                    "limit": 12,
                    "used": 0,
                    "remaining": 12,
                    "utilization": 0,
                    "estimated": True,
                    "resetsAt": "2026-08-01T04:30:00Z",
                    "windowSeconds": 18000,
                },
                "weekly": {
                    "kind": "consumption",
                    "unit": "usd",
                    "limit": 30,
                    "used": 0,
                    "remaining": 30,
                    "utilization": 0,
                    "estimated": True,
                    "resetsAt": "2026-08-03T00:00:00Z",
                    "windowSeconds": 604800,
                },
                "monthly": {
                    "kind": "consumption",
                    "unit": "usd",
                    "limit": 60,
                    "used": 48.3772,
                    "remaining": 11.6228,
                    "utilization": 0.8062866666666667,
                    "estimated": True,
                    "resetsAt": "2026-08-10T23:18:40Z",
                    "windowSeconds": 2678400,
                },
            },
        },
        via="cli",
    )
    assert acc.provider == "opencode"
    assert len(acc.windows) == 3
    monthly = next(w for w in acc.windows if "monthly" in w.label.lower())
    assert monthly.remaining() == pytest.approx(19.371333, rel=1e-3)
    assert any("estimated" in n.casefold() and "fixed $ caps" in n for n in acc.notes)
    assert all(w.raw.get("estimated") is True for w in acc.windows)


def test_openusage_sh_uses_only_explicit_quota_metrics(monkeypatch):
    monkeypatch.setattr("aiuse.collectors.openusage_sh.which", lambda _name: "openusage-sh")
    monkeypatch.setattr(
        "aiuse.collectors.openusage_sh.run_json",
        lambda *_args, **_kwargs: {
            "snapshots": [
                {
                    "provider_id": "codex",
                    "account_id": "codex-cli",
                    "status": "OK",
                    "metrics": {
                        "rate_limit_primary": {"unit": "%", "remaining": 75, "used": 25, "window": "7d"},
                        "cache_hit_ratio": {"unit": "%", "remaining": 99, "used": 1, "window": "all-time"},
                    },
                    "resets": {"rate_limit_primary": "2026-08-01T00:00:00Z"},
                }
            ]
        },
    )
    accounts = collect_openusage_sh()
    assert len(accounts) == 1
    assert accounts[0].source == "openusage_sh"
    assert accounts[0].provider == "codex"
    assert [window.label for window in accounts[0].windows] == ["weekly"]
    assert accounts[0].windows[0].remaining() == 75.0


def test_openusage_sh_deduplicates_identical_windows_and_labels_cursor_metrics(monkeypatch):
    monkeypatch.setattr("aiuse.collectors.openusage_sh.which", lambda _name: "openusage-sh")
    monkeypatch.setattr(
        "aiuse.collectors.openusage_sh.run_json",
        lambda *_args, **_kwargs: {
            "snapshots": [
                {
                    "provider_id": "codex",
                    "account_id": "codex-cli",
                    "status": "OK",
                    "resets": {"rate_limit_primary": "2026-08-01T00:00:00Z"},
                    "metrics": {
                        "rate_limit_primary": {"unit": "%", "window": "7d", "remaining": 50, "used": 50},
                        "plan_percent_used": {"unit": "%", "window": "7d", "remaining": 50, "used": 50},
                    },
                },
                {
                    "provider_id": "cursor",
                    "account_id": "cursor-ide",
                    "status": "OK",
                    "metrics": {
                        "plan_percent_used": {"unit": "%", "window": "billing-cycle", "remaining": 80},
                        "plan_auto_percent_used": {"unit": "%", "window": "billing-cycle", "remaining": 70},
                        "plan_api_percent_used": {"unit": "%", "window": "billing-cycle", "remaining": 60},
                    },
                },
            ]
        },
    )

    accounts = collect_openusage_sh()

    codex, cursor = accounts
    assert [(window.label, window.remaining()) for window in codex.windows] == [("weekly", 50.0)]
    assert [window.label for window in cursor.windows] == [
        "total",
        "auto",
        "third-party",
    ]


class _FakeHTTPResponse:
    def __init__(self, raw: bytes) -> None:
        self._raw = raw

    def __enter__(self) -> "_FakeHTTPResponse":
        return self

    def __exit__(self, *_exc: object) -> None:
        return None

    def read(self) -> bytes:
        return self._raw


def _assert_positive_zero(value: float | None) -> None:
    assert value == 0.0
    assert value is not None
    assert math.copysign(1.0, value) == 1.0


def test_finite_float_and_ratio_percent_guards():
    assert _finite_float(42) == 42.0
    assert _finite_float(" 12.5 ") == 12.5
    _assert_positive_zero(_finite_float(-0.0))
    _assert_positive_zero(_finite_float("-0.0"))
    for bad in (None, True, False, "abc", [], {}, float("nan"), float("inf"), float("-inf"), "inf", 10**400):
        assert _finite_float(bad) is None

    assert _ratio_percent(25, 100) == 25.0
    _assert_positive_zero(_ratio_percent(-0.0, 100))
    _assert_positive_zero(_ratio_percent(-1e-320, 1e10))
    assert _ratio_percent(10, 0) is None
    assert _ratio_percent(10, -5) is None
    assert _ratio_percent(True, 100) is None
    assert _ratio_percent(10, True) is None
    assert _ratio_percent(1e308, 1e-10) is None
    assert _ratio_percent(10**400, 10) is None
    assert _ratio_percent(float("nan"), 10) is None
    assert _ratio_percent(10, float("inf")) is None


def test_safe_timeout_guards():
    assert _safe_timeout(12.5, default=30.0) == 12.5
    assert _safe_timeout(99999.0, default=30.0) == 3600.0
    assert _safe_timeout(500.0, default=30.0, maximum=120.0) == 120.0
    for bad in (None, True, False, 0, 0.0, -5.0, float("nan"), float("inf"), float("-inf"), "bad", 10**400):
        assert _safe_timeout(bad, default=30.0) == 30.0


def test_safe_parse_dt_and_clean_text(monkeypatch):
    assert _safe_parse_dt("2026-07-25T14:10:00Z") is not None
    for bad in (None, 12345, True, {}, [], "not-a-date", "0001-01-01T00:00:00+05:00", "9999-12-31T23:59:59-05:00"):
        assert _safe_parse_dt(bad) is None

    def _boom(_value: Any) -> Any:
        raise OverflowError("date overflow")

    monkeypatch.setattr(openusage, "parse_dt", _boom)
    assert _safe_parse_dt("2026-07-25T14:10:00Z") is None

    assert _clean_text("a\x00\x07\x1b\x1fb\x7fc\x80\x85\x9fd\u2028e\u2029f\ud800\udfffg") == "abcdefg"
    assert _clean_text("  \x00\x1f  ") == ""
    assert _clean_text(123) == ""
    assert _clean_text(None) == ""


@pytest.mark.parametrize(
    ("exc", "expected"),
    [
        (TimeoutError("slow"), "timed out"),
        (http.client.RemoteDisconnected("closed"), "OpenUsage HTTP"),
        (OSError("broken pipe"), "OpenUsage HTTP"),
        (ValueError("bad request"), "OpenUsage HTTP"),
        (OverflowError("timeout overflow"), "OpenUsage HTTP"),
    ],
)
def test_http_limits_wraps_transport_errors(monkeypatch, exc, expected):
    def _raise(_req: Any, timeout: float) -> Any:
        raise exc

    monkeypatch.setattr(openusage.urllib.request, "urlopen", _raise)
    with pytest.raises(CollectorError, match=expected):
        _http_limits(base_url="http://127.0.0.1:6736", timeout=2.0)


def test_http_limits_rejects_malformed_ipv6_url():
    with pytest.raises(CollectorError, match=r"must use http\(s\)"):
        _http_limits(base_url="http://[invalid", timeout=1.0)


def test_http_limits_decodes_invalid_utf8_and_sanitizes_timeout(monkeypatch):
    seen_timeouts: list[float] = []

    def _fake_urlopen(_req: Any, timeout: float) -> _FakeHTTPResponse:
        seen_timeouts.append(timeout)
        return _FakeHTTPResponse(b'{"providers": {"claude": {"displayName": "Cl\xffaude"}}}')

    monkeypatch.setattr(openusage.urllib.request, "urlopen", _fake_urlopen)
    payload = _http_limits(base_url="http://127.0.0.1:6736", timeout=float("nan"))
    assert payload == {"providers": {"claude": {"displayName": "Cl\ufffdaude"}}}

    _http_limits(base_url="http://127.0.0.1:6736", timeout=99999.0)
    assert seen_timeouts == [DEFAULT_HTTP_TIMEOUT, 3600.0]


def test_http_limits_handles_large_int_and_mocked_recursion_error(monkeypatch):
    big_int_body = b'{"x": ' + b"9" * 5000 + b"}"
    monkeypatch.setattr(
        openusage.urllib.request,
        "urlopen",
        lambda _req, timeout: _FakeHTTPResponse(big_int_body),
    )
    with pytest.raises(CollectorError, match="returned non-JSON"):
        _http_limits(base_url="http://127.0.0.1:6736", timeout=2.0)

    monkeypatch.setattr(
        openusage.urllib.request,
        "urlopen",
        lambda _req, timeout: _FakeHTTPResponse(b"{}"),
    )

    def _recurse(_body: str) -> Any:
        raise RecursionError("max depth")

    monkeypatch.setattr(json, "loads", _recurse)
    with pytest.raises(CollectorError, match="returned non-JSON"):
        _http_limits(base_url="http://127.0.0.1:6736", timeout=2.0)


@pytest.mark.parametrize(
    "exc",
    [
        OSError("missing"),
        subprocess.TimeoutExpired(["open"], 15),
        ValueError("bad arg"),
        OverflowError("overflow"),
    ],
)
def test_try_open_app_uses_replace_decoding_and_catches_errors(monkeypatch, exc):
    seen_kwargs: list[dict[str, Any]] = []

    def _fake_run(_argv: list[str], **kwargs: Any) -> Any:
        seen_kwargs.append(kwargs)
        raise exc

    monkeypatch.setattr(openusage.subprocess, "run", _fake_run)
    _try_open_app()
    assert seen_kwargs[0]["encoding"] == "utf-8"
    assert seen_kwargs[0]["errors"] == "replace"


def test_timeout_sanitized_across_fetch_chain(monkeypatch):
    cli_timeouts: list[float] = []
    http_timeouts: list[float] = []

    monkeypatch.setattr(openusage, "app_cli_path", lambda: "/Applications/OpenUsage.app/Contents/Helpers/openusage")

    def _fake_run_json(_argv: list[str], *, timeout: float) -> dict[str, Any]:
        cli_timeouts.append(timeout)
        raise CollectorError("cli down")

    def _fake_http(*, base_url: str, timeout: float) -> dict[str, Any]:
        http_timeouts.append(timeout)
        return {"providers": {"claude": {"resources": {}}}}

    monkeypatch.setattr(openusage, "run_json", _fake_run_json)
    monkeypatch.setattr(openusage, "_http_limits", _fake_http)

    _fetch_limits(timeout=float("inf"), base_url="http://127.0.0.1:6736", force_refresh=False, try_launch_app=False)
    _fetch_limits(timeout=99999.0, base_url="http://127.0.0.1:6736", force_refresh=False, try_launch_app=False)
    _fetch_limits_gated(
        timeout=-1.0,
        base_url="http://127.0.0.1:6736",
        force_refresh=True,
        try_launch_app=False,
        min_intervals={"antigravity": True, "claude": float("nan"), "codex": "bad"},
    )
    collect_openusage_ai(timeout=True, try_launch_app=False)

    assert cli_timeouts == [90.0, 3600.0, 90.0, 90.0]
    assert http_timeouts == [DEFAULT_HTTP_TIMEOUT] * 4


def test_gated_providers_rejects_invalid_seconds():
    raw: dict[str, Any] = {
        "ok": 60,
        "str_ok": "120.5",
        "zero": 0,
        "neg": -10,
        "bool_true": True,
        "bool_false": False,
        "nan": float("nan"),
        "inf": float("inf"),
        "ninf": float("-inf"),
        "huge": 10**400,
        "text": "fast",
        "none": None,
    }
    assert _gated_providers(raw) == {"ok", "str_ok"}


@pytest.mark.parametrize("bad_schema", [123, True, ["limits"], {"v": 1}, None])
def test_collect_openusage_ai_guards_non_str_schema(monkeypatch, bad_schema):
    monkeypatch.setattr(
        openusage,
        "_fetch_limits_gated",
        lambda **_kw: ({"schema": bad_schema, "providers": {"claude": {"resources": {}}}}, "http", None),
    )
    accounts = collect_openusage_ai(try_launch_app=False)
    assert len(accounts) == 1
    assert accounts[0].provider == "claude"


@pytest.mark.parametrize(
    ("raw_errors", "expected_note"),
    [
        ("auth failed", "OpenUsage errors: auth failed"),
        ({"providerId": "claude", "message": "expired"}, "OpenUsage errors: claude: expired"),
        (["a", {"providerId": "codex", "message": "down"}], "OpenUsage errors: a; codex: down"),
        (42, None),
        (True, None),
        ("", None),
        ({}, None),
    ],
)
def test_collect_openusage_ai_hardens_errors_shapes(monkeypatch, raw_errors, expected_note):
    monkeypatch.setattr(
        openusage,
        "_fetch_limits_gated",
        lambda **_kw: ({"providers": {"claude": {"resources": {}}}, "errors": raw_errors}, "http", None),
    )
    accounts = collect_openusage_ai(try_launch_app=False)
    err_notes = [n for n in accounts[0].notes if n.startswith("OpenUsage errors:")]
    if expected_note is None:
        assert err_notes == []
    else:
        assert err_notes == [expected_note]


@pytest.mark.parametrize(
    ("raw_errors", "expected_detail"),
    [
        ("auth failed", "auth failed"),
        ({"providerId": "claude", "message": "expired"}, "claude: expired"),
        (123, "no providers in response"),
        (True, "no providers in response"),
    ],
)
def test_collect_openusage_ai_hardens_errors_with_no_providers(monkeypatch, raw_errors, expected_detail):
    monkeypatch.setattr(
        openusage,
        "_fetch_limits_gated",
        lambda **_kw: ({"providers": {}, "errors": raw_errors}, "http", None),
    )
    with pytest.raises(CollectorError, match=expected_detail):
        collect_openusage_ai(try_launch_app=False)


def test_from_provider_and_card_check_harden_numbers_dates_windows_and_text():
    bad_card = {
        "displayName": "Cl\x00\x7f\x85\u2028\u2029\ud800aude",
        "plan": 123,
        "fetchedAt": "9999-12-31T23:59:59-05:00",
        "resources": {
            "bool_pct": {"kind": "consumption", "unit": "percent", "used": True, "remaining": False},
            "nan_pct": {"kind": "consumption", "unit": "percent", "used": float("nan"), "remaining": float("inf")},
            "huge_int": {"kind": "consumption", "unit": "percent", "used": 10**400},
            "ratio_overflow": {"kind": "consumption", "unit": "usd", "used": 1e308, "limit": 1e-10},
            "bad_balance": {"kind": "balance", "unit": "usd", "available": True},
            "huge_balance": {"kind": "balance", "unit": "usd", "available": 10**400},
        },
    }
    assert _card_has_quota_reading(bad_card) is False

    acc_bad = _from_provider("claude", bad_card, via="http")
    assert acc_bad.plan is None
    assert acc_bad.collected_at is None
    assert acc_bad.windows == []
    assert acc_bad.balance_usd is None

    edge_card = {
        "displayName": "\x00\x1f\x9f",
        "plan": "Pro\x00\x85\u2028\ud800",
        "fetchedAt": 12345,
        "resources": {
            "neg_zero_pct": {
                "kind": "consumption",
                "unit": "percent",
                "used": -0.0,
                "remaining": -0.0,
                "windowSeconds": True,
                "resetsAt": "0001-01-01T00:00:00+05:00",
            },
            "full_pct": {
                "kind": "consumption",
                "unit": "percent",
                "used": 100.0,
                "windowSeconds": float("inf"),
            },
            "huge_window": {
                "kind": "consumption",
                "unit": "percent",
                "used": 10.0,
                "windowSeconds": 10**400,
            },
            "neg_window": {
                "kind": "consumption",
                "unit": "percent",
                "used": 20.0,
                "windowSeconds": -60,
            },
            "zero_window": {
                "kind": "consumption",
                "unit": "percent",
                "used": 30.0,
                "windowSeconds": -0.0,
            },
            "credit_overflow": {
                "kind": "consumption",
                "unit": "usd",
                "limit": 1e308,
                "used": -1e308,
                "resetsAt": 999,
            },
            "neg_zero_balance": {"kind": "balance", "unit": "usd", "available": -0.0},
        },
    }
    assert _card_has_quota_reading(edge_card) is True
    acc_edge = _from_provider("claude", edge_card, via="cli")
    assert acc_edge.plan == "Pro"
    assert acc_edge.collected_at is None
    _assert_positive_zero(acc_edge.balance_usd)
    assert acc_edge.usage_credits is not None
    assert acc_edge.usage_credits.remaining is None
    assert acc_edge.usage_credits.resets_at is None

    by_key = {w.reset_description: w for w in acc_edge.windows}
    w_neg_zero = by_key["OpenUsage resource neg_zero_pct"]
    assert w_neg_zero.label == "claude neg_zero_pct"
    _assert_positive_zero(w_neg_zero.used_percent)
    _assert_positive_zero(w_neg_zero.remaining_percent)
    assert w_neg_zero.window_minutes is None
    assert w_neg_zero.resets_at is None

    w_full = by_key["OpenUsage resource full_pct"]
    _assert_positive_zero(w_full.remaining_percent)
    assert w_full.window_minutes is None

    assert by_key["OpenUsage resource huge_window"].window_minutes is None
    assert by_key["OpenUsage resource neg_window"].window_minutes is None
    assert by_key["OpenUsage resource zero_window"].window_minutes == 0


@pytest.mark.parametrize("bad_plan", [True, {"tier": "pro"}, ["pro"], "\x00\x7f\u2029"])
def test_from_provider_does_not_stringify_non_str_or_empty_plan(bad_plan):
    acc = _from_provider(
        "claude",
        {
            "displayName": "Cl\x00\x7f\x85\u2028\u2029\ud800aude",
            "plan": bad_plan,
            "resources": {
                "session": {"kind": "consumption", "unit": "percent", "used": 25.0},
                "rem_overflow": {"kind": "consumption", "unit": "tokens", "remaining": 1e308, "limit": 1e-10},
                "rem_valid": {"kind": "consumption", "unit": "tokens", "remaining": 25.0, "limit": 100.0},
            },
        },
        via="http",
    )
    assert acc.plan is None
    by_key = {w.reset_description: w for w in acc.windows}
    assert by_key["OpenUsage resource session"].label == "Claude session"
    assert "OpenUsage resource rem_overflow" not in by_key
    assert by_key["OpenUsage resource rem_valid"].remaining_percent == 25.0
    assert by_key["OpenUsage resource rem_valid"].used_percent == 75.0


class _DirtyStr:
    def __init__(self, text: str) -> None:
        self._text = text

    def __str__(self) -> str:
        return self._text


def _assert_clean_text(value: str) -> None:
    assert openusage._CONTROL_CHARS_RE.search(value) is None, f"unsanitized text: {value!r}"


def test_from_provider_sanitizes_provider_unknown_labels_and_units():
    dirty_only = "\x00\x07\x1b\x7f\x85\u2028\u2029\ud800"
    acc = _from_provider(
        dirty_only,
        {
            "displayName": dirty_only,
            "resources": {
                dirty_only: {
                    "kind": "consumption",
                    "unit": "percent",
                    "used": 15.0,
                    "estimated": True,
                },
                "custom\x00\x1b\x7f\u2028\ud800key": {
                    "kind": "consumption",
                    "unit": "percent",
                    "used": 25.0,
                    "estimated": True,
                },
                "credits\x00": {
                    "kind": "consumption",
                    "unit": "percent",
                    "used": 30.0,
                },
                "bal\x00_dirty_unit": {
                    "kind": "balance",
                    "unit": dirty_only,
                    "available": 7.0,
                },
                "bal_embedded_unit": {
                    "kind": "balance",
                    "unit": "tok\x00ens\x1b\u2029\ud800",
                    "available": 9.0,
                },
                "bal_ws_unit": {
                    "kind": "balance",
                    "unit": "   ",
                    "available": 3.0,
                },
            },
        },
        via="http",
    )
    assert acc.provider == "unknown"
    assert acc.credits_remaining is None
    _assert_clean_text(acc.provider)
    for note in acc.notes:
        _assert_clean_text(note)
    for w in acc.windows:
        _assert_clean_text(w.label)
        _assert_clean_text(w.reset_description or "")

    by_desc = {w.reset_description: w for w in acc.windows}
    assert by_desc["OpenUsage resource unknown"].label == "unknown unknown"
    assert by_desc["OpenUsage resource customkey"].label == "unknown customkey"
    assert by_desc["OpenUsage resource credits"].label == "unknown credits"
    assert "bal_dirty_unit: 7 units" in acc.notes
    assert "bal_embedded_unit: 9 tokens" in acc.notes
    assert "bal_ws_unit: 3 units" in acc.notes
    assert any("unknown, customkey" in note for note in acc.notes)

    acc_embedded = _from_provider(
        "cl\x00aude\ud800",
        {"resources": {"session": {"kind": "consumption", "unit": "percent", "used": 10.0}}},
        via="cli",
    )
    assert acc_embedded.provider == "claude"
    assert acc_embedded.windows[0].label == "claude session"


@pytest.mark.parametrize(
    ("raw_errors", "expected_note"),
    [
        (
            [
                "\x00\x1b\u2028\ud800",
                "   ",
                {},
                {"providerId": "\x00\x1b", "message": "\x00\ud800"},
                {"providerId": "\x00\x1b", "message": "err\x00one\ud800"},
                {"providerId": "cl\x00aude\ud800", "message": "\x00\x1b\ud800"},
                {"providerId": "co\x00dex", "message": "do\x07wn\u2029"},
                "str\x00msg\ud800",
            ],
            "OpenUsage errors: ?: errone; claude: unknown; codex: down; strmsg",
        ),
        ([_DirtyStr("fb\x00msg\x1b\ud800")], "OpenUsage errors: fbmsg"),
        (["\x00\x1b\ud800", "   ", {}, {"providerId": "\x00", "message": "\ud800"}], None),
        ("   ", None),
        ("\x00\x07\ud800", None),
    ],
)
def test_collect_openusage_ai_sanitizes_errors_in_notes(monkeypatch, raw_errors, expected_note):
    monkeypatch.setattr(
        openusage,
        "_fetch_limits_gated",
        lambda **_kw: ({"providers": {"claude": {"resources": {}}}, "errors": raw_errors}, "http", None),
    )
    accounts = collect_openusage_ai(try_launch_app=False)
    for note in accounts[0].notes:
        _assert_clean_text(note)
    err_notes = [n for n in accounts[0].notes if n.startswith("OpenUsage errors:")]
    if expected_note is None:
        assert err_notes == []
    else:
        assert err_notes == [expected_note]


@pytest.mark.parametrize(
    ("raw_errors", "expected_detail"),
    [
        (
            [
                "\x00\x1b\ud800",
                {},
                {"providerId": "\x00", "message": "bad\x00\ud800"},
                {"providerId": "cl\x00aude", "message": "\x00\x1b"},
                _DirtyStr("fb\x00err\ud800"),
            ],
            "?: bad; claude: unknown; fberr",
        ),
        (["\x00\x1b\ud800", "   ", {}, {"providerId": "\x00", "message": "\ud800"}], "no providers in response"),
        ("   ", "no providers in response"),
    ],
)
def test_collect_openusage_ai_sanitizes_errors_in_collector_error(monkeypatch, raw_errors, expected_detail):
    monkeypatch.setattr(
        openusage,
        "_fetch_limits_gated",
        lambda **_kw: ({"providers": {}, "errors": raw_errors}, "http", None),
    )
    with pytest.raises(CollectorError) as exc_info:
        collect_openusage_ai(try_launch_app=False)
    msg = str(exc_info.value)
    _assert_clean_text(msg)
    assert msg == f"OpenUsage returned no provider data ({expected_detail})"
