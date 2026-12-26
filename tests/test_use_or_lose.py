"""Unit tests for use-or-lose analysis (no live CLI required)."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from aiuse.analysis.use_or_lose import (
    _classify_flexibility,
    _compute_flexibility_profile,
    _compute_value_at_risk,
    _human_when,
    _plan_meta,
    _redistribute_weights,
    _score_multi_dimension,
    analyze_use_or_lose,
)
from aiuse.models import (
    AccountUsage,
    BillingKind,
    FlexibilityClass,
    FlexibilityProfile,
    QuotaWindow,
    Snapshot,
    Urgency,
)


def _now() -> datetime:
    return datetime.now(timezone.utc)


@pytest.mark.parametrize(
    ("days", "expected"),
    [
        (0.5, "in 12h"),
        (1.0, "in 1.0 days"),
        (1.01, "in 1.0 days"),
        (1.38, "in 1.4 days"),
        (2.01, "in 2.0 days"),
    ],
)
def test_human_when_shows_remaining_days_to_one_decimal(days: float, expected: str):
    assert _human_when(days) == expected


def test_human_when_marks_date_only_reset_as_an_estimate():
    assert _human_when(1.38, estimated=True) == "in ~1 day"


def test_flags_nearly_unused_weekly_window():
    snap = Snapshot(
        collected_at=_now(),
        accounts=[
            AccountUsage(
                source="codexbar",
                provider="codex",
                account="user@example.com",
                plan="plus",
                billing_kind=BillingKind.SUBSCRIPTION_WINDOW,
                windows=[
                    QuotaWindow(
                        label="Weekly",
                        used_percent=0,
                        remaining_percent=100,
                        resets_at=_now() + timedelta(days=3),
                        window_minutes=10080,
                    )
                ],
            )
        ],
    )
    alerts = analyze_use_or_lose(
        snap,
        {
            "analysis": {
                "learn_from_history": False,
                "scoring_mode": "legacy",
                "use_multi_dim_scoring": False,
                "min_remaining_percent": 40,
                "max_days_until_reset": 14,
                "urgent_remaining_percent": 70,
                "urgent_days_until_reset": 7,
            },
            "plans": {"codex": {"name": "Codex Plus"}},
        },
    )
    assert alerts
    assert alerts[0].provider == "codex"
    assert alerts[0].remaining_percent == 100
    assert alerts[0].urgency in (Urgency.CRITICAL, Urgency.HIGH)


def test_ignores_short_5h_window():
    snap = Snapshot(
        collected_at=_now(),
        accounts=[
            AccountUsage(
                source="codexbar",
                provider="claude",
                billing_kind=BillingKind.SUBSCRIPTION_WINDOW,
                windows=[
                    QuotaWindow(
                        label="5-hour",
                        used_percent=0,
                        remaining_percent=100,
                        resets_at=_now() + timedelta(hours=4),
                    )
                ],
            )
        ],
    )
    alerts = analyze_use_or_lose(
        snap,
        {
            "analysis": {
                "learn_from_history": False,
                "scoring_mode": "legacy",
                "use_multi_dim_scoring": False,
                "min_remaining_percent": 40,
            }
        },
    )
    assert not any(a.window_label == "5-hour" for a in alerts)


def test_prepaid_is_info_only():
    snap = Snapshot(
        collected_at=_now(),
        accounts=[
            AccountUsage(
                source="codexbar",
                provider="openrouter",
                billing_kind=BillingKind.PREPAID_BALANCE,
                balance_usd=18.90,
            )
        ],
    )
    alerts = analyze_use_or_lose(snap, {"analysis": {"learn_from_history": False}})
    assert len(alerts) == 1
    assert alerts[0].urgency == Urgency.INFO
    assert alerts[0].kind == "prepaid"
    assert alerts[0].score == 0.0
    assert alerts[0].window_label == "↓ $18.90"
    assert "balance" not in alerts[0].window_label


def test_deepseek_prepaid_under_threshold_is_not_alerted():
    """Deepseek is purchased API tokens — no burn urgency even with a fake 100% window."""
    snap = Snapshot(
        collected_at=_now(),
        accounts=[
            AccountUsage(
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
                        reset_description="$4.99 (Paid: $4.99 / Granted: $0.00)",
                    )
                ],
            )
        ],
    )
    alerts = analyze_use_or_lose(snap, {"analysis": {"learn_from_history": False}})
    assert alerts == []


def test_well_used_window_not_flagged():
    snap = Snapshot(
        collected_at=_now(),
        accounts=[
            AccountUsage(
                source="codexbar",
                provider="grok",
                billing_kind=BillingKind.SUBSCRIPTION_WINDOW,
                windows=[
                    QuotaWindow(
                        label="Weekly",
                        used_percent=90,
                        remaining_percent=10,
                        resets_at=_now() + timedelta(days=2),
                    )
                ],
            )
        ],
    )
    alerts = analyze_use_or_lose(
        snap,
        {
            "analysis": {
                "learn_from_history": False,
                "scoring_mode": "legacy",
                "use_multi_dim_scoring": False,
                "min_remaining_percent": 40,
            }
        },
    )
    assert alerts == []


def test_max_days_override_allows_later_window():
    snap = Snapshot(
        collected_at=_now(),
        accounts=[
            AccountUsage(
                source="codexbar",
                provider="copilot",
                billing_kind=BillingKind.SUBSCRIPTION_WINDOW,
                windows=[
                    QuotaWindow(
                        label="GitHub Copilot completions",
                        used_percent=0,
                        remaining_percent=100,
                        resets_at=_now() + timedelta(days=20),
                    )
                ],
            )
        ],
    )
    alerts = analyze_use_or_lose(
        snap,
        {
            "analysis": {
                "learn_from_history": False,
                "scoring_mode": "legacy",
                "use_multi_dim_scoring": False,
                "min_remaining_percent": 40,
                "max_days_until_reset": 30,
                "urgent_remaining_percent": 101,
            }
        },
    )
    assert len(alerts) == 1


def test_expired_window_is_not_actionable():
    snap = Snapshot(
        collected_at=_now(),
        accounts=[
            AccountUsage(
                source="codexbar",
                provider="codex",
                billing_kind=BillingKind.SUBSCRIPTION_WINDOW,
                windows=[
                    QuotaWindow(
                        label="Codex weekly quota",
                        used_percent=0,
                        remaining_percent=100,
                        resets_at=_now() - timedelta(minutes=1),
                        window_minutes=10080,
                    )
                ],
            )
        ],
    )
    assert analyze_use_or_lose(snap, {"analysis": {"learn_from_history": False}}) == []


def test_alert_has_no_dollar_value_estimate():
    snap = Snapshot(
        collected_at=_now(),
        accounts=[
            AccountUsage(
                source="codexbar",
                provider="codex",
                billing_kind=BillingKind.SUBSCRIPTION_WINDOW,
                windows=[
                    QuotaWindow(
                        label="Codex weekly quota",
                        used_percent=0,
                        remaining_percent=100,
                        resets_at=_now() + timedelta(days=2),
                        window_minutes=10080,
                    )
                ],
            )
        ],
    )
    alert = analyze_use_or_lose(
        snap,
        {
            "analysis": {"learn_from_history": False, "scoring_mode": "legacy", "use_multi_dim_scoring": False},
            "plans": {"codex": {"name": "Codex Plus", "monthly_usd": 20}},
        },
    )[0]
    assert "monthly_usd" not in alert.to_dict()
    assert "$" not in alert.message


# --- Phase 2: multi-dimensional scoring tests ---


def test_redistribute_weights_sums_to_one():
    for flex in (0.0, 0.25, 0.5, 0.75, 1.0):
        w = _redistribute_weights(flex)
        assert abs(sum(w) - 1.0) < 0.001, f"flex={flex}: sum={sum(w)}"


def test_redistribute_weights_extremes():
    w0 = _redistribute_weights(0.0)
    assert w0 == (0.35, 0.30, 0.35)
    w1 = _redistribute_weights(1.0)
    assert w1 == (0.50, 0.00, 0.50)


def test_redistribute_weights_midpoint():
    w = _redistribute_weights(0.5)
    assert w[0] == 0.425
    assert w[1] == 0.15
    assert w[2] == 0.425


def test_classify_flexibility_throttled():
    cls, score = _classify_flexibility(
        window_minutes=300, provider="claude", config={"consumption_flexibility_defaults": {"5h": 0.0}}
    )
    assert cls == FlexibilityClass.THROTTLED
    assert score == 0.0


def test_classify_flexibility_semi():
    cls, score = _classify_flexibility(
        window_minutes=10080,
        provider="codex",
        config={"consumption_flexibility_defaults": {"weekly": 0.7}},
    )
    assert cls == FlexibilityClass.SEMI_THROTTLED
    assert score == 0.7


def test_classify_flexibility_burstable():
    cls, score = _classify_flexibility(
        window_minutes=20000,
        provider="opencode-go",
        config={"consumption_flexibility_defaults": {"monthly": 1.0}},
    )
    assert cls == FlexibilityClass.BURSTABLE
    assert score == 1.0


def test_classify_flexibility_provider_override():
    cfg = {"provider_overrides": {"claude": {"5h": {"flexibility": 0.0}}}}
    cls, score = _classify_flexibility(window_minutes=300, provider="claude", config=cfg)
    assert cls == FlexibilityClass.THROTTLED
    assert score == 0.0


def test_antigravity_uses_gemini_provider_override():
    """Config keys gemini; collector name is often antigravity after canonicalization."""
    cfg = {
        "consumption_flexibility_defaults": {"5h": 0.5},
        "provider_overrides": {"gemini": {"5h": {"flexibility": 0.0}}},
    }
    cls, score = _classify_flexibility(window_minutes=300, provider="antigravity", config=cfg)
    assert cls == FlexibilityClass.THROTTLED
    assert score == 0.0


def test_compute_value_at_risk_weekly_unchanged_when_cycles_gt_one():
    val = _compute_value_at_risk(
        remaining=100.0,
        window_minutes=10080,
        monthly_price=20.0,
        waking_hours_per_day=16,
    )
    expected = (100.0 / 100.0) * (20.0 / (16 * 30.44 * 60 / 10080))
    assert abs(val - expected) < 0.01


def test_compute_value_at_risk_monthly_window_cannot_exceed_plan_fraction():
    # window_minutes longer than waking month → active_cycles < 1 without clamp.
    val = _compute_value_at_risk(
        remaining=90.0,
        window_minutes=44640,
        monthly_price=10.0,
        waking_hours_per_day=16,
    )
    assert val <= 10.0 * 0.9 + 1e-9
    assert abs(val - 9.0) < 0.01


def test_compute_value_at_risk_5h():
    val = _compute_value_at_risk(
        remaining=80.0,
        window_minutes=300,
        monthly_price=20.0,
        waking_hours_per_day=16,
    )
    expected = 0.80 * (20.0 / (16 * 30.44 * 60 / 300))
    assert abs(val - expected) < 0.01


def test_cycles_needed_varies_with_capacity_for_same_remaining():
    now = _now()
    resets = now + timedelta(minutes=295)
    cfg = {
        "max_requests_per_minute": 0.5,
        "provider_overrides": {"claude": {"5h": {"flexibility": 0.0}}},
    }
    cycles = []
    for capacity in (1, 45, 100_000):
        window = QuotaWindow(
            label="Claude Code 5-hour",
            remaining_percent=95.0,
            resets_at=resets,
            window_minutes=300,
            refill_capacity=float(capacity),
            refill_capacity_unit="requests",
        )
        profile = _compute_flexibility_profile(
            window=window,
            provider="claude",
            config=cfg,
            monthly_price=20.0,
            now=now,
        )
        assert profile is not None
        cycles.append(profile.cycles_needed)
    assert cycles[0] != cycles[2]
    assert cycles[1] != cycles[2]
    assert len(set(cycles)) >= 2


def test_claude_5h_flexibility_urgency_not_pinned_at_100():
    """Interim fix for cycles_needed canceling capacity; full redesign is Phase 2."""
    now = _now()
    resets = now + timedelta(minutes=295)
    window = QuotaWindow(
        label="Claude Code 5-hour",
        remaining_percent=95.0,
        resets_at=resets,
        window_minutes=300,
        refill_capacity=45.0,
        refill_capacity_unit="requests",
    )
    cfg = {
        "waking_hours_per_day": 16,
        "max_requests_per_minute": 0.5,
        "provider_overrides": {
            "claude": {
                "5h": {
                    "flexibility": 0.0,
                    "refill_capacity": 45,
                    "refill_capacity_unit": "requests",
                }
            }
        },
        "plans": {"claude": {"monthly_price": 20}},
    }
    profile = _compute_flexibility_profile(
        window=window,
        provider="claude",
        config=cfg,
        monthly_price=20.0,
        now=now,
    )
    assert profile is not None
    assert profile.earliest_start_calendar is not None
    # Earliest start for remaining burn is still in the future (not one full
    # cycle before reset, which would always already be past).
    assert profile.earliest_start_calendar > now

    urgency, score = _score_multi_dimension(
        profile=profile,
        remaining=95.0,
        days=295 / 1440,
        config=cfg,
    )
    # Broken formula pinned flexibility_urgency at 100 → score ≈ 71.8 MEDIUM.
    assert score < 65.0
    assert score == pytest.approx(58.99, abs=1.5)
    assert urgency in (Urgency.LOW, Urgency.INFO, Urgency.MEDIUM)
    # Must not be the old always-MEDIUM-from-pin path alone.
    assert not (urgency == Urgency.MEDIUM and score > 70)


def test_score_multi_dim_burstable_imminent_is_critical():
    profile = FlexibilityProfile(
        flexibility_class=FlexibilityClass.BURSTABLE,
        consumption_flexibility=1.0,
        value_at_risk_usd=16.0,
    )
    urgency, score = _score_multi_dimension(profile=profile, remaining=80.0, days=0.01)
    assert urgency == Urgency.CRITICAL
    assert score >= 100


def test_score_multi_dim_burstable_far_out_is_low():
    profile = FlexibilityProfile(
        flexibility_class=FlexibilityClass.BURSTABLE,
        consumption_flexibility=1.0,
        value_at_risk_usd=4.0,
    )
    urgency, score = _score_multi_dimension(profile=profile, remaining=50.0, days=20)
    assert urgency in (Urgency.INFO, Urgency.NONE, Urgency.LOW)
    assert score < 30


def test_score_multi_dim_throttled_past_start_elevated():
    now = datetime.now(timezone.utc)
    profile = FlexibilityProfile(
        flexibility_class=FlexibilityClass.THROTTLED,
        consumption_flexibility=0.0,
        value_at_risk_usd=2.0,
        earliest_start_calendar=now - timedelta(hours=1),
    )
    urgency, score = _score_multi_dimension(profile=profile, remaining=40.0, days=0.5)
    assert urgency in (Urgency.HIGH, Urgency.MEDIUM)


def test_value_urgency_normalized_to_own_plan_not_global_max():
    """A $10 plan and $30 plan with same relative value_at_risk score equally."""
    cheap = FlexibilityProfile(
        flexibility_class=FlexibilityClass.BURSTABLE,
        consumption_flexibility=1.0,
        value_at_risk_usd=5.0,  # 50% of $10
    )
    expensive = FlexibilityProfile(
        flexibility_class=FlexibilityClass.BURSTABLE,
        consumption_flexibility=1.0,
        value_at_risk_usd=15.0,  # 50% of $30
    )
    cfg = {"plans": {"a": {"monthly_price": 10}, "b": {"monthly_price": 30}}}
    _, score_cheap = _score_multi_dimension(profile=cheap, remaining=50.0, days=5.0, config=cfg, monthly_price=10.0)
    _, score_exp = _score_multi_dimension(profile=expensive, remaining=50.0, days=5.0, config=cfg, monthly_price=30.0)
    # Same relative value urgency + same other terms → equal composite scores
    assert score_cheap == pytest.approx(score_exp, abs=0.01)


def test_score_multi_dim_zero_remaining_is_none():
    profile = FlexibilityProfile(
        flexibility_class=FlexibilityClass.BURSTABLE,
        consumption_flexibility=1.0,
        value_at_risk_usd=10.0,
    )
    urgency, score = _score_multi_dimension(profile=profile, remaining=0.5, days=2.0)
    assert urgency == Urgency.NONE


def test_multi_dim_does_not_drop_low_remaining_weekly_window():
    """min_remaining gate must not silence multi-dim (e.g. 36% left, 2 days)."""
    snap = Snapshot(
        collected_at=_now(),
        accounts=[
            AccountUsage(
                source="tokscale",
                provider="claude",
                account="user@example.com",
                billing_kind=BillingKind.SUBSCRIPTION_WINDOW,
                windows=[
                    QuotaWindow(
                        label="Weekly",
                        used_percent=64.0,
                        remaining_percent=36.0,
                        resets_at=_now() + timedelta(days=2),
                        window_minutes=10080,
                    )
                ],
            )
        ],
    )
    alerts = analyze_use_or_lose(
        snap,
        {
            "analysis": {
                "learn_from_history": False,
                "scoring_mode": "multi_dim",
                "use_multi_dim_scoring": True,
                "min_remaining_percent": 40,
                "max_days_until_reset": 14,
                "min_value_at_risk_usd": 0.0,
                "min_value_fraction_of_plan": 0.0,
            },
            "plans": {"claude": {"monthly_price": 20}},
        },
    )
    matching = [a for a in alerts if a.remaining_percent == 36.0]
    assert matching, f"expected alert for 36% remaining weekly; got {alerts!r}"
    assert matching[0].window_label == "Weekly"


def test_multi_dim_includes_throttled_5h():
    snap = Snapshot(
        collected_at=_now(),
        accounts=[
            AccountUsage(
                source="codexbar",
                provider="claude",
                billing_kind=BillingKind.SUBSCRIPTION_WINDOW,
                windows=[
                    QuotaWindow(
                        label="Claude 5-hour",
                        used_percent=0,
                        remaining_percent=100,
                        resets_at=_now() + timedelta(hours=2),
                        window_minutes=300,
                    )
                ],
            )
        ],
    )
    alerts = analyze_use_or_lose(
        snap,
        {
            "analysis": {
                "learn_from_history": False,
                "scoring_mode": "multi_dim",
                "use_multi_dim_scoring": True,
                "min_value_at_risk_usd": 0.0,
                "min_value_fraction": 0.0,
            },
            "plans": {"claude": {"monthly_price": 20}},
        },
    )
    assert len(alerts) >= 1
    assert any("5-hour" in a.window_label for a in alerts)


def test_multi_dim_filters_tiny_value():
    snap = Snapshot(
        collected_at=_now(),
        accounts=[
            AccountUsage(
                source="codexbar",
                provider="claude",
                billing_kind=BillingKind.SUBSCRIPTION_WINDOW,
                windows=[
                    QuotaWindow(
                        label="Claude 5-hour",
                        used_percent=0,
                        remaining_percent=50,
                        resets_at=_now() + timedelta(hours=2),
                        window_minutes=300,
                    )
                ],
            )
        ],
    )
    alerts = analyze_use_or_lose(
        snap,
        {
            "analysis": {
                "learn_from_history": False,
                "scoring_mode": "multi_dim",
                "use_multi_dim_scoring": True,
                "min_value_at_risk_usd": 10.0,
            },
            "plans": {"claude": {"monthly_price": 20}},
        },
    )
    # 5h window value is ~$0.11, below $10 threshold
    assert not any("5-hour" in a.window_label for a in alerts)


def _pace_cfg(**overrides: object) -> dict:
    analysis = {
        "scoring_mode": "pace",
        "pace": {
            "waste_alert_fraction": 0.30,
            "min_elapsed_fraction": 0.15,
            "conserve_min_lead_hours": 4.0,
        },
        "max_days_until_reset": 14,
        "min_value_at_risk_usd": 0.0,
        "min_value_fraction": 0.0,
        "waking_hours_per_day": 16,
        # Unit tests must not pull chronic-waste INFO from the operator's real snapshots.
        "learn_from_history": False,
    }
    analysis.update(overrides)
    return {"analysis": analysis, "plans": {"claude": {"monthly_price": 20}}}


def test_pace_mode_learned_rate_bypasses_early_window_confidence_gate(monkeypatch):
    """With learn_from_history, high historical burn can classify burn early in a window."""
    now = _now()
    # Elapsed ≈ 0.5/7 ≈ 0.07 < min_elapsed 0.15 → would be on_pace without learning.
    window = QuotaWindow(
        label="Weekly",
        used_percent=5.0,
        remaining_percent=95.0,
        resets_at=now + timedelta(days=6.5),
        window_minutes=10080,
    )
    snap = Snapshot(
        collected_at=now,
        accounts=[
            AccountUsage(
                source="tokscale",
                provider="codex",
                billing_kind=BillingKind.SUBSCRIPTION_WINDOW,
                windows=[window],
            )
        ],
    )
    # Slow learned burn (under-use) → waste projection → burn once early-window
    # confidence gate is bypassed by has_learned_rate.
    monkeypatch.setattr(
        "aiuse.analysis.use_or_lose.compute_learned_burn_rates",
        lambda **_k: {"codex:-:weekly": (0.01, 5)},  # 1% of window / day
    )
    monkeypatch.setattr(
        "aiuse.analysis.use_or_lose.compute_learned_flexibility",
        lambda **_k: {},
    )
    cfg = _pace_cfg()
    cfg["analysis"]["learn_from_history"] = True
    cfg["analysis"]["provider_overrides"] = {"codex": {"shared_allotment": False}}
    alerts = analyze_use_or_lose(snap, cfg)
    assert any(a.kind == "burn" for a in alerts), alerts


def test_pace_mode_on_pace_weekly_produces_no_alert():
    now = _now()
    snap = Snapshot(
        collected_at=now,
        accounts=[
            AccountUsage(
                source="tokscale",
                provider="claude",
                billing_kind=BillingKind.SUBSCRIPTION_WINDOW,
                windows=[
                    QuotaWindow(
                        label="Weekly",
                        used_percent=64.0,
                        remaining_percent=36.0,
                        resets_at=now + timedelta(days=2),
                        window_minutes=10080,
                    )
                ],
            )
        ],
    )
    assert analyze_use_or_lose(snap, _pace_cfg()) == []


def test_pace_mode_conserve_weekly():
    now = _now()
    snap = Snapshot(
        collected_at=now,
        accounts=[
            AccountUsage(
                source="tokscale",
                provider="claude",
                billing_kind=BillingKind.SUBSCRIPTION_WINDOW,
                windows=[
                    QuotaWindow(
                        label="Weekly",
                        used_percent=90.0,
                        remaining_percent=10.0,
                        resets_at=now + timedelta(days=3),
                        window_minutes=10080,
                    )
                ],
            )
        ],
    )
    alerts = analyze_use_or_lose(snap, _pace_cfg())
    assert len(alerts) == 1
    assert alerts[0].kind == "conserve"
    assert alerts[0].pace is not None


def test_pace_mode_burn_weekly():
    now = _now()
    snap = Snapshot(
        collected_at=now,
        accounts=[
            AccountUsage(
                source="tokscale",
                provider="claude",
                billing_kind=BillingKind.SUBSCRIPTION_WINDOW,
                windows=[
                    QuotaWindow(
                        label="Weekly",
                        used_percent=10.0,
                        remaining_percent=90.0,
                        resets_at=now + timedelta(days=3.5),
                        window_minutes=10080,
                    )
                ],
            )
        ],
    )
    alerts = analyze_use_or_lose(snap, _pace_cfg())
    assert len(alerts) == 1
    assert alerts[0].kind == "burn"


def test_cursor_shared_allotment_scores_included_and_other_models_independently():
    """Cursor total (healthy) governs; auto and third-party are breakdown rows."""
    now = _now()
    snap = Snapshot(
        collected_at=now,
        accounts=[
            AccountUsage(
                source="codexbar",
                provider="cursor",
                account="user@example.com",
                billing_kind=BillingKind.SUBSCRIPTION_WINDOW,
                windows=[
                    QuotaWindow(
                        label="total",
                        window_id="primary",
                        used_percent=61.0,
                        remaining_percent=39.0,
                        resets_at=now + timedelta(days=9.5),
                        window_minutes=44640,
                    ),
                    QuotaWindow(
                        label="auto",
                        window_id="secondary",
                        used_percent=55.0,
                        remaining_percent=45.0,
                        resets_at=now + timedelta(days=9.5),
                        window_minutes=44640,
                    ),
                    QuotaWindow(
                        label="third-party",
                        window_id="tertiary",
                        used_percent=100.0,
                        remaining_percent=0.0,
                        resets_at=now + timedelta(days=9.5),
                        window_minutes=44640,
                    ),
                ],
            )
        ],
    )
    cfg = _pace_cfg()
    cfg["analysis"]["provider_overrides"] = {"cursor": {"shared_allotment": True}}
    alerts = analyze_use_or_lose(snap, cfg)
    # Breakdown rows (auto, third-party) are visible but not scored.
    assert not any(a.window_label in ("auto", "third-party", "total") for a in alerts)


def test_cursor_other_models_is_subscription_use_or_lose_not_prepaid():
    """Other Models has a monthly reset — pace/use-or-lose, never prepaid n/a."""
    from aiuse.report import _account_is_non_expiring_prepaid, _account_use_urgency

    now = _now()
    acc = AccountUsage(
        source="codexbar",
        provider="cursor",
        account="user@example.com",
        billing_kind=BillingKind.SUBSCRIPTION_WINDOW,
        windows=[
            QuotaWindow(
                label="Cursor other models",
                used_percent=0.0,
                remaining_percent=100.0,
                resets_at=now + timedelta(days=30),
                window_minutes=44640,
            ),
        ],
    )
    assert not _account_is_non_expiring_prepaid(acc)
    assert _account_use_urgency(acc) > 0.0

    snap = Snapshot(collected_at=now, accounts=[acc])
    alerts = analyze_use_or_lose(snap, _pace_cfg())
    assert all(a.kind != "prepaid" for a in alerts)


def test_shared_allotment_suppresses_fresh_5h_when_weekly_on_pace():
    """Core regression: Claude 5h must not top the list when weekly is on-pace."""
    now = _now()
    snap = Snapshot(
        collected_at=now,
        accounts=[
            AccountUsage(
                source="cswap",
                provider="claude",
                account="user@example.com",
                billing_kind=BillingKind.SUBSCRIPTION_WINDOW,
                windows=[
                    QuotaWindow(
                        label="Claude Code 5-hour",
                        used_percent=3.0,
                        remaining_percent=97.0,
                        resets_at=now + timedelta(hours=4),
                        window_minutes=300,
                    ),
                    QuotaWindow(
                        label="Claude Code weekly",
                        used_percent=64.0,
                        remaining_percent=36.0,
                        resets_at=now + timedelta(days=2),
                        window_minutes=10080,
                    ),
                ],
            )
        ],
    )
    cfg = _pace_cfg()
    # Ensure shared_allotment is on for claude (default in DEFAULT_CONFIG too).
    cfg["analysis"]["provider_overrides"] = {
        "claude": {"shared_allotment": True, "5h": {"flexibility": 0.0}},
    }
    alerts = analyze_use_or_lose(snap, cfg)
    assert alerts == []


def test_shared_allotment_suppresses_history_child_when_governing_window_is_exhausted(
    monkeypatch,
):
    """History must not advertise a fresh child while the shared pool is empty."""
    now = _now()
    snap = Snapshot(
        collected_at=now,
        accounts=[
            AccountUsage(
                source="codexbar",
                provider="opencode-go",
                billing_kind=BillingKind.SUBSCRIPTION_WINDOW,
                windows=[
                    QuotaWindow(
                        label="OpenCode Go 5-hour quota (1)",
                        remaining_percent=100.0,
                        resets_at=now + timedelta(hours=5),
                        window_minutes=300,
                    ),
                    QuotaWindow(
                        label="OpenCode Go monthly quota (3)",
                        remaining_percent=0.0,
                        resets_at=now + timedelta(days=10),
                        window_minutes=43200,
                    ),
                ],
            )
        ],
    )
    monkeypatch.setattr(
        "aiuse.analysis.use_or_lose.should_learn_from_history",
        lambda _cfg: True,
    )
    monkeypatch.setattr(
        "aiuse.analysis.use_or_lose.compute_learned_burn_rates",
        lambda **_kwargs: {},
    )
    monkeypatch.setattr(
        "aiuse.analysis.use_or_lose.compute_learned_flexibility",
        lambda **_kwargs: {},
    )
    monkeypatch.setattr(
        "aiuse.analysis.use_or_lose.chronic_waste_summary",
        lambda **_kwargs: [
            {
                "provider": "opencode",
                "label": "OpenCode Go 5-hour quota (1)",
                "avg_remaining_pct": 100.0,
                "sample_count": 6,
            }
        ],
    )
    cfg = _pace_cfg(learn_from_history=True)
    cfg["analysis"]["provider_overrides"] = {"opencode": {"shared_allotment": True}}
    cfg["plans"] = {"opencode": {"monthly_price": 10, "name": "OpenCode Go"}}

    alerts = analyze_use_or_lose(snap, cfg)

    monthly = [
        alert
        for alert in alerts
        if alert.source == "codexbar"
        and alert.kind == "conserve"
        and alert.window_label == "OpenCode Go monthly quota (3)"
    ]
    assert monthly
    msg = monthly[0].message.lower()
    assert "exhausted" in msg
    assert "pace yourself" not in msg
    # Short windows look open but share the spent monthly pool.
    assert "5-hour" in msg or "5h" in msg
    assert "open capacity" in msg or "same exhausted" in msg
    assert not any(alert.source == "history" for alert in alerts)


def test_shared_allotment_one_conserve_alert_names_5h_child():
    now = _now()
    snap = Snapshot(
        collected_at=now,
        accounts=[
            AccountUsage(
                source="cswap",
                provider="claude",
                account="user@example.com",
                billing_kind=BillingKind.SUBSCRIPTION_WINDOW,
                windows=[
                    QuotaWindow(
                        label="Claude Code 5-hour",
                        remaining_percent=90.0,
                        resets_at=now + timedelta(hours=4),
                        window_minutes=300,
                    ),
                    QuotaWindow(
                        label="Claude Code weekly",
                        used_percent=90.0,
                        remaining_percent=10.0,
                        resets_at=now + timedelta(days=3),
                        window_minutes=10080,
                    ),
                ],
            )
        ],
    )
    cfg = _pace_cfg()
    cfg["analysis"]["provider_overrides"] = {"claude": {"shared_allotment": True}}
    alerts = analyze_use_or_lose(snap, cfg)
    assert len(alerts) == 1
    assert alerts[0].kind == "conserve"
    assert "weekly" in alerts[0].window_label.lower()
    assert "5-hour" in alerts[0].message.lower() or "5h" in alerts[0].message.lower()


def test_shared_allotment_one_burn_alert_for_weekly():
    now = _now()
    snap = Snapshot(
        collected_at=now,
        accounts=[
            AccountUsage(
                source="cswap",
                provider="claude",
                billing_kind=BillingKind.SUBSCRIPTION_WINDOW,
                windows=[
                    QuotaWindow(
                        label="Claude Code 5-hour",
                        remaining_percent=100.0,
                        resets_at=now + timedelta(hours=5),
                        window_minutes=300,
                    ),
                    QuotaWindow(
                        label="Claude Code weekly",
                        used_percent=10.0,
                        remaining_percent=90.0,
                        resets_at=now + timedelta(days=3.5),
                        window_minutes=10080,
                    ),
                ],
            )
        ],
    )
    cfg = _pace_cfg()
    cfg["analysis"]["provider_overrides"] = {"claude": {"shared_allotment": True}}
    alerts = analyze_use_or_lose(snap, cfg)
    assert len(alerts) == 1
    assert alerts[0].kind == "burn"
    assert "weekly" in alerts[0].window_label.lower()
    assert alerts[0].pace is not None
    assert alerts[0].pace.projected_waste_usd is not None


def test_shared_allotment_false_scores_windows_independently():
    now = _now()
    snap = Snapshot(
        collected_at=now,
        accounts=[
            AccountUsage(
                source="cswap",
                provider="claude",
                billing_kind=BillingKind.SUBSCRIPTION_WINDOW,
                windows=[
                    QuotaWindow(
                        label="Claude Code 5-hour",
                        used_percent=0.0,
                        remaining_percent=100.0,
                        resets_at=now + timedelta(hours=1),
                        window_minutes=300,
                    ),
                    QuotaWindow(
                        label="Claude Code weekly",
                        used_percent=10.0,
                        remaining_percent=90.0,
                        resets_at=now + timedelta(days=3.5),
                        window_minutes=10080,
                    ),
                ],
            )
        ],
    )
    cfg = _pace_cfg()
    cfg["analysis"]["provider_overrides"] = {"claude": {"shared_allotment": False}}
    # Lower min_value so a 5h burn can surface if classified burn.
    cfg["analysis"]["min_value_at_risk_usd"] = 0.0
    cfg["analysis"]["min_value_fraction"] = 0.0
    alerts = analyze_use_or_lose(snap, cfg)
    labels = {a.window_label for a in alerts}
    # Independent scoring: weekly burn is expected; 5h may also alert.
    assert any("weekly" in lab.lower() for lab in labels)
    assert len(alerts) >= 1


def test_lone_5h_window_can_still_alert_under_shared_allotment():
    now = _now()
    snap = Snapshot(
        collected_at=now,
        accounts=[
            AccountUsage(
                source="cswap",
                provider="claude",
                billing_kind=BillingKind.SUBSCRIPTION_WINDOW,
                windows=[
                    QuotaWindow(
                        label="Claude Code 5-hour",
                        used_percent=5.0,
                        remaining_percent=95.0,
                        resets_at=now + timedelta(hours=4.5),
                        window_minutes=300,
                    )
                ],
            )
        ],
    )
    cfg = _pace_cfg()
    cfg["analysis"]["provider_overrides"] = {"claude": {"shared_allotment": True}}
    cfg["analysis"]["min_value_at_risk_usd"] = 0.0
    # Fresh 5h with high remaining early in window → on_pace confidence gate;
    # use later elapsed: 4.5h left of 5h → elapsed ~0.1, still early.
    # Push toward burn: very little used, most of window already elapsed.
    snap.accounts[0].windows[0] = QuotaWindow(
        label="Claude Code 5-hour",
        used_percent=5.0,
        remaining_percent=95.0,
        resets_at=now + timedelta(hours=1),
        window_minutes=300,
    )
    alerts = analyze_use_or_lose(snap, cfg)
    # Alone, it is its own governing window — may burn or on_pace; must not crash.
    assert all(a.window_label == "Claude Code 5-hour" for a in alerts)


def test_antigravity_shared_allotment_scores_gemini_and_claude_pools():
    """Gemini vs Claude/GPT are independent; each pool's weekly can alert."""
    now = _now()
    snap = Snapshot(
        collected_at=now,
        accounts=[
            AccountUsage(
                source="codexbar",
                provider="antigravity",
                account="user@example.com",
                billing_kind=BillingKind.SUBSCRIPTION_WINDOW,
                windows=[
                    QuotaWindow(
                        label="Gemini 5-hour",
                        used_percent=10.0,
                        remaining_percent=90.0,
                        resets_at=now + timedelta(hours=4),
                        window_minutes=300,
                    ),
                    QuotaWindow(
                        label="Gemini weekly",
                        used_percent=5.0,
                        remaining_percent=95.0,
                        # Late in the week, almost unused → burn
                        resets_at=now + timedelta(days=1),
                        window_minutes=10080,
                    ),
                    QuotaWindow(
                        label="Claude/GPT 5-hour",
                        used_percent=10.0,
                        remaining_percent=90.0,
                        resets_at=now + timedelta(hours=4),
                        window_minutes=300,
                    ),
                    QuotaWindow(
                        label="Claude/GPT weekly",
                        used_percent=5.0,
                        remaining_percent=95.0,
                        resets_at=now + timedelta(days=1),
                        window_minutes=10080,
                    ),
                ],
            )
        ],
    )
    cfg = _pace_cfg()
    cfg["analysis"]["provider_overrides"] = {"gemini": {"shared_allotment": True}}
    cfg["analysis"]["min_value_at_risk_usd"] = 0.0
    cfg["analysis"]["min_value_fraction"] = 0.0
    cfg["plans"] = {"gemini": {"monthly_price": 20, "name": "Google AI"}}
    alerts = analyze_use_or_lose(snap, cfg)
    labels = {a.window_label for a in alerts}
    # Both independent weeklies should be scorable (not collapsed to one).
    assert "Gemini weekly" in labels
    assert "Claude/GPT weekly" in labels
    # 5h children suppressed within each pool
    assert not any("5-hour" in (a.window_label or "") for a in alerts)
    assert all(a.kind == "burn" for a in alerts)


