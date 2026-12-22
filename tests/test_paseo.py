"""Tests for the Paseo daemon usage collector."""

import json
import math
from datetime import datetime, timezone

import pytest

import aiuse.collectors.paseo as paseo_mod
from aiuse.collectors.paseo import _balance_note, _finite_float, _from_entry, _safe_parse_dt, _window, collect_paseo
from aiuse.models import WINDOW_NOMINAL_MINUTES, BillingKind, claude_model_scope
from aiuse.usage_sources import usage_source_report


def _entry(source_id: str, **report_extras: object) -> dict[str, object]:
    report: dict[str, object] = {
        "status": "available",
        "windows": [],
        "balances": [],
        "details": [],
    }
    report.update(report_extras)
    return {
        "id": f"{source_id}:xyz",
        "sourceId": source_id,
        "sourceLabel": source_id.title(),
        "icon": "<svg/>",
        "account": {"label": "djbclark@gmail.com"},
        "fetchedAt": "2026-10-21T16:41:24.850Z",
        "successfulAt": "2026-10-21T16:41:24.973Z",
        "report": report,
    }


def test_claude_windows_map_with_fable_sublimit():
    account = _from_entry(
        _entry(
            "claude",
            planLabel="Max 20x",
            windows=[
                {"id": "five_hour", "label": "Session", "usedPct": 0, "remainingPct": 100, "resetsAt": None},
                {
                    "id": "weekly",
                    "label": "Weekly",
                    "usedPct": 100,
                    "remainingPct": 0,
                    "resetsAt": "2026-10-23T10:00:00.022301+00:00",
                },
                {
                    "id": "weekly_model_fable",
                    "label": "Fable",
                    "usedPct": 99,
                    "remainingPct": 1,
                    "resetsAt": "2026-10-23T10:00:00.022464+00:00",
                },
            ],
        )
    )
    assert account is not None
    assert account.source == "paseo"
    assert account.provider == "claude"
    assert account.account == "djbclark@gmail.com"
    assert account.plan == "Max 20x"
    assert [w.label for w in account.windows] == [
        "Claude Code 5-hour",
        "Claude Code weekly",
        "Claude Code weekly — Fable",
    ]
    assert [w.window_minutes for w in account.windows] == [
        WINDOW_NOMINAL_MINUTES["5h"],
        WINDOW_NOMINAL_MINUTES["weekly"],
        WINDOW_NOMINAL_MINUTES["weekly"],
    ]
    assert claude_model_scope(account.windows[2].label) == "Fable"
    assert account.windows[0].resets_at is None  # session not started: clock starts on first use
    assert account.windows[1].resets_at is not None
    assert account.collected_at is not None and account.collected_at.year == 2026
    assert "icon" not in (account.raw or {})


def test_unavailable_entry_is_skipped():
    entry = _entry("claude")
    entry["report"] = {
        "status": "unavailable",
        "problem": {"kind": "expired", "refreshedBy": "pi"},
    }
    assert _from_entry(entry) is None


@pytest.mark.parametrize("source_id", ["cursor", "omp", "opencode", "pi", "muse", "unknown-vendor"])
def test_unmapped_providers_are_skipped(source_id: str):
    entry = _entry(source_id, balances=[{"id": "plan_usage", "used": 816.32, "limit": 70, "unit": "usd"}])
    assert _from_entry(entry) is None


def test_codex_windows_and_credits_balance_note():
    account = _from_entry(
        _entry(
            "codex",
            planLabel="prolite",
            windows=[
                {
                    "id": "weekly",
                    "label": "Weekly",
                    "usedPct": 49,
                    "remainingPct": 51,
                    "resetsAt": "2026-10-27T06:47:47.000Z",
                }
            ],
            balances=[{"id": "credits", "used": None, "remaining": 0, "limit": None, "unit": "credits"}],
        )
    )
    assert account is not None
    assert [w.label for w in account.windows] == ["Codex Weekly"]
    assert account.windows[0].window_minutes == WINDOW_NOMINAL_MINUTES["weekly"]
    assert "paseo balance credits: 0 credits left" in account.notes


