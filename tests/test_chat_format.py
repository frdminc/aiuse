"""Tests for the deterministic rich chat-format renderer (``--for-chat``).

Covers the full spec from https://github.com/frdminc/aiuse/issues/29:
- Status emoji with severity aggregation (remaining-% × pace)
- Pace interpretation language
- Section grouping (subscription / prepaid / long-cycle / action)
- Governing-window warnings
- Account labels
- Deterministic ordering
- No ANSI codes, no hard wraps
"""

from __future__ import annotations

import math
from datetime import datetime, timedelta, timezone, tzinfo
from types import MappingProxyType
from typing import Any

from aiuse.chat_format import (
    EMOJI_GREEN,
    EMOJI_ORANGE,
    EMOJI_PREPAID,
    EMOJI_RED,
    EMOJI_YELLOW,
    _alert_pace,
    _apply_governing_warnings,
    _build_action_items,
    _chat_deadline,
    _format_remaining,
    _grant_fragment,
    _monthly_pacing_note,
    _normalize_utc,
    _pace_emoji,
    _prepaid_sort_key,
    _projected_exhaustion_before_reset,
    _projection_disagrees_with_ratio,
    _remaining_emoji,
    _render_prepaid_row,
    _safe_days_until_reset,
    _safe_dt_lt,
    _safe_exhaustion_lead_seconds,
    _safe_format_clock,
    _safe_overall_pace,
    _safe_timestamp,
    _safe_window_pace,
    _select_long_cycle_highlights,
    _WindowRow,
    pace_interpretation,
    render_chat_report,
    status_emoji,
)
from aiuse.models import (
    AccountUsage,
    BillingKind,
    PaceProfile,
    QuotaWindow,
    RoutingContext,
    Snapshot,
    Urgency,
    UsageCredits,
    UseOrLoseAlert,
)

# -----------------------------------------------------------------------
# Fixtures
# -----------------------------------------------------------------------

NOW = datetime(2026, 8, 4, 1, 0, 0, tzinfo=timezone.utc)


def _window(
    label: str = "weekly",
    remaining: float = 50.0,
    resets_hours: float = 48.0,
    window_minutes: int = 10080,
) -> QuotaWindow:
    return QuotaWindow(
        label=label,
        remaining_percent=remaining,
        resets_at=NOW + __import__("datetime").timedelta(hours=resets_hours),
        window_minutes=window_minutes,
    )


def _account(
    provider: str = "claude",
    account: str | None = "user@example.com",
    windows: list[QuotaWindow] | None = None,
    billing_kind: BillingKind = BillingKind.SUBSCRIPTION_WINDOW,
    balance_usd: float | None = None,
    error: str | None = None,
) -> AccountUsage:
    return AccountUsage(
        source="test",
        provider=provider,
        account=account,
        billing_kind=billing_kind,
        windows=windows or [_window()],
        balance_usd=balance_usd,
        error=error,
    )


def _alert(
    provider: str = "claude",
    account: str | None = "user@example.com",
    window_label: str = "weekly",
    remaining: float = 50.0,
    kind: str = "burn",
    urgency: Urgency = Urgency.MEDIUM,
    pace_ratio: float | None = None,
    projected_used_fraction: float | None = None,
    projected_exhaust_at: datetime | None = None,
    projected_waste_fraction: float | None = None,
    has_overage: bool = False,
    window_minutes: int | None = 10080,
) -> UseOrLoseAlert:
    pace = None
    if pace_ratio is not None:
        pace = PaceProfile(
            elapsed_fraction=0.5,
            used_fraction=0.5,
            pace_ratio=pace_ratio,
            projected_used_fraction=projected_used_fraction,
            projected_waste_fraction=projected_waste_fraction,
            projected_waste_usd=None,
            projected_exhaust_at=projected_exhaust_at,
            has_overage=has_overage,
        )
    return UseOrLoseAlert(
        urgency=urgency,
        provider=provider,
        account=account,
        window_label=window_label,
        remaining_percent=remaining,
        days_until_reset=2.0,
        plan=None,
        message=f"Test alert for {provider}",
        source="test",
        score=50.0,
        kind=kind,
        pace=pace,
        window_minutes=window_minutes,
    )


def _snapshot(
    accounts: list[AccountUsage] | None = None,
    collected_at: datetime | None = None,
    collector_errors: list[str] | None = None,
) -> Snapshot:
    return Snapshot(
        collected_at=collected_at or NOW,
        accounts=accounts or [],
        collector_errors=collector_errors or [],
    )


# -----------------------------------------------------------------------
# 1. Status emoji thresholds
# -----------------------------------------------------------------------


class TestStatusEmoji:
    """Spec §1: Severity aggregation from remaining-% and pace."""

    def test_green_high_remaining(self):
        assert status_emoji(80.0) == EMOJI_GREEN

    def test_yellow_moderate(self):
        assert status_emoji(50.0) == EMOJI_YELLOW

    def test_orange_low(self):
        assert status_emoji(15.0) == EMOJI_ORANGE

    def test_red_critical(self):
        assert status_emoji(5.0) == EMOJI_RED

    def test_boundary_70_is_green(self):
        assert status_emoji(70.0) == EMOJI_GREEN

    def test_boundary_69_is_yellow(self):
        assert status_emoji(69.99) == EMOJI_YELLOW

    def test_boundary_25_is_yellow(self):
        assert status_emoji(25.0) == EMOJI_YELLOW

    def test_boundary_24_is_orange(self):
        assert status_emoji(24.99) == EMOJI_ORANGE

    def test_boundary_10_is_orange(self):
        assert status_emoji(10.0) == EMOJI_ORANGE

    def test_boundary_9_is_red(self):
        assert status_emoji(9.99) == EMOJI_RED

    def test_zero_is_red(self):
        assert status_emoji(0.0) == EMOJI_RED

    # Pace overrides.
    def test_pace_override_high_pace_65_remaining(self):
        """65% remaining, 1.5× pace → 🟠 (pace overrides to orange)."""
        assert status_emoji(65.0, 1.50) == EMOJI_ORANGE

    def test_pace_override_moderate_pace(self):
        """65% remaining, 1.18× pace → 🟡 (pace → yellow, matches remaining)."""
        assert status_emoji(65.0, 1.18) == EMOJI_YELLOW

    def test_pace_low_remaining_high(self):
        """65% remaining, 0.6× pace → 🟡 (pace → green, remaining → yellow wins)."""
        assert status_emoji(65.0, 0.60) == EMOJI_YELLOW

    def test_pace_low_remaining_high_green(self):
        """72% remaining, 0.38× pace → 🟢 (both green)."""
        assert status_emoji(72.0, 0.38) == EMOJI_GREEN

    def test_zero_overrides_low_pace(self):
        """0% remaining, 0.4× pace → 🔴 (zero always wins)."""
        assert status_emoji(0.0, 0.40) == EMOJI_RED

    def test_no_pace_override_normal_range(self):
        """Normal pace range (0.80-1.10) gives no override."""
        assert status_emoji(50.0, 0.95) == EMOJI_YELLOW


# -----------------------------------------------------------------------
# 2. Pace interpretation language
# -----------------------------------------------------------------------


