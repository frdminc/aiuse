from datetime import datetime, timedelta, timezone

import pytest

from aiuse.models import (
    AccountUsage,
    BillingKind,
    CrossCheck,
    FlexibilityClass,
    FlexibilityProfile,
    PaceProfile,
    QuotaWindow,
    Snapshot,
    Urgency,
    UsageCredits,
    UseOrLoseAlert,
    provider_display_name,
    utcnow,
)
from aiuse.report import (
    _BAND_TAG,
    ACTION_PLAN_MAX_LINES,
    ACTION_PLAN_WIDTH,
    TABLE_MAX_WIDTH,
    _action_plan_line,
    _advance_matrix_layout,
    _build_matrix_rows,
    _extra_usage_wallet_fragment,
    _format_reset_span,
    _human_deadline,
    _matrix_shows_account,
    _MatrixLayout,
    _physical_line_count,
    _render_brief_action_plan,
    _row_from_alert,
    _sorted_accounts,
    _strip_ansi,
    _Style,
    _throttled_waste_line,
    dollar_meter,
    render_clock_matrix,
    render_priority_ladder,
    render_report,
    render_status_line,
)

# Every band tag that can start a table row, e.g. {"error", "empty", "mid", ...}.
_BAND_TAGS = {tag.strip() for tag, _color in _BAND_TAG.values()}


@pytest.mark.parametrize(
    ("days", "expected"),
    [
        (0.5, "within ~12h"),
        (1.0, "within 1.0 days"),
        (1.01, "within 1.0 days"),
        (1.38, "within 1.4 days"),
        (2.01, "within 2.0 days"),
    ],
)
def test_human_deadline_shows_remaining_days_to_one_decimal(days: float, expected: str):
    assert _human_deadline(days) == expected


def test_human_deadline_marks_date_only_reset_as_an_estimate():
    assert _human_deadline(1.38, estimated=True) == "within ~1 day"


def test_ladder_includes_waste_forecast_fragment():

    from aiuse.report import render_priority_ladder

    alert = UseOrLoseAlert(
        urgency=Urgency.HIGH,
        provider="claude",
        account="a@x.com",
        window_label="Claude Code weekly",
        remaining_percent=80.0,
        days_until_reset=2.0,
        plan=None,
        message="burn",
        source="cswap",
        score=70.0,
        kind="burn",
        pace=PaceProfile(
            elapsed_fraction=0.7,
            used_fraction=0.2,
            pace_ratio=0.3,
            projected_used_fraction=0.3,
            projected_waste_fraction=0.70,
            projected_waste_usd=None,
            projected_exhaust_at=None,
        ),
    )
    text = render_priority_ladder([alert], color=False)
    assert "waste" in text
    assert "70" in text


@pytest.mark.parametrize(
    ("remaining", "expected_band"),
    [
        (0.0, "empty"),
        (0.01, "mid"),
        (1.0, "mid"),
        (50.0, "mid"),
        (100.0, "mid"),
    ],
)
def test_ladder_classifies_every_unalerted_remaining_capacity_band(remaining: float, expected_band: str):
    """Unalerted subscription windows are empty only when capacity is gone."""
    snapshot = Snapshot(
        collected_at=utcnow(),
        accounts=[
            AccountUsage(
                source="codexbar",
                provider="grok",
                account="djbclark@gmail.com",
                billing_kind=BillingKind.SUBSCRIPTION_WINDOW,
                windows=[
                    QuotaWindow(
                        label="Grok usage limit",
                        used_percent=100.0 - remaining,
                        remaining_percent=remaining,
                        resets_at=utcnow() + timedelta(days=1),
                    )
                ],
            )
        ],
    )

    text = render_priority_ladder([], snapshot=snapshot, color=False)

    assert text.split()[0] == expected_band
    assert "grok · djbclark@gmail.com · Grok usage limit:" in text
    expected_remaining = "<1%" if 0.0 < remaining < 1.0 else f"{remaining:.0f}%"
    assert f"{expected_remaining} left" in text
    if remaining <= 0.0:
        # Depleted rows name the reset, not "ok" / "pace".
        assert "· resets within" in text
        assert "· ok within" not in text
    else:
        assert "· ok within" in text


def test_ladder_keeps_opencode_zen_separate_from_go_quota_alert():
    snapshot = Snapshot(
        collected_at=utcnow(),
        accounts=[
            AccountUsage(
                source="codexbar",
                provider="opencode-go",
                billing_kind=BillingKind.SUBSCRIPTION_WINDOW,
                windows=[QuotaWindow(label="OpenCode Go monthly quota", used_percent=100, remaining_percent=0)],
            ),
            AccountUsage(
                source="codexbar",
                provider="opencode-zen",
                billing_kind=BillingKind.PREPAID_BALANCE,
                balance_usd=-0.04,
            ),
        ],
    )
    alert = UseOrLoseAlert(
        urgency=Urgency.HIGH,
        provider="opencode-go",
        account=None,
        window_label="OpenCode Go monthly quota",
        remaining_percent=0,
        days_until_reset=1,
        plan="OpenCode Go",
        message="conserve",
        source="codexbar",
        score=100,
        kind="conserve",
    )

    text = render_priority_ladder([alert], snapshot=snapshot, color=False)

    lines = text.splitlines()
    go_line = next(line for line in lines if "opencode-go" in line)
    assert go_line.startswith("empty")
    assert "100u/0l" in go_line
    assert "resets" in go_line
    # Empty tag must not also claim pace / upcoming lockout.
    assert " pace " not in go_line
    assert "~lockout" not in go_line
    zen_line = next(line for line in lines if "opencode-zen" in line)
    assert zen_line.startswith("empty")
    assert "↓ $-0.04 prepaid" in zen_line
    assert "balance" not in zen_line
    assert "no expiry" not in zen_line


def test_ladder_empty_conserve_skips_pace_and_lockout_forecast():
    """Fully spent conserve alerts are empty, not 'pace yourself' copy."""
    from aiuse.report import render_priority_ladder

    exhaust = utcnow()  # already exhausted — projected_exhaust_at is "now"
    alert = UseOrLoseAlert(
        urgency=Urgency.HIGH,
        provider="opencode-go",
        account=None,
        window_label="OpenCode Go monthly quota (3)",
        remaining_percent=0.0,
        days_until_reset=10.0,
        plan="OpenCode Go",
        message="exhausted",
        source="codexbar",
        score=100.0,
        kind="conserve",
        pace=PaceProfile(
            elapsed_fraction=0.67,
            used_fraction=1.0,
            pace_ratio=1.5,
            projected_used_fraction=1.0,
            projected_waste_fraction=0.0,
            projected_waste_usd=None,
            projected_exhaust_at=exhaust,
            governing=True,
        ),
    )
    text = render_priority_ladder([alert], color=False, width=120)
    assert text.startswith("empty")
    assert "100u/0l" in text
    assert "resets within" in text
    assert "pace" not in text
    assert "~lockout" not in text


def test_ladder_includes_lockout_forecast_for_conserve():
    from aiuse.report import render_priority_ladder

    exhaust = utcnow() + timedelta(hours=6)
    alert = UseOrLoseAlert(
        urgency=Urgency.HIGH,
        provider="claude",
        account="a@x.com",
        window_label="Claude Code 5-hour",
        remaining_percent=5.0,
        days_until_reset=0.2,
        plan=None,
        message="conserve",
        source="cswap",
        score=70.0,
        kind="conserve",
        pace=PaceProfile(
            elapsed_fraction=0.5,
            used_fraction=0.95,
            pace_ratio=1.9,
            projected_used_fraction=1.0,
            projected_waste_fraction=0.0,
            projected_waste_usd=None,
            projected_exhaust_at=exhaust,
        ),
    )
    text = render_priority_ladder([alert], color=False)
    assert "~lockout" in text


def test_ladder_history_alert_without_live_reset_uses_cycle_guidance():
    from aiuse.report import render_priority_ladder

    alert = UseOrLoseAlert(
        urgency=Urgency.INFO,
        provider="claude",
        account=None,
        window_label="Claude Code 5-hour",
        remaining_percent=90.0,
        days_until_reset=None,
        plan=None,
        message="consistently underused",
        source="history",
        score=4.0,
        kind="burn",
    )

    text = render_priority_ladder([alert], color=False)

    assert "use more each cycle" in text
    assert "time unknown" not in text


def test_status_line_nothing_urgent():
    snap = Snapshot(collected_at=utcnow(), accounts=[AccountUsage(provider="codex", source="codexbar")])
    line = render_status_line(snap, [])
    assert line.startswith("ok:")
    assert "nothing urgent" in line
    assert "\n" not in line


def test_status_line_top_burn():
    alerts = [
        UseOrLoseAlert(
            urgency=Urgency.HIGH,
            provider="claude",
            account="a@x.com",
            window_label="Claude Code weekly",
            remaining_percent=91.0,
            days_until_reset=2.0,
            plan=None,
            message="burn",
            source="cswap",
            score=80.0,
            kind="burn",
        ),
        UseOrLoseAlert(
            urgency=Urgency.MEDIUM,
            provider="codex",
            account=None,
            window_label="Codex weekly",
            remaining_percent=50.0,
            days_until_reset=3.0,
            plan=None,
            message="burn2",
            source="codexbar",
            score=40.0,
            kind="burn",
        ),
    ]
    snap = Snapshot(collected_at=utcnow(), accounts=[])
    line = render_status_line(snap, alerts)
    assert line.startswith("use:")
    assert "Claude Code weekly" in line
    assert "91%" in line
    assert "2 burns" in line


def test_per_provider_accounts_are_sorted_by_display_name():
    accounts = [
        AccountUsage(provider="antigravity", source="codexbar"),
        AccountUsage(provider="copilot", source="tokscale"),
        AccountUsage(provider="codex", source="codexbar"),
        AccountUsage(provider="claude", source="cswap", error="unavailable"),
    ]

    # Order follows the *display* name, not the canonical provider id:
    # antigravity < claude < copilot < openai (codex).
    assert [account.provider for account in _sorted_accounts(accounts)] == [
        "antigravity",
        "claude",
        "copilot",
        "codex",
    ]


def test_accounts_for_same_provider_are_sorted_by_account_then_source():
    accounts = [
        AccountUsage(provider="claude", account="z@example.com", source="cswap"),
        AccountUsage(provider="claude", account="A@example.com", source="cswap"),
    ]

    assert [account.account for account in _sorted_accounts(accounts)] == [
        "A@example.com",
        "z@example.com",
    ]


def _alert_with_value(*, window_minutes: int, value_usd: float) -> UseOrLoseAlert:
    return UseOrLoseAlert(
        urgency=Urgency.MEDIUM,
        provider="claude",
        account="user@example.com",
        window_label="Claude 5-hour",
        remaining_percent=50.0,
        days_until_reset=0.1,
        plan=None,
        message="test",
        source="cswap",
        score=50.0,
        flexibility_profile=FlexibilityProfile(
            flexibility_class=FlexibilityClass.THROTTLED,
            consumption_flexibility=0.0,
            value_at_risk_usd=value_usd,
        ),
        window_minutes=window_minutes,
    )


def test_throttled_waste_5h_uses_real_cycles_per_month():
    # 16h * 30.44 * 60 / 300 ≈ 97.408 cycles/month
    line = _throttled_waste_line(
        _alert_with_value(window_minutes=300, value_usd=0.18),
        _Style(False),
        waking_hours_per_day=16.0,
    )
    assert "~$0.18/cycle" in line
    assert "~$17.53/month" in line
    assert "$5.40/month" not in line  # old value_usd * 30


def test_throttled_waste_monthly_window_not_overstated():
    # 16h * 30.44 * 60 / 43800 ≈ 0.668 cycles/month
    line = _throttled_waste_line(
        _alert_with_value(window_minutes=43800, value_usd=0.18),
        _Style(False),
        waking_hours_per_day=16.0,
    )
    assert "~$0.18/cycle" in line
    assert "~$0.12/month" in line
    assert "$5.40/month" not in line


def test_render_report_shows_conserve_before_burn_buckets():
    now = utcnow()
    burn = UseOrLoseAlert(
        urgency=Urgency.HIGH,
        provider="codex",
        account="a@example.com",
        window_label="Weekly",
        remaining_percent=90.0,
        days_until_reset=2.0,
        plan=None,
        message="burn me",
        source="codexbar",
        score=80.0,
        kind="burn",
        flexibility_profile=FlexibilityProfile(
            flexibility_class=FlexibilityClass.BURSTABLE,
            consumption_flexibility=1.0,
            value_at_risk_usd=5.0,
        ),
        pace=PaceProfile(
            elapsed_fraction=0.5,
            used_fraction=0.1,
            pace_ratio=0.2,
            projected_used_fraction=0.2,
            projected_waste_fraction=0.8,
            projected_waste_usd=4.0,
            projected_exhaust_at=None,
        ),
    )
    conserve = UseOrLoseAlert(
        urgency=Urgency.MEDIUM,
        provider="claude",
        account="b@example.com",
        window_label="Claude Code weekly",
        remaining_percent=10.0,
        days_until_reset=3.0,
        plan=None,
        message="slow down",
        source="cswap",
        score=70.0,
        kind="conserve",
        pace=PaceProfile(
            elapsed_fraction=0.6,
            used_fraction=0.9,
            pace_ratio=1.5,
            projected_used_fraction=1.0,
            projected_waste_fraction=0.0,
            projected_waste_usd=0.0,
            projected_exhaust_at=now + timedelta(days=1),
        ),
    )
    snap = Snapshot(collected_at=now, accounts=[])
    text = render_report(snap, [burn, conserve], config={}, color=False, full=True)
    assert "CONSERVE" in text
    conserve_at = text.index("CONSERVE")
    # Burn buckets appear after conserve when present
    assert "THIS WEEK" in text or "use within" in text.lower() or "90%" in text
    if "THIS WEEK" in text:
        assert conserve_at < text.index("THIS WEEK")
    # Conserve alert not in a burn action-plan style "burn" numbered list only
    assert "slow down" in text
    assert "burn me" not in text or "90%" in text  # burn line may use remaining