def test_copilot_keeps_premium_only():
    account = _from_entry(
        _entry(
            "copilot",
            windows=[
                {"id": "chat", "label": "Chat", "usedPct": 36, "remainingPct": 64},
                {"id": "completions", "label": "Completions", "usedPct": 0, "remainingPct": 100},
                {"id": "premium", "label": "Premium requests", "usedPct": 100, "remainingPct": 0},
            ],
        )
    )
    assert account is not None
    assert [w.label for w in account.windows] == ["GitHub Copilot Premium requests"]


def test_grok_weekly_window():
    account = _from_entry(
        _entry(
            "grok",
            windows=[
                {
                    "id": "weekly",
                    "label": "Weekly",
                    "usedPct": 84,
                    "remainingPct": 16,
                    "resetsAt": "2026-10-22T06:41:20.351443+00:00",
                }
            ],
        )
    )
    assert account is not None
    assert [w.label for w in account.windows] == ["Grok Weekly"]
    assert account.windows[0].remaining_percent == 16


def test_collect_paseo_runs_cli_and_maps_rows(monkeypatch):
    monkeypatch.setattr(paseo_mod, "which", lambda cmd: f"/bin/{cmd}")
    monkeypatch.setattr(
        paseo_mod,
        "run_json",
        lambda argv, timeout: [_entry("grok", windows=[{"id": "weekly", "label": "Weekly", "usedPct": 84}])],
    )
    accounts = collect_paseo()
    assert [a.provider for a in accounts] == ["grok"]


def test_collect_paseo_missing_binary_is_quiet(monkeypatch):
    monkeypatch.setattr(paseo_mod, "which", lambda cmd: None)
    assert collect_paseo() == []


def test_usage_sources_lists_paseo_as_active_tool():
    report = usage_source_report({"collectors": {}}, which_fn=lambda cmd: f"/bin/{cmd}")
    claude = next(row for row in report["providers"] if row["provider"] == "claude")
    paseo_row = next(source for source in claude["sources"] if source["id"] == "paseo")
    assert paseo_row["status"] == "active"


def test_stopped_daemon_is_one_line_error(monkeypatch):
    from aiuse.collectors.base import CollectorError

    envelope = (
        "no JSON from paseo usage ls --json: {\n"
        '  "error": {\n'
        '    "code": "DAEMON_NOT_RUNNING",\n'
        '    "message": "Cannot connect to daemon at home /h/.paseo: Daemon is not running",\n'
        '    "details": "Start with: paseo daemon start"\n'
        "  }\n"
        "}"
    )

    def fail(argv, timeout):
        raise CollectorError(envelope)

    monkeypatch.setattr(paseo_mod, "which", lambda cmd: f"/bin/{cmd}")
    monkeypatch.setattr(paseo_mod, "run_json", fail)
    with pytest.raises(CollectorError) as info:
        collect_paseo()
    message = str(info.value)
    assert "\n" not in message
    assert "DAEMON_NOT_RUNNING" in message


def test_other_paseo_errors_keep_code_and_message():
    envelope = 'x: {"error": {"code": "BOOM", "message": "bad\\n  thing"}}'
    assert paseo_mod._short_error(envelope) == "paseo usage ls failed (BOOM): bad thing"
    assert paseo_mod._short_error("exit 1") == "exit 1"


@pytest.mark.parametrize(
    "value",
    [
        True,
        False,
        None,
        "42",
        "nan",
        "",
        [],
        {},
        float("nan"),
        float("inf"),
        float("-inf"),
        10**309,
        -(10**309),
        10**400,
    ],
)
def test_finite_float_rejects_invalid_values(value: object):
    assert _finite_float(value) is None


def test_finite_float_accepts_numbers_and_normalizes_negative_zero():
    assert _finite_float(0) == 0.0
    assert _finite_float(42) == 42.0
    assert _finite_float(12.5) == 12.5
    assert _finite_float(-3.5) == -3.5
    neg_zero = _finite_float(-0.0)
    assert neg_zero == 0.0
    assert neg_zero is not None and math.copysign(1.0, neg_zero) == 1.0


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("2026-10-21T16:41:24.973Z", datetime(2026, 10, 21, 16, 41, 24, 973000, tzinfo=timezone.utc)),
        ("2026-10-23T12:00:00+02:00", datetime(2026, 10, 23, 10, 0, 0, tzinfo=timezone.utc)),
        ("2026-10-23T10:00:00", datetime(2026, 10, 23, 10, 0, 0, tzinfo=timezone.utc)),
        ("2026-10-23 10:00:00", datetime(2026, 10, 23, 10, 0, 0, tzinfo=timezone.utc)),
        ("2026-10-23", datetime(2026, 10, 23, 0, 0, 0, tzinfo=timezone.utc)),
    ],
)
def test_safe_parse_dt_preserves_utc_timezone_semantics(raw: str, expected: datetime):
    assert _safe_parse_dt(raw) == expected