def test_legacy_mode_via_use_multi_dim_false():
    snap = Snapshot(
        collected_at=_now(),
        accounts=[
            AccountUsage(
                source="codexbar",
                provider="codex",
                billing_kind=BillingKind.SUBSCRIPTION_WINDOW,
                windows=[
                    QuotaWindow(
                        label="Weekly",
                        used_percent=0,
                        remaining_percent=100,
                        resets_at=_now() + timedelta(days=3),
                        window_minutes=10080,
                    )
                ],
            )
        ],
    )
    alerts = analyze_use_or_lose(
        snap,
        {"analysis": {"learn_from_history": False, "use_multi_dim_scoring": False, "min_remaining_percent": 40}},
    )
    assert len(alerts) >= 1
    assert all(a.kind == "burn" for a in alerts)  # default kind; no pace path


def _antigravity_snapshot(now: datetime) -> Snapshot:
    """CodexBar's view of the Antigravity subscription: real account, bare labels."""
    return Snapshot(
        collected_at=now,
        accounts=[
            AccountUsage(
                source="codexbar",
                provider="antigravity",
                account="user@example.com",
                plan="Google AI Pro",
                billing_kind=BillingKind.SUBSCRIPTION_WINDOW,
                windows=[
                    QuotaWindow(
                        label="Gemini 5-hour",
                        remaining_percent=100.0,
                        resets_at=now + timedelta(hours=4),
                        window_minutes=300,
                    ),
                    QuotaWindow(
                        label="Claude/GPT 5-hour",
                        remaining_percent=100.0,
                        resets_at=now + timedelta(hours=4),
                        window_minutes=300,
                    ),
                ],
            )
        ],
    )