def test_render_report_shows_usage_credits_section():
    from aiuse.models import BillingKind, UsageCredits

    now = utcnow()
    acc = AccountUsage(
        source="cswap",
        provider="claude",
        account="a@example.com",
        billing_kind=BillingKind.SUBSCRIPTION_WINDOW,
        usage_credits=UsageCredits(
            used=50.0,
            limit=100.0,
            remaining=50.0,
            currency="USD",
            used_percent=50.0,
            resets_at=now + timedelta(days=5),
        ),
    )
    text = render_report(Snapshot(collected_at=now, accounts=[acc]), [], config={}, color=False, full=True)
    assert "extra $" in text.lower()
    assert "↑ $50.00 of $100.00 USD" in text
    assert "↓ $50.00 USD left" in text


def test_action_plan_line_includes_pace_fragment():
    alert = UseOrLoseAlert(
        urgency=Urgency.MEDIUM,
        provider="codex",
        account=None,
        window_label="Weekly",
        remaining_percent=80.0,
        days_until_reset=2.0,
        plan=None,
        message="x",
        source="tokscale",
        score=50.0,
        kind="burn",
        flexibility_profile=FlexibilityProfile(
            flexibility_class=FlexibilityClass.SEMI_THROTTLED,
            consumption_flexibility=0.5,
            value_at_risk_usd=3.0,
        ),
        pace=PaceProfile(
            elapsed_fraction=0.5,
            used_fraction=0.2,
            pace_ratio=0.4,
            projected_used_fraction=0.4,
            projected_waste_fraction=0.6,
            projected_waste_usd=2.0,
            projected_exhaust_at=None,
        ),
    )
    line = _action_plan_line(alert, _Style(False))
    assert "pace -60%" in line
    assert "(history-blended)" not in line
    assert "$3.00 at risk" not in line
    assert "at risk" not in line
    assert "projected 60% unused" in line


def test_action_plan_line_notes_blended_history():
    alert = UseOrLoseAlert(
        urgency=Urgency.MEDIUM,
        provider="codex",
        account=None,
        window_label="Weekly",
        remaining_percent=80.0,
        days_until_reset=2.0,
        plan=None,
        message="x",
        source="tokscale",
        score=50.0,
        kind="burn",
        flexibility_profile=FlexibilityProfile(
            flexibility_class=FlexibilityClass.SEMI_THROTTLED,
            consumption_flexibility=0.5,
            value_at_risk_usd=3.0,
        ),
        pace=PaceProfile(
            elapsed_fraction=0.5,
            used_fraction=0.2,
            pace_ratio=0.4,
            projected_used_fraction=0.4,
            projected_waste_fraction=0.6,
            projected_waste_usd=2.0,
            projected_exhaust_at=None,
            learned_sample_count=5,
        ),
    )
    line = _action_plan_line(alert, _Style(False))
    assert "pace -60% (history-blended)" in line
    assert "blended with history" not in line
    assert "$3.00 at risk" not in line
    assert "at risk" not in line
    assert "projected 60% unused" in line


def test_render_report_full_includes_history_section():
    snap = Snapshot(collected_at=datetime(2026, 7, 24, 12, 0, tzinfo=timezone.utc), accounts=[])
    text = render_report(
        snap,
        [],
        config={"analysis": {"learn_from_history": False}},
        color=False,
        full=True,
    )
    assert "## History" in text
    assert "learning off" in text
    assert "Learning disabled" in text
    now = utcnow()
    burn = UseOrLoseAlert(
        urgency=Urgency.HIGH,
        provider="codex",
        account="a@example.com",
        window_label="Weekly",
        remaining_percent=90.0,
        days_until_reset=2.0,
        plan=None,
        message="burn me",
        source="codexbar",
        score=80.0,
        kind="burn",
        flexibility_profile=FlexibilityProfile(
            flexibility_class=FlexibilityClass.BURSTABLE,
            consumption_flexibility=1.0,
            value_at_risk_usd=5.0,
        ),
    )
    acc = AccountUsage(provider="codex", source="codexbar", account="a@example.com")
    text = render_report(
        Snapshot(collected_at=now, accounts=[acc]),
        [burn],
        config={},
        color=False,
        full=True,
    )
    assert text.index("## Per-provider usage") < text.index("## Cross-checks")
    assert text.index("## Cross-checks") < text.index("## Tips")
    assert text.index("## Tips") < text.index("## Action plan")
    # Action plan is the last section heading
    last_heading = max(
        text.rfind("## Per-provider"),
        text.rfind("## Cross-checks"),
        text.rfind("## Tips"),
        text.rfind("## Action plan"),
        text.rfind("## Collector"),
    )
    assert last_heading == text.rfind("## Action plan")
    assert "1 alert" in text or "alerts" in text


def test_action_plan_section_fits_viewport_when_short():
    now = utcnow()
    burn = UseOrLoseAlert(
        urgency=Urgency.HIGH,
        provider="codex",
        account="a@example.com",
        window_label="Weekly",
        remaining_percent=90.0,
        days_until_reset=2.0,
        plan=None,
        message="burn me",
        source="codexbar",
        score=80.0,
        kind="burn",
        flexibility_profile=FlexibilityProfile(
            flexibility_class=FlexibilityClass.BURSTABLE,
            consumption_flexibility=1.0,
            value_at_risk_usd=5.0,
        ),
    )
    text = render_report(
        Snapshot(collected_at=now, accounts=[]),
        [burn],
        config={},
        color=False,
        full=True,
    )
    # Only one action-plan heading when it fits
    assert text.count("## Action plan") == 1
    assert "at a glance" not in text
    plan_start = text.index("## Action plan")
    plan_lines = text[plan_start:].splitlines()
    assert len(plan_lines) <= ACTION_PLAN_MAX_LINES
    assert all(len(line) <= ACTION_PLAN_WIDTH + 5 for line in plan_lines)  # small slack


def test_long_action_plan_appends_brief_at_end():
    """Many alerts → detailed plan + trailing at-a-glance brief ≤ 23 lines."""
    now = utcnow()
    alerts: list[UseOrLoseAlert] = []
    for i in range(12):
        alerts.append(
            UseOrLoseAlert(
                urgency=Urgency.MEDIUM,
                provider="codex",
                account=f"user{i}@example.com",
                window_label="Weekly",
                remaining_percent=80.0 + i,
                days_until_reset=2.0 + (i % 5),
                plan=None,
                message=f"burn {i}",
                source="codexbar",
                score=50.0 + i,
                kind="burn",
                flexibility_profile=FlexibilityProfile(
                    flexibility_class=FlexibilityClass.BURSTABLE,
                    consumption_flexibility=1.0,
                    value_at_risk_usd=1.0 + i,
                ),
            )
        )
    text = render_report(
        Snapshot(collected_at=now, accounts=[]),
        alerts,
        config={},
        color=False,
        full=True,
    )
    assert "## Action plan (detailed)" in text
    assert "## Action plan — at a glance" in text
    assert text.index("(detailed)") < text.index("at a glance")
    # Trailing brief block is last and viewport-sized
    glance_start = text.index("## Action plan — at a glance")
    glance_lines = text[glance_start:].splitlines()
    assert len(glance_lines) <= ACTION_PLAN_MAX_LINES
    assert text.strip().endswith(glance_lines[-1].strip()) or glance_lines[-1] in text[-200:]


def test_brief_action_plan_respects_max_lines():
    alerts = [
        UseOrLoseAlert(
            urgency=Urgency.LOW,
            provider="codex",
            account=f"u{i}@x.com",
            window_label="Weekly",
            remaining_percent=50.0,
            days_until_reset=3.0,
            plan=None,
            message="x",
            source="codexbar",
            score=float(i),
            kind="burn",
        )
        for i in range(30)
    ]
    body = _render_brief_action_plan(alerts, _Style(False), clamp_width=80, max_lines=10)
    assert _physical_line_count(body) <= 10
    assert any("more" in line for line in body)


def test_brief_action_plan_caps_lines_per_provider():
    from aiuse.report import BRIEF_MAX_LINES_PER_PROVIDER

    alerts = [
        UseOrLoseAlert(
            urgency=Urgency.HIGH,
            provider="claude",
            account=f"a{i}@x.com",
            window_label=f"window-{i}",
            remaining_percent=50.0,
            days_until_reset=2.0,
            plan=None,
            message="x",
            source="cswap",
            score=float(100 - i),
            kind="burn",
        )
        for i in range(8)
    ] + [
        UseOrLoseAlert(
            urgency=Urgency.MEDIUM,
            provider="codex",
            account="c@x.com",
            window_label="Weekly",
            remaining_percent=80.0,
            days_until_reset=3.0,
            plan=None,
            message="y",
            source="codexbar",
            score=10.0,
            kind="burn",
        )
    ]
    body = _render_brief_action_plan(alerts, _Style(False), clamp_width=80, max_lines=40)
    plain = [_strip_ansi(line) for line in body]
    claude_alert_lines = [line for line in plain if "claude" in line and "window-" in line]
    assert len(claude_alert_lines) == BRIEF_MAX_LINES_PER_PROVIDER
    assert any("more" in line for line in plain)
    assert any("openai" in line for line in plain)


def test_default_report_is_clock_matrix():
    from aiuse.report import render_stderr_meta

    now = utcnow()
    acc = AccountUsage(provider="codex", source="codexbar", account="a@x.com")
    broken = AccountUsage(
        provider="grok",
        source="codexbar",
        account="b@x.com",
        error="session expired",
    )
    burn = UseOrLoseAlert(
        urgency=Urgency.HIGH,
        provider="codex",
        account="a@x.com",
        window_label="Weekly",
        remaining_percent=90.0,
        days_until_reset=2.0,
        plan=None,
        message="burn",
        source="codexbar",
        score=80.0,
        kind="burn",
    )
    empty = UseOrLoseAlert(
        urgency=Urgency.HIGH,
        provider="copilot",
        account="default",
        window_label="premium",
        remaining_percent=0.0,
        days_until_reset=7.0,
        plan=None,
        message="gone",
        source="tokscale",
        score=90.0,
        kind="conserve",
    )
    snap = Snapshot(
        collected_at=now,
        accounts=[acc, broken],
        collector_errors=["tokscale: boom"],
    )
    text = render_report(snap, [empty, burn], config={}, color=False)
    assert "(full)" not in text
    assert "## Per-provider usage" not in text
    assert "\n\n" not in text
    lines = text.splitlines()
    # Header first, then one tagged row per account/pool, then any legend.
    # The codex alert-only row carries SCOPE=codex (matching account rows), so SCOPE appears.
    assert lines[0].split() == ["##", "POOL", "SCOPE", "PACE", "5H", "WEEK", "MONTH"]
    rows = [line for line in lines[1:] if line[:5].strip() in _BAND_TAGS]
    assert rows[0].startswith("error")
    assert "session expired" in rows[0]
    # Order by row tag, not by raw substring position — the header note
    # ("% used …") contains "use" and would satisfy a naive text.index check.
    tags = [row[:5].strip() for row in rows]
    assert tags.index("error") < tags.index("empty") < tags.index("use")
    assert rows[-1].startswith("use")
    # Every account appears (broken as error; codex via burn alert)
    assert "grok" in text.lower()
    assert "openai" in text
    meta = render_stderr_meta(snap, [empty, burn], color=False)
    assert "Collected by aiuse ? at" in meta  # hand-built snapshot: no recorded build
    assert "tokscale: boom" in meta
    assert "Detail:" not in meta


def test_priority_ladder_sorts_by_use_urgency_not_alphabet():
    """Sooner high-score burn sorts below a later lower-score burn (tags may match)."""
    from aiuse.analysis.ranking import _alert_queue_priority, alert_use_urgency
    from aiuse.report import render_priority_ladder

    later = UseOrLoseAlert(
        urgency=Urgency.HIGH,
        provider="aaa",
        account="a",
        window_label="Weekly",
        remaining_percent=80.0,
        days_until_reset=6.0,
        plan=None,
        message="later",
        source="codexbar",
        score=40.0,
        kind="burn",
    )
    sooner = UseOrLoseAlert(
        urgency=Urgency.HIGH,
        provider="zzz",
        account="z",
        window_label="Weekly",
        remaining_percent=80.0,
        days_until_reset=1.0,
        plan=None,
        message="sooner",
        source="codexbar",
        score=90.0,
        kind="burn",
    )
    # Equal capacity: the earlier reset needs more value rescued per day.
    assert alert_use_urgency(sooner) > alert_use_urgency(later)
    assert _alert_queue_priority(sooner) > _alert_queue_priority(later)
    text = render_priority_ladder([later, sooner], color=False)
    assert text.index("Zzz") > text.index("Aaa")
    assert text.strip().splitlines()[-1].startswith("use")
    assert "Zzz" in text.strip().splitlines()[-1]


def test_priority_ladder_empty_queue_puts_soonest_known_refill_last():
    def empty(provider: str, days: float | None) -> UseOrLoseAlert:
        return UseOrLoseAlert(
            urgency=Urgency.HIGH,
            provider=provider,
            account=None,
            window_label="quota",
            remaining_percent=0.0,
            days_until_reset=days,
            plan=None,
            message="empty",
            source="test",
            score=50.0,
            kind="conserve",
        )

    text = render_priority_ladder(
        [empty("empty_soon", 1.0), empty("empty_unknown", None), empty("empty_far", 7.0)],
        color=False,
        width=200,
    )
    assert text.index("Empty_Unknown") < text.index("Empty_Far") < text.index("Empty_Soon")


def test_priority_ladder_error_queue_is_deterministic_without_fake_urgency():
    now = utcnow()
    snapshot = Snapshot(
        collected_at=now,
        accounts=[
            AccountUsage(provider="z_error", source="test", error="failed"),
            AccountUsage(provider="a_error", source="test", error="failed"),
        ],
    )
    text = render_priority_ladder([], snapshot=snapshot, color=False, width=200)
    assert text.index("A_Error") < text.index("Z_Error")