class TestPaceInterpretation:
    """Spec §4: Pace interpretation language with threshold lookup."""

    def test_no_pace(self):
        assert pace_interpretation(None, None) is None

    def test_projected_exhaustion(self):
        pace = PaceProfile(
            elapsed_fraction=0.5,
            used_fraction=0.8,
            pace_ratio=1.47,
            projected_used_fraction=1.2,
            projected_waste_fraction=None,
            projected_waste_usd=None,
            projected_exhaust_at=None,
        )
        result = pace_interpretation(pace, NOW)
        assert result == "Projected to exhaust before reset"
        assert "1.47×" not in (result or "")

    def test_projected_exhaustion_with_overage(self):
        pace = PaceProfile(
            elapsed_fraction=0.5,
            used_fraction=0.8,
            pace_ratio=1.47,
            projected_used_fraction=1.2,
            projected_waste_fraction=None,
            projected_waste_usd=None,
            projected_exhaust_at=None,
            has_overage=True,
        )
        result = pace_interpretation(pace, NOW)
        assert "overage may create real spending" in result
        assert "Projected to exhaust before reset" in result

    def test_no_overage_no_spending(self):
        pace = PaceProfile(
            elapsed_fraction=0.5,
            used_fraction=0.8,
            pace_ratio=1.47,
            projected_used_fraction=1.2,
            projected_waste_fraction=None,
            projected_waste_usd=None,
            projected_exhaust_at=None,
            has_overage=False,
        )
        result = pace_interpretation(pace, NOW)
        assert "overage" not in result
        assert "Projected to exhaust before reset" in result

    def test_waste_from_fraction(self):
        pace = PaceProfile(
            elapsed_fraction=0.5,
            used_fraction=0.3,
            pace_ratio=0.60,
            projected_used_fraction=0.60,
            projected_waste_fraction=0.40,
            projected_waste_usd=None,
            projected_exhaust_at=None,
        )
        assert pace_interpretation(pace, NOW) is None

    def test_low_pace(self):
        pace = PaceProfile(
            elapsed_fraction=0.5,
            used_fraction=0.3,
            pace_ratio=0.50,
            projected_used_fraction=0.60,
            projected_waste_fraction=0.10,
            projected_waste_usd=None,
            projected_exhaust_at=None,
        )
        assert pace_interpretation(pace, NOW) is None

    def test_significantly_ahead(self):
        pace = PaceProfile(
            elapsed_fraction=0.5,
            used_fraction=0.7,
            pace_ratio=1.40,
            projected_used_fraction=0.95,
            projected_waste_fraction=None,
            projected_waste_usd=None,
            projected_exhaust_at=None,
        )
        assert pace_interpretation(pace, NOW) is None

    def test_slightly_ahead(self):
        pace = PaceProfile(
            elapsed_fraction=0.5,
            used_fraction=0.6,
            pace_ratio=1.15,
            projected_used_fraction=0.85,
            projected_waste_fraction=None,
            projected_waste_usd=None,
            projected_exhaust_at=None,
        )
        assert pace_interpretation(pace, NOW) is None

    def test_on_pace(self):
        pace = PaceProfile(
            elapsed_fraction=0.5,
            used_fraction=0.5,
            pace_ratio=1.0,
            projected_used_fraction=0.95,
            projected_waste_fraction=0.05,
            projected_waste_usd=None,
            projected_exhaust_at=None,
        )
        assert pace_interpretation(pace, NOW) is None


# -----------------------------------------------------------------------
# 3. Deadline formatting
# -----------------------------------------------------------------------


class TestChatDeadline:
    """Chat-specific deadline formatting."""

    def test_none(self):
        assert _chat_deadline(None) == "reset time unavailable"

    def test_zero(self):
        assert _chat_deadline(0) == "reset imminent"

    def test_negative(self):
        assert _chat_deadline(-0.5) == "reset imminent"

    def test_hours(self):
        result = _chat_deadline(0.5)  # 12 hours
        assert "12h" in result

    def test_hours_with_minutes(self):
        result = _chat_deadline(0.22)  # ~5h 17m
        assert "h" in result

    def test_days(self):
        result = _chat_deadline(3.0)
        assert "3d" in result

    def test_days_with_hours(self):
        result = _chat_deadline(2.5)  # 2d 12h
        assert "2d" in result
        assert "12h" in result


class TestFormatRemaining:
    def test_zero(self):
        assert _format_remaining(0.0) == "0%"

    def test_fraction(self):
        assert _format_remaining(0.5) == "<1%"

    def test_normal(self):
        assert _format_remaining(74.0) == "74%"


# -----------------------------------------------------------------------
# 4. Governing-window warnings
# -----------------------------------------------------------------------


class TestGoverningWarnings:
    """Spec §3: Governing window exhausted, siblings have capacity."""

    def test_warning_on_exhausted_governing(self):
        monthly = _window("monthly", remaining=0.0, resets_hours=168, window_minutes=43200)
        weekly = _window("weekly", remaining=100.0, resets_hours=168, window_minutes=10080)
        five_h = _window("5h", remaining=100.0, resets_hours=5, window_minutes=300)

        rows = [
            _WindowRow("opencode_go", None, five_h, None),
            _WindowRow("opencode_go", None, weekly, None),
            _WindowRow("opencode_go", None, monthly, None),
        ]
        _apply_governing_warnings(rows)

        # Monthly row should have the warning.
        monthly_row = [r for r in rows if r.window.label == "monthly"][0]
        assert monthly_row.governing_warning is not None
        assert "exhausted 'monthly' budget" in monthly_row.governing_warning

        # Shorter windows should NOT have warnings.
        for r in rows:
            if r.window.label != "monthly":
                assert r.governing_warning is None

    def test_no_warning_when_governing_has_capacity(self):
        monthly = _window("monthly", remaining=50.0, resets_hours=168, window_minutes=43200)
        weekly = _window("weekly", remaining=100.0, resets_hours=168, window_minutes=10080)

        rows = [
            _WindowRow("opencode_go", None, weekly, None),
            _WindowRow("opencode_go", None, monthly, None),
        ]
        _apply_governing_warnings(rows)

        for r in rows:
            assert r.governing_warning is None

    def test_no_warning_when_single_window(self):
        monthly = _window("monthly", remaining=0.0, resets_hours=168, window_minutes=43200)
        rows = [_WindowRow("opencode_go", None, monthly, None)]
        _apply_governing_warnings(rows)
        assert rows[0].governing_warning is None

    def test_no_warning_when_all_exhausted(self):
        monthly = _window("monthly", remaining=0.0, resets_hours=168, window_minutes=43200)
        weekly = _window("weekly", remaining=0.0, resets_hours=168, window_minutes=10080)

        rows = [
            _WindowRow("opencode_go", None, weekly, None),
            _WindowRow("opencode_go", None, monthly, None),
        ]
        _apply_governing_warnings(rows)
        for r in rows:
            assert r.governing_warning is None


# -----------------------------------------------------------------------
# 5. Long-cycle highlight selection
# -----------------------------------------------------------------------


class TestLongCycleHighlights:
    """Spec §2: Monthly/long-cycle section is a derived highlight."""

    def test_monthly_window_selected(self):
        monthly = _window("monthly", remaining=50.0, window_minutes=43200)
        row = _WindowRow("provider", None, monthly, None)
        selected = _select_long_cycle_highlights([row], [])
        assert len(selected) == 1

    def test_weekly_non_alerted_included(self):
        weekly = _window("weekly", remaining=80.0, window_minutes=10080)
        row = _WindowRow("provider", None, weekly, None)
        selected = _select_long_cycle_highlights([row], [])
        assert len(selected) == 1

    def test_weekly_conserve_included(self):
        weekly = _window("weekly", remaining=20.0, window_minutes=10080)
        alert = _alert(kind="conserve", remaining=20.0, urgency=Urgency.HIGH)
        row = _WindowRow("claude", "user@example.com", weekly, alert)
        selected = _select_long_cycle_highlights([row], [alert])
        assert len(selected) == 1

    def test_weekly_with_high_waste_included(self):
        weekly = _window("weekly", remaining=80.0, window_minutes=10080)
        alert = _alert(
            kind="burn",
            remaining=80.0,
            pace_ratio=0.5,
            projected_waste_fraction=0.40,
        )
        row = _WindowRow("claude", "user@example.com", weekly, alert)
        selected = _select_long_cycle_highlights([row], [alert])
        assert len(selected) == 1


# -----------------------------------------------------------------------
# 6. Action items
# -----------------------------------------------------------------------