def _chronic_openusage_rows() -> list[dict]:
    """chronic_waste_summary output for rows OpenUsage wrote (no account, prefixed)."""
    from aiuse.analysis.history import window_series_key

    return [
        {
            "provider": "antigravity",
            "account": "user@example.com",
            "label": "Gemini 5-hour",
            "window_key": window_series_key("antigravity", "Antigravity Gemini 5-hour", 300),
            "avg_remaining_pct": 94.0,
            "sample_count": 3,
        }
    ]


def test_history_alert_uses_the_same_provider_name_as_live_rows(monkeypatch):
    """One vendor, one display name — history rows must not print a second one."""
    from aiuse.models import provider_display_name

    now = _now()
    snap = _antigravity_snapshot(now)

    monkeypatch.setattr("aiuse.analysis.use_or_lose.should_learn_from_history", lambda _cfg: True)
    monkeypatch.setattr("aiuse.analysis.use_or_lose.compute_learned_burn_rates", lambda **_k: {})
    monkeypatch.setattr("aiuse.analysis.use_or_lose.compute_learned_flexibility", lambda **_k: {})
    monkeypatch.setattr(
        "aiuse.analysis.use_or_lose.chronic_waste_summary",
        lambda **_k: _chronic_openusage_rows(),
    )

    cfg = _pace_cfg(learn_from_history=True)
    cfg["plans"] = {"gemini": {"monthly_price": 20, "name": "Google AI Pro / Ultra"}}

    alerts = analyze_use_or_lose(snap, cfg)

    history_alerts = [a for a in alerts if a.source == "history"]
    assert history_alerts, "expected the chronic-waste row to survive (no weekly parent here)"

    names = {provider_display_name(a.provider) for a in alerts}
    assert names == {"antigravity"}, names

    alert = history_alerts[0]
    # Identity is borrowed from the live row, not left anonymous.
    assert alert.account == "user@example.com"
    assert alert.window_label == "Gemini 5-hour"
    # And it inherits the live reset instead of reporting an unknown deadline.
    assert alert.days_until_reset is not None


