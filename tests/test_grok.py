import json
import math
from datetime import datetime, timedelta, timezone

import pytest

from aiuse.collectors.base import CollectorError
from aiuse.collectors.grok import (
    _fetch_billing,
    _finite_float,
    _plan_window,
    _prepaid_balance_usd,
    _product_usage_note,
    _read_auth,
    _refresh_oidc_token,
    collect_grok,
)
from aiuse.collectors.runner import _merge_grok_extra_credits
from aiuse.models import AccountUsage, BillingKind, QuotaWindow, UsageCredits

_WEEKLY_PERIOD = {
    "type": "USAGE_PERIOD_TYPE_WEEKLY",
    "start": "2026-09-24T06:41:20+00:00",
    "end": "2026-10-01T06:41:20+00:00",
}


def _billing_payload(config: dict) -> dict:
    return {"config": config}


def test_prepaid_balance_usd_from_cents():
    assert _prepaid_balance_usd({"val": 1893}) == 18.93
    assert _prepaid_balance_usd({"val": 0}) == 0.0
    assert _prepaid_balance_usd({}) is None
    assert _prepaid_balance_usd(None) is None


def test_collect_grok_returns_quiet_without_auth(monkeypatch):
    monkeypatch.setattr("aiuse.collectors.grok._read_bearer_token", lambda: None)
    assert collect_grok() == []


def test_collect_grok_returns_extra_usage_credits(monkeypatch):
    monkeypatch.setattr("aiuse.collectors.grok._read_bearer_token", lambda: "token")
    monkeypatch.setattr("aiuse.collectors.grok._email_from_auth", lambda: "user@example.com")
    monkeypatch.setattr(
        "aiuse.collectors.grok._fetch_billing",
        lambda _token, _timeout: _billing_payload({"prepaidBalance": {"val": 2000}}),
    )

    accounts = collect_grok(timeout=5)

    assert len(accounts) == 1
    assert accounts[0].provider == "grok"
    assert accounts[0].source == "grok_billing"
    assert accounts[0].account == "user@example.com"
    assert accounts[0].usage_credits is not None
    assert accounts[0].usage_credits.remaining == 20.0


def test_collect_grok_parses_plan_window_and_product_pools(monkeypatch):
    monkeypatch.setattr("aiuse.collectors.grok._read_bearer_token", lambda: "token")
    monkeypatch.setattr("aiuse.collectors.grok._email_from_auth", lambda: "user@example.com")
    monkeypatch.setattr(
        "aiuse.collectors.grok._fetch_billing",
        lambda _token, _timeout: _billing_payload(
            {
                "prepaidBalance": {"val": 1446},
                "creditUsagePercent": 100.0,
                "currentPeriod": _WEEKLY_PERIOD,
                "productUsage": [
                    {"product": "GrokBuild", "usagePercent": 93.0},
                    {"product": "GrokChat", "usagePercent": 7.0},
                ],
            }
        ),
    )

    accounts = collect_grok(timeout=5)

    assert len(accounts) == 1
    row = accounts[0]
    assert row.billing_kind == BillingKind.SUBSCRIPTION_WINDOW
    assert len(row.windows) == 1
    window = row.windows[0]
    assert window.label == "weekly plan"
    assert window.window_minutes == 10080
    assert window.used_percent == 100.0
    assert window.remaining_percent == 0.0
    assert window.resets_at == datetime(2026, 10, 1, 6, 41, 20, tzinfo=timezone.utc)
    assert row.usage_credits is not None
    assert row.usage_credits.remaining == 14.46
    assert any("GrokBuild 93% used" in note for note in row.notes)
    assert any("GrokChat 7% used" in note for note in row.notes)