def test_priority_ladder_na_queue_puts_larger_inventory_last():
    now = utcnow()
    snapshot = Snapshot(
        collected_at=now,
        accounts=[
            AccountUsage(
                provider="inventory_large",
                source="test",
                billing_kind=BillingKind.PREPAID_BALANCE,
                balance_usd=20.0,
            ),
            AccountUsage(
                provider="inventory_small",
                source="test",
                billing_kind=BillingKind.PREPAID_BALANCE,
                balance_usd=2.0,
            ),
        ],
    )
    text = render_priority_ladder([], snapshot=snapshot, color=False, width=200)
    assert text.index("Inventory_Small") < text.index("Inventory_Large")


def test_priority_ladder_slow_queue_puts_safest_to_resume_last():
    now = utcnow()

    def slow(provider: str, score: float, exhaust_days: float) -> UseOrLoseAlert:
        return UseOrLoseAlert(
            urgency=Urgency.HIGH,
            provider=provider,
            account=None,
            window_label="weekly",
            remaining_percent=80.0,
            days_until_reset=7.0,
            plan=None,
            message="conserve",
            source="test",
            score=score,
            kind="conserve",
            pace=PaceProfile(
                elapsed_fraction=0.2,
                used_fraction=0.2,
                pace_ratio=2.0,
                projected_used_fraction=1.0,
                projected_waste_fraction=0.0,
                projected_waste_usd=0.0,
                projected_exhaust_at=now + timedelta(days=exhaust_days),
            ),
        )

    severe = slow("slow_severe", 90.0, 1.0)
    mild = slow("slow_mild", 50.0, 6.0)
    text = render_priority_ladder([mild, severe], color=False, width=200)
    assert text.index("Slow_Severe") < text.index("Slow_Mild")


def test_priority_ladder_mid_queue_uses_remaining_capacity_and_deadline():
    now = utcnow()

    def account(provider: str, remaining: float, days: float) -> AccountUsage:
        return AccountUsage(
            provider=provider,
            source="test",
            billing_kind=BillingKind.SUBSCRIPTION_WINDOW,
            windows=[
                QuotaWindow(
                    label="weekly",
                    remaining_percent=remaining,
                    resets_at=now + timedelta(days=days),
                    window_minutes=10080,
                )
            ],
        )

    snapshot = Snapshot(
        collected_at=now,
        # Both past the early gate: a 12-day reset on a 7-day window clamps elapsed to 0, which the
        # analyzer's min_elapsed_fraction now routes to capacity instead of a projection.
        accounts=[account("mid_soon", 90.0, 2.0), account("mid_far", 90.0, 5.0)],
    )
    text = render_priority_ladder([], snapshot=snapshot, color=False, width=200)
    assert text.index("Mid_Far") < text.index("Mid_Soon")


def test_priority_ladder_mid_queue_uses_most_valuable_clock_without_nested_5h_noise():
    now = utcnow()

    def window(label: str, remaining: float, days: float, minutes: int) -> QuotaWindow:
        return QuotaWindow(
            label=label,
            remaining_percent=remaining,
            resets_at=now + timedelta(days=days),
            window_minutes=minutes,
        )

    def account(provider: str, windows: list[QuotaWindow]) -> AccountUsage:
        return AccountUsage(
            provider=provider,
            source="test",
            billing_kind=BillingKind.SUBSCRIPTION_WINDOW,
            windows=windows,
        )

    # No config: every provider is unpriced, so each is valued at the cheapest built-in
    # plan ($10).  Capacity is dollars at risk in the clock that drives the row:
    #   weekly 80% = $2.76, monthly 80% = $8.00, monthly 0.8% = $0.08, monthly 0.5% = $0.05.
    snapshot = Snapshot(
        collected_at=now,
        accounts=[
            # Its full 5h window is worth $0.10 if counted, which would lift this row
            # above mid_tiny_monthly; ignored beside the monthly clock, it is worth $0.05.
            account(
                "mid_short_noise",
                [
                    window("5-hour", 100.0, 0.2, 300),
                    window("monthly", 0.5, 20.0, 43200),
                ],
            ),
            account("mid_tiny_monthly", [window("monthly", 0.8, 20.0, 43200)]),
            account("mid_monthly_only", [window("monthly", 80.0, 20.0, 43200)]),
            account(
                "mid_weekly_signal",
                [
                    window("5-hour", 100.0, 0.2, 300),
                    window("weekly", 80.0, 2.0, 10080),
                    window("monthly", 0.5, 20.0, 43200),
                ],
            ),
        ],
    )
    text = render_priority_ladder([], snapshot=snapshot, color=False, width=200)
    assert (
        text.index("Mid_Short_Noise")
        < text.index("Mid_Tiny_Monthly")
        < text.index("Mid_Monthly_Only")
        < text.index("Mid_Weekly_Signal")
    )


def test_clock_matrix_action_score_covers_all_bands_and_uses_color():
    now = utcnow()

    def alert(
        provider: str,
        *,
        kind: str,
        urgency: Urgency,
        score: float,
        remaining: float,
        days: float | None,
        pace: PaceProfile | None = None,
    ) -> UseOrLoseAlert:
        return UseOrLoseAlert(
            urgency=urgency,
            provider=provider,
            account=None,
            window_label="weekly",
            remaining_percent=remaining,
            days_until_reset=days,
            plan=None,
            message=kind,
            source="test",
            score=score,
            kind=kind,
            pace=pace,
        )

    alerts = [
        alert("empty_score", kind="conserve", urgency=Urgency.HIGH, score=100.0, remaining=0.0, days=2.0),
        alert(
            "slow_score",
            kind="conserve",
            urgency=Urgency.HIGH,
            score=90.0,
            remaining=80.0,
            days=7.0,
            pace=PaceProfile(
                elapsed_fraction=0.2,
                used_fraction=0.2,
                pace_ratio=2.0,
                projected_used_fraction=1.0,
                projected_waste_fraction=0.0,
                projected_waste_usd=0.0,
                projected_exhaust_at=now + timedelta(days=1.0),
            ),
        ),
        alert("mid_score", kind="burn", urgency=Urgency.LOW, score=50.0, remaining=60.0, days=12.0),
        alert("use_score", kind="burn", urgency=Urgency.HIGH, score=100.0, remaining=100.0, days=1.0),
    ]
    snapshot = Snapshot(
        collected_at=now,
        accounts=[
            AccountUsage(provider="error_score", source="test", error="failed"),
            AccountUsage(
                provider="na_score",
                source="test",
                billing_kind=BillingKind.PREPAID_BALANCE,
                balance_usd=5.0,
            ),
        ],
    )

    plain = render_clock_matrix(alerts, snapshot=snapshot, color=False, width=200)
    assert plain.splitlines()[0].split()[0] == "##"
    scores = {
        parts[0]: parts[1] for line in plain.splitlines() if line[:5].strip() in _BAND_TAGS and (parts := line.split())
    }
    assert scores["error"] == "??"
    assert scores["empty"] == "0"
    assert scores["n/a"] == "--"
    assert 25 <= int(scores["slow"]) <= 49
    assert 50 <= int(scores["mid"]) <= 74
    # use_score is unpriced, so it is valued at the cheapest built-in plan ($10); a weekly
    # window is 34.5% of the waking month and 100% is left: $3.45, log-scaled from $0.01..$100
    # onto 75-99 -> 75 + round(0.634 x 24) = 90.
    assert scores["use"] == "90"

    colored = render_clock_matrix(alerts, snapshot=snapshot, color=True, width=200)
    assert "\033[32m\033[1m90" in colored


def test_action_score_has_contiguous_cross_band_boundaries():
    """Category transitions add evidence, not an artificial 30-point gap."""
    from aiuse.report import _queue_score

    # priority[0] is capacity (dollars at risk) in every active band, log-scaled over the
    # same $0.01..$100 span onto the band's own range.
    assert _queue_score(3, (0.01, 0.0, 0.0)) == 25  # least-capacity slow (floor)
    assert _queue_score(3, (100.0, 0.0, 0.0)) == 49  # most-capacity slow
    assert _queue_score(4, (0.01, 0.0, 0.0)) == 50  # weakest mid
    assert _queue_score(4, (100.0, 0.0, 0.0)) == 74  # strongest mid
    assert _queue_score(5, (0.01, 0.0, 0.0)) == 75  # weakest use
    assert _queue_score(5, (100.0, 0.0, 0.0)) == 99  # strongest use
    # Clamped, not extrapolated: outside the span a row stays inside its band.
    assert _queue_score(3, (0.0, 0.0, 0.0)) == 25
    assert _queue_score(5, (10_000.0, 0.0, 0.0)) == 99
    # One capacity sits at the same relative position in every band ($1 is halfway).
    assert [_queue_score(band, (1.0, 0.0, 0.0)) for band in (3, 4, 5)] == [37, 62, 87]


def test_window_value_usd_prices_the_account_and_keeps_unpriceable_providers_none():
    """Per-account price (aiuse-qm7); an unpriced provider shows no dollars, never a fallback price."""
    from aiuse.report import _window_value_usd

    plans = {
        "claude": {"monthly_price": 20, "value_multiplier": {"5h": 1.4}, "max@x.com": {"monthly_price": 200}},
        "devin": {"name": "Devin"},
        "other": {"only@x.com": {"monthly_price": 30}},
    }
    weekly = QuotaWindow(label="weekly", remaining_percent=50.0, window_minutes=10080)
    five_hour = QuotaWindow(label="5-hour", remaining_percent=100.0, window_minutes=300)
    weekly_share = 10080 / (16 * 30.44 * 60)
    five_hour_share = 300 / (16 * 30.44 * 60)

    assert _window_value_usd(weekly, 50.0, "claude", "max@x.com", plans, {}) == pytest.approx(
        200 * weekly_share * 0.5, abs=0.01
    )
    assert _window_value_usd(weekly, 50.0, "claude", "pro@x.com", plans, {}) == pytest.approx(
        20 * weekly_share * 0.5, abs=0.01
    )
    # value_multiplier keeps applying on top of the account's price.
    assert _window_value_usd(five_hour, 100.0, "claude", "max@x.com", plans, {}) == pytest.approx(
        200 * five_hour_share * 1.4, abs=0.01
    )
    # waking hours come from the analysis config.
    assert _window_value_usd(weekly, 50.0, "claude", "pro@x.com", plans, {"waking_hours_per_day": 8}) == pytest.approx(
        2 * 20 * weekly_share * 0.5, abs=0.01
    )
    # Legitimately unpriceable: no price anywhere, no plans at all, or no known window length.
    assert _window_value_usd(weekly, 50.0, "devin", None, plans, {}) is None
    assert _window_value_usd(weekly, 50.0, "claude", None, {}, {}) is None
    assert (
        _window_value_usd(QuotaWindow(label="quota", remaining_percent=50.0), 50.0, "claude", "max@x.com", plans, {})
        is None
    )
    # An account-level price alone prices that account only.
    assert _window_value_usd(weekly, 50.0, "other", "only@x.com", plans, {}) == pytest.approx(
        30 * weekly_share * 0.5, abs=0.01
    )
    assert _window_value_usd(weekly, 50.0, "other", "someone@x.com", plans, {}) is None


def test_soft_window_score_combines_capacity_with_deadline_pressure():
    """A distant full pool must not outrank the same capacity near reset."""
    from aiuse.report import _window_use_urgency

    now = utcnow()
    near = QuotaWindow(label="weekly", used_percent=10.0, resets_at=now + timedelta(days=1.0))
    far = QuotaWindow(label="monthly", used_percent=0.0, resets_at=now + timedelta(days=28.0))

    assert _window_use_urgency(near) > _window_use_urgency(far)
    assert _window_use_urgency(near) == pytest.approx(78.75, abs=0.1)
    assert _window_use_urgency(far) == pytest.approx(20.0, abs=0.1)


def test_priority_ladder_includes_on_pace_providers():
    from datetime import timedelta

    from aiuse.models import BillingKind, QuotaWindow
    from aiuse.report import render_priority_ladder

    now = utcnow()
    ok = AccountUsage(
        provider="cursor",
        source="codexbar",
        account="c@x.com",
        billing_kind=BillingKind.SUBSCRIPTION_WINDOW,
        windows=[
            QuotaWindow(
                label="Cursor included",
                used_percent=40.0,
                remaining_percent=60.0,
                resets_at=now + timedelta(days=10),
                window_minutes=44640,
            )
        ],
    )
    snap = Snapshot(collected_at=now, accounts=[ok])
    text = render_priority_ladder([], snapshot=snap, color=False)
    assert text.startswith("mid")
    assert "Cursor" in text
    assert "60%" in text
    assert "\n\n" not in text


def test_priority_ladder_lists_antigravity_pools_separately():
    """Gemini and Claude/GPT budgets must each get a ladder row."""
    from datetime import timedelta

    from aiuse.models import BillingKind, QuotaWindow, Urgency, UseOrLoseAlert
    from aiuse.report import render_priority_ladder

    now = utcnow()
    acc = AccountUsage(
        provider="antigravity",
        source="codexbar",
        account="user@example.com",
        billing_kind=BillingKind.SUBSCRIPTION_WINDOW,
        windows=[
            QuotaWindow(
                label="Gemini 5-hour",
                used_percent=99.0,
                remaining_percent=1.0,
                resets_at=now + timedelta(hours=1),
                window_minutes=300,
            ),
            QuotaWindow(
                label="Gemini weekly",
                used_percent=34.0,
                remaining_percent=66.0,
                resets_at=now + timedelta(days=4),
                window_minutes=10080,
            ),
            QuotaWindow(
                label="Claude/GPT 5-hour",
                used_percent=57.0,
                remaining_percent=43.0,
                resets_at=now + timedelta(hours=3),
                window_minutes=300,
            ),
            QuotaWindow(
                label="Claude/GPT weekly",
                used_percent=19.0,
                remaining_percent=81.0,
                resets_at=now + timedelta(days=6),
                window_minutes=10080,
            ),
        ],
    )
    snap = Snapshot(collected_at=now, accounts=[acc])
    text = render_priority_ladder([], snapshot=snap, color=False)
    lines = [ln for ln in text.splitlines() if ln.strip()]
    assert len(lines) == 2
    joined = "\n".join(lines)
    assert "Gemini weekly" in joined
    assert "Claude/GPT weekly" in joined
    assert "66%" in joined
    assert "81%" in joined

    # One pool burn must not swallow the other pool's mid row.
    gemini_burn = UseOrLoseAlert(
        urgency=Urgency.HIGH,
        provider="antigravity",
        account="user@example.com",
        window_label="Gemini weekly",
        remaining_percent=66.0,
        days_until_reset=4.0,
        plan="Google AI",
        message="burn Gemini",
        source="codexbar",
        score=80.0,
        kind="burn",
    )
    text2 = render_priority_ladder([gemini_burn], snapshot=snap, color=False)
    assert "Gemini weekly" in text2
    assert "Claude/GPT weekly" in text2