class TestActionItems:
    """Spec §7: Deterministic action section."""

    def test_conserve_alert(self):
        alerts = [_alert(kind="conserve", remaining=15.0, urgency=Urgency.HIGH)]
        items = _build_action_items(alerts)
        assert len(items) >= 1
        assert "Conserve" in items[0]

    def test_burn_alert(self):
        alerts = [
            _alert(
                kind="burn",
                remaining=80.0,
                urgency=Urgency.MEDIUM,
                pace_ratio=0.5,
            )
        ]
        items = _build_action_items(alerts)
        assert len(items) >= 1
        assert "wasted" in items[0] or "capacity" in items[0]

    def test_max_5_items(self):
        alerts = [
            _alert(
                provider=f"provider_{i}",
                account=f"acct_{i}@example.com",
                kind="conserve",
                remaining=10.0,
                urgency=Urgency.HIGH,
            )
            for i in range(10)
        ]
        items = _build_action_items(alerts)
        assert len(items) <= 5

    def test_dedup_same_pool(self):
        alerts = [
            _alert(window_label="weekly", kind="conserve", remaining=10.0, urgency=Urgency.HIGH),
            _alert(window_label="5h", kind="conserve", remaining=5.0, urgency=Urgency.HIGH),
        ]
        items = _build_action_items(alerts)
        # Same provider+account should be deduped.
        assert len(items) == 1

    def test_routing_action_aliasing(self):
        # Hermes uses 'openai-codex', aiuse account uses 'codex'
        routing = RoutingContext(
            primary_model="gpt-5",
            primary_provider="openai-codex",
        )
        weekly = _window("weekly", remaining=49.0, window_minutes=10080)
        row = _WindowRow("codex", "user@example.com", weekly, None)
        items = _build_action_items([], routing_context=routing, sub_rows=[row])
        assert len(items) >= 1
        assert "Keep openai as primary" in items[0]
        assert "49%" in items[0]

    def test_prepaid_excluded(self):
        alerts = [
            _alert(kind="prepaid", remaining=50.0, urgency=Urgency.MEDIUM),
        ]
        items = _build_action_items(alerts)
        assert len(items) == 0


# -----------------------------------------------------------------------
# 7. Full renderer
# -----------------------------------------------------------------------


class TestRenderChatReport:
    """Integration tests for the full ``render_chat_report``."""

    def test_no_ansi_codes(self):
        """Spec: no ANSI escape sequences."""
        snap = _snapshot([_account()])
        alerts = [_alert()]
        output = render_chat_report(snap, alerts)
        assert "\033[" not in output
        assert "\x1b[" not in output

    def test_has_header(self):
        snap = _snapshot([_account()])
        output = render_chat_report(snap, [])
        assert "AI USAGE" in output
        assert "🤖" in output

    def test_subscription_section(self):
        snap = _snapshot([_account()])
        alerts = [_alert()]
        output = render_chat_report(snap, alerts)
        assert "SUBSCRIPTION WINDOWS" in output

    def test_prepaid_section(self):
        acc = _account(
            provider="deepseek",
            billing_kind=BillingKind.PREPAID_BALANCE,
            balance_usd=4.03,
            windows=[],
        )
        snap = _snapshot([acc])
        output = render_chat_report(snap, [])
        assert "PREPAID" in output
        assert "↓ $4.03 prepaid" in output
        assert "no expiry" not in output
        assert EMOJI_PREPAID in output

    def test_negative_prepaid_warning(self):
        acc = _account(
            provider="opencode_zen",
            billing_kind=BillingKind.PREPAID_BALANCE,
            balance_usd=-0.04,
            windows=[],
        )
        snap = _snapshot([acc])
        output = render_chat_report(snap, [])
        assert "↓ $-0.04 prepaid" in output
        assert "no expiry" not in output
        assert "negative reported" in output

    def test_zero_prepaid_balance(self):
        acc = _account(
            provider="opencode_zen",
            billing_kind=BillingKind.PREPAID_BALANCE,
            balance_usd=0.00,
            windows=[],
        )
        snap = _snapshot([acc])
        output = render_chat_report(snap, [])
        assert "empty" in output
        assert "$0.00" not in output
        assert "Negative balance" not in output

    def test_account_email_shown(self):
        """One person on the board does not need the account repeated in every heading."""
        acc = _account(account="djbclark@gmail.com")
        snap = _snapshot([acc])
        output = render_chat_report(snap, [])
        assert "djbclark@gmail.com" not in output

    def test_two_accounts_stay_in_the_heading(self):
        first = _account(account="one@gmail.com")
        second = _account(provider="codex", account="two@example.com")
        snap = _snapshot([first, second])
        output = render_chat_report(snap, [])
        assert "one@gmail.com" in output
        assert "two@example.com" in output

    def test_account_omitted_when_none(self):
        """Spec §10: omit (default) when no real account identity."""
        acc = _account(account=None)
        snap = _snapshot([acc])
        output = render_chat_report(snap, [])
        assert "(default)" not in output

    def test_continuation_markers(self):
        """All sub-lines use ↳ continuation markers."""
        snap = _snapshot([_account()])
        alerts = [_alert(pace_ratio=1.0)]
        output = render_chat_report(snap, alerts)
        # Every non-heading detail line should have ↳
        for line in output.split("\n"):
            stripped = line.strip()
            if stripped and not stripped.startswith(
                ("🤖", "📊", "📅", "💳", "📌", "⚠️", "ℹ️", "━", "🟢", "🟡", "🟠", "🔴", "No ", "")
            ):
                if stripped and not stripped.startswith("**"):
                    assert "↳" in stripped, f"Missing ↳ in detail line: {stripped!r}"

    def test_governing_warning_in_output(self):
        """Governing-budget warning appears in the rendered output."""
        monthly = _window("monthly", remaining=0.0, resets_hours=168, window_minutes=43200)
        weekly = _window("weekly", remaining=100.0, resets_hours=168, window_minutes=10080)
        acc = _account(
            provider="opencode_go",
            account=None,
            windows=[monthly, weekly],
        )
        snap = _snapshot([acc])
        output = render_chat_report(snap, [])
        assert "exhausted 'monthly' budget" in output

    def test_action_section_appears(self):
        alerts = [
            _alert(kind="conserve", remaining=10.0, urgency=Urgency.HIGH),
        ]
        snap = _snapshot([_account()])
        output = render_chat_report(snap, alerts)
        assert "ACTION" in output

    def test_errors_section(self):
        snap = _snapshot(
            accounts=[_account(error="timeout")],
            collector_errors=["cswap: connection refused"],
        )
        output = render_chat_report(snap, [])
        assert "ERRORS" in output
        assert "connection refused" in output

    def test_empty_snapshot(self):
        snap = _snapshot()
        output = render_chat_report(snap, [])
        assert "No usage data collected" in output

    def test_multiple_providers_sorted(self):
        """Worst-first ordering: red before green."""
        red_acc = _account(
            provider="opencode_go",
            account=None,
            windows=[_window("monthly", remaining=5.0, window_minutes=43200)],
        )
        green_acc = _account(
            provider="claude",
            account="user@example.com",
            windows=[_window("weekly", remaining=80.0, window_minutes=10080)],
        )
        snap = _snapshot([green_acc, red_acc])
        output = render_chat_report(snap, [])
        # Red should appear before green in the subscription section.
        red_pos = output.index(EMOJI_RED)
        green_pos = output.index(EMOJI_GREEN)
        assert red_pos < green_pos

    def test_bold_markdown(self):
        """Section headings use **bold** markdown."""
        snap = _snapshot([_account()])
        output = render_chat_report(snap, [])
        assert "**SUBSCRIPTION WINDOWS**" in output

    def test_pace_line_present(self):
        """Pace data is rendered in window code span and header."""
        acc = _account()
        alert = _alert(pace_ratio=1.15)
        snap = _snapshot([acc])
        output = render_chat_report(snap, [alert])
        assert "pace " in output
        assert "1.15×" not in output
        assert "Pace:" not in output


# -----------------------------------------------------------------------
# 8. Monthly pacing note
# -----------------------------------------------------------------------


