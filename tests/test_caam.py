"""Unit tests for the caam collector (no live caam binary, no network)."""

import copy
import json
import math

import pytest

from aiuse.collectors.base import CollectorError
from aiuse.collectors.caam import (
    _MAX_REDACT_DEPTH,
    _from_row,
    _looks_secret,
    _redact,
    _status_notes,
    _status_tools,
    _usage_notes,
    _window,
    collect_caam,
)

# caam v0.1.23 `caam limits --format json` rows (usage.ProfileUsage shape).
LIMITS = [
    {
        "provider": "claude",
        "profile_name": "work-max",
        "usage": {
            "provider": "claude",
            "profile_name": "work-max",
            "plan_type": "claude_max_5x",
            "source": "vault",
            "fetched_at": "2026-10-10T11:00:00Z",
            "quota_status": "ok",
            "api_key": "sk-fixture",
            "primary_window": {
                "used_percent": 100,
                "resets_at": "2026-10-10T18:00:00Z",
                "label": "5h session",
                "refresh_token": "eyJfixture",
            },
            "secondary_window": {
                "used_percent": 47,
                "resets_at": "2026-10-13T09:00:00Z",
                "label": "7d",
            },
        },
    },
    {
        "provider": "codex",
        "profile_name": "plus-main",
        "usage": {
            "provider": "codex",
            "profile_name": "plus-main",
            "source": "vault",
            "fetched_at": "2026-10-10T11:00:00Z",
            "quota_status": "ok",
            "primary_window": {"used_percent": 12, "resets_at": "2026-10-10T15:00:00Z"},
            # Unmeasured secondary must not become a 0%-used window.
            "secondary_window": {"used_percent": 63, "unmeasured": True},
        },
    },
    {
        "provider": "grok",
        "profile_name": "supergrok-2",
        "usage": {
            "provider": "grok",
            "profile_name": "supergrok-2",
            "fetched_at": "2026-10-10T11:00:00Z",
            "error": "grok api: 401 credentials rejected",
            "primary_window": {"used_percent": 5, "resets_at": "2026-10-11T01:00:00Z"},
        },
    },
]

# caam v0.1.23 `caam status --json` (statusOutput shape); local, no network.
STATUS = {
    "tools": [
        {
            "tool": "claude",
            "logged_in": True,
            "active_profile": "work-max",
            "health": {
                "status": "warning",
                "reason": "token expires soon",
                "expires_at": "2026-10-12T00:00:00Z",
                "error_count": 1,
                "refresh_due": False,
                "login_required": False,
            },
            "identity": {"email": "me@example.com", "plan_type": "Max 5x"},
        },
        {
            "tool": "codex",
            "logged_in": True,
            "health": {"status": "ok", "refresh_due": True, "login_required": True},
            "identity": {"email": "me@example.com", "plan_type": "Plus"},
        },
    ],
    "warnings": [],
    "recommendations": [],
}


def _row(provider: str) -> dict:
    return copy.deepcopy(next(row for row in LIMITS if row["provider"] == provider))


def _fake_run_json(limits_payload, status_payload=STATUS, calls=None):
    def run(argv, **_kwargs):
        if calls is not None:
            calls.append(list(argv))
        if argv[1] == "limits":
            assert argv == ["caam", "limits", "--format", "json"]
            return limits_payload
        assert argv == ["caam", "status", "--json"]
        if isinstance(status_payload, Exception):
            raise status_payload
        return status_payload

    return run


def test_used_percent_is_consumed_share_not_inverted():
    account = _from_row(_row("claude"), status_tool=None)
    primary, secondary = account.windows
    assert primary.used_percent == 100 and primary.remaining_percent == 0
    assert secondary.used_percent == 47 and secondary.remaining_percent == 53