def test_dollar_meter_names_direction_and_kind():
    """↓ counts down, ↑ counts up; plan, prepaid, and PAYG stay distinct."""
    assert dollar_meter("down", "plan", 80, 200) == "↓ $80.00 left of $200.00 plan"
    assert dollar_meter("down", "plan", 249.27, 250, compact=True) == "↓$249.27/$250.00 plan"
    assert dollar_meter("down", "prepaid", 1.64) == "↓ $1.64 prepaid"
    assert dollar_meter("down", "prepaid", 1.64, compact=True) == "↓$1.64 prepaid"
    assert dollar_meter("up", "PAYG", 16.89) == "↑ $16.89 PAYG"
    assert dollar_meter("up", "PAYG", 16.89, 50) == "↑ $16.89 of $50.00 PAYG"
    assert dollar_meter("up", "PAYG", 16.89, 50, compact=True) == "↑$16.89/$50.00 PAYG"


def test_api_inventory_note_uses_window_reset_description_before_generic_api():
    from aiuse.report import _api_inventory_note

    account = AccountUsage(
        provider="omp",
        account="anthropic api key",
        source="omp_agent_db",
        billing_kind=BillingKind.PREPAID_BALANCE,
        windows=[
            QuotaWindow(
                label="api key",
                used_percent=None,
                reset_description="Anthropic API credits; no balance known",
            )
        ],
    )
    assert _api_inventory_note(account) == "Anthropic API credits; no balance known"


def test_grok_extra_usage_wallet_fragment():
    account = AccountUsage(
        provider="grok",
        source="codexbar",
        usage_credits=UsageCredits(remaining=18.93, currency="USD"),
    )
    assert _extra_usage_wallet_fragment(account) == " · ↓ $18.93 prepaid"
    assert _extra_usage_wallet_fragment(AccountUsage(provider="grok", source="codexbar")) == ""


def test_clock_matrix_shows_reset_clock_beside_wallet_note():
    """A wallet must not suppress the reset cells: Grok renders weekly + credits."""
    snap = Snapshot(
        collected_at=utcnow(),
        accounts=[
            AccountUsage(
                source="codexbar",
                provider="grok",
                account="djbclark@gmail.com",
                billing_kind=BillingKind.SUBSCRIPTION_WINDOW,
                windows=[
                    QuotaWindow(
                        label="Grok usage limit",
                        used_percent=100.0,
                        remaining_percent=0.0,
                        resets_at=utcnow() + timedelta(days=3, hours=14),
                        window_minutes=10080,
                    )
                ],
                usage_credits=UsageCredits(remaining=14.46, currency="USD"),
            )
        ],
    )
    text = render_clock_matrix([], snapshot=snap, color=False)
    grok_line = next(line for line in text.splitlines() if "grok" in line)
    assert "100u/0l/3d14h" in grok_line
    # The wallet sits in OTHER, after the clocks: compact prepaid dollars.
    assert grok_line.endswith("↓$14.46 prepaid")
    assert grok_line.index("100u/0l/3d14h") < grok_line.index("$14.46")
    assert text.splitlines()[0].split()[-1] == "OTHER"


def test_clock_matrix_trims_other_before_dropping_pace():
    snap = Snapshot(
        collected_at=utcnow(),
        accounts=[
            AccountUsage(
                source="codexbar",
                provider="grok",
                account="djbclark@gmail.com",
                billing_kind=BillingKind.SUBSCRIPTION_WINDOW,
                windows=[
                    QuotaWindow(
                        label="Grok usage limit",
                        used_percent=100.0,
                        remaining_percent=0.0,
                        resets_at=utcnow() + timedelta(days=3, hours=14),
                        window_minutes=10080,
                    )
                ],
                usage_credits=UsageCredits(remaining=14.46, currency="USD"),
            )
        ],
    )
    full = render_clock_matrix([], snapshot=snap, color=False, width=200).splitlines()
    full_width = len(next(line for line in full if "grok" in line))

    trimmed = render_clock_matrix([], snapshot=snap, color=False, width=full_width - 4).splitlines()
    grok_line = next(line for line in trimmed if "grok" in line)
    assert "PACE" in trimmed[0]
    assert grok_line.endswith("…✂")
    assert len(grok_line) == full_width - 4
    assert trimmed[0].split()[-1] == "OTHER"

    # Trimming stops at the OTHER header's width; PACE still survives compacting
    # deadlines and only drops as the final squish stage.
    narrow = render_clock_matrix([], snapshot=snap, color=False, width=full_width - 12).splitlines()
    assert "PACE" in narrow[0]
    very_narrow = render_clock_matrix([], snapshot=snap, color=False, width=40).splitlines()
    assert "PACE" not in very_narrow[0]


def test_clock_matrix_depleted_clock_reads_empty_despite_sibling_conserve_alert():
    """A depleted 5h clock blocks its pool; a sibling weekly conserve alert must
    not downgrade the row tag from ``empty`` to ``slow``.

    The exhausted window raises no alert of its own (zero projected waste is
    ``on_pace``), so the alert band used to be taken from the healthy sibling.
    """
    snap = Snapshot(
        collected_at=utcnow(),
        accounts=[
            AccountUsage(
                source="codexbar",
                provider="codex",
                account="gmail",
                billing_kind=BillingKind.SUBSCRIPTION_WINDOW,
                windows=[
                    QuotaWindow(
                        label="5-hour",
                        used_percent=100.0,
                        remaining_percent=0.0,
                        resets_at=utcnow() + timedelta(hours=2, minutes=12),
                        window_minutes=300,
                    ),
                    QuotaWindow(
                        label="weekly",
                        used_percent=47.0,
                        remaining_percent=53.0,
                        resets_at=utcnow() + timedelta(days=5),
                        window_minutes=10080,
                    ),
                ],
            )
        ],
    )
    alert = UseOrLoseAlert(
        urgency=Urgency.HIGH,
        provider="codex",
        account="gmail",
        window_label="weekly",
        remaining_percent=53.0,
        days_until_reset=5.0,
        plan=None,
        message="pace yourself",
        source="codexbar",
        score=40.0,
        kind="conserve",
        window_minutes=10080,
    )
    with_alert = next(
        line
        for line in render_clock_matrix([alert], snapshot=snap, color=False, width=140).splitlines()
        if "codex" in line
    )
    assert with_alert.startswith("empty")
    assert with_alert.split()[1] == "0"
    assert "100u/0l/2h12m" in with_alert

    # Same row without the sibling alert was already ``empty``; it must stay so.
    without_alert = next(
        line for line in render_clock_matrix([], snapshot=snap, color=False, width=140).splitlines() if "codex" in line
    )
    assert without_alert.startswith("empty")


def test_clock_matrix_wallet_only_row_stays_note_only():
    """No windows → the whole row is still the inventory note (wallet case)."""
    snap = Snapshot(
        collected_at=utcnow(),
        accounts=[
            AccountUsage(
                source="codexbar",
                provider="grok",
                account="djbclark@gmail.com",
                usage_credits=UsageCredits(remaining=14.46, currency="USD"),
            )
        ],
    )
    text = render_clock_matrix([], snapshot=snap, color=False)
    grok_line = next(line for line in text.splitlines() if "grok" in line)
    assert "↓ $14.46 prepaid" in grok_line
    assert "%/" not in grok_line


def test_negative_prepaid_is_empty_band():
    """Negative/zero prepaid balance should be classified as empty, not n/a."""
    from aiuse.models import AccountUsage, BillingKind, Snapshot, utcnow
    from aiuse.report import render_priority_ladder

    acc = AccountUsage(
        source="codexbar",
        provider="opencode-zen",
        billing_kind=BillingKind.PREPAID_BALANCE,
        balance_usd=-0.04,
        windows=[],
    )
    snap = Snapshot(collected_at=utcnow(), accounts=[acc])
    text = render_priority_ladder([], snapshot=snap, color=False)
    assert text.startswith("empty")
    assert "n/a" not in text
    assert "-0.04" in text


def test_deepseek_prepaid_has_no_use_urgency():
    """Deepseek CodexBar row is prepaid tokens — not '100% left · use before reset'."""
    from aiuse.analysis.ranking import alert_use_urgency
    from aiuse.models import BillingKind, QuotaWindow
    from aiuse.report import (
        _account_use_urgency,
        render_priority_ladder,
    )

    deepseek = AccountUsage(
        source="codexbar",
        provider="deepseek",
        account="CodexBar",
        billing_kind=BillingKind.PREPAID_BALANCE,
        balance_usd=4.99,
        windows=[
            QuotaWindow(
                label="Deepseek quota 1 (name not supplied by CodexBar)",
                used_percent=0.0,
                remaining_percent=100.0,
                resets_at=None,
            )
        ],
    )
    # Fake 100% window must not score like a subscription burn candidate.
    assert _account_use_urgency(deepseek) == 0.0

    sub = AccountUsage(
        source="codexbar",
        provider="cursor",
        account="c@x.com",
        billing_kind=BillingKind.SUBSCRIPTION_WINDOW,
        windows=[
            QuotaWindow(
                label="Cursor included",
                used_percent=40.0,
                remaining_percent=60.0,
                resets_at=utcnow() + timedelta(days=10),
                window_minutes=44640,
            )
        ],
    )
    assert _account_use_urgency(sub) > _account_use_urgency(deepseek)

    empty = UseOrLoseAlert(
        urgency=Urgency.HIGH,
        provider="copilot",
        account="default",
        window_label="premium",
        remaining_percent=0.0,
        days_until_reset=7.0,
        plan=None,
        message="gone",
        source="tokscale",
        score=90.0,
        kind="conserve",
    )
    slow = UseOrLoseAlert(
        urgency=Urgency.HIGH,
        provider="codex",
        account="a@x.com",
        window_label="Weekly",
        remaining_percent=10.0,
        days_until_reset=3.0,
        plan=None,
        message="pace",
        source="codexbar",
        score=70.0,
        kind="conserve",
    )
    snap = Snapshot(collected_at=utcnow(), accounts=[deepseek, sub])
    text = render_priority_ladder([empty, slow], snapshot=snap, color=False)
    deep_line = next(line for line in text.splitlines() if "eepseek" in line)
    assert deep_line.startswith("n/a")
    assert "↓ $4.99 prepaid" in deep_line
    assert "balance" not in deep_line
    assert "no expiry" not in deep_line
    assert "100%" not in deep_line
    assert "use before" not in deep_line.casefold()
    # Lane order: empty → n/a → slow → mid
    assert text.index("empty") < text.index("n/a")
    assert text.index("n/a") < text.index("slow")
    cursor_line = next(line for line in text.splitlines() if "Cursor" in line)
    assert text.index(deep_line) < text.index(cursor_line)

    large = UseOrLoseAlert(
        urgency=Urgency.INFO,
        provider="openrouter",
        account="default",
        window_label="$18.90",
        remaining_percent=0.0,
        days_until_reset=None,
        plan=None,
        message="prepaid",
        source="codexbar",
        score=0.0,
        kind="prepaid",
    )
    assert alert_use_urgency(large) == 0.0
    prepaid_text = render_priority_ladder([large], color=False)
    assert prepaid_text.startswith("n/a")
    assert "↓ $18.90" in prepaid_text
    assert "no expiry" not in prepaid_text
    assert "use before" not in prepaid_text.casefold()
    assert "100%" not in prepaid_text
    matrix_text = render_clock_matrix([large], color=False, width=200)
    assert "* [↓ $18.90]" in matrix_text


def test_brief_aliases_default_priority_ladder():
    now = utcnow()
    acc = AccountUsage(provider="codex", source="codexbar", account="a@x.com")
    snap = Snapshot(collected_at=now, accounts=[acc])
    default = render_report(snap, [], config={}, color=False)
    brief = render_report(snap, [], config={}, color=False, brief=True)
    assert default == brief
    assert "## Per-provider usage" not in brief


def test_full_report_includes_providers():
    now = utcnow()
    acc = AccountUsage(provider="codex", source="codexbar", account="a@x.com")
    text = render_report(
        Snapshot(collected_at=now, accounts=[acc]),
        [],
        config={},
        color=False,
        full=True,
    )
    assert "(full)" in text
    assert "## Per-provider usage" in text
    assert "## Tips" in text
    assert "History:" in text
    assert "learning" in text


def test_brief_report_omits_usage_and_tips():
    from datetime import timedelta

    from aiuse.models import BillingKind, QuotaWindow

    now = utcnow()
    acc = AccountUsage(
        provider="codex",
        source="codexbar",
        account="a@x.com",
        billing_kind=BillingKind.SUBSCRIPTION_WINDOW,
        windows=[
            QuotaWindow(
                label="Weekly",
                used_percent=10.0,
                remaining_percent=90.0,
                resets_at=now + timedelta(days=5),
                window_minutes=10080,
            )
        ],
    )
    snap = Snapshot(collected_at=now, accounts=[acc], collector_errors=["tokscale: boom"])
    text = render_report(snap, [], config={}, color=False, brief=True)
    assert "## Per-provider usage" not in text
    assert "## Cross-checks" not in text
    assert "## Tips" not in text
    lines = text.splitlines()
    assert lines[0].split()[0] == "##"
    assert lines[1].startswith("mid")
    assert "codex" in text
    # Consumption and headroom print together, labeled: 10u used / 90l left.
    assert "10u/90l" in lines[1]