class TestMonthlyPacingNote:
    """Spec §8: Emit when important providers lack monthly data."""

    def test_note_when_weekly_only_in_longcycle(self):
        weekly = _window("weekly", remaining=30.0, window_minutes=10080)
        alert = _alert(kind="conserve", remaining=30.0)
        row = _WindowRow("claude", "user@example.com", weekly, alert)
        note = _monthly_pacing_note([row], [row])
        assert note is not None
        assert "weekly" in note

    def test_no_note_when_monthly_exists(self):
        monthly = _window("monthly", remaining=50.0, window_minutes=43200)
        row = _WindowRow("claude", None, monthly, None)
        note = _monthly_pacing_note([row], [row])
        assert note is None

    def test_no_note_when_no_longcycle(self):
        weekly = _window("weekly", remaining=80.0, window_minutes=10080)
        row = _WindowRow("claude", None, weekly, None)
        note = _monthly_pacing_note([row], [])
        assert note is None


def _cross_format_snapshot():
    from datetime import timedelta

    from aiuse.models import AccountUsage, BillingKind, QuotaWindow, Snapshot, utcnow

    now = utcnow()
    return Snapshot(
        collected_at=now,
        accounts=[
            AccountUsage(
                provider="claude",
                source="cswap",
                account="me@gmail.com",
                billing_kind=BillingKind.SUBSCRIPTION_WINDOW,
                windows=[
                    QuotaWindow(
                        label="Claude Code weekly",
                        used_percent=75.0,
                        remaining_percent=25.0,
                        resets_at=now + timedelta(days=3),
                        window_minutes=10080,
                    )
                ],
            )
        ],
    )


def test_all_three_formats_report_the_same_percentage():
    """`aiuse`, `--for-chat` and `--json` must not disagree about one window.

    The table prints consumption, chat prints headroom and the JSON carries
    both. They are three views of one number, so pin them together — this is
    the assertion that catches one format being changed without the others.
    """
    import json as _json

    from aiuse.chat_format import render_chat_report
    from aiuse.report import render_clock_matrix

    snap = _cross_format_snapshot()
    alerts = []

    table = render_clock_matrix(alerts, snapshot=snap, color=False, width=120)
    chat = render_chat_report(snap, alerts)
    payload = _json.loads(_json.dumps(snap.to_dict()))

    window = payload["accounts"][0]["windows"][0]
    assert window["used_percent"] == 75.0
    assert window["remaining_percent"] == 25.0

    # Table states consumption and headroom together, labeled per cell.
    assert "75u/25l" in table
    assert "percent used / percent left" in table
    # Chat states headroom and labels its own.
    assert "25% left" in chat


def test_json_alerts_expose_both_percentage_conventions():
    """A JSON consumer must not have to guess which convention it is reading."""
    alert = UseOrLoseAlert(
        urgency=Urgency.HIGH,
        provider="claude",
        account="me@gmail.com",
        window_label="Claude Code weekly",
        remaining_percent=25.0,
        days_until_reset=3.0,
        plan=None,
        message="burn",
        source="cswap",
        score=50.0,
        kind="burn",
    )
    d = alert.to_dict()
    assert d["remaining_percent"] == 25.0
    assert d["used_percent"] == 75.0
    assert d["used_percent"] + d["remaining_percent"] == 100.0


def test_pace_below_sustainable_is_never_projected_to_exhaust():
    """Regression: "`0.00×` normal — projected to exhaust before reset".

    `projected_exhaust_at` is set even for windows being consumed slower than
    sustainably, so the phrase contradicted the ratio printed beside it.
    """
    from datetime import timedelta

    from aiuse.chat_format import pace_interpretation
    from aiuse.models import utcnow

    now = utcnow()
    resets = now + timedelta(days=6)
    for ratio in (0.0, 0.6, 0.99):
        pace = PaceProfile(
            elapsed_fraction=0.1,
            used_fraction=0.0,
            pace_ratio=ratio,
            projected_used_fraction=0.05,
            projected_waste_fraction=0.9,
            projected_waste_usd=None,
            projected_exhaust_at=now + timedelta(hours=1),
        )
        line = pace_interpretation(pace, resets)
        assert line is None or "projected to exhaust" not in line.lower(), f"ratio {ratio}: {line}"

    # At or above sustainable pace the warning is still allowed through.
    fast = PaceProfile(
        elapsed_fraction=0.1,
        used_fraction=0.5,
        pace_ratio=3.0,
        projected_used_fraction=0.9,
        projected_waste_fraction=0.0,
        projected_waste_usd=None,
        projected_exhaust_at=now + timedelta(hours=1),
    )
    assert "projected to exhaust" in (pace_interpretation(fast, resets) or "").lower()


def test_exhausted_window_is_not_described_as_conserve():
    """0% left has nothing to conserve — say the same thing the table's `empty` tag does."""
    from aiuse.chat_format import _build_action_items

    alert = UseOrLoseAlert(
        urgency=Urgency.HIGH,
        provider="codex",
        account="me@gmail.com",
        window_label="Codex weekly quota (2)",
        remaining_percent=0.0,
        days_until_reset=5.9,
        plan=None,
        message="exhausted",
        source="codexbar",
        score=90.0,
        kind="conserve",
    )
    items = _build_action_items([alert])
    assert items
    assert any("exhausted" in item for item in items)
    assert not any("Conserve" in item for item in items)


def test_history_driven_projection_names_its_source():
    """When projection and ratio disagree, say which one is talking.

    `projected_used_fraction` blends learned history burn rates; `pace_ratio`
    describes the current window. A window idle right now can legitimately be
    projected to exhaust, but the sentence must not read as though the printed
    ratio implied it.
    """
    from datetime import timedelta

    from aiuse.chat_format import pace_interpretation
    from aiuse.models import utcnow

    now = utcnow()
    pace = PaceProfile(
        elapsed_fraction=0.1,
        used_fraction=0.0,
        pace_ratio=0.0,
        projected_used_fraction=1.0,  # history says it always burns out
        projected_waste_fraction=0.0,
        projected_waste_usd=None,
        projected_exhaust_at=now + timedelta(days=1),
        learned_sample_count=10,
    )
    line = pace_interpretation(pace, now + timedelta(days=6))
    assert line is not None
    assert "0.00×" not in line
    assert "history projects exhaustion" in line.lower()
    # The bare claim, which would contradict the 0.00× beside it, is gone.
    assert "normal — projected to exhaust" not in line


# -----------------------------------------------------------------------
# Pool grouping: one chat entry per account/pool, matching the usage table
# -----------------------------------------------------------------------


def _antigravity_snapshot():
    """One agy account with both pools on both clocks — four windows."""
    return Snapshot(
        collected_at=NOW,
        accounts=[
            _account(
                provider="antigravity",
                account="me@gmail.com",
                windows=[
                    _window("Gemini 5-hour", remaining=72.0, resets_hours=4, window_minutes=300),
                    _window("Gemini weekly", remaining=82.0, resets_hours=140, window_minutes=10080),
                    _window("Claude/GPT 5-hour", remaining=100.0, resets_hours=5, window_minutes=300),
                    _window("Claude/GPT weekly", remaining=100.0, resets_hours=140, window_minutes=10080),
                ],
            )
        ],
    )