def test_missing_unmeasured_and_zero_time_windows_dropped():
    account = _from_row(_row("codex"), status_tool=None)
    assert len(account.windows) == 1
    window = account.windows[0]
    assert window.label == "primary"  # payload Label absent -> fallback
    assert window.used_percent == 12

    row = _row("codex")
    row["usage"]["primary_window"]["resets_at"] = "0001-01-01T00:00:00Z"
    account = _from_row(row, status_tool=None)
    assert account.windows[0].resets_at is None  # Go zero time, not a timestamp


def test_error_row_and_quota_unavailable_emit_no_account():
    assert _from_row(_row("grok"), status_tool=None) is None

    row = _row("claude")
    row["usage"]["quota_status"] = "unavailable"
    assert _from_row(row, status_tool=None) is None

    # Every window unmeasured -> nothing measured -> no account either.
    row = _row("claude")
    row["usage"]["primary_window"]["unmeasured"] = True
    del row["usage"]["secondary_window"]
    assert _from_row(row, status_tool=None) is None


def test_agy_maps_to_antigravity():
    row = {
        "provider": "agy",
        "profile_name": "ultra",
        "usage": {
            "provider": "agy",
            "primary_window": {"used_percent": 10, "resets_at": "2026-10-10T20:00:00Z"},
            "quota_status": "ok",
        },
    }
    account = _from_row(row, status_tool=None)
    assert account is not None
    assert account.provider == "antigravity"


def test_rolled_window_is_honest_zero_with_note():
    row = _row("claude")
    row["usage"]["primary_window"] = {"used_percent": 0, "rolled": True}
    account = _from_row(row, status_tool=None)
    window = account.windows[0]
    assert window.used_percent == 0 and window.remaining_percent == 100
    assert "rolled" in (window.reset_description or "")


def test_raw_is_redacted_and_notes_carry_no_secrets():
    account = _from_row(_row("claude"), status_tool=STATUS["tools"][0])
    raw_text = json.dumps(account.raw) + json.dumps(account.notes)
    assert "sk-fixture" not in raw_text
    assert "eyJfixture" not in raw_text
    assert "api_key" not in json.dumps(account.raw)
    assert "refresh_token" not in json.dumps(account.raw["usage"]["primary_window"])


def test_collect_maps_rows_and_health_notes(monkeypatch):
    calls: list[list[str]] = []
    monkeypatch.setattr("aiuse.collectors.caam.which", lambda _c: "/usr/local/bin/caam")
    monkeypatch.setattr("aiuse.collectors.caam.run_json", _fake_run_json(LIMITS, calls=calls))

    accounts = collect_caam()

    assert [account.provider for account in accounts] == ["claude", "codex"]
    assert all(account.source == "caam" for account in accounts)
    assert calls[0] == ["caam", "limits", "--format", "json"]
    assert calls[1] == ["caam", "status", "--json"]

    claude, codex = accounts
    assert claude.account == "work-max"
    assert claude.plan == "claude_max_5x"  # payload plan_type wins over status identity
    assert "caam health: warning" in " ".join(claude.notes)
    assert "caam credential expires_at 2026-10-12T00:00:00Z" in " ".join(claude.notes)
    assert "caam: refresh_due" in codex.notes
    assert "caam: login_required" in codex.notes
    assert codex.plan == "Plus"  # no payload plan_type -> status identity plan_type


def test_collect_empty_vault_is_success(monkeypatch):
    monkeypatch.setattr("aiuse.collectors.caam.which", lambda _c: "/usr/local/bin/caam")
    monkeypatch.setattr("aiuse.collectors.caam.run_json", _fake_run_json([]))
    assert collect_caam() == []


def test_collect_status_failure_is_tolerated(monkeypatch):
    monkeypatch.setattr("aiuse.collectors.caam.which", lambda _c: "/usr/local/bin/caam")
    monkeypatch.setattr(
        "aiuse.collectors.caam.run_json",
        _fake_run_json(LIMITS, status_payload=CollectorError("caam status: no vault")),
    )
    accounts = collect_caam()
    assert [account.provider for account in accounts] == ["claude", "codex"]
    assert not any("caam health" in note for account in accounts for note in account.notes)