def test_glance_respects_custom_width():
    alerts = [
        UseOrLoseAlert(
            urgency=Urgency.HIGH,
            provider="codex",
            account="long.email.address@example.com",
            window_label="Codex weekly quota with a long label",
            remaining_percent=88.0,
            days_until_reset=4.4,
            plan=None,
            message="x",
            source="codexbar",
            score=50.0,
            kind="burn",
        )
    ]
    narrow = _render_brief_action_plan(alerts, _Style(False), clamp_width=50, max_lines=10)
    wide = _render_brief_action_plan(alerts, _Style(False), clamp_width=120, max_lines=10)
    assert all(len(_strip_ansi(line)) <= 50 for line in narrow)
    assert any(len(_strip_ansi(line)) > 50 for line in wide)


def test_at_a_glance_clamps_to_the_terminal_not_the_rule_width(monkeypatch):
    """A wide terminal must not have its alert rows cut at the 80-column rule.

    The plain renderer draws its section rules at ACTION_PLAN_WIDTH regardless
    of terminal size, and used to pass that same 80 down as the truncation
    width. On a 200-column terminal the at-a-glance rows were therefore cut with
    "…" for no reason. Reachable whenever the detailed plan exceeds
    ACTION_PLAN_MAX_LINES, which is what the 12 alerts below force.
    """
    now = utcnow()
    alerts = [
        UseOrLoseAlert(
            urgency=Urgency.MEDIUM,
            provider="codex",
            # Sized so a row lands between ACTION_PLAN_WIDTH and TABLE_MAX_WIDTH:
            # long enough that the old 80-column clamp cut it, short enough that
            # the new one does not.
            account=f"user{i}@example.com",
            window_label=f"Codex weekly quota {i}",
            remaining_percent=70.0 + i,
            days_until_reset=4.0,
            plan=None,
            message="x",
            source="codexbar",
            score=float(30 - i),
            kind="burn",
        )
        for i in range(12)
    ]

    def _glance_rows(columns: str) -> list[str]:
        monkeypatch.setenv("COLUMNS", columns)
        text = render_report(
            Snapshot(collected_at=now, accounts=[]),
            alerts,
            config={},
            color=False,
            full=True,
        )
        start = text.index("## Action plan — at a glance")
        return [line for line in text[start:].splitlines() if line.startswith("  ") and "·" in line]

    wide_rows = _glance_rows("200")
    assert wide_rows, "expected the at-a-glance block to be reached"
    # Nothing truncated, and rows genuinely exceed the 80-column rule width.
    assert not any(row.endswith("…") for row in wide_rows)
    assert any(len(row) > ACTION_PLAN_WIDTH for row in wide_rows)
    # Still bounded — a very wide terminal does not mean unbounded rows.
    assert all(len(row) <= TABLE_MAX_WIDTH for row in wide_rows)

    # A narrow terminal still clamps, so the block keeps fitting its viewport.
    narrow_rows = _glance_rows("60")
    assert all(len(row) <= 60 for row in narrow_rows)


def test_render_cross_checks_use_soft_labels():
    now = utcnow()
    snap = Snapshot(
        collected_at=now,
        cross_checks=[
            CrossCheck(
                provider="claude",
                account="a@x.com",
                status="warning",
                sources=["cswap", "CodexBar"],
                message="Tools disagree on some live quota figures: weekly differs. Small gaps are often expected.",
            ),
            CrossCheck(
                provider="codex",
                account=None,
                status="consistent",
                sources=["CodexBar", "tokscale"],
                message="Agree on 1 overlapping live quota measurement within tolerance.",
            ),
        ],
    )
    text = render_report(snap, [], config={}, color=False, full=True)
    assert "[NOTE]" in text
    assert "[OK]" in text
    assert "WARNING" not in text
    assert "informational" in text.lower()
    assert "cswap-only" in text or "poll" in text.lower()


def test_throttled_monthly_waste_stays_near_plan_scale_for_realistic_value():
    """Property: monthly waste ≈ value_usd * cycles; for value from clamp, not absurd *30."""
    monthly_price = 20.0
    remaining_frac = 0.5
    value_usd = monthly_price * remaining_frac  # max per-cycle after Fix #4 clamp
    window_minutes = 300
    waking = 16.0
    from aiuse.analysis.use_or_lose import DAYS_PER_MONTH

    cycles = (waking * DAYS_PER_MONTH * 60) / window_minutes
    monthly_waste = value_usd * cycles
    # 5h windows can waste more than one month's sticker price if chronically underused
    # (many cycles) — but must not use the old *30 formula ($300 for $10/cycle).
    assert monthly_waste != value_usd * 30
    line = _throttled_waste_line(
        _alert_with_value(window_minutes=window_minutes, value_usd=value_usd),
        _Style(False),
        waking_hours_per_day=waking,
    )
    assert f"~${monthly_waste:.2f}/month" in line


def _matrix_snapshot():
    """One account per shape the table has to handle."""
    from aiuse.models import BillingKind

    now = utcnow()
    return Snapshot(
        collected_at=now,
        accounts=[
            # Nested windows on two clocks, one account.
            AccountUsage(
                provider="claude",
                source="cswap",
                account="me@gmail.com",
                billing_kind=BillingKind.SUBSCRIPTION_WINDOW,
                windows=[
                    QuotaWindow(
                        label="Claude Code 5-hour",
                        used_percent=75.0,
                        remaining_percent=25.0,
                        resets_at=now + timedelta(hours=4),
                        window_minutes=300,
                    ),
                    QuotaWindow(
                        label="Claude Code weekly",
                        used_percent=3.0,
                        remaining_percent=97.0,
                        resets_at=now + timedelta(days=7),
                        window_minutes=10080,
                    ),
                ],
            ),
            # Two hard-separated pools under one account.
            AccountUsage(
                provider="antigravity",
                source="codexbar",
                account="me@gmail.com",
                billing_kind=BillingKind.SUBSCRIPTION_WINDOW,
                windows=[
                    QuotaWindow(
                        label="Gemini weekly",
                        used_percent=12.0,
                        remaining_percent=88.0,
                        resets_at=now + timedelta(days=6),
                        window_minutes=10080,
                    ),
                    QuotaWindow(
                        label="Claude/GPT weekly",
                        used_percent=0.0,
                        remaining_percent=100.0,
                        resets_at=now + timedelta(days=6),
                        window_minutes=10080,
                    ),
                ],
            ),
            AccountUsage(
                provider="openrouter",
                source="codexbar",
                billing_kind=BillingKind.PREPAID_BALANCE,
                balance_usd=4.30,
            ),
            AccountUsage(provider="grok", source="codexbar", error="session expired"),
        ],
    )


def test_clock_matrix_puts_each_window_under_its_own_clock():
    text = render_clock_matrix([], snapshot=_matrix_snapshot(), color=False)
    rows = {line.split()[2]: line for line in text.splitlines() if line[:5].strip() in _BAND_TAGS}

    # Claude reports both clocks; the monthly cell is empty, not fabricated.
    claude = rows["claude"].split()
    assert "75u/25l/4h" in claude
    assert "3u/97l/7d" in claude
    assert claude.index("75u/25l/4h") < claude.index("3u/97l/7d") < claude.index("<-")


def test_clock_matrix_shows_used_not_remaining():
    """0 must mean untouched and 100 exhausted — and both print, labeled."""
    text = render_clock_matrix([], snapshot=_matrix_snapshot(), color=False)
    claude = next(line for line in text.splitlines() if " claude " in line)
    assert "75u/25l" in claude  # used first, left second, labeled per cell
    assert "3u/97l" in claude


def test_clock_matrix_splits_independent_pools_into_their_own_rows():
    text = render_clock_matrix([], snapshot=_matrix_snapshot(), color=False)
    agy = [line for line in text.splitlines() if " antigravity " in line]
    assert len(agy) == 2
    scopes = sorted(line.split()[3] for line in agy)
    assert scopes == ["claude/gpt", "gemini"]


def test_clock_matrix_keeps_non_window_accounts_as_notes():
    text = render_clock_matrix([], snapshot=_matrix_snapshot(), color=False)
    assert "↓ $4.30 prepaid" in text
    assert "session expired" in text


def test_clock_matrix_labels_expired_opencode_go_subscription():
    snap = Snapshot(
        collected_at=utcnow(),
        accounts=[
            AccountUsage(
                source="opencode_go",
                provider="opencode-go",
                plan="expired",
                billing_kind=BillingKind.SUBSCRIPTION_WINDOW,
                windows=[
                    QuotaWindow(
                        label="OpenCode Go",
                        remaining_percent=0.0,
                        reset_description="subscription expired",
                    )
                ],
            )
        ],
    )
    matrix = render_clock_matrix([], snapshot=snap, color=False)
    go_line = next(line for line in matrix.splitlines() if "opencode" in line)
    assert go_line.startswith("empty")
    assert "subscription expired" in go_line
    assert "98%" not in go_line
    assert "2%" not in go_line

    ladder = render_priority_ladder([], snapshot=snap, color=False)
    assert "subscription expired" in ladder
    assert ladder.startswith("empty")
    assert "0% left" not in ladder


def test_clock_matrix_labels_config_lapsed_subscription():
    snap = Snapshot(
        collected_at=utcnow(),
        accounts=[
            AccountUsage(
                source="cswap",
                provider="claude",
                account="me@mit.edu",
                plan="expired",
                billing_kind=BillingKind.SUBSCRIPTION_WINDOW,
                windows=[
                    QuotaWindow(
                        label="claude subscription",
                        remaining_percent=0.0,
                        reset_description="subscription not renewed (not renewed 2026-08)",
                    )
                ],
            )
        ],
    )
    matrix = render_clock_matrix([], snapshot=snap, color=False)
    claude_line = next(line for line in matrix.splitlines() if "claude" in line)
    assert claude_line.startswith("empty")
    assert "subscription not renewed" in claude_line

    ladder = render_priority_ladder([], snapshot=snap, color=False)
    assert "subscription not renewed" in ladder
    assert ladder.startswith("empty")
    assert "0% left" not in ladder


def test_clock_matrix_sheds_columns_before_truncating_numbers():
    snap = _matrix_snapshot()
    wide = render_clock_matrix([], snapshot=snap, color=False, width=120)
    narrow = render_clock_matrix([], snapshot=snap, color=False, width=60)

    assert "PACE" in wide
    assert "PACE" not in narrow
    assert "NEXT" not in wide
    # The clock columns are the point of the table and survive the squeeze.
    for header in ("5H", "WEEK", "MONTH"):
        assert header in narrow
    assert all(len(_strip_ansi(line)) <= 60 for line in narrow.splitlines())


def test_clock_matrix_shortens_emails_to_their_domain():
    snap = _matrix_snapshot()
    snap.accounts.append(AccountUsage(provider="claude", source="test", account="other@mit.edu", error="down"))
    text = render_clock_matrix([], snapshot=snap, color=False)
    assert "ACCT" in text.splitlines()[0]
    assert "gmail" in text
    assert "mit" in text
    assert "me@gmail.com" not in text


def test_clock_matrix_hides_acct_when_no_service_has_two_different_accounts():
    snap = _matrix_snapshot()
    snap.accounts.append(AccountUsage(provider="codex", source="test", account="other@mit.edu", error="down"))
    text = render_clock_matrix([], snapshot=snap, color=False, width=200)
    assert "ACCT" not in text.splitlines()[0]
    built = _build_matrix_rows([], snap, None)
    assert not _matrix_shows_account(built)


def test_clock_matrix_keeps_full_account_when_short_names_collide():
    from aiuse.models import BillingKind

    now = utcnow()
    windows = [
        QuotaWindow(
            label="Claude Code weekly",
            used_percent=10.0,
            remaining_percent=90.0,
            resets_at=now + timedelta(days=3),
            window_minutes=10080,
        )
    ]
    snap = Snapshot(
        collected_at=now,
        accounts=[
            AccountUsage(
                provider="claude",
                source="cswap",
                account=who,
                billing_kind=BillingKind.SUBSCRIPTION_WINDOW,
                windows=list(windows),
            )
            for who in ("a@gmail.com", "b@gmail.com")
        ],
    )
    text = render_clock_matrix([], snapshot=snap, color=False)
    # Both would shorten to "gmail", so neither may: each keeps its full address,
    # cut to the 9-character ACCT cap, which still tells them apart.
    assert "a@gmail.…" in text
    assert "b@gmail.…" in text
    assert "gmail " not in text


@pytest.mark.parametrize(
    ("days", "kwargs", "expected"),
    [
        (None, {}, None),
        (0.0, {}, "now"),
        (-0.1, {}, "now"),
        (45 / 86400, {}, "45s"),
        (6 / 1440, {}, "6m"),
        ((3 * 60 + 43) / 1440, {}, "3h43m"),
        (3 / 24, {}, "3h"),
        (14 / 24, {}, "14h"),
        (1 + 15 / 24, {}, "1d15h"),
        (2 + 14 / 24, {}, "2d14h"),
        (4 + 4 / 24, {}, "4d4h"),
        (27 + 4 / 24, {}, "27d4h"),
        (27.0, {}, "27d"),
        (12.2, {"estimated": True}, "~12d"),
        (0.4, {"estimated": True}, "~10h"),
        ((3 * 60 + 43) / 1440, {"compact": True}, "3h"),
        (2 + 14 / 24, {"compact": True}, "2d"),
        (4 / 24, {}, "4h"),
    ],
)
def test_format_reset_span_option_b(days, kwargs, expected):
    span = _format_reset_span(days, **kwargs)
    assert (None if span is None else span.plain()) == expected


def test_format_reset_span_omits_minutes_once_days_are_showing():
    # 1d 0h 30m rounds to the hour and then drops the zero hour.
    span = _format_reset_span(1 + 30 / 1440)
    assert span is not None
    assert span.plain() == "1d"