def _patch_history(monkeypatch, rows: list[dict]) -> None:
    monkeypatch.setattr("aiuse.analysis.use_or_lose.should_learn_from_history", lambda _cfg: True)
    monkeypatch.setattr("aiuse.analysis.use_or_lose.compute_learned_burn_rates", lambda **_k: {})
    monkeypatch.setattr("aiuse.analysis.use_or_lose.compute_learned_flexibility", lambda **_k: {})
    monkeypatch.setattr("aiuse.analysis.use_or_lose.chronic_waste_summary", lambda **_k: rows)


def test_history_alert_dropped_when_every_live_account_of_the_pool_is_exhausted(monkeypatch):
    """An unresolvable history account must not outlive an exhausted live pool."""
    from aiuse.analysis.history import window_series_key

    now = _now()
    snap = Snapshot(
        collected_at=now,
        accounts=[
            AccountUsage(
                source="codexbar",
                provider="codex",
                account=who,
                billing_kind=BillingKind.SUBSCRIPTION_WINDOW,
                windows=[
                    QuotaWindow(
                        label="Codex 5-hour quota (1)",
                        remaining_percent=0.5,
                        resets_at=now + timedelta(hours=1),
                        window_minutes=300,
                    )
                ],
            )
            for who in ("a@example.com", "b@example.com")
        ],
    )
    _patch_history(
        monkeypatch,
        [
            {
                "provider": "codex",
                "account": None,  # ambiguous across two live accounts: resolution fails
                "label": "Codex 5-hour quota (1)",
                "window_key": window_series_key("codex", "Codex 5-hour quota (1)", 300),
                "avg_remaining_pct": 75.0,
                "sample_count": 6,
            }
        ],
    )

    alerts = analyze_use_or_lose(snap, _pace_cfg(learn_from_history=True))

    assert not any(a.source == "history" for a in alerts)