def test_collect_missing_binary_matches_caut_behavior(monkeypatch):
    def _fail(argv, **_kwargs):
        pytest.fail("run_json must not run when the binary is missing")

    monkeypatch.setattr("aiuse.collectors.caam.which", lambda _c: None)
    monkeypatch.setattr("aiuse.collectors.caam.run_json", _fail)
    with pytest.raises(CollectorError, match="caam not found on PATH"):
        collect_caam()


def test_status_notes_drops_prefixed_and_bare_secret_values():
    status_tool = {
        "health": {
            "status": "sk-testtok",
            "reason": "eyJtesttok",
            "expires_at": "Bearer eyJtesttok",
            "refresh_due": True,
        }
    }
    assert _status_notes(status_tool) == ["caam: refresh_due"]

    # Secret inside reason behind "caam health: " prefix when status is ok.
    assert _status_notes({"health": {"status": "ok", "reason": "sk-testtok"}}) == []
    assert _status_notes({"health": {"status": "warning", "reason": "failed with eyJtesttok"}}) == []
    assert _status_notes({"health": {"status": "ok", "expires_at": "sk-testtok"}}) == []
    assert _status_notes({"health": {"status": "warning", "reason": "risk-free desktop"}}) == [
        "caam health: warning — risk-free desktop"
    ]


def test_looks_secret_and_redact_prefixes_and_benign_words():
    gh_tok = "gh" + "p_testtok"
    pat_tok = "github" + "_pat_testtok"

    assert _looks_secret("gh" + "p_fixture") is True
    assert _looks_secret(pat_tok) is True
    assert _looks_secret("risk-free") is False
    assert _looks_secret("desktop") is False

    payload = {
        "bearer": "Bearer eyJtesttok",
        "spaced": "  sk-testtok",
        "assigned": f"token={gh_tok}",
        "pat": pat_tok,
        "bare_jwt": "eyJtesttok",
        "bare_sk": "sk-testtok",
        "nested": ["risk-free", "desktop", f"({gh_tok})"],
    }
    redacted = _redact(payload)
    assert redacted == {
        "bearer": "[redacted]",
        "spaced": "[redacted]",
        "assigned": "[redacted]",
        "pat": "[redacted]",
        "bare_jwt": "[redacted]",
        "bare_sk": "[redacted]",
        "nested": ["risk-free", "desktop", "[redacted]"],
    }


def test_redact_caps_extreme_nesting_depth():
    nested: dict = {"leaf": "ok"}
    for _ in range(_MAX_REDACT_DEPTH + 20):
        nested = {"child": nested}

    redacted = _redact(nested)
    node = redacted
    for _ in range(_MAX_REDACT_DEPTH):
        assert isinstance(node, dict)
        node = node["child"]
    assert node == "[truncated]"


@pytest.mark.parametrize(
    "bad_value",
    [float("nan"), float("inf"), float("-inf"), "nan", "inf", "-inf", 10**400, True, False],
)
def test_window_rejects_non_finite_overflow_and_bool_used_percent(bad_value):
    assert _window({"used_percent": bad_value}, "primary") is None


def test_window_normalizes_negative_zero_and_year_one_offset_timestamp():
    neg_zero = _window({"used_percent": -0.0, "resets_at": "0001-01-01T00:00:00+02:00"}, "primary")
    assert neg_zero is not None
    assert neg_zero.used_percent == 0.0
    assert math.copysign(1.0, neg_zero.used_percent) == 1.0
    assert neg_zero.remaining_percent == 100.0
    assert neg_zero.resets_at is None

    full = _window({"used_percent": 100.0}, "primary")
    assert full is not None
    assert full.remaining_percent == 0.0
    assert math.copysign(1.0, full.remaining_percent) == 1.0