def test_clock_matrix_puts_reset_after_slash_not_in_next_column():
    now = utcnow()
    snap = Snapshot(
        collected_at=now,
        accounts=[
            AccountUsage(
                provider="claude",
                source="cswap",
                account="me@gmail.com",
                billing_kind=BillingKind.SUBSCRIPTION_WINDOW,
                windows=[
                    QuotaWindow(
                        label="Claude Code 5-hour",
                        used_percent=10.0,
                        remaining_percent=90.0,
                        resets_at=now + timedelta(hours=3, minutes=43),
                        window_minutes=300,
                    ),
                    QuotaWindow(
                        label="Claude Code weekly",
                        used_percent=16.0,
                        remaining_percent=84.0,
                        resets_at=now + timedelta(days=2, hours=14),
                        window_minutes=10080,
                    ),
                ],
            )
        ],
    )
    text = render_clock_matrix([], snapshot=snap, color=False, width=120)
    assert "NEXT" not in text
    assert "10u/90l/3h43m" in text
    assert "16u/84l/2d14h" in text


def test_clock_matrix_omits_slash_when_clock_has_no_timestamp():
    now = utcnow()
    snap = Snapshot(
        collected_at=now,
        accounts=[
            AccountUsage(
                provider="zai",
                source="codexbar",
                billing_kind=BillingKind.SUBSCRIPTION_WINDOW,
                windows=[
                    QuotaWindow(
                        label="z.ai 5-hour",
                        used_percent=12.0,
                        remaining_percent=88.0,
                        window_minutes=300,
                    ),
                    QuotaWindow(
                        label="z.ai weekly",
                        used_percent=0.0,
                        remaining_percent=100.0,
                        resets_at=now + timedelta(days=6, hours=20),
                        window_minutes=10080,
                    ),
                ],
            )
        ],
    )
    text = render_clock_matrix([], snapshot=snap, color=False, width=120)
    zai = next(line for line in text.splitlines() if " zai " in line)
    assert "0u/100l/6d20h" in zai
    # The 5h cell is a labeled pair, not 12u/88l/—.
    assert "12u/88l/—" not in zai
    tokens = zai.split()
    assert "12u/88l" in tokens


def test_clock_matrix_pads_percents_and_colors_only_the_left_token():
    """A short ``4u/96l`` must not slide the next clock left of a ``79u/21l``.

    Color wraps the whole left token (``21l``), not just the digits, and the
    used side stays plain. Stripping ANSI leaves the plain table unchanged.
    """
    now = utcnow()

    def window(label: str, used: float, left: float, *, window_minutes: int, **when: float) -> QuotaWindow:
        return QuotaWindow(
            label=label,
            used_percent=used,
            remaining_percent=left,
            resets_at=now + timedelta(**when),
            window_minutes=window_minutes,
        )

    snap = Snapshot(
        collected_at=now,
        accounts=[
            AccountUsage(
                provider="claude",
                source="cswap",
                account="me@gmail.com",
                billing_kind=BillingKind.SUBSCRIPTION_WINDOW,
                windows=[
                    window("5-hour", 79.0, 21.0, window_minutes=300, hours=1, minutes=52),
                    window("weekly", 56.0, 44.0, window_minutes=10080, days=5, hours=8),
                ],
            ),
            AccountUsage(
                provider="cursor",
                source="codexbar",
                account="me@gmail.com",
                billing_kind=BillingKind.SUBSCRIPTION_WINDOW,
                windows=[
                    window("5-hour", 4.0, 96.0, window_minutes=300, minutes=36),
                    window("weekly", 29.0, 71.0, window_minutes=10080, days=3, hours=2),
                ],
            ),
        ],
    )
    plain = render_clock_matrix([], snapshot=snap, color=False, width=160)
    colored = render_clock_matrix([], snapshot=snap, color=True, width=160)
    # A zebra stripe pads its row out to the table width; nothing else differs.
    assert [line.rstrip() for line in _strip_ansi(colored).splitlines()] == plain.splitlines()

    rows = {line.split()[2]: line for line in plain.splitlines() if line[:5].strip() in _BAND_TAGS}
    claude = rows["claude"]
    cursor = rows["cursor"]
    assert claude.index("56u/44l") == cursor.index("29u/71l")
    assert claude.index("79u/21l") == cursor.index("4u/96l") - 1
    header = plain.splitlines()[0]
    assert header.index("5H") + 1 == claude.index("79u/21l") + len("79u/21l") - 1
    assert header.index("WEEK") + 3 == claude.index("56u/44l") + len("56u/44l") - 1

    # First data row has no zebra stripe, so the reset is a plain ``[0m``.
    # The next row's stripe rewrites that reset; the open code is what matters.
    assert "79u/\033[33m21l\033[0m" in colored
    assert "\033[32m96l" in colored
    assert "\033[33m79u" not in colored
    assert "\033[32m4u" not in colored


def test_style_clock_percent_pads_and_leaves_the_fold_mark_to_the_span():
    from aiuse.report import _ClockCell, _style_clock_percent

    on = _Style(True)
    short = _style_clock_percent(on, _ClockCell(used_percent=4.0), width=8)
    assert _strip_ansi(short) == "  4u/96l"
    assert short == "  4u/\033[32m96l\033[0m"

    # The `+` hangs after the reset span (like ↻), not inside the pair, so a
    # folded cell's `l` stays in the same column as its neighbours'.
    folded = _style_clock_percent(on, _ClockCell(used_percent=56.0, folded=2), width=8)
    assert _strip_ansi(folded) == " 56u/44l"
    assert folded == " 56u/\033[36m44l\033[0m"

    inferred = _style_clock_percent(on, _ClockCell(used_percent=4.0, inferred=True), width=8)
    assert inferred == on.dim("  4u/96l")

    off = _Style(False)
    assert _style_clock_percent(off, _ClockCell(used_percent=4.0), width=8) == "  4u/96l"


def _unused_window_snapshot(*, five_hour_used: float, five_hour_resets: bool = False) -> Snapshot:
    """One account with a 5h window (reset optional) and a weekly with a countdown."""
    now = utcnow()
    return Snapshot(
        collected_at=now,
        accounts=[
            AccountUsage(
                provider="claude",
                account="a@example.com",
                source="test",
                windows=[
                    QuotaWindow(
                        label="5h",
                        used_percent=five_hour_used,
                        remaining_percent=100.0 - five_hour_used,
                        resets_at=now + timedelta(hours=3) if five_hour_resets else None,
                        window_minutes=300,
                    ),
                    QuotaWindow(
                        label="weekly",
                        used_percent=40.0,
                        remaining_percent=60.0,
                        resets_at=now + timedelta(days=2, hours=14),
                        window_minutes=10080,
                    ),
                ],
            ),
        ],
    )


_UNSTARTED_LEGEND_LINE = "↻ = starts on first use"


def test_unused_rolling_window_shows_full_length_and_marker_with_legend():
    text = render_clock_matrix([], snapshot=_unused_window_snapshot(five_hour_used=0.0), color=False, width=200)
    row = next(line for line in text.splitlines() if " claude " in line)
    assert "0u/100l/5h↻" in row
    # The weekly countdown on the same row is untouched.
    assert "40u/60l/2d14h" in row
    assert _UNSTARTED_LEGEND_LINE in text
    # Real countdowns exist, so their legend line stays too.
    assert "until this clock resets" in text


def test_marker_only_board_has_no_countdown_legend():
    snap = _unused_window_snapshot(five_hour_used=0.0)
    snap.accounts[0].windows = snap.accounts[0].windows[:1]
    text = render_clock_matrix([], snapshot=snap, color=False, width=200)
    assert "0u/100l/5h↻" in text
    assert _UNSTARTED_LEGEND_LINE in text
    assert "until this clock resets" not in text


def test_used_window_without_reset_has_no_marker_or_span():
    text = render_clock_matrix([], snapshot=_unused_window_snapshot(five_hour_used=12.0), color=False, width=200)
    row = next(line for line in text.splitlines() if " claude " in line)
    assert "12u/88l" in row
    assert "12u/88l/" not in row
    assert "↻" not in text


def test_unused_window_without_known_length_renders_as_before():
    snap = _unused_window_snapshot(five_hour_used=0.0)
    window = snap.accounts[0].windows[0]
    window.label = "quota"
    window.window_minutes = None
    text = render_clock_matrix([], snapshot=snap, color=False, width=200)
    assert "↻" not in text


def test_unused_window_of_a_day_or_longer_gets_no_marker():
    # Weekly/monthly windows are usually anchored to a calendar or billing date,
    # so "starts on first use" would be a false claim there.
    snap = _unused_window_snapshot(five_hour_used=12.0)
    weekly = snap.accounts[0].windows[1]
    weekly.used_percent, weekly.remaining_percent, weekly.resets_at = 0.0, 100.0, None
    text = render_clock_matrix([], snapshot=snap, color=False, width=200)
    row = next(line for line in text.splitlines() if " claude " in line)
    assert "0u/100l/" not in row
    assert "↻" not in text


def test_unused_rolling_monthly_window_shows_full_length_and_marker():
    now = utcnow()
    snap = Snapshot(
        collected_at=now,
        accounts=[
            AccountUsage(
                provider="clinepass",
                account="cline",
                source="clinepass",
                windows=[
                    QuotaWindow(
                        label="ClinePass 5-hour",
                        used_percent=0.0,
                        remaining_percent=100.0,
                        window_minutes=300,
                        rolling=True,
                    ),
                    QuotaWindow(
                        label="ClinePass weekly",
                        used_percent=24.0,
                        remaining_percent=76.0,
                        resets_at=now + timedelta(hours=17, minutes=11),
                        window_minutes=10080,
                        rolling=True,
                    ),
                    QuotaWindow(
                        label="ClinePass monthly",
                        used_percent=0.0,
                        remaining_percent=100.0,
                        window_minutes=43200,
                        rolling=True,
                    ),
                ],
            ),
        ],
    )
    text = render_clock_matrix([], snapshot=snap, color=False, width=200)
    row = next(line for line in text.splitlines() if " clinepass " in line)
    assert "0u/100l/5h↻" in row
    assert "0u/100l/30d↻" in row
    assert _UNSTARTED_LEGEND_LINE in text


def test_board_without_unstarted_windows_has_no_marker_legend():
    text = render_clock_matrix(
        [], snapshot=_unused_window_snapshot(five_hour_used=0.0, five_hour_resets=True), color=False, width=200
    )
    row = next(line for line in text.splitlines() if " claude " in line)
    assert "0u/100l/3h" in row
    assert "↻" not in text


def test_clock_column_stays_aligned_when_marker_and_countdown_share_it():
    now = utcnow()
    accounts = [
        AccountUsage(
            provider="claude",
            account="a@example.com",
            source="test",
            windows=[QuotaWindow(label="5h", used_percent=0.0, remaining_percent=100.0, window_minutes=300)],
        ),
        AccountUsage(
            provider="codex",
            account="b@example.com",
            source="test",
            windows=[
                QuotaWindow(
                    label="5h",
                    used_percent=20.0,
                    remaining_percent=80.0,
                    resets_at=now + timedelta(hours=2, minutes=27),
                    window_minutes=300,
                )
            ],
        ),
    ]
    snap = Snapshot(collected_at=now, accounts=accounts)
    for width in (200, 60):  # roomy, and squeezed into the compact-deadline layout
        text = render_clock_matrix([], snapshot=snap, color=False, width=width)
        rows = [_strip_ansi(line) for line in text.splitlines() if " claude " in line or " codex " in line]
        assert len(rows) == 2
        assert any("↻" in line for line in rows)
        marker_row = next(line for line in rows if "↻" in line)
        # The next column (an arrow toward the 5h window) starts at the same
        # character in both rows, so the marker's extra cell was budgeted.
        assert {line.index("<-") for line in rows} == {marker_row.index("<-")}


@pytest.mark.parametrize(
    ("provider", "display"),
    [
        ("zai", "zai"),
        ("clinepass", "clinepass"),
        ("deepseek", "deepseek"),
        ("opencode-go", "opencode-go"),
        ("opencode-zen", "opencode-zen"),
        ("omp", "claude-api"),
        ("pi", "openai-api"),
        ("codex", "openai"),
        ("antigravity", "antigravity"),
        ("googledeveloper", "Googledeveloper"),
    ],
)
def test_provider_display_names_preserve_service_and_default_client(provider, display):
    assert provider_display_name(provider) == display


def test_clock_matrix_compacts_deadline_before_dropping_identity():
    now = utcnow()
    snap = Snapshot(
        collected_at=now,
        accounts=[
            AccountUsage(
                provider="claude",
                source="cswap",
                account="me@gmail.com",
                billing_kind=BillingKind.SUBSCRIPTION_WINDOW,
                windows=[
                    QuotaWindow(
                        label="Claude Code 5-hour",
                        used_percent=10.0,
                        remaining_percent=90.0,
                        resets_at=now + timedelta(hours=3, minutes=43),
                        window_minutes=300,
                    )
                ],
            )
        ],
    )
    wide = render_clock_matrix([], snapshot=snap, color=False, width=120)
    # One account, so ACCT is omitted at every width. Deadline compaction
    # still happens before the service name is lost; that boundary is 44.
    mid = render_clock_matrix([], snapshot=snap, color=False, width=44)
    assert "10u/90l/3h43m" in wide
    assert "10u/90l/3h" in mid
    assert "3h43m" not in mid
    assert "claude" in mid
    assert "gmail" not in mid