def test_history_alert_survives_when_one_live_account_still_has_quota(monkeypatch):
    from aiuse.analysis.history import window_series_key

    now = _now()
    snap = Snapshot(
        collected_at=now,
        accounts=[
            AccountUsage(
                source="codexbar",
                provider="codex",
                account=who,
                billing_kind=BillingKind.SUBSCRIPTION_WINDOW,
                windows=[
                    QuotaWindow(
                        label="Codex 5-hour quota (1)",
                        remaining_percent=rem,
                        resets_at=now + timedelta(hours=1),
                        window_minutes=300,
                    )
                ],
            )
            for who, rem in (("a@example.com", 0.0), ("b@example.com", 80.0))
        ],
    )
    _patch_history(
        monkeypatch,
        [
            {
                "provider": "codex",
                "account": None,
                "label": "Codex 5-hour quota (1)",
                "window_key": window_series_key("codex", "Codex 5-hour quota (1)", 300),
                "avg_remaining_pct": 75.0,
                "sample_count": 6,
            }
        ],
    )

    alerts = analyze_use_or_lose(snap, _pace_cfg(learn_from_history=True))

    assert any(a.source == "history" for a in alerts)


def test_exhausted_pool_does_not_suppress_the_providers_other_pool_history(monkeypatch):
    """Antigravity's Gemini and Claude/GPT pools are independent budgets."""
    from aiuse.analysis.history import window_series_key

    now = _now()
    snap = _antigravity_snapshot(now)
    snap.accounts[0].windows[0].remaining_percent = 0.0  # Gemini 5-hour spent
    _patch_history(
        monkeypatch,
        [
            {
                "provider": "antigravity",
                "account": None,
                "label": label,
                "window_key": window_series_key("antigravity", label, 300),
                "avg_remaining_pct": 94.0,
                "sample_count": 3,
            }
            for label in ("Gemini 5-hour", "Claude/GPT 5-hour")
        ],
    )
    cfg = _pace_cfg(learn_from_history=True)
    cfg["plans"] = {"gemini": {"monthly_price": 20, "name": "Google AI Pro / Ultra"}}

    alerts = analyze_use_or_lose(snap, cfg)

    labels = {a.window_label for a in alerts if a.source == "history"}
    assert labels == {"Claude/GPT 5-hour"}