def test_collect_grok_without_period_keeps_wallet_only_row(monkeypatch):
    """Legacy payload shape (no currentPeriod): wallet row, no windows."""
    monkeypatch.setattr("aiuse.collectors.grok._read_bearer_token", lambda: "token")
    monkeypatch.setattr("aiuse.collectors.grok._email_from_auth", lambda: "user@example.com")
    monkeypatch.setattr(
        "aiuse.collectors.grok._fetch_billing",
        lambda _token, _timeout: _billing_payload({"prepaidBalance": {"val": 2000}}),
    )

    accounts = collect_grok(timeout=5)

    assert len(accounts) == 1
    row = accounts[0]
    assert row.windows == []
    assert row.billing_kind == BillingKind.UNKNOWN
    assert row.usage_credits is not None
    assert row.usage_credits.remaining == 20.0


def test_collect_grok_returns_plan_row_without_prepaid_balance(monkeypatch):
    """A subscriber with an empty wallet still has a plan window and reset."""
    monkeypatch.setattr("aiuse.collectors.grok._read_bearer_token", lambda: "token")
    monkeypatch.setattr("aiuse.collectors.grok._email_from_auth", lambda: "user@example.com")
    monkeypatch.setattr(
        "aiuse.collectors.grok._fetch_billing",
        lambda _token, _timeout: _billing_payload({"creditUsagePercent": 42.0, "currentPeriod": _WEEKLY_PERIOD}),
    )

    accounts = collect_grok(timeout=5)

    assert len(accounts) == 1
    row = accounts[0]
    assert row.usage_credits is None
    assert len(row.windows) == 1
    assert row.windows[0].used_percent == 42.0
    assert row.windows[0].resets_at is not None


def test_plan_window_maps_period_type_to_clock():
    weekly = _plan_window({"creditUsagePercent": 1.0, "currentPeriod": _WEEKLY_PERIOD})
    assert weekly is not None
    assert weekly.label == "weekly plan"
    assert weekly.window_minutes == 10080

    hourly = _plan_window({"currentPeriod": {"type": "USAGE_PERIOD_TYPE_HOURLY", "end": "2026-10-01T07:41:20+00:00"}})
    assert hourly is not None
    assert hourly.label == "hourly plan"
    assert hourly.window_minutes == 60
    assert hourly.used_percent is None

    monthly = _plan_window({"currentPeriod": {"type": "USAGE_PERIOD_TYPE_MONTHLY", "end": "2026-10-24T06:41:20+00:00"}})
    assert monthly is not None
    assert monthly.label == "monthly plan"
    assert monthly.window_minutes == 43200

    unknown = _plan_window({"currentPeriod": {"type": "USAGE_PERIOD_TYPE_WEIRD", "end": "2026-10-01T06:41:20+00:00"}})
    assert unknown is not None
    assert unknown.label == "plan"
    assert unknown.window_minutes is None
    assert unknown.resets_at is not None


def test_plan_window_none_without_period_or_reset():
    assert _plan_window({}) is None
    assert _plan_window({"currentPeriod": {"type": "USAGE_PERIOD_TYPE_WEEKLY"}}) is None
    assert _plan_window({"currentPeriod": "not-a-dict"}) is None


def test_product_usage_note_skips_malformed_entries():
    assert _product_usage_note({}) is None
    assert _product_usage_note({"productUsage": [{"product": "GrokBuild"}, {"usagePercent": 5.0}]}) is None
    note = _product_usage_note({"productUsage": [{"product": "GrokBuild", "usagePercent": 93.0}]})
    assert note == "Plan pools: GrokBuild 93% used"