def test_clock_matrix_shortens_then_folds_colliding_identity():
    now = utcnow()
    windows_5h = QuotaWindow(
        label="Gemini 5-hour",
        used_percent=4.0,
        remaining_percent=96.0,
        resets_at=now + timedelta(hours=2),
        window_minutes=300,
    )
    snap = Snapshot(
        collected_at=now,
        accounts=[
            AccountUsage(
                provider="antigravity",
                source="codexbar",
                account="a@gmail.com",
                billing_kind=BillingKind.SUBSCRIPTION_WINDOW,
                windows=[
                    windows_5h,
                    QuotaWindow(
                        label="Gemini weekly",
                        used_percent=12.0,
                        remaining_percent=88.0,
                        resets_at=now + timedelta(days=6),
                        window_minutes=10080,
                    ),
                    QuotaWindow(
                        label="Claude/GPT 5-hour",
                        used_percent=100.0,
                        remaining_percent=0.0,
                        resets_at=now + timedelta(hours=2),
                        window_minutes=300,
                    ),
                    QuotaWindow(
                        label="Claude/GPT weekly",
                        used_percent=82.0,
                        remaining_percent=18.0,
                        resets_at=now + timedelta(days=6),
                        window_minutes=10080,
                    ),
                ],
            ),
            AccountUsage(
                provider="claude",
                source="cswap",
                account="x@mit.edu",
                billing_kind=BillingKind.SUBSCRIPTION_WINDOW,
                windows=[
                    QuotaWindow(
                        label="Claude Code weekly",
                        used_percent=89.0,
                        remaining_percent=11.0,
                        resets_at=now + timedelta(days=2),
                        window_minutes=10080,
                    )
                ],
            ),
            AccountUsage(
                provider="claude",
                source="cswap",
                account="y@gmail.com",
                billing_kind=BillingKind.SUBSCRIPTION_WINDOW,
                windows=[
                    QuotaWindow(
                        label="Claude Code weekly",
                        used_percent=94.0,
                        remaining_percent=6.0,
                        resets_at=now + timedelta(days=1, hours=15),
                        window_minutes=10080,
                    )
                ],
            ),
        ],
    )
    wide = render_clock_matrix([], snapshot=snap, color=False, width=120)
    short = render_clock_matrix([], snapshot=snap, color=False, width=48)
    folded = render_clock_matrix([], snapshot=snap, color=False, width=40)

    assert "claude/gpt" in wide
    assert "gemini" in wide
    assert "c/gpt" in short
    assert "gem" in short
    assert "claude/gpt" not in short
    # Last resort folds the leftover disambiguator into TUI.
    assert "antigravity/gem" in folded or "antigravity/c/gpt" in folded
    assert "claude/mit" in folded or "claude/gmail" in folded
    header = folded.splitlines()[0]
    assert "SCOPE" not in header.split()
    assert "ACCT" not in header.split()


def test_advance_matrix_layout_skips_identity_still_needed_for_uniqueness():
    now = utcnow()
    snap = Snapshot(
        collected_at=now,
        accounts=[
            AccountUsage(
                provider="antigravity",
                source="codexbar",
                account="a@gmail.com",
                billing_kind=BillingKind.SUBSCRIPTION_WINDOW,
                windows=[
                    QuotaWindow(
                        label="Gemini weekly",
                        used_percent=10.0,
                        remaining_percent=90.0,
                        resets_at=now + timedelta(days=6),
                        window_minutes=10080,
                    ),
                    QuotaWindow(
                        label="Claude/GPT weekly",
                        used_percent=20.0,
                        remaining_percent=80.0,
                        resets_at=now + timedelta(days=6),
                        window_minutes=10080,
                    ),
                ],
            )
        ],
    )
    built = _build_matrix_rows([], snap, {})
    layout = _MatrixLayout(show_value=False, show_pace=False, compact_deadline=True, short_scope=True, show_scope=True)
    # Unique account can go; SCOPE still distinguishes the two agy rows.
    assert _advance_matrix_layout(layout, built) is True
    assert not layout.show_account
    assert layout.show_scope
    assert not layout.fold_identity
    # Next step folds rather than dropping the still-needed SCOPE column.
    assert _advance_matrix_layout(layout, built) is True
    assert layout.fold_identity
    assert not layout.show_scope


# ---------------------------------------------------------------------------
# Zebra striping
# ---------------------------------------------------------------------------


class TestZebraStriping:
    """Alternating row backgrounds in the clock matrix and priority ladder."""

    def test_zebra_bg_adds_background_when_color_enabled(self):
        sty = _Style(enabled=True)
        line = "hello world"
        result = sty.zebra_bg(line)
        # Should contain the 256-color dark-gray BG escape and a BG-reset.
        assert "\033[48;5;236m" in result
        assert "\033[49m" in result
        # Original text must be present.
        assert "hello world" in result

    def test_zebra_bg_noop_when_color_disabled(self):
        sty = _Style(enabled=False)
        line = "hello world"
        assert sty.zebra_bg(line) == line

    def test_zebra_bg_pads_to_width(self):
        sty = _Style(enabled=True)
        line = "short"
        result = sty.zebra_bg(line, width=20)
        plain = _strip_ansi(result)
        # The visible content should be padded with spaces to reach width.
        assert len(plain) >= 20

    def test_zebra_bg_preserves_embedded_styles(self):
        """Embedded \\033[0m resets must not punch holes in the stripe."""
        sty = _Style(enabled=True)
        inner = sty.bold("HELLO")  # contains \033[1m...\033[0m
        result = sty.zebra_bg(inner)
        # The full-reset inside should have been replaced with reset+re-bg.
        assert "\033[0;48;5;236m" in result

    def test_clock_matrix_zebra_stripes_with_color(self):
        """When color=True, alternating data rows get background escapes."""
        text = render_clock_matrix([], snapshot=_matrix_snapshot(), color=True, width=120)
        data_lines = [
            line for line in text.splitlines() if any(tag.strip() in _strip_ansi(line)[:6] for tag in _BAND_TAGS)
        ]
        assert len(data_lines) >= 2, "need ≥2 data rows for zebra test"
        # Odd-indexed rows (0-based: indices 1, 3, …) should have the BG code.
        for idx, line in enumerate(data_lines):
            if idx % 2:
                assert "\033[48;5;236m" in line, f"row {idx} should be striped"
            else:
                assert "\033[48;5;236m" not in line, f"row {idx} should NOT be striped"

    def test_clock_matrix_no_zebra_without_color(self):
        """When color=False, no ANSI escapes at all (clean pipe output)."""
        text = render_clock_matrix([], snapshot=_matrix_snapshot(), color=False, width=120)
        assert "\033[" not in text

    def test_priority_ladder_zebra_stripes_with_color(self):
        """Priority ladder alternating rows get background escapes."""
        alerts = [
            UseOrLoseAlert(
                provider="claude",
                account="a@gmail.com",
                window_label=f"Claude Code weekly {i}",
                remaining_percent=50.0 + i * 10,
                score=30.0 - i * 5,
                days_until_reset=5.0,
                kind="burn",
                urgency=Urgency.MEDIUM,
                plan="Max",
                message="burn it",
                source="cswap",
            )
            for i in range(4)
        ]
        text = render_priority_ladder(alerts, color=True, width=100)
        lines = text.splitlines()
        assert len(lines) >= 2
        for idx, line in enumerate(lines):
            if idx % 2:
                assert "\033[48;5;236m" in line, f"ladder row {idx} should be striped"
            else:
                assert "\033[48;5;236m" not in line, f"ladder row {idx} should NOT be striped"

    def test_priority_ladder_no_zebra_without_color(self):
        """Priority ladder with color=False produces no ANSI escapes."""
        alerts = [
            UseOrLoseAlert(
                provider="claude",
                account="default",
                window_label="Claude Code weekly",
                remaining_percent=50.0,
                score=30.0,
                days_until_reset=5.0,
                kind="burn",
                urgency=Urgency.MEDIUM,
                plan="Max",
                message="burn it",
                source="cswap",
            )
        ]
        text = render_priority_ladder(alerts, color=False, width=100)
        assert "\033[" not in text


def test_fold_mark_hangs_after_the_pair_so_the_l_column_stays_aligned():
    # Two Gemini weeklies fold into one WEEK cell (`+`); the Claude/GPT pool has
    # one. The `u/l` pair must end in the same column on both rows, with or
    # without the mark, and whether or not the cell carries a reset span.
    now = datetime.now(timezone.utc)

    def weekly(label: str, used: float, *, resets_at: datetime | None) -> QuotaWindow:
        return QuotaWindow(
            label=label,
            used_percent=used,
            remaining_percent=100.0 - used,
            resets_at=resets_at,
            window_minutes=10080,
        )

    snap = Snapshot(
        collected_at=now,
        accounts=[
            AccountUsage(
                provider="antigravity",
                source="codexbar",
                account="a@gmail.com",
                billing_kind=BillingKind.SUBSCRIPTION_WINDOW,
                windows=[
                    weekly("Gemini weekly", 0.0, resets_at=None),
                    weekly("Gemini weekly", 0.0, resets_at=None),
                    weekly("Claude/GPT weekly", 0.0, resets_at=None),
                ],
            ),
            AccountUsage(
                provider="codex",
                source="codexbar",
                account="a@gmail.com",
                billing_kind=BillingKind.SUBSCRIPTION_WINDOW,
                windows=[weekly("Codex weekly quota (2)", 2.0, resets_at=now + timedelta(days=6))],
            ),
        ],
    )
    text = render_clock_matrix([], snapshot=snap, color=False, width=140)
    # Matrix rows start with a band tag; the `u/l = …` legend line does not.
    lines = [line for line in text.splitlines() if line[:5].strip() in {"empty", "slow", "mid", "use"}]
    assert len(lines) == 3, text
    folded = next(line for line in lines if "gemini" in line)
    plain = next(line for line in lines if "claude/gpt" in line)
    spanned = next(line for line in lines if "codex" in line)
    assert "0u/100l+" in folded
    assert "0u/100l+/" not in folded
    assert "98l/" in spanned
    # Same column for the end of the `u/l` pair on every row.
    assert folded.index("100l") == plain.index("100l") == spanned.index("98l") - 1
    assert "+ = >1 window, most-used shown" in text


def test_matrix_acct_column_capped_at_9_chars():
    now = datetime(2026, 11, 15, 12, 0, tzinfo=timezone.utc)

    def weekly(label: str, pct: float) -> QuotaWindow:
        return QuotaWindow(
            label=label,
            used_percent=pct,
            remaining_percent=100.0 - pct,
            resets_at=now + timedelta(days=5),
            window_minutes=10080,
        )

    snap = Snapshot(
        collected_at=now,
        accounts=[
            AccountUsage(
                provider="clinepass",
                source="codexbar",
                account="CODEXBAR_CLINEPASS_DJBCLARK_API_KEY",
                billing_kind=BillingKind.SUBSCRIPTION_WINDOW,
                windows=[weekly("ClinePass weekly", 24.0)],
            ),
            AccountUsage(
                provider="clinepass",
                source="codexbar",
                account="NINE_CHAR",
                billing_kind=BillingKind.SUBSCRIPTION_WINDOW,
                windows=[weekly("ClinePass weekly", 0.0)],
            ),
        ],
    )
    text = render_clock_matrix([], snapshot=snap, color=False, width=160)
    assert "CODEXBAR…" in text  # 8 characters and the ellipsis make 9
    assert "CODEXBAR_CLINEPASS_DJBCLARK_API_KEY" not in text
    assert "NINE_CHAR" in text  # exactly 9: not cut
    assert "NINE_CH…" not in text


@pytest.mark.parametrize(
    ("provider", "window_label", "expected_scope"),
    [
        ("codex", "Codex weekly", "codex"),
        ("pi", "OpenAI API credits", "api-spend"),
        ("antigravity", "Gemini 4 Argon weekly", "gemini-argon"),
        ("cursor", "Total", "total"),
    ],
)
def test_alert_only_row_scope_matches_matrix_pool_scope(provider, window_label, expected_scope):
    now = datetime(2026, 11, 17, 12, 0, tzinfo=timezone.utc)
    alert = UseOrLoseAlert(
        kind="burn",
        urgency=Urgency.HIGH,
        provider=provider,
        account="user@example.com",
        window_label=window_label,
        remaining_percent=80.0,
        days_until_reset=1.0,
        plan=None,
        message="burn soon",
        source="codexbar",
        score=80.0,
        window_minutes=10080,
    )
    row = _row_from_alert(alert, now=now)
    assert row.scope == expected_scope
    rendered = render_clock_matrix([alert], snapshot=Snapshot(collected_at=now, accounts=[]), color=False, width=140)
    if expected_scope != "—":
        assert expected_scope in rendered


# ---------------------------------------------------------------------------
# Hardening guards: non-finite/bool/overflow values, timezones, config types,
# and untrusted ANSI / control-character stripping
# ---------------------------------------------------------------------------


def test_colored_bar_guards_nonfinite_bool_negzero_and_width():
    from typing import Any

    from aiuse.report import _colored_bar

    plain = _Style(False)
    colored = _Style(True)
    for bad in (float("nan"), float("inf"), float("-inf"), True, False):
        bad_val: Any = bad
        assert _colored_bar(bad_val, plain) == "[????????????]"
        assert _colored_bar(bad_val, colored) == "\033[2m[????????????]\033[0m"
    assert _colored_bar(-0.0, plain) == "[------------]"
    assert _colored_bar(50.0, plain, width=0) == "[======------]"
    bad_width: Any = True
    assert _colored_bar(50.0, plain, width=bad_width) == "[======------]"
    assert _colored_bar(80.0, colored) == "\033[33m[==========--]\033[0m"


def test_human_deadline_time_bucket_and_reset_span_guards():
    from typing import Any

    from aiuse.report import _time_bucket

    for bad in (float("nan"), float("inf"), float("-inf"), True, False, 10**400):
        bad_val: Any = bad
        assert _human_deadline(bad_val) == "before the next reset (time unknown)"
        assert _human_deadline(bad_val, estimated=True) == "before the next reset (time unknown)"
        assert _time_bucket(bad_val) == "later / unknown reset"
        assert _format_reset_span(bad_val) is None

    assert _human_deadline(1e308) == "before the next reset (time unknown)"
    assert _human_deadline(1e308, estimated=True) == "before the next reset (time unknown)"
    assert _time_bucket(1e308) == "later / unknown reset"
    assert _format_reset_span(1e308) is None

    assert _human_deadline(-0.0) == "immediately (reset imminent or past)"
    assert _time_bucket(-0.0) == "within 24 hours"
    span_zero = _format_reset_span(-0.0)
    assert span_zero is not None and span_zero.plain() == "now"