class TestPoolGrouping:
    """``--for-chat`` renders one entry per account/pool, not per window."""

    def test_independent_pools_render_as_two_entries(self):
        """agy's four windows collapse to two headings, one per pool.

        This is the disagreement the grouping exists to remove: the usage
        table showed two rows for agy while chat showed four entries.
        """
        output = render_chat_report(_antigravity_snapshot(), [])
        headings = [ln for ln in output.splitlines() if ln.startswith(("🟢", "🟡", "🟠", "🔴"))]
        assert len(headings) == 2
        assert any("gemini" in h for h in headings)
        assert any("claude/gpt" in h for h in headings)

    def test_entry_count_matches_table_row_count(self):
        """The two formats must agree on how many things there are."""
        from aiuse.report import render_clock_matrix

        snap = _antigravity_snapshot()
        chat = render_chat_report(snap, [])
        table = render_clock_matrix([], snapshot=snap, color=False, width=120)

        chat_entries = len([ln for ln in chat.splitlines() if ln.startswith(("🟢", "🟡", "🟠", "🔴"))])
        table_rows = len([ln for ln in table.splitlines() if "antigravity" in ln])
        assert chat_entries == table_rows == 2

    def test_pool_windows_are_listed_shortest_clock_first(self):
        """Mirrors the table's 5H → WEEK → MONTH column order."""
        output = render_chat_report(_antigravity_snapshot(), [])
        assert output.index("5-hour — `72% left") < output.index("weekly — `82% left")

    def test_pool_prefix_is_stripped_from_window_labels(self):
        """The heading already says ``gemini``; the line need not repeat it."""
        output = render_chat_report(_antigravity_snapshot(), [])
        assert "   ↳ 5-hour — `72% left" in output
        assert "Gemini 5-hour —" not in output

    def test_single_window_pool_keeps_the_compact_form(self):
        """One window means no sub-list: the label stays in the heading."""
        snap = Snapshot(
            collected_at=NOW,
            accounts=[_account(windows=[_window("Claude Code weekly", remaining=50.0)])],
        )
        output = render_chat_report(snap, [])
        assert "**claude · Claude Code weekly**" in output
        # No per-window sub-line: the status follows the heading directly.
        assert "Claude Code weekly — `" not in output

    def test_shared_pool_windows_merge_into_one_entry(self):
        """A 5-hour carved out of a weekly is one budget, so one entry."""
        snap = Snapshot(
            collected_at=NOW,
            accounts=[
                _account(
                    windows=[
                        _window("Claude Code 5-hour", remaining=0.0, resets_hours=3, window_minutes=300),
                        _window("Claude Code weekly", remaining=94.0, resets_hours=160, window_minutes=10080),
                    ]
                )
            ],
        )
        output = render_chat_report(snap, [])
        headings = [ln for ln in output.splitlines() if ln.startswith(("🟢", "🟡", "🟠", "🔴"))]
        assert len(headings) == 1
        assert "Claude Code 5-hour — `0% left" in output
        assert "Claude Code weekly — `94% left" in output

    def test_entry_emoji_is_the_worst_of_its_windows(self):
        """An exhausted 5-hour governs the entry even beside a 94% weekly."""
        snap = Snapshot(
            collected_at=NOW,
            accounts=[
                _account(
                    windows=[
                        _window("Claude Code 5-hour", remaining=0.0, resets_hours=3, window_minutes=300),
                        _window("Claude Code weekly", remaining=94.0, resets_hours=160, window_minutes=10080),
                    ]
                )
            ],
        )
        output = render_chat_report(snap, [])
        heading = next(ln for ln in output.splitlines() if "**claude" in ln)
        assert heading.startswith(EMOJI_RED)

    def test_per_window_notes_are_indented_under_their_window(self):
        """With several windows in one entry, a bare note would be ambiguous."""
        snap = Snapshot(
            collected_at=NOW,
            accounts=[
                _account(
                    windows=[
                        _window("Claude Code 5-hour", remaining=0.0, resets_hours=3, window_minutes=300),
                        _window("Claude Code weekly", remaining=94.0, resets_hours=160, window_minutes=10080),
                    ]
                )
            ],
        )
        output = render_chat_report(snap, [])
        lines = output.splitlines()
        idx = next(i for i, ln in enumerate(lines) if ln.startswith("   ↳ Claude Code 5-hour — `0% left"))
        assert lines[idx + 1] == "     · Exhausted"


class TestActionItemsPerPool:
    """Action items deduplicate per pool, not per account."""

    def test_two_pools_of_one_account_each_get_an_item(self):
        alerts = [
            _alert(
                provider="antigravity",
                account="me@gmail.com",
                window_label="Gemini weekly",
                remaining=82.0,
                kind="conserve",
                urgency=Urgency.HIGH,
            ),
            _alert(
                provider="antigravity",
                account="me@gmail.com",
                window_label="Claude/GPT weekly",
                remaining=40.0,
                kind="conserve",
                urgency=Urgency.HIGH,
            ),
        ]
        items = _build_action_items(alerts)
        assert len(items) == 2
        assert any("gemini" in i for i in items)
        assert any("claude/gpt" in i for i in items)

    def test_same_pool_twice_still_collapses(self):
        alerts = [
            _alert(window_label="Claude Code weekly", kind="conserve", urgency=Urgency.HIGH),
            _alert(window_label="Claude Code 5-hour", kind="conserve", urgency=Urgency.HIGH),
        ]
        assert len(_build_action_items(alerts)) == 1


def _empty_account(provider: str = "opencode-go") -> AccountUsage:
    """Collected cleanly, produced nothing: no windows, no balance, no error."""
    return AccountUsage(
        source="test",
        provider=provider,
        account=None,
        billing_kind=BillingKind.UNKNOWN,
        windows=[],
    )


class TestNoDataAccounts:
    """An account that collected nothing must not vanish from the report."""

    def test_account_without_windows_is_reported(self):
        """The usage table shows ``no usage data``; chat used to show nothing."""
        snap = Snapshot(collected_at=NOW, accounts=[_empty_account()])
        output = render_chat_report(snap, [])
        assert "opencode" in output
        assert "no usage data" in output

    def test_present_in_both_formats(self):
        from aiuse.report import render_clock_matrix

        snap = Snapshot(collected_at=NOW, accounts=[_empty_account()])
        assert "opencode" in render_chat_report(snap, [])
        assert "opencode" in render_clock_matrix([], snapshot=snap, color=False, width=120)

    def test_an_account_with_a_balance_is_not_treated_as_empty(self):
        """Only a genuinely empty collection lands in the no-data bucket."""
        snap = Snapshot(
            collected_at=NOW,
            accounts=[
                _account(
                    provider="deepseek",
                    account=None,
                    billing_kind=BillingKind.PREPAID_BALANCE,
                    balance_usd=8.36,
                )
            ],
        )
        output = render_chat_report(snap, [])
        assert "no usage data" not in output
        assert EMOJI_PREPAID in output