def test_merge_grok_extra_credits_folds_into_codexbar_row():
    codexbar = AccountUsage(
        source="codexbar",
        provider="grok",
        account="user@example.com",
        billing_kind=BillingKind.SUBSCRIPTION_WINDOW,
        windows=[QuotaWindow(label="Grok usage limit", used_percent=100.0, remaining_percent=0.0)],
        notes=["Live data fetched by CodexBar via grok-cli-proxy."],
    )
    billing = AccountUsage(
        source="grok_billing",
        provider="grok",
        account="user@example.com",
        usage_credits=UsageCredits(remaining=18.93, currency="USD"),
        notes=["Live data fetched from Grok billing (Extra Usage Credits)."],
    )
    accounts = [codexbar, billing]
    _merge_grok_extra_credits(accounts)

    assert len(accounts) == 1
    assert accounts[0].source == "codexbar"
    assert accounts[0].usage_credits is not None
    assert accounts[0].usage_credits.remaining == 18.93
    assert any("Extra Usage Credits" in note for note in accounts[0].notes)
    # Host windows win: the billing window must not duplicate beside them.
    assert [w.label for w in accounts[0].windows] == ["Grok usage limit"]


def test_merge_grok_folds_plan_window_into_windowless_host():
    host = AccountUsage(
        source="codexbar",
        provider="grok",
        billing_kind=BillingKind.SUBSCRIPTION_WINDOW,
        windows=[],
    )
    billing = AccountUsage(
        source="grok_billing",
        provider="grok",
        windows=[
            QuotaWindow(
                label="weekly plan",
                used_percent=100.0,
                resets_at=datetime.now(timezone.utc) + timedelta(days=3),
                window_minutes=10080,
            )
        ],
        usage_credits=UsageCredits(remaining=14.46, currency="USD"),
    )
    accounts = [host, billing]
    _merge_grok_extra_credits(accounts)

    assert len(accounts) == 1
    assert accounts[0].source == "codexbar"
    assert [w.label for w in accounts[0].windows] == ["weekly plan"]
    assert accounts[0].usage_credits is not None


def test_merge_grok_keeps_wallet_without_host_row():
    """CodexBar being disabled must not hide a known prepaid wallet."""
    billing = AccountUsage(
        source="grok_billing",
        provider="grok",
        usage_credits=UsageCredits(remaining=18.93, currency="USD"),
    )
    accounts = [billing]
    _merge_grok_extra_credits(accounts)

    assert len(accounts) == 1
    assert accounts[0].source == "grok_billing"
    assert accounts[0].usage_credits is not None
    assert accounts[0].usage_credits.remaining == 18.93


def test_merge_grok_keeps_window_only_billing_row_without_host():
    """A plan window alone (no wallet, no host) is still worth a row."""
    billing = AccountUsage(
        source="grok_billing",
        provider="grok",
        windows=[QuotaWindow(label="weekly plan", used_percent=100.0, window_minutes=10080)],
    )
    accounts = [billing]
    _merge_grok_extra_credits(accounts)

    assert len(accounts) == 1
    assert accounts[0].source == "grok_billing"
    assert len(accounts[0].windows) == 1