def test_history_child_is_suppressed_across_collector_label_variants(monkeypatch):
    """A 5h child under a live weekly parent stays suppressed despite relabelling."""
    from aiuse.analysis.history import window_series_key

    now = _now()
    snap = Snapshot(
        collected_at=now,
        accounts=[
            AccountUsage(
                source="codexbar",
                provider="antigravity",
                account="user@example.com",
                billing_kind=BillingKind.SUBSCRIPTION_WINDOW,
                windows=[
                    QuotaWindow(
                        label="Gemini 5-hour",
                        remaining_percent=100.0,
                        resets_at=now + timedelta(hours=4),
                        window_minutes=300,
                    ),
                    QuotaWindow(
                        label="Gemini weekly",
                        remaining_percent=91.0,
                        resets_at=now + timedelta(days=6),
                        window_minutes=10080,
                    ),
                ],
            )
        ],
    )

    monkeypatch.setattr("aiuse.analysis.use_or_lose.should_learn_from_history", lambda _cfg: True)
    monkeypatch.setattr("aiuse.analysis.use_or_lose.compute_learned_burn_rates", lambda **_k: {})
    monkeypatch.setattr("aiuse.analysis.use_or_lose.compute_learned_flexibility", lambda **_k: {})
    monkeypatch.setattr(
        "aiuse.analysis.use_or_lose.chronic_waste_summary",
        lambda **_k: [
            {
                "provider": "antigravity",
                "account": None,
                # Label as the *other* collector wrote it — suppression must
                # still recognise this as the live weekly window's child.
                "label": "Antigravity Gemini 5-hour",
                "window_key": window_series_key("antigravity", "Antigravity Gemini 5-hour", 300),
                "avg_remaining_pct": 94.0,
                "sample_count": 3,
            }
        ],
    )

    cfg = _pace_cfg(learn_from_history=True)
    cfg["analysis"]["provider_overrides"] = {"gemini": {"shared_allotment": True}}
    cfg["plans"] = {"gemini": {"monthly_price": 20}}

    alerts = analyze_use_or_lose(snap, cfg)
    assert not any(a.source == "history" for a in alerts)


def test_pace_scoring_prioritizes_soon_and_inflexible():
    """Verify that a rigid window expiring soon outscores a flexible monthly window
    with a higher projected waste fraction."""
    from datetime import timedelta

    from aiuse.analysis.use_or_lose import analyze_use_or_lose
    from aiuse.models import AccountUsage, BillingKind, QuotaWindow, Snapshot, utcnow

    now = utcnow()

    snap = Snapshot(
        collected_at=now,
        accounts=[
            AccountUsage(
                source="test",
                provider="claude",
                account="user1",
                billing_kind=BillingKind.SUBSCRIPTION_WINDOW,
                windows=[
                    # Window 1: rigid, short, expires very soon
                    QuotaWindow(
                        label="5-hour",
                        used_percent=10.0,
                        remaining_percent=90.0,
                        resets_at=now + timedelta(hours=1),
                        window_minutes=300,
                    ),
                    # Window 2: flexible, long, expires later
                    QuotaWindow(
                        label="monthly",
                        used_percent=10.0,
                        remaining_percent=90.0,
                        resets_at=now + timedelta(days=2),
                        window_minutes=43200,  # 30 days
                    ),
                ],
            )
        ],
    )

    cfg = _pace_cfg()
    cfg["analysis"]["provider_overrides"] = {
        "claude": {
            "5h": {"flexibility": 0.0},  # Inflexible
            "monthly": {"flexibility": 1.0},  # Flexible
            "shared_allotment": False,  # Score them both
        }
    }
    cfg["analysis"]["min_value_at_risk_usd"] = 0.0
    cfg["analysis"]["min_value_fraction"] = 0.0
    cfg["plans"] = {"claude": {"monthly_price": 20, "name": "Claude Pro"}}

    alerts = analyze_use_or_lose(snap, cfg)
    assert len(alerts) == 2

    # Sort order is highest score first, breaking ties by sooner reset
    assert alerts[0].window_label == "5-hour"
    assert alerts[1].window_label == "monthly"
    assert alerts[0].score >= alerts[1].score


def _claude_account(name: str, now: datetime, *, label: str, minutes: int, resets_in: timedelta) -> AccountUsage:
    return AccountUsage(
        source="cswap",
        provider="claude",
        account=name,
        billing_kind=BillingKind.SUBSCRIPTION_WINDOW,
        windows=[
            QuotaWindow(
                label=label,
                used_percent=5.0,
                remaining_percent=95.0,
                resets_at=now + resets_in,
                window_minutes=minutes,
            )
        ],
    )


def test_plan_meta_resolves_the_account_price_and_leaves_unpriced_providers_unpriced():
    plans = {
        "claude": {
            "name": "Claude",
            "monthly_price": 20,
            "value_multiplier": {"5h": 1.4},
            "max@x.com": {"monthly_price": 200},
        },
        "gemini": {"monthly_price": 20},
        "devin": {"name": "Devin"},
        "free": {"monthly_price": 0},
    }
    # Account sub-table beats the provider price (case-insensitive); others keep the provider's.
    assert _plan_meta("claude", plans, "max@x.com")["monthly_price"] == 200.0
    assert _plan_meta("claude", plans, "MAX@x.com")["monthly_price"] == 200.0
    assert _plan_meta("claude", plans, "pro@x.com")["monthly_price"] == 20
    assert _plan_meta("claude", plans)["monthly_price"] == 20
    # The rest of the provider's meta rides along, and the config is not mutated.
    meta = _plan_meta("claude", plans, "max@x.com")
    assert meta["name"] == "Claude" and meta["value_multiplier"] == {"5h": 1.4}
    assert plans["claude"]["monthly_price"] == 20
    # Collector ids alias to the config key (antigravity -> gemini).
    assert _plan_meta("antigravity", plans, None)["monthly_price"] == 20
    # No price anywhere stays unpriced (the board's cheapest-plan fallback is ordering only);
    # a configured 0 keeps meaning "free plan".
    assert _plan_meta("devin", plans, "me@x").get("monthly_price") is None
    assert _plan_meta("free", plans, "me@x")["monthly_price"] == 0
    assert _plan_meta("nobody", plans, "me@x") == {}


def test_value_at_risk_prices_each_account_by_its_own_plan():
    """``[plans.<provider>."<account>"] monthly_price`` sets that account's dollars (aiuse-qm7)."""
    now = _now()
    snap = Snapshot(
        collected_at=now,
        accounts=[
            _claude_account("max@x.com", now, label="Claude Code weekly", minutes=10080, resets_in=timedelta(days=2)),
            _claude_account("pro@x.com", now, label="Claude Code weekly", minutes=10080, resets_in=timedelta(days=2)),
        ],
    )
    cfg = _pace_cfg()
    cfg["plans"] = {"claude": {"monthly_price": 20, "max@x.com": {"monthly_price": 200}}}
    by_account = {a.account: a for a in analyze_use_or_lose(snap, cfg)}
    weekly_share = 10080 / (16 * 30.44 * 60)
    big, small = by_account["max@x.com"], by_account["pro@x.com"]
    assert big.flexibility_profile.value_at_risk_usd == pytest.approx(200 * weekly_share * 0.95, abs=0.01)
    assert small.flexibility_profile.value_at_risk_usd == pytest.approx(20 * weekly_share * 0.95, abs=0.01)
    # The projected-waste dollars are priced per account as well.
    assert big.pace.projected_waste_usd == pytest.approx(10 * small.pace.projected_waste_usd, rel=0.01)