@pytest.mark.parametrize(
    "value",
    [
        None,
        12345,
        True,
        [],
        {},
        "",
        "   ",
        "not-a-date",
        "2026-13-45T00:00:00Z",
        "0001-01-01T00:00:00+01:00",
        "9999-12-31T23:59:59-01:00",
    ],
)
def test_safe_parse_dt_rejects_invalid_and_overflow_values(value: object):
    assert _safe_parse_dt(value) is None


def test_short_error_handles_mocked_recursion_error(monkeypatch):
    def boom(_text: str) -> object:
        raise RecursionError("max recursion depth exceeded")

    monkeypatch.setattr(paseo_mod.json, "loads", boom)
    message = 'prefix: {"error": {"code": "X", "message": "y"}}'
    assert paseo_mod._short_error(message) == message


def test_short_error_handles_deep_nesting_and_int_limit_value_error():
    deeply_nested = "prefix: " + ("{" * 2000) + ("}" * 2000)
    assert paseo_mod._short_error(deeply_nested) == deeply_nested

    huge_int_envelope = '{"x": ' + ("9" * 5000) + "}"
    with pytest.raises(ValueError):
        json.loads(huge_int_envelope)
    assert paseo_mod._short_error(huge_int_envelope) == huge_int_envelope


@pytest.mark.parametrize("bad_shape", ["weekly", {"a": 1}, 123, True, None])
def test_from_entry_ignores_non_list_windows_and_balances(bad_shape: object):
    account = _from_entry(_entry("claude", windows=bad_shape, balances=bad_shape))
    assert account is not None
    assert account.windows == []
    assert account.billing_kind == BillingKind.UNKNOWN
    assert len(account.notes) == 1


@pytest.mark.parametrize("bad_source_id", [123, True, ["claude"], {"id": "claude"}, None])
def test_from_entry_skips_non_str_source_id(bad_source_id: object):
    entry = _entry("claude")
    entry["sourceId"] = bad_source_id
    assert _from_entry(entry) is None


@pytest.mark.parametrize("bad_label", [123, True, ["a"], {"a": 1}, "", "   ", "\x1b\n\x07"])
def test_from_entry_requires_str_account_label_and_plan_label(bad_label: object):
    entry = _entry("claude", planLabel=bad_label)
    entry["account"] = {"label": bad_label}
    account = _from_entry(entry)
    assert account is not None
    assert account.account is None
    assert account.plan is None


def test_from_entry_sanitizes_control_chars_in_account_and_plan_labels():
    entry = _entry("claude", planLabel="Max\x1b[31m\n 20x\x07")
    entry["account"] = {"label": "user\x07@example.invalid\n"}
    account = _from_entry(entry)
    assert account is not None
    assert account.account == "user@example.invalid"
    assert account.plan == "Max[31m 20x"


def test_from_entry_falls_back_when_successful_at_invalid():
    entry = _entry("claude")
    entry["successfulAt"] = "0001-01-01T00:00:00+01:00"
    account = _from_entry(entry)
    assert account is not None
    assert account.collected_at == datetime(2026, 10, 21, 16, 41, 24, 850000, tzinfo=timezone.utc)

    entry["successfulAt"] = "not-a-date"
    entry["fetchedAt"] = 12345
    account_none = _from_entry(entry)
    assert account_none is not None
    assert account_none.collected_at is None


@pytest.mark.parametrize(
    "bad_num",
    [True, False, float("nan"), float("inf"), float("-inf"), "50", 10**309, -(10**309)],
)
def test_window_drops_entries_with_only_invalid_numbers(bad_num: object):
    assert _window("claude", {"id": "weekly", "usedPct": bad_num, "remainingPct": bad_num}) is None