class TestPaceHeadlinesAndWindowPace:
    """Tests for per-window pace, overall header pace, and action pace in chat format."""

    def test_window_line_ends_with_pace_in_code_span(self):
        # 48h left out of 10080m (7d = 168h). Elapsed is 120h/168h = 71.4%.
        # Used is 50%. Pace ratio is 50 / 71.4 = 0.70. Pace percent is -30%.
        win = _window("weekly", remaining=50.0, resets_hours=48.0, window_minutes=10080)
        row = _WindowRow("claude", "user@example.com", win, None, now=NOW)
        assert row.status_line == "`50% left · resets in 2d · pace -30%`"

    def test_window_line_omits_pace_when_exhausted_or_unclocked(self):
        win_exhausted = _window("weekly", remaining=0.0, resets_hours=48.0, window_minutes=10080)
        row1 = _WindowRow("claude", "user@example.com", win_exhausted, None, now=NOW)
        assert "pace" not in row1.status_line

        win_unclocked = QuotaWindow(label="unclocked", remaining_percent=50.0, resets_at=None, window_minutes=None)
        row2 = _WindowRow("claude", "user@example.com", win_unclocked, None, now=NOW)
        assert "pace" not in row2.status_line

    def test_header_line_gets_overall_pace_and_window_lines_have_pace(self):
        # Window 1: 5-hour, 94% left, 1.5h left out of 5h -> elapsed 3.5/5 = 70%. Used 6%. Pace 6/70 = 0.086 -> -91%.
        # Window 2: weekly, 22% left, 88h left out of 168h -> elapsed 80/168 = 47.6%. Used 78%. Pace 78/47.6 = 1.638 -> +64%.
        w1 = _window("5-hour", remaining=94.0, resets_hours=1.5, window_minutes=300)
        w2 = _window("weekly", remaining=22.0, resets_hours=88.0, window_minutes=10080)
        acc = _account(provider="claude", account="user@example.com", windows=[w1, w2])
        snap = _snapshot([acc])
        output = render_chat_report(snap, [])
        # Header line gets overall pace (highest = +64%)
        assert "**claude** · pace +64%" in output
        # Windows get their respective pace
        assert "5-hour — `94% left · resets in 1h 30m · pace -91%`" in output
        assert "weekly — `22% left · resets in 3d 15h · pace +64%`" in output

    def test_header_pace_keeps_governing_window_unless_all_exhausted(self):
        w1 = _window("5-hour", remaining=0.0, resets_hours=1.0, window_minutes=300)
        w2 = _window("weekly", remaining=50.0, resets_hours=48.0, window_minutes=10080)
        acc = _account(provider="claude", account="user@example.com", windows=[w1, w2])
        snap = _snapshot([acc])
        output = render_chat_report(snap, [])
        header = next(ln for ln in output.splitlines() if "**claude" in ln)
        assert "pace -30%" in header

        w2_empty = _window("weekly", remaining=0.0, resets_hours=48.0, window_minutes=10080)
        snap_all_empty = _snapshot([_account(provider="claude", account="user@example.com", windows=[w1, w2_empty])])
        header_all_empty = next(ln for ln in render_chat_report(snap_all_empty, []).splitlines() if "**claude" in ln)
        assert "pace" not in header_all_empty

    def test_no_separate_pace_number_line_keep_projection(self):
        w = _window("weekly", remaining=22.0, resets_hours=88.0, window_minutes=10080)
        alert = _alert(
            kind="conserve",
            remaining=22.0,
            urgency=Urgency.HIGH,
            pace_ratio=1.65,
            projected_used_fraction=1.2,
        )
        snap = _snapshot([_account(windows=[w])])
        output = render_chat_report(snap, [alert])
        assert "Projected to exhaust before reset" in output
        assert "1.65×" not in output
        assert "Pace:" not in output

    def test_reset_time_unavailable_wording_fix(self):
        win = QuotaWindow(label="5-hour", remaining_percent=100.0, resets_at=None, window_minutes=300)
        row = _WindowRow("zai", None, win, None, now=NOW)
        assert row.status_line == "`100% left · reset time unavailable`"
        assert "resets in reset time unavailable" not in row.status_line

    def test_action_lines_signed_pace_percent(self):
        alert = _alert(
            provider="codex",
            account="me@gmail.com",
            window_label="weekly",
            remaining=6.0,
            kind="conserve",
            urgency=Urgency.HIGH,
            pace_ratio=4.62,
        )
        items = _build_action_items([alert])
        assert len(items) == 1
        assert "Conserve openai · me@gmail.com: `6%` remains and pace `+362%`" == items[0]

    def test_legend_line_at_end_of_chat_output(self):
        snap = _snapshot([_account()])
        output = render_chat_report(snap, [])
        expected_legend = "+ ahead / - behind · ~ = early · ↑$ PAYG counts up · ↓$ plan or prepaid counts down"
        assert output.strip().endswith(expected_legend)


# -----------------------------------------------------------------------
# 9. Hardening: non-finite floats, bools, -0.0, overflow, tz, controls
# -----------------------------------------------------------------------


def _bad_numeric_values() -> list[Any]:
    return [float("nan"), float("inf"), float("-inf"), True, False, 10**400]


def _make_pace(
    pace_ratio: Any = 1.5,
    projected_used_fraction: Any = None,
    projected_exhaust_at: datetime | None = None,
    elapsed_fraction: Any = 0.5,
    exhaustion_lead_seconds: Any = None,
) -> PaceProfile:
    return PaceProfile(
        elapsed_fraction=elapsed_fraction,
        used_fraction=0.5,
        pace_ratio=pace_ratio,
        projected_used_fraction=projected_used_fraction,
        projected_waste_fraction=None,
        projected_waste_usd=None,
        projected_exhaust_at=projected_exhaust_at,
        exhaustion_lead_seconds=exhaustion_lead_seconds,
    )