def test_dollar_and_percent_formatters_guard_invalid_numbers():
    from typing import Any

    from aiuse.report import (
        _format_remaining_percent,
        _format_used_percent,
        _positive_usd,
        _usage_credits_lines,
        _used_percent,
        _window_use_urgency,
    )

    for bad in (float("nan"), float("inf"), float("-inf"), True, False, 10**400):
        bad_val: Any = bad
        assert _positive_usd(bad_val) is None
        assert _format_used_percent(bad_val) == "?"
        assert _format_remaining_percent(bad_val) == "?"
        rendered = dollar_meter("down", "plan", bad_val, bad_val)
        assert "nan" not in rendered.lower()
        assert "inf" not in rendered.lower()
        assert "$-0.00" not in rendered
        compact = dollar_meter("up", "PAYG", bad_val, bad_val, compact=True)
        assert "nan" not in compact.lower()
        assert "inf" not in compact.lower()
        assert "$-0.00" not in compact

    assert _positive_usd(-0.0) is None
    assert dollar_meter("down", "prepaid", -0.0) == "↓ $0.00 prepaid"
    assert dollar_meter("down", "prepaid", -0.001) == "↓ $0.00 prepaid"
    assert dollar_meter("down", "prepaid", -0.0, -0.0, compact=True) == "↓$0.00/$0.00 prepaid"
    assert _format_used_percent(-0.0) == "0%"
    assert _format_remaining_percent(-0.0) == "0%"

    bad_credits: Any = UsageCredits(
        used=float("nan"),
        limit=float("inf"),
        remaining=-0.001,
        currency="USD\x1b[31m\x07",
    )
    lines = _usage_credits_lines(bad_credits, _Style(False))
    joined = "\n".join(lines)
    assert "nan" not in joined.lower()
    assert "inf" not in joined.lower()
    assert "$-0.00" not in joined
    assert "$0.00 USD left" in joined
    assert "\x1b" not in joined
    assert "\x07" not in joined

    huge_credits = UsageCredits(used=10**400, limit=10**400, remaining=10**400)
    huge_joined = "\n".join(_usage_credits_lines(huge_credits, _Style(False)))
    assert "↑" not in huge_joined
    assert "↓" not in huge_joined

    nan_win = QuotaWindow(label="Weekly", used_percent=float("nan"), remaining_percent=float("nan"))
    assert _used_percent(nan_win) is None
    assert _window_use_urgency(nan_win) == 0.0


def test_datetime_helpers_normalize_naive_aware_and_overflow_timezones():
    from aiuse.report import _account_data_age, _fmt_dt, _matrix_rate_gate_note, _prepaid_expiry_note

    aware_now = datetime(2026, 12, 20, 12, 0, tzinfo=timezone.utc)
    naive_past = datetime(2026, 12, 20, 11, 0)
    naive_future = datetime(2026, 12, 22, 12, 0)

    acc_age = AccountUsage(provider="codex", source="codexbar", collected_at=naive_past)
    assert _account_data_age(acc_age, aware_now) == pytest.approx(3600.0)
    assert (
        _account_data_age(AccountUsage(provider="codex", source="codexbar", collected_at=aware_now), naive_past) == 0.0
    )

    overflow_plus = datetime(1, 1, 1, 0, 0, tzinfo=timezone(timedelta(hours=14)))
    overflow_minus = datetime(9999, 12, 31, 23, 59, tzinfo=timezone(timedelta(hours=-14)))
    assert (
        _account_data_age(AccountUsage(provider="codex", source="codexbar", collected_at=overflow_plus), aware_now)
        is None
    )
    assert _fmt_dt(overflow_plus) == "?"
    assert _fmt_dt(overflow_minus) == "?"
    year_one = _fmt_dt(datetime(1, 1, 1, 0, 0, tzinfo=timezone.utc))
    assert year_one == "?" or "Jan 1" in year_one
    assert _fmt_dt(naive_past) != "?"

    gated = AccountUsage(
        provider="omp",
        source="cswap",
        balance_usd=10.0,
        rate_gated_by={"resets_at": "2026-12-22T12:00:00"},
    )
    gate_note = _matrix_rate_gate_note(gated, datetime(2026, 12, 20, 12, 0))
    assert gate_note is not None and gate_note.startswith("rate-gated until ")

    pool = [QuotaWindow(label="Credits", resets_at=naive_future, raw={"credits_remaining": 42})]
    expiry_note = _prepaid_expiry_note(pool, AccountUsage(provider="codex", source="codexbar"), aware_now)
    assert expiry_note is not None and "42 credits" in expiry_note and "expires in" in expiry_note

    overflow_pool = [QuotaWindow(label="Credits", resets_at=overflow_minus)]
    assert _prepaid_expiry_note(overflow_pool, AccountUsage(provider="codex", source="codexbar"), aware_now) is None


def test_forecast_fragment_guards_nonfinite_fields():
    from typing import Any

    from aiuse.report import _forecast_fragment

    exhaust = datetime(2026, 12, 20, 18, 0, tzinfo=timezone.utc)
    bad_flag: Any = True
    conserve = UseOrLoseAlert(
        urgency=Urgency.HIGH,
        provider="claude",
        account="a@example.com",
        window_label="Claude weekly",
        remaining_percent=float("nan"),
        days_until_reset=1.0,
        plan=None,
        message="slow",
        source="cswap",
        score=80.0,
        kind="conserve",
        pace=PaceProfile(
            elapsed_fraction=0.5,
            used_fraction=0.5,
            pace_ratio=1.2,
            projected_used_fraction=1.0,
            projected_waste_fraction=float("nan"),
            projected_waste_usd=None,
            projected_exhaust_at=exhaust,
            exhaustion_lead_seconds=float("inf"),
            learned_sample_count=bad_flag,
        ),
    )
    assert _forecast_fragment(conserve, compact=False) == ""

    burn = UseOrLoseAlert(
        urgency=Urgency.HIGH,
        provider="claude",
        account="a@example.com",
        window_label="Claude weekly",
        remaining_percent=50.0,
        days_until_reset=1.0,
        plan=None,
        message="use",
        source="cswap",
        score=80.0,
        kind="burn",
        pace=PaceProfile(
            elapsed_fraction=0.5,
            used_fraction=0.5,
            pace_ratio=0.5,
            projected_used_fraction=0.5,
            projected_waste_fraction=float("inf"),
            projected_waste_usd=None,
            projected_exhaust_at=None,
            exhaustion_lead_seconds=1e308,
            learned_sample_count=bad_flag,
        ),
    )
    assert _forecast_fragment(burn, compact=False) == ""

    lockout_bad_lead = UseOrLoseAlert(
        urgency=Urgency.HIGH,
        provider="claude",
        account="a@example.com",
        window_label="Claude weekly",
        remaining_percent=10.0,
        days_until_reset=1.0,
        plan=None,
        message="slow",
        source="cswap",
        score=80.0,
        kind="conserve",
        pace=PaceProfile(
            elapsed_fraction=0.5,
            used_fraction=0.9,
            pace_ratio=1.8,
            projected_used_fraction=1.0,
            projected_waste_fraction=0.0,
            projected_waste_usd=None,
            projected_exhaust_at=exhaust,
            exhaustion_lead_seconds=1e308,
        ),
    )
    frag = _forecast_fragment(lockout_bad_lead, compact=True)
    assert "~lockout" in frag
    assert "inf" not in frag.lower()
    assert "before reset" not in frag


def test_terminal_width_guards_invalid_default_and_size(monkeypatch):
    import os
    import shutil

    from aiuse.report import terminal_width

    monkeypatch.setattr(shutil, "get_terminal_size", lambda fallback=(80, 24): os.terminal_size(fallback))
    assert terminal_width(0) == ACTION_PLAN_WIDTH
    assert terminal_width(-1) == ACTION_PLAN_WIDTH
    assert terminal_width(True) == ACTION_PLAN_WIDTH

    monkeypatch.setattr(shutil, "get_terminal_size", lambda fallback=(80, 24): os.terminal_size((0, 24)))
    assert terminal_width(90) == 90
    monkeypatch.setattr(shutil, "get_terminal_size", lambda fallback=(80, 24): os.terminal_size((-5, 24)))
    assert terminal_width(90) == 90


def test_config_readers_and_render_report_handle_non_mapping_config():
    from typing import Any

    from aiuse.report import _hide_ceiling_pool_row, _show_total_rows

    acc = AccountUsage(
        provider="cursor",
        source="codexbar",
        windows=[QuotaWindow(label="Auto", used_percent=10.0, remaining_percent=90.0)],
    )
    snap = Snapshot(collected_at=utcnow(), accounts=[acc])
    for bad_cfg in ("not-a-dict", 123, ["a"], {"analysis": "bad"}):
        cfg_val: Any = bad_cfg
        assert _show_total_rows(cfg_val) is False
        assert _hide_ceiling_pool_row(acc, "cursor_total", cfg_val) is True
        assert isinstance(render_report(snap, [], config=cfg_val, color=False, full=False), str)
        assert isinstance(render_report(snap, [], config=cfg_val, color=False, full=True), str)


def test_untrusted_ansi_and_control_chars_stripped_while_style_colors_preserved():
    from aiuse.report import _priority_error_line, _render_account, _render_cross_checks

    csi = "\x1b[31m"
    reset = "\x1b[0m"
    osc = "\x1b]0;pwned\x07"
    osc_st = "\x1b]8;;https://evil.example\x1b\\"
    c1 = "\x9b32m\x9d0;title\x9c"
    controls = "\x00\x07\x0d\n\x7f\x85"
    payload = f"{csi}{osc}{osc_st}{c1}BAD{controls}TEXT{reset}"

    bad_acc = AccountUsage(
        provider="codex",
        source="codexbar",
        account=f"u{payload}@x.com",
        plan=f"Pro{payload}",
        error=f"boom {payload}",
        notes=[f"note {payload}"],
        windows=[QuotaWindow(label=f"Weekly {payload}", used_percent=20.0, remaining_percent=80.0)],
    )

    err_plain = _priority_error_line(bad_acc, _Style(False))
    assert "\x1b" not in err_plain
    assert "pwned" not in err_plain
    assert "\x7f" not in err_plain
    assert "\x85" not in err_plain
    assert "boom BADTEXT" in err_plain

    err_colored = _priority_error_line(bad_acc, _Style(True))
    assert "\033[31m\033[1merror\033[0m" in err_colored
    assert "pwned" not in err_colored
    assert "boom BADTEXT" in err_colored

    acc_plain = "\n".join(_render_account(bad_acc, _Style(False)))
    assert "\x1b" not in acc_plain
    assert "pwned" not in acc_plain
    assert "BADTEXT" in acc_plain

    acc_colored = "\n".join(_render_account(bad_acc, _Style(True)))
    assert "\033[31m" in acc_colored  # intentional ERROR line styling preserved
    assert "\033[33m" in acc_colored  # intentional 80% remaining yellow bar preserved
    assert "pwned" not in acc_colored

    check = CrossCheck(
        provider="codex",
        account=f"a{payload}",
        status="warning",
        sources=["codexbar", f"src{payload}"],
        message=f"gap {payload}",
    )
    cc_plain = "\n".join(_render_cross_checks([check], _Style(False)))
    assert "\x1b" not in cc_plain
    assert "pwned" not in cc_plain
    assert "gap BADTEXT" in cc_plain

    cc_colored = "\n".join(_render_cross_checks([check], _Style(True)))
    assert "\033[33mNOTE\033[0m" in cc_colored
    assert "pwned" not in cc_colored

    snap = Snapshot(
        collected_at=utcnow(),
        accounts=[bad_acc],
        disabled_services={"claude": f"paused {payload}"},
        hidden_pools={f"pool{payload}": f"noisy {payload}"},
        collector_errors=[f"collector {payload}"],
    )
    report_plain = render_report(snap, [], config={}, color=False, full=True)
    assert "\x1b" not in report_plain
    assert "pwned" not in report_plain
    assert "paused BADTEXT" in report_plain
    assert "noisy BADTEXT" in report_plain
    assert "collector BADTEXT" in report_plain

    report_colored = render_report(snap, [], config={}, color=True, full=True)
    assert "\033[1m## Disabled by operator\033[0m" in report_colored
    assert "\033[1m## Hidden by operator\033[0m" in report_colored
    assert "pwned" not in report_colored


def test_window_value_usd_guards_invalid_window_minutes():
    from typing import Any

    from aiuse.report import _window_value_usd

    plans = {"claude": {"monthly_price": 100.0}}
    for bad in (10**400, float("nan"), float("inf"), True, 0, -1):
        bad_minutes: Any = bad
        win = QuotaWindow(label="Weekly", remaining_percent=50.0, window_minutes=bad_minutes)
        assert _window_value_usd(win, 50.0, "claude", None, plans, {}) is None

    valid_win = QuotaWindow(label="Weekly", remaining_percent=50.0, window_minutes=10080)
    priced = _window_value_usd(valid_win, 50.0, "claude", None, plans, {})
    assert priced is not None and priced > 0


def test_normalize_utc_handles_typeerror_from_tzinfo():
    from datetime import tzinfo

    from aiuse.report import _normalize_utc

    class _TypeErrTZ(tzinfo):
        def utcoffset(self, dt: datetime | None) -> timedelta | None:
            raise TypeError("bad tz")

        def dst(self, dt: datetime | None) -> timedelta | None:
            return None

        def tzname(self, dt: datetime | None) -> str | None:
            return "BAD"

    assert _normalize_utc(datetime(2026, 12, 20, 12, 0, tzinfo=_TypeErrTZ())) is None


def test_collected_meta_line_sanitizes_aiuse_version():
    from aiuse.report import collected_meta_line

    when = datetime(2026, 12, 20, 12, 0, tzinfo=timezone.utc)
    snap = Snapshot(
        collected_at=when,
        accounts=[],
        aiuse_version="5.11.3\x1b[31m\x1b]0;pwned\x07\x7f\x85",
    )
    line = collected_meta_line(snap, 1, 0)
    assert "\x1b" not in line
    assert "pwned" not in line
    assert "\x7f" not in line
    assert "\x85" not in line
    assert "Collected by aiuse 5.11.3 at " in line

    only_controls = Snapshot(collected_at=when, accounts=[], aiuse_version="\x1b[31m\x07")
    fallback = collected_meta_line(only_controls, 1, 0)
    assert "\x1b" not in fallback
    assert "\x07" not in fallback
    assert "Collected by aiuse ? at " in fallback