def test_value_multiplier_still_scales_an_accounts_own_price():
    now = _now()
    snap = Snapshot(
        collected_at=now,
        accounts=[
            _claude_account("max@x.com", now, label="Claude Code 5-hour", minutes=300, resets_in=timedelta(hours=1))
        ],
    )
    cfg = _pace_cfg()
    cfg["plans"] = {
        "claude": {"monthly_price": 20, "value_multiplier": {"5h": 1.4}, "max@x.com": {"monthly_price": 200}}
    }
    (alert,) = analyze_use_or_lose(snap, cfg)
    five_hour_share = 300 / (16 * 30.44 * 60)
    assert alert.flexibility_profile.value_at_risk_usd == pytest.approx(200 * five_hour_share * 1.4 * 0.95, abs=0.01)


# --- Hardening guards: non-finite values, bools, MappingProxyType, tz, overflow ---


@pytest.mark.parametrize(
    "bad_mult",
    [False, True, "bad", None, 10**400, float("nan"), float("inf"), float("-inf"), -2.0],
)
def test_window_value_multiplier_rejects_invalid_and_bool_values(bad_mult: object):
    from types import MappingProxyType

    from aiuse.analysis.use_or_lose import window_value_multiplier

    meta = MappingProxyType({"value_multiplier": MappingProxyType({"5h": bad_mult})})
    assert window_value_multiplier(meta, 300) == 1.0


def test_window_value_multiplier_accepts_mapping_proxy_and_normalizes_neg_zero():
    import math
    from types import MappingProxyType

    from aiuse.analysis.use_or_lose import window_value_multiplier

    meta = MappingProxyType({"value_multiplier": MappingProxyType({"5h": 1.4, "weekly": -0.0})})
    assert window_value_multiplier(meta, 300) == 1.4
    zero = window_value_multiplier(meta, 10080)
    assert zero == 0.0
    assert math.copysign(1.0, zero) == 1.0
    assert window_value_multiplier(meta, True) == 1.0
    assert window_value_multiplier(meta, 0) == 1.0
    assert window_value_multiplier(meta, -10) == 1.0


def test_compute_value_at_risk_guards_nonfinite_bool_and_overflow():
    import math
    from typing import Any

    bad_vals: list[Any] = [float("nan"), float("inf"), float("-inf"), True, False, "bad", 10**400, None]
    for bad in bad_vals:
        assert (
            _compute_value_at_risk(remaining=bad, window_minutes=300, monthly_price=20.0, waking_hours_per_day=16)
            == 0.0
        )
        assert (
            _compute_value_at_risk(remaining=50.0, window_minutes=bad, monthly_price=20.0, waking_hours_per_day=16)
            == 0.0
        )
        assert (
            _compute_value_at_risk(remaining=50.0, window_minutes=300, monthly_price=bad, waking_hours_per_day=16)
            == 0.0
        )
        assert (
            _compute_value_at_risk(remaining=50.0, window_minutes=300, monthly_price=20.0, waking_hours_per_day=bad)
            == 0.0
        )
        assert (
            _compute_value_at_risk(
                remaining=50.0,
                window_minutes=300,
                monthly_price=20.0,
                waking_hours_per_day=16,
                value_multiplier=bad,
            )
            == 0.0
        )
    # Overflow product and huge waking hours
    assert (
        _compute_value_at_risk(
            remaining=100.0,
            window_minutes=44640,
            monthly_price=1e308,
            waking_hours_per_day=16,
            value_multiplier=10.0,
        )
        == 0.0
    )
    assert (
        _compute_value_at_risk(
            remaining=100.0,
            window_minutes=300,
            monthly_price=20.0,
            waking_hours_per_day=1e308,
        )
        == 0.0
    )
    # -0.0 normalization
    zero = _compute_value_at_risk(
        remaining=50.0,
        window_minutes=300,
        monthly_price=20.0,
        waking_hours_per_day=16,
        value_multiplier=-0.0,
    )
    assert zero == 0.0
    assert math.copysign(1.0, zero) == 1.0


@pytest.mark.parametrize("bad_flex", ["bad", float("nan"), float("inf"), float("-inf"), True, False, 10**400, None])
def test_classify_flexibility_guards_malformed_values_and_mappings(bad_flex: object):
    from types import MappingProxyType

    cfg = MappingProxyType(
        {
            "consumption_flexibility_defaults": MappingProxyType({"5h": bad_flex}),
            "provider_overrides": MappingProxyType(
                {"claude": MappingProxyType({"5h": MappingProxyType({"flexibility": bad_flex})})}
            ),
        }
    )
    cls, score = _classify_flexibility(window_minutes=300, provider="claude", config=cfg)
    assert cls == FlexibilityClass.SEMI_THROTTLED
    assert score == 0.5


def test_classify_flexibility_falls_back_on_non_mapping_config():
    from typing import Any

    bad_configs: list[Any] = [None, "bad", 123, ["list"]]
    for bad_cfg in bad_configs:
        cls, score = _classify_flexibility(window_minutes=300, provider="claude", config=bad_cfg)
        assert cls == FlexibilityClass.SEMI_THROTTLED
        assert score == 0.5


def test_classify_flexibility_bad_override_falls_back_to_valid_default():
    from types import MappingProxyType

    cfg = MappingProxyType(
        {
            "consumption_flexibility_defaults": MappingProxyType({"5h": 0.95}),
            "provider_overrides": MappingProxyType(
                {"claude": MappingProxyType({"5h": MappingProxyType({"flexibility": "bad"})})}
            ),
        }
    )
    cls, score = _classify_flexibility(window_minutes=300, provider="claude", config=cfg)
    assert cls == FlexibilityClass.BURSTABLE
    assert score == 0.95


@pytest.mark.parametrize(
    "bad_days",
    [None, float("nan"), float("inf"), float("-inf"), True, False, "bad", 10**400],
)
def test_human_when_guards_nonfinite_and_bool(bad_days: object):
    from typing import Any

    val: Any = bad_days
    assert _human_when(val) == "on an unknown schedule"
    assert _human_when(val, estimated=True) == "on an unknown schedule"


def test_human_when_handles_neg_zero_and_extreme_hours():
    assert _human_when(-0.0) == "in 0h"
    assert _human_when(-1e308) == "on an unknown schedule"


def test_score_multi_dimension_guards_nonfinite_and_normalizes_neg_zero():
    import math
    from typing import Any

    bad_any: Any = float("nan")
    profile = FlexibilityProfile(
        flexibility_class=FlexibilityClass.BURSTABLE,
        consumption_flexibility=bad_any,
        value_at_risk_usd=float("inf"),
    )
    urgency, score = _score_multi_dimension(
        profile=profile,
        remaining=50.0,
        days=float("nan"),
        monthly_price=float("inf"),
    )
    assert urgency == Urgency.NONE
    assert math.isfinite(score)
    assert score == pytest.approx(5.625)

    # Non-finite or bool remaining -> NONE, 0.0
    for rem in (float("nan"), float("inf"), float("-inf"), True, False, 10**400):
        rem_val: Any = rem
        assert _score_multi_dimension(profile=profile, remaining=rem_val, days=1.0) == (Urgency.NONE, 0.0)

    # Mixed naive earliest_start_calendar against aware utcnow
    naive_past = datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(hours=1)
    throttled = FlexibilityProfile(
        flexibility_class=FlexibilityClass.THROTTLED,
        consumption_flexibility=0.0,
        value_at_risk_usd=2.0,
        earliest_start_calendar=naive_past,
    )
    urg, sc = _score_multi_dimension(profile=throttled, remaining=40.0, days=0.5)
    assert math.isfinite(sc)
    assert urg in (Urgency.HIGH, Urgency.MEDIUM)

    # -0.0 normalization in _score_multi_dimension and _redistribute_weights
    zero_profile = FlexibilityProfile(
        flexibility_class=FlexibilityClass.BURSTABLE,
        consumption_flexibility=1.0,
        value_at_risk_usd=-0.0,
    )
    z_urg, z_score = _score_multi_dimension(profile=zero_profile, remaining=50.0, days=None, monthly_price=20.0)
    assert z_urg == Urgency.NONE
    assert z_score == 0.0
    assert math.copysign(1.0, z_score) == 1.0
    assert _redistribute_weights(float("nan")) == (0.425, 0.15, 0.425)
    assert all(math.copysign(1.0, w) == 1.0 for w in _redistribute_weights(1.0))