def test_collect_grok_refreshes_expired_oidc_token_and_persists(tmp_path, monkeypatch):
    auth_file = tmp_path / "auth.json"
    expired = (datetime.now(timezone.utc) - timedelta(hours=1)).isoformat().replace("+00:00", "Z")
    auth_file.write_text(
        json.dumps(
            {
                "https://auth.x.ai::client-1": {
                    "key": "stale-token",
                    "refresh_token": "old-refresh",
                    "expires_at": expired,
                    "oidc_issuer": "https://auth.x.ai",
                    "oidc_client_id": "client-1",
                    "email": "user@example.com",
                }
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setenv("GROK_HOME", str(tmp_path))

    class _FakeResp:
        def __init__(self, body: dict):
            self._body = json.dumps(body).encode("utf-8")

        def read(self) -> bytes:
            return self._body

        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return False

    monkeypatch.setattr(
        "urllib.request.urlopen",
        lambda _req, timeout=15.0: _FakeResp(
            {"access_token": "fresh-token", "refresh_token": "new-refresh", "expires_in": 3600}
        ),
    )
    seen_tokens: list[str] = []

    def fake_fetch(token: str, _timeout: float) -> dict:
        seen_tokens.append(token)
        return _billing_payload({"prepaidBalance": {"val": 92}})

    monkeypatch.setattr("aiuse.collectors.grok._fetch_billing", fake_fetch)

    accounts = collect_grok(timeout=5)
    assert seen_tokens == ["fresh-token"]
    assert len(accounts) == 1
    assert accounts[0].usage_credits is not None
    assert accounts[0].usage_credits.remaining == 0.92

    persisted = json.loads(auth_file.read_text(encoding="utf-8"))["https://auth.x.ai::client-1"]
    assert persisted["key"] == "fresh-token"
    assert persisted["refresh_token"] == "new-refresh"


def test_collect_grok_retries_on_401_after_oidc_refresh(tmp_path, monkeypatch):
    auth_file = tmp_path / "auth.json"
    future = (datetime.now(timezone.utc) + timedelta(hours=1)).isoformat().replace("+00:00", "Z")
    auth_file.write_text(
        json.dumps(
            {
                "https://auth.x.ai::client-1": {
                    "key": "revoked-token",
                    "refresh_token": "old-refresh",
                    "expires_at": future,
                    "oidc_issuer": "https://auth.x.ai",
                    "oidc_client_id": "client-1",
                }
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setenv("GROK_HOME", str(tmp_path))
    monkeypatch.setattr(
        "aiuse.collectors.grok._refresh_oidc_token",
        lambda entry, _timeout: {**entry, "key": "fresh-token"},
    )
    calls: list[str] = []

    def fake_fetch(token: str, _timeout: float) -> dict:
        calls.append(token)
        if token == "revoked-token":
            raise CollectorError("Grok billing HTTP 401")
        return _billing_payload({"prepaidBalance": {"val": 500}})

    monkeypatch.setattr("aiuse.collectors.grok._fetch_billing", fake_fetch)

    accounts = collect_grok(timeout=5)
    assert calls == ["revoked-token", "fresh-token"]
    assert accounts[0].usage_credits is not None
    assert accounts[0].usage_credits.remaining == 5.0


def test_refresh_oidc_token_rejects_non_https_issuer():
    assert (
        _refresh_oidc_token(
            {"refresh_token": "r", "oidc_issuer": "http://auth.x.ai", "oidc_client_id": "c"},
            5.0,
        )
        is None
    )
    with pytest.raises(CollectorError):
        raise CollectorError("Grok billing HTTP 401")


class _FakeRawResp:
    def __init__(self, body: bytes):
        self._body = body

    def read(self) -> bytes:
        return self._body

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        return False


_INVALID_NUMERIC_VALUES = [
    True,
    False,
    float("nan"),
    float("inf"),
    float("-inf"),
    "nan",
    "inf",
    "-inf",
    10**400,
]

_VALID_OIDC_ENTRY = {
    "refresh_token": "old-refresh",
    "oidc_issuer": "https://auth.x.ai",
    "oidc_client_id": "client-1",
}


@pytest.mark.parametrize("bad_value", _INVALID_NUMERIC_VALUES)
def test_finite_float_rejects_invalid_values(bad_value):
    assert _finite_float(bad_value) is None


def test_finite_float_normalizes_negative_zero_and_keeps_negative():
    zero = _finite_float(-0.0)
    assert zero is not None
    assert zero == 0.0
    assert math.copysign(1.0, zero) == 1.0
    str_zero = _finite_float("-0.0")
    assert str_zero is not None
    assert str_zero == 0.0
    assert math.copysign(1.0, str_zero) == 1.0
    assert _finite_float(-12.5) == -12.5


@pytest.mark.parametrize("bad_value", _INVALID_NUMERIC_VALUES)
def test_prepaid_balance_usd_rejects_invalid_values(bad_value):
    assert _prepaid_balance_usd({"val": bad_value}) is None


def test_prepaid_balance_usd_normalizes_negative_zero_and_preserves_negative():
    zero = _prepaid_balance_usd({"val": -0.0})
    assert zero is not None
    assert zero == 0.0
    assert math.copysign(1.0, zero) == 1.0
    assert _prepaid_balance_usd({"val": -500}) == -5.0
    underflow_zero = _prepaid_balance_usd({"val": -1e-323})
    assert underflow_zero is not None
    assert underflow_zero == 0.0
    assert math.copysign(1.0, underflow_zero) == 1.0


@pytest.mark.parametrize("bad_value", _INVALID_NUMERIC_VALUES)
def test_plan_window_rejects_invalid_percent(bad_value):
    window = _plan_window({"creditUsagePercent": bad_value, "currentPeriod": _WEEKLY_PERIOD})
    assert window is not None
    assert window.used_percent is None
    assert window.remaining_percent is None
    assert (
        _plan_window({"creditUsagePercent": bad_value, "currentPeriod": {"type": "USAGE_PERIOD_TYPE_WEEKLY"}}) is None
    )


def test_plan_window_normalizes_negative_zero_percent():
    window = _plan_window({"creditUsagePercent": -0.0, "currentPeriod": _WEEKLY_PERIOD})
    assert window is not None
    assert window.used_percent is not None
    assert window.used_percent == 0.0
    assert math.copysign(1.0, window.used_percent) == 1.0
    assert window.remaining_percent == 100.0


@pytest.mark.parametrize("bad_value", _INVALID_NUMERIC_VALUES)
def test_product_usage_note_skips_invalid_percent(bad_value):
    assert _product_usage_note({"productUsage": [{"product": "GrokBuild", "usagePercent": bad_value}]}) is None


def test_product_usage_note_normalizes_negative_zero():
    assert _product_usage_note({"productUsage": [{"product": "GrokBuild", "usagePercent": -0.0}]}) == (
        "Plan pools: GrokBuild 0% used"
    )


@pytest.mark.parametrize("bad_expires_in", [*_INVALID_NUMERIC_VALUES, -0.0, 1e20, 1e12])
def test_refresh_oidc_token_omits_expires_at_for_invalid_or_overflow_expires_in(monkeypatch, bad_expires_in):
    payload = json.dumps({"access_token": "fresh-token", "expires_in": bad_expires_in}).encode("utf-8")
    monkeypatch.setattr("urllib.request.urlopen", lambda _req, timeout=15.0: _FakeRawResp(payload))

    updated = _refresh_oidc_token(_VALID_OIDC_ENTRY, 5.0)

    assert updated is not None
    assert updated["key"] == "fresh-token"
    assert "expires_at" not in updated


@pytest.mark.parametrize("raw_bytes", [b"\xff\xfe", b'{"n": ' + b"9" * 5000 + b"}"])
def test_read_auth_returns_none_on_invalid_utf8_or_huge_json_int(tmp_path, monkeypatch, raw_bytes):
    (tmp_path / "auth.json").write_bytes(raw_bytes)
    monkeypatch.setenv("GROK_HOME", str(tmp_path))

    assert _read_auth() is None


@pytest.mark.parametrize("raw_bytes", [b"\xff\xfe", b'{"n": ' + b"9" * 5000 + b"}"])
def test_refresh_oidc_token_returns_none_on_invalid_utf8_or_huge_json_int(monkeypatch, raw_bytes):
    monkeypatch.setattr("urllib.request.urlopen", lambda _req, timeout=15.0: _FakeRawResp(raw_bytes))

    assert _refresh_oidc_token(_VALID_OIDC_ENTRY, 5.0) is None


@pytest.mark.parametrize("raw_bytes", [b"\xff\xfe", b'{"n": ' + b"9" * 5000 + b"}"])
def test_fetch_billing_raises_collector_error_on_invalid_utf8_or_huge_json_int(monkeypatch, raw_bytes):
    monkeypatch.setattr("urllib.request.urlopen", lambda _req, timeout=15.0: _FakeRawResp(raw_bytes))

    with pytest.raises(CollectorError):
        _fetch_billing("token", 5.0)