class TestNonFiniteAndTypeGuards:
    """Non-finite floats, booleans, -0.0, and huge integers fail closed cleanly."""

    def test_remaining_emoji_guards(self):
        for bad in _bad_numeric_values():
            assert _remaining_emoji(bad) == EMOJI_RED
        assert _remaining_emoji(-0.0) == EMOJI_RED

    def test_pace_emoji_guards(self):
        for bad in _bad_numeric_values():
            assert _pace_emoji(bad) is None
        assert _pace_emoji(-0.0) == EMOJI_GREEN

    def test_projected_exhaustion_and_disagreement_guards(self):
        resets = NOW + timedelta(days=2)
        exhaust = NOW + timedelta(hours=6)
        for bad in _bad_numeric_values():
            assert (
                _projected_exhaustion_before_reset(_make_pace(pace_ratio=bad, projected_used_fraction=1.2), resets)
                is False
            )
            assert (
                _projected_exhaustion_before_reset(_make_pace(pace_ratio=1.5, projected_used_fraction=bad), resets)
                is False
            )
            assert _projection_disagrees_with_ratio(_make_pace(pace_ratio=bad, projected_used_fraction=1.2)) is False
            assert _projection_disagrees_with_ratio(_make_pace(pace_ratio=0.5, projected_used_fraction=bad)) is False
        assert (
            _projected_exhaustion_before_reset(_make_pace(pace_ratio=-0.0, projected_exhaust_at=exhaust), resets)
            is False
        )
        assert _projection_disagrees_with_ratio(_make_pace(pace_ratio=-0.0, projected_used_fraction=1.2)) is True

    def test_pace_interpretation_guards(self):
        resets = NOW + timedelta(days=2)
        exhaust = NOW + timedelta(hours=6)
        for bad in _bad_numeric_values():
            assert pace_interpretation(_make_pace(pace_ratio=bad, projected_used_fraction=1.2), resets) is None
        assert pace_interpretation(_make_pace(pace_ratio=-0.0, projected_used_fraction=1.2), resets) == (
            "History projects exhaustion before reset"
        )
        # Non-finite or huge exhaustion_lead_seconds falls back cleanly without raising.
        for bad_lead in (*_bad_numeric_values(), 1e308):
            pace = _make_pace(
                pace_ratio=1.5,
                projected_used_fraction=1.2,
                projected_exhaust_at=exhaust,
                exhaustion_lead_seconds=bad_lead,
            )
            result = pace_interpretation(pace, None)
            assert result == "Projected to exhaust before reset"
        # Extreme timestamp does not crash format_clock.
        extreme = _make_pace(
            pace_ratio=1.5,
            projected_used_fraction=1.2,
            projected_exhaust_at=datetime(9999, 12, 31, 23, 59, tzinfo=timezone.utc),
            exhaustion_lead_seconds=3600.0,
        )
        assert pace_interpretation(extreme, None) is not None

    def test_chat_deadline_guards(self):
        for bad in (*_bad_numeric_values(), 1e308, 1e10):
            assert _chat_deadline(bad) == "reset time unavailable"
            assert _chat_deadline(bad, estimated=True) == "reset time unavailable"
        assert _chat_deadline(-0.0) == "reset imminent"

    def test_format_remaining_guards(self):
        for bad in _bad_numeric_values():
            assert _format_remaining(bad) == "?"
        assert _format_remaining(-0.0) == "0%"

    def test_alert_pace_guards(self):
        for bad in (*_bad_numeric_values(), 1e307):
            alert = _alert(pace_ratio=bad)
            assert _alert_pace(alert, None, None) == (None, False)
        neg_zero_alert = _alert(pace_ratio=-0.0)
        assert _alert_pace(neg_zero_alert, None, None) == (-100, False)
        # Bad elapsed_fraction yields early=False rather than raising or treating False as 0.0.
        for bad_elapsed in _bad_numeric_values():
            alert = _alert(pace_ratio=1.5)
            alert.pace = _make_pace(pace_ratio=1.5, elapsed_fraction=bad_elapsed)
            assert _alert_pace(alert, None, None) == (50, False)

    def test_prepaid_sort_key_guards_and_strict_weak_ordering(self):
        bad_accounts = [
            _account(
                provider="p", account=f"bad-{i}", billing_kind=BillingKind.PREPAID_BALANCE, balance_usd=bad, windows=[]
            )
            for i, bad in enumerate(_bad_numeric_values())
        ]
        none_acc = _account(
            provider="p", account="none", billing_kind=BillingKind.PREPAID_BALANCE, balance_usd=None, windows=[]
        )
        neg_acc = _account(
            provider="p", account="neg", billing_kind=BillingKind.PREPAID_BALANCE, balance_usd=-1.0, windows=[]
        )
        neg_zero_acc = _account(
            provider="p", account="neg0", billing_kind=BillingKind.PREPAID_BALANCE, balance_usd=-0.0, windows=[]
        )
        pos_acc = _account(
            provider="p", account="pos", billing_kind=BillingKind.PREPAID_BALANCE, balance_usd=5.0, windows=[]
        )

        for acc in (*bad_accounts, none_acc):
            assert _prepaid_sort_key(acc) == (1, float("inf"))
        assert _prepaid_sort_key(neg_zero_acc) == (0, 0.0)
        assert math.copysign(1.0, _prepaid_sort_key(neg_zero_acc)[1]) == 1.0

        ordered = sorted([*bad_accounts, pos_acc, none_acc, neg_zero_acc, neg_acc], key=_prepaid_sort_key)
        assert ordered[0] is neg_acc
        assert ordered[1] is neg_zero_acc
        assert ordered[2] is pos_acc
        assert all(_prepaid_sort_key(a) == (1, float("inf")) for a in ordered[3:])

    def test_grant_fragment_guards(self):
        win_bad_cap: Any = _window("monthly", remaining=50.0, window_minutes=43200)
        win_bad_cap.refill_capacity_unit = "usd"

        for bad in _bad_numeric_values():
            acc_bad_spent: Any = _account(
                provider="omp", billing_kind=BillingKind.SUBSCRIPTION_WINDOW, balance_usd=10.0
            )
            acc_bad_spent.spent_usd = bad
            assert _grant_fragment(acc_bad_spent, win_bad_cap) is None

            acc_bad_bal: Any = _account(provider="omp", billing_kind=BillingKind.SUBSCRIPTION_WINDOW, balance_usd=bad)
            acc_bad_bal.spent_usd = 2.0
            assert _grant_fragment(acc_bad_bal, win_bad_cap) == "↑ $2.00 spent"

            acc_ok: Any = _account(provider="omp", billing_kind=BillingKind.SUBSCRIPTION_WINDOW, balance_usd=10.0)
            acc_ok.spent_usd = 2.0
            win_bad_cap.refill_capacity = bad
            assert _grant_fragment(acc_ok, win_bad_cap) == "↑ $2.00 spent · ↓ $10.00 plan"

        acc_neg_zero: Any = _account(provider="omp", billing_kind=BillingKind.SUBSCRIPTION_WINDOW, balance_usd=-0.0)
        acc_neg_zero.spent_usd = -0.0
        win_bad_cap.refill_capacity = -0.0
        rendered = _grant_fragment(acc_neg_zero, win_bad_cap)
        assert rendered == "↑ $0.00 spent · ↓ $0.00 plan"
        assert "$-0.00" not in rendered

    def test_render_prepaid_row_guards(self):
        for bad in _bad_numeric_values():
            acc_bal = _account(
                provider="deepseek", billing_kind=BillingKind.PREPAID_BALANCE, balance_usd=bad, windows=[]
            )
            line = _render_prepaid_row(acc_bal)[0]
            assert line.endswith(": API")
            assert "nan" not in line.lower() and "inf" not in line.lower()

            acc_cred: Any = _account(
                provider="deepseek", billing_kind=BillingKind.PREPAID_BALANCE, balance_usd=None, windows=[]
            )
            acc_cred.credits_remaining = bad
            assert _render_prepaid_row(acc_cred)[0].endswith(": API")

            acc_payg: Any = _account(
                provider="deepseek", billing_kind=BillingKind.PAYG_API, balance_usd=None, windows=[]
            )
            acc_payg.usage_credits = UsageCredits(used=bad, limit=bad)
            assert _render_prepaid_row(acc_payg)[0].endswith(": API")

            acc_bedrock: Any = _account(
                provider="bedrock", billing_kind=BillingKind.PAYG_API, balance_usd=None, windows=[]
            )
            acc_bedrock.usage_credits = UsageCredits(used=bad, limit=bad)
            assert "`UNKNOWN`" in _render_prepaid_row(acc_bedrock)[0]

            acc_spent: Any = _account(
                provider="omp", billing_kind=BillingKind.PREPAID_BALANCE, balance_usd=10.0, windows=[]
            )
            acc_spent.spent_usd = bad
            assert "`↓ $10.00 prepaid`" in _render_prepaid_row(acc_spent)[0]

        win_bad_cap: Any = _window("monthly", remaining=50.0, window_minutes=43200)
        win_bad_cap.refill_capacity_unit = "usd"
        win_bad_cap.refill_capacity = 10**400
        acc_grant: Any = _account(
            provider="omp", billing_kind=BillingKind.PREPAID_BALANCE, balance_usd=10.0, windows=[win_bad_cap]
        )
        acc_grant.spent_usd = -0.0
        assert "`↑ $0.00 spent · ↓ $10.00 plan`" in _render_prepaid_row(acc_grant)[0]

        acc_neg0_bal = _account(
            provider="deepseek", billing_kind=BillingKind.PREPAID_BALANCE, balance_usd=-0.0, windows=[]
        )
        assert "`empty`" in _render_prepaid_row(acc_neg0_bal)[0]

        acc_neg0_cred: Any = _account(
            provider="deepseek", billing_kind=BillingKind.PREPAID_BALANCE, balance_usd=None, windows=[]
        )
        acc_neg0_cred.credits_remaining = -0.0
        assert "`empty`" in _render_prepaid_row(acc_neg0_cred)[0]

        acc_neg0_payg: Any = _account(
            provider="deepseek", billing_kind=BillingKind.PAYG_API, balance_usd=None, windows=[]
        )
        acc_neg0_payg.usage_credits = UsageCredits(used=-0.0, limit=10.0)
        assert "`↑ $0.00 of $10.00 PAYG`" in _render_prepaid_row(acc_neg0_payg)[0]