def test_window_normalizes_negative_zero_and_clamps_derived_remaining():
    zero_win = _window("claude", {"id": "weekly", "usedPct": -0.0, "remainingPct": -0.0})
    assert zero_win is not None
    assert zero_win.used_percent is not None and math.copysign(1.0, zero_win.used_percent) == 1.0
    assert zero_win.remaining_percent is not None and math.copysign(1.0, zero_win.remaining_percent) == 1.0

    neg_used = _window("claude", {"id": "weekly", "usedPct": -1e308})
    assert neg_used is not None
    assert neg_used.remaining_percent == 100.0

    huge_used = _window("claude", {"id": "weekly", "usedPct": 1e308})
    assert huge_used is not None
    assert huge_used.remaining_percent == 0.0

    fallback_rem = _window("claude", {"id": "weekly", "usedPct": 30, "remainingPct": float("nan")})
    assert fallback_rem is not None
    assert fallback_rem.remaining_percent == 70.0

    fallback_used = _window("claude", {"id": "weekly", "usedPct": 10**309, "remainingPct": 25})
    assert fallback_used is not None
    assert fallback_used.used_percent is None
    assert fallback_used.remaining_percent == 25.0


@pytest.mark.parametrize("result", [OverflowError("boom"), float("nan"), float("inf"), -0.0])
def test_window_guards_remaining_subtraction_edge_cases(monkeypatch, result: object):
    class WeirdFloat(float):
        def __rsub__(self, other: float) -> float:
            if isinstance(result, Exception):
                raise result
            return float(result)  # type: ignore[arg-type]

    orig_finite_float = paseo_mod._finite_float
    monkeypatch.setattr(
        paseo_mod,
        "_finite_float",
        lambda val: WeirdFloat(val) if val == 42 else orig_finite_float(val),
    )
    window = _window("claude", {"id": "weekly", "usedPct": 42})
    assert window is not None
    if result == -0.0 and not isinstance(result, bool):
        assert window.remaining_percent == 0.0
        assert window.remaining_percent is not None and math.copysign(1.0, window.remaining_percent) == 1.0
    else:
        assert window.remaining_percent is None


def test_window_handles_non_str_and_control_chars_and_bad_resets_at():
    non_str = _window("codex", {"id": 123, "label": ["bad"], "usedPct": 10, "resetsAt": "9999-12-31T23:59:59-01:00"})
    assert non_str is not None
    assert non_str.label == "Codex quota"
    assert non_str.window_minutes is None
    assert non_str.resets_at is None

    ctrl_model = _window("claude", {"id": "weekly_model_fable\x07", "label": "Fable", "usedPct": 100})
    assert ctrl_model is not None
    assert ctrl_model.label == "Claude Code weekly — Unknown model"

    ctrl_other = _window("codex", {"id": "weekly\x1b[31m\n", "label": 456, "usedPct": 10})
    assert ctrl_other is not None
    assert "\x1b" not in ctrl_other.label and "\n" not in ctrl_other.label
    assert ctrl_other.label == "Codex weekly[31m"
    assert ctrl_other.window_minutes is None

    ctrl_copilot = _window("copilot", {"id": "premium\x07", "label": "Premium\x1b[31m requests\n", "usedPct": 50})
    assert ctrl_copilot is not None
    assert "\x1b" not in ctrl_copilot.label and "\n" not in ctrl_copilot.label
    assert ctrl_copilot.label == "GitHub Copilot Premium[31m requests"


def test_balance_note_hardening():
    assert _balance_note({"id": "credits", "remaining": True, "used": False, "unit": "credits"}) is None
    assert _balance_note({"id": "credits", "remaining": float("nan"), "used": 10**309, "unit": "usd"}) is None
    assert _balance_note({"id": "credits", "remaining": float("inf"), "used": -0.0, "unit": "credits"}) == (
        "paseo balance credits: 0 credits used"
    )
    assert _balance_note({"id": "credits", "remaining": -0.0, "unit": "credits"}) == (
        "paseo balance credits: 0 credits left"
    )
    assert _balance_note({"id": 123, "remaining": 5, "unit": ["usd"]}) == "paseo balance unknown: 5 left"
    assert _balance_note({"id": "\x1b\n\x07", "used": 2, "unit": "\x00\x07"}) == "paseo balance unknown: 2 used"
    note = _balance_note({"id": "plan\x1b[31m\n", "remaining": 1.5, "unit": "usd\x07\n"})
    assert note == "paseo balance plan[31m: 1.5 usd left"