def test_analyze_use_or_lose_mixed_naive_aware_and_extreme_dates(monkeypatch):
    # Case 1: naive utcnow() + offset-aware non-UTC resets_at
    fixed_naive = datetime(2026, 12, 20, 12, 0, 0)
    monkeypatch.setattr("aiuse.analysis.use_or_lose.utcnow", lambda: fixed_naive)
    plus_two = timezone(timedelta(hours=2))
    snap = Snapshot(
        collected_at=fixed_naive,
        accounts=[
            AccountUsage(
                source="test",
                provider="claude",
                billing_kind=BillingKind.SUBSCRIPTION_WINDOW,
                windows=[
                    QuotaWindow(
                        label="Weekly",
                        used_percent=10.0,
                        remaining_percent=90.0,
                        resets_at=datetime(2026, 12, 23, 14, 0, 0, tzinfo=plus_two),
                        window_minutes=10080,
                    ),
                    QuotaWindow(
                        label="Extreme",
                        used_percent=10.0,
                        remaining_percent=90.0,
                        resets_at=datetime.min.replace(tzinfo=timezone(timedelta(hours=1))),
                        window_minutes=10080,
                    ),
                ],
            )
        ],
    )
    alerts = analyze_use_or_lose(snap, _pace_cfg())
    assert any(a.window_label == "Weekly" and a.kind == "burn" for a in alerts)

    # Case 2: aware utcnow() + naive resets_at
    fixed_aware = datetime(2026, 12, 20, 12, 0, 0, tzinfo=timezone.utc)
    monkeypatch.setattr("aiuse.analysis.use_or_lose.utcnow", lambda: fixed_aware)
    snap2 = Snapshot(
        collected_at=fixed_aware,
        accounts=[
            AccountUsage(
                source="test",
                provider="claude",
                billing_kind=BillingKind.SUBSCRIPTION_WINDOW,
                windows=[
                    QuotaWindow(
                        label="Weekly",
                        used_percent=10.0,
                        remaining_percent=90.0,
                        resets_at=datetime(2026, 12, 23, 12, 0, 0),
                        window_minutes=10080,
                    )
                ],
            )
        ],
    )
    alerts2 = analyze_use_or_lose(snap2, _pace_cfg())
    assert len(alerts2) == 1
    assert alerts2[0].kind == "burn"


def test_analyze_use_or_lose_guards_malformed_config_nan_remaining_and_non_str_label():
    from types import MappingProxyType
    from typing import Any

    now = _now()
    non_str_label: Any = 123
    non_str_provider: Any = None
    snap = Snapshot(
        collected_at=now,
        accounts=[
            AccountUsage(
                source="test",
                provider="claude",
                account="user@example.com",
                billing_kind=BillingKind.SUBSCRIPTION_WINDOW,
                windows=[
                    # NaN remaining must be skipped without crashing or suppressing valid sibling
                    QuotaWindow(
                        label="Weekly",
                        used_percent=None,
                        remaining_percent=float("nan"),
                        resets_at=now + timedelta(days=3.5),
                        window_minutes=10080,
                    ),
                    QuotaWindow(
                        label=non_str_label,
                        used_percent=10.0,
                        remaining_percent=90.0,
                        resets_at=now + timedelta(hours=1),
                        window_minutes=300,
                    ),
                ],
            ),
            AccountUsage(
                source="test",
                provider=non_str_provider,
                billing_kind=BillingKind.PREPAID_BALANCE,
                balance_usd=float("nan"),
            ),
        ],
    )
    bad_config: Any = MappingProxyType(
        {
            "analysis": MappingProxyType(
                {
                    "learn_from_history": False,
                    "scoring_mode": "pace",
                    "min_remaining_percent": True,
                    "max_days_until_reset": "bad",
                    "urgent_remaining_percent": 10**400,
                    "urgent_days_until_reset": float("nan"),
                    "min_value_at_risk_usd": False,
                    "min_value_fraction": float("inf"),
                    "waking_hours_per_day": 10**400,
                    "snapshot_retention_days": True,
                    "provider_priority": "claude",
                    "provider_overrides": MappingProxyType(
                        {
                            "claude": MappingProxyType(
                                {
                                    "shared_allotment": True,
                                    "overage_state": "enabled",
                                    "5h": MappingProxyType({"flexibility": "bad"}),
                                }
                            )
                        }
                    ),
                    "pace": MappingProxyType(
                        {
                            "waste_alert_fraction": float("nan"),
                            "min_elapsed_fraction": True,
                            "conserve_min_lead_hours": 1e20,
                        }
                    ),
                }
            ),
            "plans": MappingProxyType(
                {
                    "claude": MappingProxyType(
                        {
                            "monthly_price": 10**400,
                            "value_multiplier": MappingProxyType({"5h": False}),
                        }
                    )
                }
            ),
        }
    )
    # Must not raise in pace, multi_dim, legacy, or completely non-Mapping configs
    alerts_pace = analyze_use_or_lose(snap, bad_config)
    assert all(a.window_label != "Weekly" for a in alerts_pace)
    assert isinstance(
        analyze_use_or_lose(snap, {"analysis": {"learn_from_history": False, "scoring_mode": "multi_dim"}}),
        list,
    )
    assert isinstance(
        analyze_use_or_lose(
            snap, {"analysis": {"learn_from_history": False, "scoring_mode": "legacy", "min_remaining_percent": "bad"}}
        ),
        list,
    )
    non_mapping_cfg: Any = "not-a-dict"
    assert isinstance(analyze_use_or_lose(snap, non_mapping_cfg), list)


def test_plan_meta_accepts_mapping_proxy_and_guards_huge_price():
    from types import MappingProxyType

    plans = MappingProxyType(
        {
            "claude": MappingProxyType(
                {
                    "name": "Claude",
                    "monthly_price": 20,
                    "max@x.com": MappingProxyType({"monthly_price": 200}),
                }
            ),
            "huge": MappingProxyType({"name": "Huge", "monthly_price": 10**400}),
        }
    )
    assert _plan_meta("claude", plans, "max@x.com")["monthly_price"] == 200.0
    assert _plan_meta("huge", plans)["monthly_price"] == 10**400
    assert _plan_meta("claude", None) == {}


def test_auxiliary_helpers_guard_malformed_inputs():
    from typing import Any

    from aiuse.analysis.use_or_lose import (
        _chronic_series_key,
        _mark_operator_gate,
        _series_exhausted,
        _shared_allotment_child_keys,
    )
    from aiuse.models import UseOrLoseAlert

    now = _now()
    # _compute_flexibility_profile with NaN remaining returns None; huge capacity does not overflow timedelta
    assert (
        _compute_flexibility_profile(
            window=QuotaWindow(label="5h", remaining_percent=float("nan"), window_minutes=300),
            provider="claude",
            config={},
            monthly_price=20.0,
        )
        is None
    )
    profile = _compute_flexibility_profile(
        window=QuotaWindow(
            label="5h",
            remaining_percent=100.0,
            resets_at=now + timedelta(hours=2),
            window_minutes=300,
            refill_capacity=1e20,
            refill_capacity_unit="requests",
        ),
        provider="claude",
        config={"max_requests_per_minute": "bad"},
        monthly_price=10**400,
        learned={"claude:-:5h": float("nan")},
    )
    assert profile is not None
    assert profile.earliest_start_calendar is None

    # _series_exhausted rejects NaN, bool, and non-mapping entries
    bad_entries: list[Any] = [
        [{"remaining_percent": float("nan")}],
        [{"remaining_percent": False}],
        ["not-a-dict"],
    ]
    for entries in bad_entries:
        assert _series_exhausted(entries) is False

    # _chronic_series_key handles non-mapping and non-str fields
    assert isinstance(_chronic_series_key(None), str)
    assert isinstance(_chronic_series_key({"window_key": 123, "provider": None, "label": 456}), str)

    # _mark_operator_gate handles non-str provider/account/message
    non_str: Any = 123
    snap = Snapshot(
        collected_at=now,
        accounts=[
            AccountUsage(
                source="test",
                provider="omp",
                account="a@x.com",
                billing_kind=BillingKind.SUBSCRIPTION_WINDOW,
                requires_operator_approval=True,
            )
        ],
    )
    alert = UseOrLoseAlert(
        urgency=Urgency.INFO,
        provider=non_str,
        account=non_str,
        window_label=non_str,
        remaining_percent=50.0,
        days_until_reset=1.0,
        plan=None,
        message=non_str,
        source="test",
        score=0.0,
    )
    _mark_operator_gate([alert], snap)
    assert _shared_allotment_child_keys(snap, None) == set()