class TestTimezoneNormalizationAndOrdering:
    """Naive and aware datetimes compare and sort cleanly without TypeError or OverflowError."""

    def test_projected_exhaustion_naive_vs_aware(self):
        naive_exhaust = datetime(2026, 8, 4, 6, 0, 0)
        aware_reset = datetime(2026, 8, 5, 6, 0, 0, tzinfo=timezone.utc)
        aware_exhaust = datetime(2026, 8, 4, 6, 0, 0, tzinfo=timezone.utc)
        naive_reset = datetime(2026, 8, 5, 6, 0, 0)

        assert (
            _projected_exhaustion_before_reset(
                _make_pace(pace_ratio=1.5, projected_exhaust_at=naive_exhaust), aware_reset
            )
            is True
        )
        assert (
            _projected_exhaustion_before_reset(
                _make_pace(pace_ratio=1.5, projected_exhaust_at=aware_exhaust), naive_reset
            )
            is True
        )
        line = pace_interpretation(_make_pace(pace_ratio=1.5, projected_exhaust_at=naive_exhaust), aware_reset)
        assert line is not None and "before reset" in line

    def test_window_row_naive_aware_and_extreme_sorting(self):
        naive_win = QuotaWindow(
            label="naive", remaining_percent=50.0, resets_at=datetime(2026, 8, 5, 1, 0, 0), window_minutes=10080
        )
        aware_win = QuotaWindow(
            label="aware",
            remaining_percent=50.0,
            resets_at=datetime(2026, 8, 4, 12, 0, 0, tzinfo=timezone.utc),
            window_minutes=10080,
        )
        none_win = QuotaWindow(label="none", remaining_percent=50.0, resets_at=None, window_minutes=10080)
        year1_win = QuotaWindow(
            label="year1", remaining_percent=50.0, resets_at=datetime(1, 1, 1, 0, 0, 0), window_minutes=10080
        )

        rows = [
            _WindowRow("claude", "a", none_win, None, now=NOW),
            _WindowRow("claude", "a", naive_win, None, now=NOW),
            _WindowRow("claude", "a", aware_win, None, now=NOW),
            _WindowRow("claude", "a", year1_win, None, now=NOW),
        ]
        # status_line must not raise on naive vs aware now.
        assert "resets in" in rows[1].status_line
        rows.sort(key=lambda r: r.sort_key())
        assert rows[-1].window.label == "none"

    def test_build_action_items_ignores_nan_in_primary_min(self):
        routing = RoutingContext(primary_model="gpt-5", primary_provider="openai-codex")
        win_nan = _window("weekly", remaining=float("nan"), window_minutes=10080)
        win_ok = _window("5h", remaining=40.0, window_minutes=300)
        row_nan = _WindowRow("codex", "user@example.com", win_nan, None)
        row_ok = _WindowRow("codex", "user@example.com", win_ok, None)
        # Put NaN first so unguarded min([nan, 40.0]) would return nan.
        items = _build_action_items([], routing_context=routing, sub_rows=[row_nan, row_ok])
        assert len(items) == 1
        assert "40%" in items[0]
        assert "Keep openai as primary" in items[0]

        # When all primary rows are non-finite, do not emit a misleading threshold action.
        assert _build_action_items([], routing_context=routing, sub_rows=[row_nan]) == []

        # Non-finite alert remaining_percent formats as "?" rather than crashing or claiming exhausted.
        nan_alert = _alert(remaining=float("nan"), kind="conserve", urgency=Urgency.HIGH)
        alert_items = _build_action_items([nan_alert])
        assert len(alert_items) == 1
        assert "`?`" in alert_items[0]
        assert "exhausted" not in alert_items[0]

    def test_misbehaving_tzinfo_never_raises(self):
        class _BoomTZ(tzinfo):
            def __init__(self, exc: Exception) -> None:
                self._exc = exc

            def utcoffset(self, dt: datetime | None) -> timedelta | None:
                raise self._exc

            def dst(self, dt: datetime | None) -> timedelta | None:
                return None

            def tzname(self, dt: datetime | None) -> str | None:
                return "BOOM"

        good_win = _window("weekly", remaining=50.0, resets_hours=48.0, window_minutes=10080)
        expected_good_pace = _safe_window_pace(good_win, NOW)

        for exc in (OverflowError("boom tz"), ValueError("bad offset")):
            boom_dt = datetime(2026, 8, 5, 1, 0, 0, tzinfo=_BoomTZ(exc))
            boom_win = QuotaWindow(label="boom", remaining_percent=50.0, resets_at=boom_dt, window_minutes=10080)

            assert _normalize_utc(boom_dt) is None
            assert _safe_dt_lt(boom_dt, NOW) is False
            assert _safe_dt_lt(NOW, boom_dt) is False
            assert _safe_timestamp(boom_dt) == float("inf")
            assert _safe_format_clock(boom_dt) == "?"
            assert _safe_exhaustion_lead_seconds(boom_dt, NOW) is None
            assert _safe_exhaustion_lead_seconds(NOW, boom_dt) is None
            assert _safe_days_until_reset(boom_win, NOW) is None
            assert _safe_days_until_reset(good_win, boom_dt) is None
            assert _safe_window_pace(boom_win, NOW) == (None, False)
            assert _safe_window_pace(good_win, boom_dt) == (None, False)
            assert _safe_overall_pace([boom_win], NOW) == (None, False)
            assert _safe_overall_pace([good_win], boom_dt) == (None, False)
            assert _safe_overall_pace([boom_win, good_win], NOW) == expected_good_pace

    def test_aware_extreme_astimezone_overflow_never_raises(self):
        # Converting 0001-01-01T00:00+02:00 to UTC underflows datetime.min.
        extreme_dt = datetime(1, 1, 1, 0, 0, 0, tzinfo=timezone(timedelta(hours=2)))
        extreme_win = QuotaWindow(label="extreme", remaining_percent=50.0, resets_at=extreme_dt, window_minutes=10080)

        assert _normalize_utc(extreme_dt) is None
        assert _safe_dt_lt(extreme_dt, NOW) is False
        assert _safe_dt_lt(NOW, extreme_dt) is False
        assert _safe_timestamp(extreme_dt) == float("inf")
        assert _safe_format_clock(extreme_dt) == "?"
        assert _safe_exhaustion_lead_seconds(extreme_dt, NOW) is None
        assert _safe_days_until_reset(extreme_win, NOW) is None
        assert _safe_window_pace(extreme_win, NOW) == (None, False)
        assert _safe_overall_pace([extreme_win], NOW) == (None, False)


class TestControlCharSanitization:
    """ANSI CSI/OSC escapes and C0/DEL/C1 control chars are stripped across report fields."""

    def test_render_chat_report_strips_ansi_and_controls(self):
        csi = "\x1b[31m"
        csi_reset = "\x1b[0m"
        osc_bel = "\x1b]8;;https://evil.example\x07"
        osc_st = "\x1b]0;spoof\x1b\\"
        csi_8bit = "\x9b32m"
        controls = "\x00\x07\x0b\x1f\x7f\x80\x85\x9f"

        def dirty(text: str) -> str:
            return f"{csi}{osc_bel}{osc_st}{csi_8bit}{text}{controls}\r\nline2{csi_reset}"

        sub_acc = AccountUsage(
            source="test",
            provider="claude",
            account=dirty("acct1@example.com"),
            billing_kind=BillingKind.SUBSCRIPTION_WINDOW,
            windows=[_window(dirty("Claude Code weekly"), remaining=50.0)],
            rate_gated_by={
                "window_label": dirty("5-hour"),
                "resets_at": f"{csi}soon{controls}{csi_reset}",
            },
        )
        sub_acc2 = AccountUsage(
            source="test",
            provider="codex",
            account=dirty("acct2@example.com"),
            billing_kind=BillingKind.SUBSCRIPTION_WINDOW,
            windows=[_window("weekly", remaining=60.0)],
        )
        err_acc = AccountUsage(
            source="test",
            provider="gemini",
            account=dirty("err@example.com"),
            billing_kind=BillingKind.SUBSCRIPTION_WINDOW,
            windows=[],
            error=dirty("boom"),
        )
        snap = Snapshot(
            collected_at=NOW,
            aiuse_version=dirty("5.1.3"),
            accounts=[sub_acc, sub_acc2, err_acc],
            collector_errors=[dirty("collector failed")],
            disabled_services={dirty("grok"): dirty("maintenance")},
            hidden_pools={dirty("claude/fable"): dirty("operator hidden")},
        )
        routing = RoutingContext(
            primary_model=dirty("claude-sonnet"),
            primary_provider="claude",
            fallback_model=dirty("gpt-5"),
            fallback_provider="codex",
        )
        output = render_chat_report(snap, [], routing_context=routing)

        assert "\x1b" not in output
        assert "\r" not in output
        assert "\t" not in output
        for code in (*range(0x00, 0x0A), *range(0x0B, 0x20), *range(0x7F, 0xA0)):
            assert chr(code) not in output, f"Found control char U+{code:04X} in output"
        assert "5.1.3" in output
        assert "maintenance" in output
        assert "operator hidden" in output
        assert "claude-sonnet" in output
        assert "gpt-5" in output
        assert "acct1@example.com" in output
        assert "boom" in output
        assert "collector failed" in output


class TestNonMappingInputs:
    """Non-Mapping config, disabled_services, and hidden_pools do not crash rendering."""

    def test_render_chat_report_non_mapping_fields(self):
        snap: Any = _snapshot([_account()])
        snap.disabled_services = ["not", "a", "mapping"]
        snap.hidden_pools = "not-a-mapping"

        for bad_config in (None, "bad", ["bad"], 123, MappingProxyType({"analysis": "bad"})):
            bad_cfg: Any = bad_config
            output = render_chat_report(snap, [], config=bad_cfg)
            assert "AI USAGE" in output
            assert "Disabled by operator" not in output
            assert "Hidden by operator" not in output
