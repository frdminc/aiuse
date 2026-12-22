"""Unit tests for the OpenUsage.sh collector."""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any

import pytest

from aiuse.collectors import openusage_sh
from aiuse.collectors.base import CollectorError, CollectorNotInstalled
from aiuse.models import BillingKind


def _stub_binary(monkeypatch: pytest.MonkeyPatch, payload: Any) -> None:
    monkeypatch.setattr(openusage_sh, "which", lambda _name: "openusage-sh")
    monkeypatch.setattr(openusage_sh, "run_json", lambda *_args, **_kwargs: payload)


def test_missing_binary_raises_not_installed(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(openusage_sh, "which", lambda _name: None)
    with pytest.raises(CollectorNotInstalled, match="openusage-sh not found on PATH"):
        openusage_sh.collect_openusage_sh()


def test_timeout_and_command_forwarded_to_run_json(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[tuple[list[str], float]] = []

    def fake_run_json(cmd: list[str], *, timeout: float) -> dict[str, Any]:
        calls.append((cmd, timeout))
        return {"snapshots": []}

    monkeypatch.setattr(openusage_sh, "which", lambda _name: "/usr/local/bin/openusage-sh")
    monkeypatch.setattr(openusage_sh, "run_json", fake_run_json)

    assert openusage_sh.collect_openusage_sh() == []
    assert openusage_sh.collect_openusage_sh(timeout=42.5) == []
    expected_cmd = ["openusage-sh", "export", "--output", "-", "--format", "json"]
    assert calls == [(expected_cmd, 90.0), (expected_cmd, 42.5)]


@pytest.mark.parametrize(
    "payload",
    [
        [],
        "invalid",
        None,
        {},
        {"snapshots": "not-a-list"},
        {"snapshots": {}},
        {"snapshots": None},
    ],
)
def test_malformed_payload_raises_collector_error(monkeypatch: pytest.MonkeyPatch, payload: Any) -> None:
    _stub_binary(monkeypatch, payload)
    with pytest.raises(CollectorError, match="missing snapshots"):
        openusage_sh.collect_openusage_sh()


def test_snapshot_filtering_and_tolerated_fields(monkeypatch: pytest.MonkeyPatch) -> None:
    _stub_binary(
        monkeypatch,
        {
            "snapshots": [
                "not-a-dict",
                {
                    "provider_id": "codex",
                    "status": "ERROR",
                    "metrics": {"rate_limit_primary": {"unit": "%", "remaining": 50}},
                },
                {"provider_id": "codex", "metrics": {"rate_limit_primary": {"unit": "%", "remaining": 50}}},
                {"provider_id": "codex", "status": "OK", "metrics": ["not-a-dict"]},
                {"provider_id": "codex", "status": "OK", "metrics": {}},
                {"provider_id": "codex", "status": "OK", "metrics": {"rate_limit_primary": "not-a-dict"}},
                {
                    "provider_id": "codex",
                    "account_id": "acct-1",
                    "status": "ok",
                    "resets": ["ignored-non-dict"],
                    "metrics": {
                        "rate_limit_primary": {"unit": "%", "window": "5h", "remaining": 80, "used": 20},
                    },
                },
            ]
        },
    )

    accounts = openusage_sh.collect_openusage_sh()
    assert len(accounts) == 1
    account = accounts[0]
    assert account.source == "openusage_sh"
    assert account.provider == "codex"
    assert account.account == "acct-1"
    assert account.billing_kind == BillingKind.SUBSCRIPTION_WINDOW
    assert len(account.windows) == 1
    assert account.windows[0].label == "5h"
    assert account.windows[0].remaining_percent == 80.0
    assert account.windows[0].used_percent == 20.0
    assert account.windows[0].resets_at is None


@pytest.mark.parametrize(
    "bad_value",
    [True, False, float("nan"), float("inf"), float("-inf"), -1, -0.5, "50", None],
)
def test_invalid_numeric_values_rejected_when_both_invalid(monkeypatch: pytest.MonkeyPatch, bad_value: Any) -> None:
    _stub_binary(
        monkeypatch,
        {
            "snapshots": [
                {
                    "provider_id": "codex",
                    "status": "OK",
                    "metrics": {
                        "rate_limit_primary": {
                            "unit": "%",
                            "window": "7d",
                            "remaining": bad_value,
                            "used": bad_value,
                        }
                    },
                }
            ]
        },
    )

    assert openusage_sh.collect_openusage_sh() == []


@pytest.mark.parametrize(
    "bad_value",
    [True, False, float("nan"), float("inf"), float("-inf"), -1, -0.01, "10", None],
)
def test_invalid_numeric_value_keeps_valid_peer(monkeypatch: pytest.MonkeyPatch, bad_value: Any) -> None:
    _stub_binary(
        monkeypatch,
        {
            "snapshots": [
                {
                    "provider_id": "codex",
                    "status": "OK",
                    "metrics": {
                        "rate_limit_primary": {
                            "unit": "%",
                            "window": "5h",
                            "remaining": 40,
                            "used": bad_value,
                        },
                        "rate_limit_secondary": {
                            "unit": "%",
                            "window": "7d",
                            "remaining": bad_value,
                            "used": 65.5,
                        },
                    },
                }
            ]
        },
    )

    accounts = openusage_sh.collect_openusage_sh()
    assert len(accounts) == 1
    first, second = accounts[0].windows
    assert (first.label, first.remaining_percent, first.used_percent) == ("5h", 40.0, None)
    assert (second.label, second.remaining_percent, second.used_percent) == ("weekly", None, 65.5)


def test_zero_values_are_accepted(monkeypatch: pytest.MonkeyPatch) -> None:
    _stub_binary(
        monkeypatch,
        {
            "snapshots": [
                {
                    "provider_id": "codex",
                    "status": "OK",
                    "metrics": {
                        "rate_limit_primary": {"unit": "%", "window": "5h", "remaining": 0, "used": 100.0},
                        "rate_limit_secondary": {"unit": "%", "window": "7d", "remaining": 100, "used": 0.0},
                    },
                }
            ]
        },
    )

    accounts = openusage_sh.collect_openusage_sh()
    assert len(accounts) == 1
    first, second = accounts[0].windows
    assert (first.remaining_percent, first.used_percent) == (0.0, 100.0)
    assert (second.remaining_percent, second.used_percent) == (100.0, 0.0)


def test_non_percent_units_and_non_quota_prefixes_skipped(monkeypatch: pytest.MonkeyPatch) -> None:
    _stub_binary(
        monkeypatch,
        {
            "snapshots": [
                {
                    "provider_id": "codex",
                    "status": "OK",
                    "metrics": {
                        "rate_limit_primary": {"unit": "usd", "window": "7d", "remaining": 10, "used": 5},
                        "rate_limit_secondary": {"window": "5h", "remaining": 10, "used": 5},
                        "cache_hit_ratio": {"unit": "%", "window": "all", "remaining": 90, "used": 10},
                        "plan_cost_used": {"unit": "%", "window": "monthly", "remaining": 50, "used": 50},
                    },
                }
            ]
        },
    )

    assert openusage_sh.collect_openusage_sh() == []


def test_labels_aliases_and_empty_account_id(monkeypatch: pytest.MonkeyPatch) -> None:
    _stub_binary(
        monkeypatch,
        {
            "snapshots": [
                {
                    "provider_id": "cursor",
                    "account_id": "",
                    "status": "OK",
                    "metrics": {
                        "plan_percent_used": {"unit": "%", "window": "billing", "remaining": 80},
                        "plan_auto_percent_used": {"unit": "%", "window": "billing", "remaining": 70},
                        "plan_api_percent_used": {"unit": "%", "window": "billing", "remaining": 60},
                        "rate_limit_primary": {"unit": "%", "window": "custom_window", "remaining": 50},
                        "rate_limit_secondary": {"unit": "%", "remaining": 40},
                    },
                },
                {
                    "provider_id": "claude_code",
                    "account_id": None,
                    "status": "OK",
                    "metrics": {
                        "rate_limit_primary": {"unit": "%", "window": "7d", "remaining": 90},
                        "rate_limit_secondary": {"unit": "%", "window": "7D", "remaining": 85},
                        "plan_percent_used": {"unit": "%", "window": "five_hour", "remaining": 75},
                    },
                },
                {
                    "provider_id": "opencode",
                    "status": "OK",
                    "metrics": {
                        "rate_limit_primary": {"unit": "%", "remaining": 30},
                    },
                },
                {
                    "status": "OK",
                    "metrics": {
                        "rate_limit_primary": {"unit": "%", "remaining": 20},
                    },
                },
            ]
        },
    )

    cursor, claude, opencode, unknown = openusage_sh.collect_openusage_sh()
    assert cursor.provider == "cursor"
    assert cursor.account is None
    assert [w.label for w in cursor.windows] == [
        "total",
        "auto",
        "third-party",
        "custom window",
        "rate limit secondary",
    ]
    assert claude.provider == "claude"
    assert claude.account is None
    assert [w.label for w in claude.windows] == ["weekly", "weekly", "five hour"]
    assert opencode.provider == "opencode-go"
    assert opencode.account is None
    assert [w.label for w in opencode.windows] == ["rate limit primary"]
    assert unknown.provider == "unknown"
    assert unknown.account is None


@pytest.mark.parametrize(
    ("metrics", "expected_label"),
    [
        (
            {
                "rate_limit_secondary": {"unit": "%", "remaining": 50, "used": 50},
                "rate_limit_primary": {"unit": "%", "remaining": 50, "used": 50},
            },
            "rate limit primary",
        ),
        (
            {
                "plan_percent_used": {"unit": "%", "remaining": 50, "used": 50},
                "rate_limit_secondary": {"unit": "%", "remaining": 50, "used": 50},
            },
            "rate limit secondary",
        ),
        (
            {
                "plan_auto_percent_used": {"unit": "%", "remaining": 50, "used": 50},
                "plan_percent_used": {"unit": "%", "remaining": 50, "used": 50},
            },
            "total",
        ),
        (
            {
                "plan_api_percent_used": {"unit": "%", "remaining": 50, "used": 50},
                "plan_auto_percent_used": {"unit": "%", "remaining": 50, "used": 50},
            },
            "auto",
        ),
        (
            {
                "rate_limit_custom": {"unit": "%", "remaining": 50, "used": 50},
                "plan_api_percent_used": {"unit": "%", "remaining": 50, "used": 50},
            },
            "third-party",
        ),
    ],
)
def test_deduplication_priority_order(
    monkeypatch: pytest.MonkeyPatch,
    metrics: dict[str, dict[str, object]],
    expected_label: str,
) -> None:
    _stub_binary(
        monkeypatch,
        {
            "snapshots": [
                {
                    "provider_id": "cursor",
                    "status": "OK",
                    "metrics": metrics,
                }
            ]
        },
    )

    accounts = openusage_sh.collect_openusage_sh()
    assert len(accounts) == 1
    assert [w.label for w in accounts[0].windows] == [expected_label]


def test_deduplication_casefolds_window_and_preserves_distinct_values(monkeypatch: pytest.MonkeyPatch) -> None:
    _stub_binary(
        monkeypatch,
        {
            "snapshots": [
                {
                    "provider_id": "cursor",
                    "status": "OK",
                    "metrics": {
                        "plan_api_percent_used": {"unit": "%", "window": "7D", "remaining": 50, "used": 50},
                        "plan_percent_used": {"unit": "%", "window": "7d", "remaining": 50, "used": 50},
                        "plan_auto_percent_used": {"unit": "%", "window": "7d", "remaining": 40, "used": 60},
                    },
                }
            ]
        },
    )

    accounts = openusage_sh.collect_openusage_sh()
    assert len(accounts) == 1
    assert [(w.label, w.remaining_percent, w.used_percent) for w in accounts[0].windows] == [
        ("total", 50.0, 50.0),
        ("auto", 40.0, 60.0),
    ]


def test_reset_precedence_and_invalid_dates(monkeypatch: pytest.MonkeyPatch) -> None:
    _stub_binary(
        monkeypatch,
        {
            "snapshots": [
                {
                    "provider_id": "codex",
                    "status": "OK",
                    "resets": {
                        "rate_limit_primary": "2026-09-01T00:00:00Z",
                        "quota_reset": "2026-09-02T00:00:00Z",
                        "billing_cycle_end": "2026-09-03T00:00:00Z",
                    },
                    "metrics": {
                        "rate_limit_primary": {"unit": "%", "window": "5h", "remaining": 50},
                        "rate_limit_secondary": {"unit": "%", "window": "7d", "remaining": 60},
                    },
                },
                {
                    "provider_id": "codex",
                    "status": "OK",
                    "resets": {
                        "billing_cycle_end": "2026-09-03T00:00:00Z",
                    },
                    "metrics": {
                        "rate_limit_primary": {"unit": "%", "window": "monthly", "remaining": 70},
                    },
                },
                {
                    "provider_id": "codex",
                    "status": "OK",
                    "resets": {
                        "rate_limit_primary": "not-a-date",
                        "quota_reset": "2026-09-02T00:00:00Z",
                        "rate_limit_secondary": 12345,
                    },
                    "metrics": {
                        "rate_limit_primary": {"unit": "%", "window": "5h", "remaining": 80},
                        "rate_limit_secondary": {"unit": "%", "window": "7d", "remaining": 85},
                    },
                },
            ]
        },
    )

    first, second, third = openusage_sh.collect_openusage_sh()
    assert first.windows[0].resets_at == datetime(2026, 9, 1, 0, 0, tzinfo=timezone.utc)
    assert first.windows[1].resets_at == datetime(2026, 9, 2, 0, 0, tzinfo=timezone.utc)
    assert second.windows[0].resets_at == datetime(2026, 9, 3, 0, 0, tzinfo=timezone.utc)
    assert third.windows[0].resets_at is None
    assert third.windows[1].resets_at is None