@pytest.mark.parametrize(
    "bad_rate",
    [float("nan"), float("inf"), float("-inf"), 10**400, True, False],
)
def test_usage_notes_ignores_bad_burn_rate(bad_rate):
    notes = _usage_notes(
        {
            "quota_status": "ok",
            "burn_rate": {"percent_per_hour": bad_rate},
            "estimated_depletion": "0001-01-01T00:00:00+02:00",
        }
    )
    assert notes == []


def test_usage_notes_handles_valid_burn_rate_and_year_one_depletion():
    notes = _usage_notes(
        {
            "quota_status": "ok",
            "burn_rate": {"percent_per_hour": 2.5},
            "estimated_depletion": "0001-01-01T00:00:00+02:00",
        }
    )
    assert notes == ["caam burn 2.5%/h"]


def test_from_row_handles_year_one_offset_fetched_at():
    row = _row("codex")
    row["usage"]["fetched_at"] = "0001-01-01T00:00:00+02:00"
    account = _from_row(row, status_tool=None)
    assert account is not None
    assert account.collected_at is None


@pytest.mark.parametrize("bad_tools", [123, "abc", {}])
def test_status_tools_ignores_non_list_tools(monkeypatch, bad_tools):
    monkeypatch.setattr("aiuse.collectors.caam.run_json", lambda *_a, **_kw: {"tools": bad_tools})
    assert _status_tools(timeout=5.0) == {}


def test_from_row_redacts_token_shaped_metadata_notes_and_keys():
    row = _row("claude")
    row["profile_name"] = "sk-profile"
    row["usage"]["source"] = "Bearer eyJleak"
    row["usage"]["quota_status"] = "sk-leak"
    row["usage"]["plan_type"] = "eyJplanleak"
    row["usage"]["primary_window"]["label"] = "sk-label"
    row["usage"]["sk-header"] = "hdr-val"
    row["usage"]["eyJheader"] = "jwt-hdr-val"

    account = _from_row(row, status_tool=STATUS["tools"][0])
    assert account is not None
    assert account.account is None
    assert account.plan is None
    assert account.windows[0].label == "primary"
    assert "caam vault profile limits via [redacted]." in account.notes
    assert not any("quota_status" in note for note in account.notes)
    assert "sk-header" not in account.raw["usage"]
    assert "eyJheader" not in account.raw["usage"]

    serialized = json.dumps(
        {
            "notes": account.notes,
            "account": account.account,
            "plan": account.plan,
            "label": account.windows[0].label,
            "raw": account.raw,
            "window_raw": account.windows[0].raw,
        }
    )
    for leaked in (
        "eyJleak",
        "sk-leak",
        "sk-profile",
        "eyJplanleak",
        "sk-label",
        "sk-header",
        "eyJheader",
    ):
        assert leaked not in serialized

    # Identity plan fallback from status_tool is also filtered.
    codex_row = _row("codex")
    codex_status = copy.deepcopy(STATUS["tools"][1])
    codex_status["identity"]["plan_type"] = "eyJstatusplan"
    codex_account = _from_row(codex_row, status_tool=codex_status)
    assert codex_account is not None
    assert codex_account.plan is None


def test_usage_notes_filters_secret_quota_status_and_keeps_benign():
    assert _usage_notes({"quota_status": "sk-leak"}) == []
    assert _usage_notes({"quota_status": "degraded"}) == ["caam quota_status: degraded"]


@pytest.mark.parametrize(
    "value",
    [
        "a,sk-test",
        "a;sk-test",
        "[eyJtest]",
        "{eyJtest}",
        "<" + "gh" + "p_test>",
        "a|sk-test",
        "a&sk-test",
        "a?sk-test",
        "a\\sk-test",
        "a+sk-test",
        ";" + "github" + "_pat_test",
    ],
)
def test_looks_secret_matches_punctuation_delimiters(value):
    assert _looks_secret(value) is True


@pytest.mark.parametrize("value", ["task-foo", "disk-space", "primary", "risk-free", "desktop"])
def test_looks_secret_ignores_benign_words(value):
    assert _looks_secret(value) is False
