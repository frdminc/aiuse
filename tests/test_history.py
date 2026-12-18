"""Unit tests for snapshot persistence and consumption-rate learning."""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

import pytest

from aiuse.analysis.history import (
    _burn_rate_to_flexibility,
    _duration_key,
    _remaining_from_used,
    chronic_waste_summary,
    compute_learned_burn_rates,
    compute_learned_flexibility,
    count_snapshots,
    history_insights,
    history_section_lines,
    history_status_line,
    late_cycle_remaining_summary,
    load_recent_snapshots,
    merge_learned_flexibility,
    save_snapshot,
)
from aiuse.models import (
    AccountUsage,
    BillingKind,
    QuotaWindow,
    Snapshot,
    Urgency,
    UseOrLoseAlert,
)


def _now() -> datetime:
    return datetime.now(timezone.utc)


def test_remaining_from_used():
    assert _remaining_from_used(30) == 70.0
    assert _remaining_from_used(100) == 0.0
    assert _remaining_from_used(0) == 100.0
    assert _remaining_from_used(None) is None
    assert _remaining_from_used("bad") is None


def test_duration_key():
    assert _duration_key(300) == "5h"
    assert _duration_key(360) == "5h"
    assert _duration_key(10080) == "weekly"
    assert _duration_key(20000) == "monthly"
    assert _duration_key(44640) == "monthly"
    assert _duration_key(None) is None
    assert _duration_key("bad") is None


def test_burn_rate_to_flexibility():
    assert _burn_rate_to_flexibility(0) == 0.0
    assert _burn_rate_to_flexibility(5) > 0.0
    assert _burn_rate_to_flexibility(5) < 0.3
    assert _burn_rate_to_flexibility(20) > 0.25
    assert _burn_rate_to_flexibility(20) < 0.7
    assert _burn_rate_to_flexibility(60) > 0.7
    assert _burn_rate_to_flexibility(60) < 1.0
    assert _burn_rate_to_flexibility(100) == 1.0


def test_merge_learned_flexibility_no_learned():
    result = merge_learned_flexibility(0.7, "codex:-:weekly", {})
    assert result == 0.7


def test_merge_learned_flexibility_with_match():
    learned = {"codex:-:weekly": 0.9}
    result = merge_learned_flexibility(0.7, "codex:-:weekly", learned)
    assert result == 0.3 * 0.9 + 0.7 * 0.7


def test_merge_learned_flexibility_does_not_cross_providers():
    learned = {"grok:-:weekly": 0.3}
    result = merge_learned_flexibility(0.7, "codex:-:weekly", learned)
    assert result == 0.7


def test_merge_learned_flexibility_no_duration():
    result = merge_learned_flexibility(0.5, "", {"codex:-:weekly": 0.9})
    assert result == 0.5


def test_save_and_load_snapshot(tmp_path: Path):
    with patch("aiuse.analysis.history.snapshot_dir", return_value=tmp_path):
        snap = Snapshot(
            collected_at=_now(),
            accounts=[
                AccountUsage(
                    source="codexbar",
                    provider="codex",
                    account="test",
                    billing_kind=BillingKind.SUBSCRIPTION_WINDOW,
                    windows=[
                        QuotaWindow(
                            label="weekly",
                            used_percent=20,
                            remaining_percent=80,
                            resets_at=_now() + timedelta(days=5),
                            window_minutes=10080,
                        )
                    ],
                )
            ],
        )
        alert = UseOrLoseAlert(
            urgency=Urgency.LOW,
            provider="codex",
            account="test",
            window_label="weekly",
            remaining_percent=80,
            days_until_reset=5.0,
            plan="plus",
            message="test alert",
            source="codexbar",
            score=35.0,
        )
        path = save_snapshot(snap, [alert])
        assert path.exists()
        assert path.stat().st_mode & 0o777 == 0o600

        loaded = load_recent_snapshots(retention_days=90, max_count=10)
        assert len(loaded) == 1
        assert loaded[0]["collected_at"] == snap.collected_at.isoformat()
        assert len(loaded[0]["accounts"]) == 1

        # Same collected_at must not overwrite the first file.
        path2 = save_snapshot(snap, [alert])
        assert path2 != path
        assert path2.exists()
        assert len([f for f in tmp_path.glob("*.json") if f.name != "latest.json"]) == 2


def test_history_status_line(tmp_path: Path):
    with patch("aiuse.analysis.history.snapshot_dir", return_value=tmp_path):
        line = history_status_line(analysis_cfg={"learn_from_history": False})
        assert "0 snapshots" in line
        assert "learning off" in line
        assert str(tmp_path) in line
        line_auto = history_status_line(analysis_cfg={"learn_from_history": "auto"})
        assert "learning auto/waiting" in line_auto
        (tmp_path / "a.json").write_text(
            json.dumps({"collected_at": _now().isoformat(), "accounts": []}),
            encoding="utf-8",
        )
        (tmp_path / "b.json").write_text(
            json.dumps({"collected_at": _now().isoformat(), "accounts": []}),
            encoding="utf-8",
        )
        line2 = history_status_line(analysis_cfg={"learn_from_history": True})
        assert "2 snapshots" in line2
        assert "learning on" in line2
        line_auto_on = history_status_line(analysis_cfg={"learn_from_history": "auto"})
        assert "learning auto/on" in line_auto_on


def test_history_section_lines_waiting_and_disabled(tmp_path: Path):
    snap = Snapshot(collected_at=_now(), accounts=[])
    with patch("aiuse.analysis.history.snapshot_dir", return_value=tmp_path):
        waiting = history_section_lines(snap, analysis_cfg={"learn_from_history": "auto"})
        assert any("History:" in line for line in waiting)
        assert any("Learning waits" in line for line in waiting)

        off = history_section_lines(snap, analysis_cfg={"learn_from_history": False})
        assert any("Learning disabled" in line for line in off)
        assert not any("Learning waits" in line for line in off)


def test_late_cycle_and_history_insights(tmp_path: Path):
    now = _now()
    # Two late-in-week samples for codex weekly (~90% elapsed).
    resets = now + timedelta(days=0.5)
    for i, rem in enumerate((70.0, 65.0)):
        ts = now - timedelta(hours=2 + i)
        payload = {
            "collected_at": ts.isoformat(),
            "accounts": [
                {
                    "provider": "codex",
                    "account": "u@x.com",
                    "windows": [
                        {
                            "label": "Codex weekly",
                            "remaining_percent": rem,
                            "window_minutes": 10080,
                            "resets_at": resets.isoformat(),
                        }
                    ],
                }
            ],
        }
        (tmp_path / f"s{i}.json").write_text(json.dumps(payload), encoding="utf-8")

    snap = Snapshot(
        collected_at=now,
        accounts=[
            AccountUsage(
                source="codexbar",
                provider="codex",
                account="u@x.com",
                billing_kind=BillingKind.SUBSCRIPTION_WINDOW,
                windows=[
                    QuotaWindow(
                        label="Codex weekly",
                        remaining_percent=60.0,
                        resets_at=resets,
                        window_minutes=10080,
                    )
                ],
            )
        ],
    )
    with patch("aiuse.analysis.history.snapshot_dir", return_value=tmp_path):
        late = late_cycle_remaining_summary(retention_days=90)
        assert late
        assert late[0]["provider"] == "codex"
        assert late[0]["duration_kind"] == "weekly"
        assert late[0]["avg_remaining_pct"] == pytest.approx(67.5, abs=0.1)

        insights = history_insights(snap, analysis_cfg={"learn_from_history": True, "snapshot_retention_days": 90})
        assert insights["learning_active"] is True
        assert insights["snapshot_count"] >= 2
        assert insights["usually_left_late_cycle"]
        assert insights["burn_candidates_from_history"]

        lines = history_section_lines(snap, analysis_cfg={"learn_from_history": True, "snapshot_retention_days": 90})
        joined = "\n".join(lines)
        assert "Usually left late" in joined
        assert "History suggests burning" in joined
        assert "retention:" in joined


def test_should_learn_from_history_auto(tmp_path: Path):
    from aiuse.analysis.history import should_learn_from_history, should_persist_snapshots

    with patch("aiuse.analysis.history.snapshot_dir", return_value=tmp_path):
        assert should_learn_from_history({"learn_from_history": "auto"}) is False
        assert should_persist_snapshots({"learn_from_history": "auto"}) is True
        assert should_persist_snapshots({"learn_from_history": False}) is False
        assert should_persist_snapshots({"persist_snapshots": True, "learn_from_history": False}) is True
        (tmp_path / "a.json").write_text(
            json.dumps({"collected_at": _now().isoformat(), "accounts": []}),
            encoding="utf-8",
        )
        (tmp_path / "b.json").write_text(
            json.dumps({"collected_at": _now().isoformat(), "accounts": []}),
            encoding="utf-8",
        )
        assert should_learn_from_history({"learn_from_history": "auto"}) is True
        assert should_learn_from_history({"learn_from_history": False}) is False
        assert should_learn_from_history({"learn_from_history": True}) is True


def test_count_snapshots_uses_filename_time(tmp_path: Path):
    now = _now()
    recent = now.strftime("%Y-%m-%dT%H%M%S.%fZ") + ".json"
    also_recent = (now - timedelta(seconds=1)).strftime("%Y-%m-%dT%H%M%S.%fZ") + "-1.json"
    old = (now - timedelta(days=120)).strftime("%Y-%m-%dT%H%M%S.%fZ") + ".json"
    (tmp_path / recent).write_text("not json", encoding="utf-8")
    (tmp_path / also_recent).write_text("not json", encoding="utf-8")
    (tmp_path / old).write_text("not json", encoding="utf-8")
    (tmp_path / "latest.json").write_text("not json", encoding="utf-8")

    def opened(path: Path) -> dict[str, object]:
        raise AssertionError(path)

    with (
        patch("aiuse.analysis.history.snapshot_dir", return_value=tmp_path),
        patch("aiuse.analysis.history._read_snapshot_file", side_effect=opened),
    ):
        assert count_snapshots(retention_days=90) == 2
        assert count_snapshots(retention_days=90, max_count=1) == 1
        assert count_snapshots(retention_days=90, max_count=0) == 0


def test_load_recent_snapshots_empty_dir(tmp_path: Path):
    with patch("aiuse.analysis.history.snapshot_dir", return_value=tmp_path):
        assert load_recent_snapshots() == []


def test_load_recent_snapshots_filters_old(tmp_path: Path):
    with patch("aiuse.analysis.history.snapshot_dir", return_value=tmp_path):
        old = tmp_path / "old.json"
        old_data = {"collected_at": (_now() - timedelta(days=100)).isoformat(), "accounts": []}
        old.write_text(json.dumps(old_data))

        recent = tmp_path / "recent.json"
        recent_data = {"collected_at": _now().isoformat(), "accounts": []}
        recent.write_text(json.dumps(recent_data))

        loaded = load_recent_snapshots(retention_days=90, max_count=10)
        assert len(loaded) == 1


def test_compute_learned_flexibility_needs_min_snapshots(tmp_path: Path):
    with patch("aiuse.analysis.history.snapshot_dir", return_value=tmp_path):
        snap = Snapshot(collected_at=_now(), accounts=[])
        learned = compute_learned_flexibility(current=snap, retention_days=90, min_snapshots=5)
        assert learned == {}


def test_compute_learned_flexibility_with_data(tmp_path: Path):
    with patch("aiuse.analysis.history.snapshot_dir", return_value=tmp_path):
        now = _now()

        snap1 = {
            "collected_at": (now - timedelta(days=1)).isoformat(),
            "accounts": [
                {
                    "provider": "codex",
                    "account": "test",
                    "windows": [{"label": "weekly", "remaining_percent": 80, "window_minutes": 10080}],
                }
            ],
        }
        snap2 = {
            "collected_at": (now - timedelta(days=2)).isoformat(),
            "accounts": [
                {
                    "provider": "codex",
                    "account": "test",
                    "windows": [{"label": "weekly", "remaining_percent": 95, "window_minutes": 10080}],
                }
            ],
        }
        (tmp_path / "s1.json").write_text(json.dumps(snap1))
        (tmp_path / "s2.json").write_text(json.dumps(snap2))

        current = Snapshot(
            collected_at=now,
            accounts=[
                AccountUsage(
                    source="codexbar",
                    provider="codex",
                    account="test",
                    billing_kind=BillingKind.SUBSCRIPTION_WINDOW,
                    windows=[
                        QuotaWindow(
                            label="weekly",
                            used_percent=55,
                            remaining_percent=45,
                            resets_at=now + timedelta(days=5),
                            window_minutes=10080,
                        )
                    ],
                )
            ],
        )
        learned = compute_learned_flexibility(current=current, retention_days=90, min_snapshots=2)
        assert "codex:-:weekly" in learned
        assert 0.0 <= learned["codex:-:weekly"] <= 1.0

        rates = compute_learned_burn_rates(current=current, retention_days=90, min_snapshots=2)
        assert "codex:-:weekly" in rates
        rate, n = rates["codex:-:weekly"]
        assert n >= 2
        assert rate > 0
        # Flexibility and raw rate move together (higher burn → higher flex).
        assert learned["codex:-:weekly"] == pytest.approx(_burn_rate_to_flexibility(rate * 100.0))


def test_chronic_waste_detection(tmp_path: Path):
    with patch("aiuse.analysis.history.snapshot_dir", return_value=tmp_path):
        now = _now()
        for i in range(1, 8):
            data = {
                "collected_at": (now - timedelta(days=i)).isoformat(),
                "accounts": [
                    {
                        "provider": "claude",
                        "windows": [{"label": "5-hour", "remaining_percent": 80 + i, "window_minutes": 300}],
                    }
                ],
            }
            (tmp_path / f"s{i}.json").write_text(json.dumps(data))

        current = Snapshot(collected_at=now, accounts=[])
        wasted = chronic_waste_summary(current=current, retention_days=90)
        assert len(wasted) >= 1
        assert wasted[0]["avg_remaining_pct"] > 80


@pytest.mark.parametrize(
    "snapshot_kwargs",
    [
        {"provider_selection": {"include": [], "exclude": ["claude"]}},
        {"provider_selection": {"include": ["codex"], "exclude": ["cl*"]}},
        {"disabled_services": {"claude": "shelved"}},
    ],
)
def test_history_of_a_provider_the_run_leaves_out_does_not_resurface(tmp_path: Path, snapshot_kwargs):
    """Chronic-underuse history skips a provider the run did not collect."""
    with patch("aiuse.analysis.history.snapshot_dir", return_value=tmp_path):
        now = _now()
        for i in range(1, 8):
            data = {
                "collected_at": (now - timedelta(days=i)).isoformat(),
                "accounts": [
                    {
                        "provider": "claude",
                        "windows": [{"label": "5-hour", "remaining_percent": 80 + i, "window_minutes": 300}],
                    }
                ],
            }
            (tmp_path / f"s{i}.json").write_text(json.dumps(data))
        full = Snapshot(collected_at=now, accounts=[])
        assert chronic_waste_summary(current=full, retention_days=90)
        narrowed = Snapshot(collected_at=now, accounts=[], **snapshot_kwargs)
        assert chronic_waste_summary(current=narrowed, retention_days=90) == []


def test_short_interval_pair_has_negligible_weight_in_burn_rate(tmp_path: Path):
    with patch("aiuse.analysis.history.snapshot_dir", return_value=tmp_path):
        now = _now()
        # Two day-scale samples: 20% consumed over ~1 day each → moderate rate.
        for i, (ago, rem) in enumerate([(2.0, 80.0), (1.0, 60.0)]):
            data = {
                "collected_at": (now - timedelta(days=ago)).isoformat(),
                "accounts": [
                    {
                        "provider": "codex",
                        "account": "test",
                        "windows": [
                            {
                                "label": "weekly",
                                "remaining_percent": rem,
                                "window_minutes": 10080,
                                "resets_at": (now + timedelta(days=5)).isoformat(),
                            }
                        ],
                    }
                ],
            }
            (tmp_path / f"day{i}.json").write_text(json.dumps(data))

        current = Snapshot(
            collected_at=now,
            accounts=[
                AccountUsage(
                    source="codexbar",
                    provider="codex",
                    account="test",
                    billing_kind=BillingKind.SUBSCRIPTION_WINDOW,
                    windows=[
                        QuotaWindow(
                            label="weekly",
                            remaining_percent=40.0,
                            resets_at=now + timedelta(days=5),
                            window_minutes=10080,
                        )
                    ],
                )
            ],
        )
        baseline = compute_learned_burn_rates(current=current, retention_days=90, min_snapshots=2)
        assert "codex:-:weekly" in baseline

        # Add a 3-minute-apart noisy pair with a huge extrapolated rate if equally weighted.
        noisy = {
            "collected_at": (now - timedelta(minutes=3)).isoformat(),
            "accounts": [
                {
                    "provider": "codex",
                    "account": "test",
                    "windows": [
                        {
                            "label": "weekly",
                            "remaining_percent": 50.0,
                            "window_minutes": 10080,
                            "resets_at": (now + timedelta(days=5)).isoformat(),
                        }
                    ],
                }
            ],
        }
        (tmp_path / "noisy.json").write_text(json.dumps(noisy))
        with_noise = compute_learned_burn_rates(current=current, retention_days=90, min_snapshots=2)
        # Weighted average must stay near baseline (noise weight ~3min << 1 day).
        assert abs(with_noise["codex:-:weekly"][0] - baseline["codex:-:weekly"][0]) < 0.05


def test_chronic_waste_requires_distinct_reset_cycles(tmp_path: Path):
    with patch("aiuse.analysis.history.snapshot_dir", return_value=tmp_path):
        now = _now()
        same_reset = (now + timedelta(days=1)).isoformat()
        for i in range(5):
            data = {
                "collected_at": (now - timedelta(hours=i)).isoformat(),
                "accounts": [
                    {
                        "provider": "claude",
                        "windows": [
                            {
                                "label": "5-hour",
                                "remaining_percent": 95.0,
                                "window_minutes": 300,
                                "resets_at": same_reset,
                            }
                        ],
                    }
                ],
            }
            (tmp_path / f"same{i}.json").write_text(json.dumps(data))
        current = Snapshot(collected_at=now, accounts=[])
        assert chronic_waste_summary(current=current) == []

        # Three distinct cycles → chronic pattern can surface.
        for i, rem in enumerate([90.0, 88.0, 92.0]):
            data = {
                "collected_at": (now - timedelta(days=i + 1)).isoformat(),
                "accounts": [
                    {
                        "provider": "claude",
                        "windows": [
                            {
                                "label": "5-hour",
                                "remaining_percent": rem,
                                "window_minutes": 300,
                                "resets_at": (now + timedelta(days=i + 2)).isoformat(),
                            }
                        ],
                    }
                ],
            }
            (tmp_path / f"cycle{i}.json").write_text(json.dumps(data))
        result = chronic_waste_summary(current=current)
        assert any(r["provider"] == "claude" and r["label"] == "5-hour" for r in result)


def _antigravity_history_snapshot(ts: datetime, resets: datetime) -> dict:
    """A snapshot as OpenUsage writes it: no account, vendor-prefixed labels."""
    return {
        "collected_at": ts.isoformat(),
        "accounts": [
            {
                "source": "openusage_ai",
                "provider": "antigravity",
                "account": None,
                "windows": [
                    {
                        "label": "Antigravity Gemini 5-hour",
                        "remaining_percent": 96.0,
                        "window_minutes": 300,
                        "resets_at": resets.isoformat(),
                    }
                ],
            }
        ],
    }


def _antigravity_live_snapshot(now: datetime, resets: datetime) -> Snapshot:
    """The same subscription as CodexBar reports it: real account, bare labels."""
    return Snapshot(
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
                        resets_at=resets,
                        window_minutes=300,
                    )
                ],
            )
        ],
    )


def test_window_series_key_is_stable_across_collector_label_variants():
    """CodexBar and OpenUsage name the same window differently — one series."""
    from aiuse.analysis.history import window_series_key

    codexbar = window_series_key("antigravity", "Gemini 5-hour", 300)
    openusage = window_series_key("antigravity", "Antigravity Gemini 5-hour", 300)
    assert codexbar == openusage

    # A config-key spelling of the provider is the same series too.
    assert window_series_key("gemini", "Gemini 5-hour", 300) == codexbar

    # Independent pools within one provider stay distinct.
    assert window_series_key("antigravity", "Claude/GPT 5-hour", 300) != codexbar
    # So do different durations.
    assert window_series_key("antigravity", "Gemini weekly", 10080) != codexbar


def test_effective_window_minutes_prefers_declared_then_label():
    """A labelled window resolves a duration; an unnamed one deliberately does not."""
    from aiuse.models import effective_window_minutes

    # Declared always wins, even when the label disagrees.
    assert effective_window_minutes("Gemini weekly", 300) == 300
    # CodexBar's bare slot shape supplies no windowMinutes, only a composed label.
    assert effective_window_minutes("Gemini 5-hour", None) == 300
    assert effective_window_minutes("Claude/GPT weekly", None) == 10080
    assert effective_window_minutes("Cursor monthly", None) == 43200
    # The pre-fix generic fallback names no period, so it stays unresolved rather
    # than being guessed at from a reset distance.
    assert effective_window_minutes("Google AI / Antigravity quota 1 (name not supplied by CodexBar)", None) is None
    assert effective_window_minutes(None, None) is None


def test_bare_slot_shape_joins_the_titled_series_not_a_forked_one(tmp_path: Path):
    """CodexBar's two payload shapes describe one allotment — one series, not two.

    The titled `extraRateWindows` shape carries `windowMinutes`; the bare
    primary/secondary slot shape carries none. Keying on the raw value forked
    them into `antigravity:gemini:5h` and `antigravity:gemini:?`, so every
    bare-shape observation was silently dropped by chronic-waste detection
    (which requires a non-null duration under 360 minutes).
    """
    with patch("aiuse.analysis.history.snapshot_dir", return_value=tmp_path):
        now = _now()
        for i in range(3):
            data = {
                "collected_at": (now - timedelta(hours=6 * i)).isoformat(),
                "accounts": [
                    {
                        "source": "codexbar",
                        "provider": "antigravity",
                        "account": "user@example.com",
                        "windows": [
                            {
                                "label": "Gemini 5-hour",
                                "remaining_percent": 95.0,
                                # The bare slot shape: no windowMinutes at all.
                                "window_minutes": None,
                                "resets_at": (now - timedelta(hours=6 * i) + timedelta(hours=4)).isoformat(),
                            }
                        ],
                    }
                ],
            }
            (tmp_path / f"bare{i}.json").write_text(json.dumps(data), encoding="utf-8")

        rows = chronic_waste_summary(
            current=_antigravity_live_snapshot(now, now + timedelta(hours=4)),
            retention_days=90,
        )

        assert len(rows) == 1
        # The same key the titled shape produces — not `antigravity:gemini:?`.
        assert rows[0]["window_key"] == "antigravity:gemini:5h"
        assert rows[0]["sample_count"] == 3


def test_chronic_waste_reports_live_account_and_label(tmp_path: Path):
    """A history row written by an anonymous collector adopts the live identity."""
    with patch("aiuse.analysis.history.snapshot_dir", return_value=tmp_path):
        now = _now()
        live_resets = now + timedelta(hours=4)
        for i in range(3):
            payload = _antigravity_history_snapshot(
                now - timedelta(hours=6 * (i + 1)),
                now - timedelta(hours=6 * i),
            )
            (tmp_path / f"h{i}.json").write_text(json.dumps(payload), encoding="utf-8")

        current = _antigravity_live_snapshot(now, live_resets)
        rows = chronic_waste_summary(current=current, retention_days=90)

        assert len(rows) == 1
        row = rows[0]
        # Canonical provider id — never the `[plans]` config key, which would
        # render as a second display name for the same vendor.
        assert row["provider"] == "antigravity"
        assert row["account"] == "user@example.com"
        assert row["label"] == "Gemini 5-hour"
        assert row["window_key"] == "antigravity:gemini:5h"
        assert row["sample_count"] == 3


def test_chronic_waste_merges_both_collectors_into_one_series(tmp_path: Path):
    """Two collectors describing one subscription must not fork into two rows."""
    with patch("aiuse.analysis.history.snapshot_dir", return_value=tmp_path):
        now = _now()
        # Alternating sources, each with its own labelling and account.
        for i in range(4):
            resets = now - timedelta(hours=6 * i)
            if i % 2:
                payload = _antigravity_history_snapshot(now - timedelta(hours=6 * (i + 1)), resets)
            else:
                payload = {
                    "collected_at": (now - timedelta(hours=6 * (i + 1))).isoformat(),
                    "accounts": [
                        {
                            "source": "codexbar",
                            "provider": "antigravity",
                            "account": "user@example.com",
                            "windows": [
                                {
                                    "label": "Gemini 5-hour",
                                    "remaining_percent": 94.0,
                                    "window_minutes": 300,
                                    "resets_at": resets.isoformat(),
                                }
                            ],
                        }
                    ],
                }
            (tmp_path / f"m{i}.json").write_text(json.dumps(payload), encoding="utf-8")

        current = _antigravity_live_snapshot(now, now + timedelta(hours=4))
        rows = chronic_waste_summary(current=current, retention_days=90)
        assert len(rows) == 1
        assert rows[0]["sample_count"] == 4


def test_format_learned_burn_rate_label():
    from aiuse.analysis.history import format_learned_burn_rate_label

    assert format_learned_burn_rate_label("cursor:cursor_auto:monthly") == "cursor auto (monthly)"
    assert format_learned_burn_rate_label("cursor:cursor_total:monthly") == "cursor total (monthly)"
    assert format_learned_burn_rate_label("codex:-:weekly") == "openai (weekly)"


def test_history_section_cursor_learned_burn_rate_labels(tmp_path: Path):
    now = _now()
    reset = now + timedelta(days=10)

    def snap(rem_total: float, rem_auto: float, collected_at: datetime) -> dict:
        return {
            "collected_at": collected_at.isoformat(),
            "accounts": [
                {
                    "provider": "cursor",
                    "account": "u@example.com",
                    "windows": [
                        {
                            "label": "total",
                            "window_id": "primary",
                            "remaining_percent": rem_total,
                            "window_minutes": 44640,
                            "resets_at": reset.isoformat(),
                        },
                        {
                            "label": "auto",
                            "window_id": "secondary",
                            "remaining_percent": rem_auto,
                            "window_minutes": 44640,
                            "resets_at": reset.isoformat(),
                        },
                    ],
                }
            ],
        }

    (tmp_path / "a.json").write_text(json.dumps(snap(80.0, 70.0, now - timedelta(days=1))))
    (tmp_path / "b.json").write_text(json.dumps(snap(60.0, 50.0, now - timedelta(days=2))))

    current = Snapshot(
        collected_at=now,
        accounts=[
            AccountUsage(
                source="codexbar",
                provider="cursor",
                account="u@example.com",
                billing_kind=BillingKind.SUBSCRIPTION_WINDOW,
                windows=[
                    QuotaWindow(
                        label="total",
                        window_id="primary",
                        remaining_percent=40.0,
                        resets_at=reset,
                        window_minutes=44640,
                    ),
                    QuotaWindow(
                        label="auto",
                        window_id="secondary",
                        remaining_percent=20.0,
                        resets_at=reset,
                        window_minutes=44640,
                    ),
                ],
            )
        ],
    )
    with patch("aiuse.analysis.history.snapshot_dir", return_value=tmp_path):
        lines = history_section_lines(
            current,
            analysis_cfg={"learn_from_history": True, "snapshot_retention_days": 90},
        )
    joined = "\n".join(lines)
    assert "Learned burn rates" in joined
    assert "cursor auto (monthly)" in joined
    assert "cursor cursor_auto:monthly" not in joined


def test_learned_burn_rates_key_on_canonical_provider(tmp_path: Path):
    """merge_learned_flexibility must find the rate the store wrote."""
    with patch("aiuse.analysis.history.snapshot_dir", return_value=tmp_path):
        now = _now()
        resets = now + timedelta(days=3)
        for i, rem in enumerate((90.0, 70.0)):
            payload = {
                "collected_at": (now - timedelta(days=2 - i)).isoformat(),
                "accounts": [
                    {
                        "source": "codexbar",
                        "provider": "antigravity",
                        "account": "user@example.com",
                        "windows": [
                            {
                                "label": "Gemini weekly",
                                "remaining_percent": rem,
                                "window_minutes": 10080,
                                "resets_at": resets.isoformat(),
                            }
                        ],
                    }
                ],
            }
            (tmp_path / f"b{i}.json").write_text(json.dumps(payload), encoding="utf-8")

        current = Snapshot(
            collected_at=now,
            accounts=[
                AccountUsage(
                    source="codexbar",
                    provider="antigravity",
                    account="user@example.com",
                    billing_kind=BillingKind.SUBSCRIPTION_WINDOW,
                    windows=[
                        QuotaWindow(
                            label="Gemini weekly",
                            remaining_percent=50.0,
                            resets_at=resets,
                            window_minutes=10080,
                        )
                    ],
                )
            ],
        )
        rates = compute_learned_burn_rates(current=current, retention_days=90, min_snapshots=2)
        assert "antigravity:gemini:weekly" in rates

        learned = compute_learned_flexibility(current=current, retention_days=90, min_snapshots=2)
        # The series key used by callers must hit the stored key.
        assert merge_learned_flexibility(0.5, "antigravity:gemini:weekly", learned) != 0.5


def test_history_matches_snapshot_rows_with_null_account(tmp_path: Path):
    """`"account": null` must not be read back as the literal string "none"."""
    from aiuse.analysis.history import _find_current_remaining

    snapshot = Snapshot(
        collected_at=_now(),
        accounts=[
            AccountUsage(
                source="tokscale",
                provider="copilot",
                account=None,
                billing_kind=BillingKind.SUBSCRIPTION_WINDOW,
                windows=[
                    QuotaWindow(
                        label="GitHub Copilot premium requests",
                        remaining_percent=42.0,
                        window_minutes=43200,
                    )
                ],
            )
        ],
    )
    prev_account = {"provider": "copilot", "account": None}
    prev_window = {"label": "GitHub Copilot premium requests"}
    assert _find_current_remaining(snapshot, prev_account, prev_window, match_resets=False) == 42.0


def test_chronic_waste_keeps_two_accounts_of_one_provider_apart(tmp_path: Path):
    """Two Claude subscriptions are two series, not one averaged together."""
    with patch("aiuse.analysis.history.snapshot_dir", return_value=tmp_path):
        now = _now()
        for i in range(3):
            resets = now - timedelta(hours=6 * i)
            payload = {
                "collected_at": (now - timedelta(hours=6 * (i + 1))).isoformat(),
                "accounts": [
                    {
                        "source": "cswap",
                        "provider": "claude",
                        "account": who,
                        "windows": [
                            {
                                "label": "Claude Code 5-hour",
                                "remaining_percent": rem,
                                "window_minutes": 300,
                                "resets_at": resets.isoformat(),
                            }
                        ],
                    }
                    for who, rem in (("a@example.com", 90.0), ("b@example.com", 50.0))
                ],
            }
            (tmp_path / f"two{i}.json").write_text(json.dumps(payload), encoding="utf-8")

        current = Snapshot(
            collected_at=now,
            accounts=[
                AccountUsage(
                    source="cswap",
                    provider="claude",
                    account=who,
                    billing_kind=BillingKind.SUBSCRIPTION_WINDOW,
                    windows=[
                        QuotaWindow(
                            label="Claude Code 5-hour",
                            remaining_percent=80.0,
                            resets_at=now + timedelta(hours=2),
                            window_minutes=300,
                        )
                    ],
                )
                for who in ("a@example.com", "b@example.com")
            ],
        )
        rows = chronic_waste_summary(current=current, retention_days=90)
        by_account = {row["account"]: row for row in rows}
        assert set(by_account) == {"a@example.com", "b@example.com"}
        assert by_account["a@example.com"]["avg_remaining_pct"] == 90.0
        assert by_account["b@example.com"]["avg_remaining_pct"] == 50.0


def test_anonymous_history_row_does_not_borrow_a_sibling_account(tmp_path: Path):
    """With two live accounts, an account-less history row stays anonymous."""
    from aiuse.analysis.history import live_window_index, resolve_live_window, window_series_key

    now = _now()
    snapshot = Snapshot(
        collected_at=now,
        accounts=[
            AccountUsage(
                source="cswap",
                provider="claude",
                account=who,
                billing_kind=BillingKind.SUBSCRIPTION_WINDOW,
                windows=[
                    QuotaWindow(
                        label="Claude Code 5-hour",
                        remaining_percent=80.0,
                        resets_at=now + timedelta(hours=2),
                        window_minutes=300,
                    )
                ],
            )
            for who in ("a@example.com", "b@example.com")
        ],
    )
    index = live_window_index(snapshot)
    key = window_series_key("claude", "Claude Code 5-hour", 300)
    assert len(index[key]) == 2
    # Ambiguous → no identity adopted.
    assert resolve_live_window(index, key, None) is None
    # Named → exactly that account.
    assert resolve_live_window(index, key, "b@example.com")["account"] == "b@example.com"


def _codex_snapshot(account: str | None) -> Snapshot:
    now = _now()
    return Snapshot(
        collected_at=now,
        accounts=[
            AccountUsage(
                source="codexbar",
                provider="codex",
                account=account,
                billing_kind=BillingKind.SUBSCRIPTION_WINDOW,
                windows=[
                    QuotaWindow(
                        label="Codex 5-hour quota (1)",
                        remaining_percent=0.0,
                        resets_at=now + timedelta(hours=1),
                        window_minutes=300,
                    )
                ],
            )
        ],
    )


def test_named_history_row_follows_account_that_went_anonymous():
    """Codex shape: history said gmail, the live row now reports no account."""
    from aiuse.analysis.history import live_window_index, resolve_live_window, window_series_key

    index = live_window_index(_codex_snapshot(None))
    key = window_series_key("codex", "Codex 5-hour quota (1)", 300)
    found = resolve_live_window(index, key, "djbclark@gmail.com")
    assert found is not None
    assert found["remaining_percent"] == 0.0


def test_anonymous_history_row_follows_account_that_became_named():
    """Reverse of the Codex shape: history had no account, live names one."""
    from aiuse.analysis.history import live_window_index, resolve_live_window, window_series_key

    index = live_window_index(_codex_snapshot("djbclark@gmail.com"))
    key = window_series_key("codex", "Codex 5-hour quota (1)", 300)
    found = resolve_live_window(index, key, None)
    assert found is not None
    assert found["account"] == "djbclark@gmail.com"


def test_named_history_row_does_not_follow_a_different_named_account():
    """A switch to another named account is not drift; it stays unresolved."""
    from aiuse.analysis.history import live_window_index, resolve_live_window, window_series_key

    index = live_window_index(_codex_snapshot("other@example.com"))
    key = window_series_key("codex", "Codex 5-hour quota (1)", 300)
    assert resolve_live_window(index, key, "djbclark@gmail.com") is None


def test_sliding_reset_counts_one_cycle_not_one_per_collection(tmp_path: Path):
    """Most providers recompute the reset on every poll — that is not a new cycle.

    Regression: `by_reset` keyed the raw `resets_at` string, so seven snapshots
    ~90s apart produced seven distinct keys and the report claimed "over 7
    cycles" for a 5-hour window. Seven cycles would take 35 hours.
    """
    with patch("aiuse.analysis.history.snapshot_dir", return_value=tmp_path):
        now = _now()
        for i in range(8):
            collected = now - timedelta(minutes=90 * i / 60.0)
            data = {
                "collected_at": collected.isoformat(),
                "accounts": [
                    {
                        "provider": "claude",
                        "account": "u@x.com",
                        "windows": [
                            {
                                "label": "Claude Code 5-hour",
                                "remaining_percent": 90.0,
                                "window_minutes": 300,
                                # Sliding: recomputed relative to each poll.
                                "resets_at": (collected + timedelta(hours=4)).isoformat(),
                            }
                        ],
                    }
                ],
            }
            (tmp_path / f"s{i}.json").write_text(json.dumps(data), encoding="utf-8")

        current = Snapshot(collected_at=now, accounts=[])
        wasted = chronic_waste_summary(current=current, retention_days=90)
        # All eight observations sit inside a single 5-hour cycle, so there are
        # not >=2 cycles to call anything "chronic".
        assert wasted == []


def test_genuine_reset_cycles_are_still_counted(tmp_path: Path):
    """A fixed reset that really does advance a window at a time still counts."""
    with patch("aiuse.analysis.history.snapshot_dir", return_value=tmp_path):
        now = _now()
        for i in range(3):
            collected = now - timedelta(hours=5 * i)
            data = {
                "collected_at": collected.isoformat(),
                "accounts": [
                    {
                        "provider": "claude",
                        "account": "u@x.com",
                        "windows": [
                            {
                                "label": "Claude Code 5-hour",
                                "remaining_percent": 95.0,
                                "window_minutes": 300,
                                # Fixed schedule: a full window between resets.
                                "resets_at": (now + timedelta(hours=1) - timedelta(hours=5 * i)).isoformat(),
                            }
                        ],
                    }
                ],
            }
            (tmp_path / f"s{i}.json").write_text(json.dumps(data), encoding="utf-8")

        current = Snapshot(collected_at=now, accounts=[])
        wasted = chronic_waste_summary(current=current, retention_days=90)
        assert len(wasted) == 1
        assert wasted[0]["sample_count"] == 3


def test_reset_cycle_grouping_thresholds():
    from aiuse.analysis.history import _group_into_reset_cycles

    def dated(*iso: str):
        return {stamp: (100.0, None) for stamp in iso}

    # A sliding 5h reset drifting a few minutes per poll is one cycle.
    sliding = dated(*[f"2026-08-14T15:{25 + i}:00+00:00" for i in range(8)])
    assert len(_group_into_reset_cycles(sliding, 300)) == 1

    # Resets a full window apart are distinct cycles.
    fixed_5h = dated(
        "2026-08-14T05:00:00+00:00",
        "2026-08-14T10:00:00+00:00",
        "2026-08-14T15:00:00+00:00",
    )
    assert len(_group_into_reset_cycles(fixed_5h, 300)) == 3

    weekly = dated(
        "2026-08-07T09:00:00+00:00",
        "2026-08-14T09:00:00+00:00",
        "2026-08-21T09:00:00+00:00",
    )
    assert len(_group_into_reset_cycles(weekly, 10080)) == 3
    # The same three timestamps are one cycle for a monthly window.
    assert len(_group_into_reset_cycles(weekly, 43800)) == 1


def test_reset_cycles_fall_back_to_collection_time_without_a_reset():
    """No resets_at at all: separate cycles by when we saw them."""
    from aiuse.analysis.history import _group_into_reset_cycles

    base = datetime(2026, 8, 14, 12, 0, tzinfo=timezone.utc)
    daily = {f"unknown:{i}": (80.0, base - timedelta(days=i)) for i in range(4)}
    assert len(_group_into_reset_cycles(daily, 300)) == 4

    minutes_apart = {f"unknown:{i}": (80.0, base - timedelta(minutes=i)) for i in range(4)}
    assert len(_group_into_reset_cycles(minutes_apart, 300)) == 1


def test_chronic_waste_uses_a_time_window_not_a_file_count(tmp_path: Path):
    """The old `history[:7]` slice meant "last 9 minutes" at a 90s cadence."""
    with patch("aiuse.analysis.history.snapshot_dir", return_value=tmp_path):
        now = _now()
        # 12 snapshots, one per day: all but the oldest few are inside 7 days.
        for i in range(12):
            collected = now - timedelta(days=i)
            data = {
                "collected_at": collected.isoformat(),
                "accounts": [
                    {
                        "provider": "claude",
                        "account": "u@x.com",
                        "windows": [
                            {
                                "label": "Claude Code 5-hour",
                                "remaining_percent": 90.0,
                                "window_minutes": 300,
                                "resets_at": (collected + timedelta(hours=1)).isoformat(),
                            }
                        ],
                    }
                ],
            }
            (tmp_path / f"s{i:02d}.json").write_text(json.dumps(data), encoding="utf-8")

        current = Snapshot(collected_at=now, accounts=[])
        wasted = chronic_waste_summary(current=current, retention_days=90)
        assert len(wasted) == 1
        # 7-day lookback over daily snapshots: 8 cycles (day 0 through day 7),
        # not the 7 files the old slice happened to take.
        assert wasted[0]["sample_count"] == 8


def _write_ts_snapshot(directory: Path, collected_at: datetime, accounts: list[dict]) -> None:
    name = collected_at.astimezone(timezone.utc).strftime("%Y-%m-%dT%H%M%S.%fZ") + ".json"
    payload = {"collected_at": collected_at.astimezone(timezone.utc).isoformat(), "accounts": accounts}
    (directory / name).write_text(json.dumps(payload), encoding="utf-8")


def test_dense_sampling_burst_does_not_starve_multiday_history(tmp_path: Path):
    """35 ten-minute snapshots in a 5-hour burst must not crowd out multi-day history (aiuse-76z)."""
    from aiuse.analysis.pace import classify_pace, compute_pace

    with patch("aiuse.analysis.history.snapshot_dir", return_value=tmp_path):
        now = _now()
        resets = now + timedelta(days=1.7)

        def row(rem: float) -> list[dict]:
            return [
                {
                    "provider": "antigravity",
                    "account": None,
                    "windows": [
                        {
                            "label": "Gemini weekly",
                            "window_id": "antigravity-quota-summary-gemini-weekly",
                            "remaining_percent": rem,
                            "window_minutes": 10080,
                            "resets_at": resets.isoformat(),
                        }
                    ],
                }
            ]

        # Five earlier days of steady light usage: 100% -> 71% over ~5 days (~5.8%/day).
        for day_ago, rem in [(5.0, 100.0), (4.0, 94.0), (3.0, 88.0), (2.0, 82.0), (1.0, 76.0)]:
            _write_ts_snapshot(tmp_path, now - timedelta(days=day_ago), row(rem))

        # Recent 3.5-hour burst sampled every 10 minutes (22 files) + 13 flat files = 35 files > 30 cap.
        for mins_ago in range(350, 210, -10):
            _write_ts_snapshot(tmp_path, now - timedelta(minutes=mins_ago), row(71.4))
        for step, mins_ago in enumerate(range(210, 0, -10), start=1):
            rem = 71.4 - (13.4 * step / 21.0)
            _write_ts_snapshot(tmp_path, now - timedelta(minutes=mins_ago), row(rem))

        window = QuotaWindow(
            label="Gemini weekly",
            window_id="antigravity-quota-summary-gemini-weekly",
            used_percent=42.0,
            remaining_percent=58.0,
            resets_at=resets,
            window_minutes=10080,
        )
        current = Snapshot(
            collected_at=now,
            accounts=[
                AccountUsage(
                    source="codexbar",
                    provider="antigravity",
                    account=None,
                    billing_kind=BillingKind.SUBSCRIPTION_WINDOW,
                    windows=[window],
                )
            ],
        )

        rates = compute_learned_burn_rates(current=current, retention_days=90, min_snapshots=2)
        assert "antigravity:gemini:weekly" in rates
        rate, n = rates["antigravity:gemini:weekly"]
        # True 5-day average is ~8.4%/day (slightly higher with recency decay), never ~77%/day.
        assert 0.05 < rate < 0.15
        # Effective samples reflect ~5 observed days, not 30+ correlated 10-minute files.
        assert 4 <= n <= 7

        pace = compute_pace(window, now=now, learned_rate_per_day=rate, learned_sample_count=n)
        assert pace is not None
        assert pace.projected_waste_fraction is not None
        assert pace.projected_waste_fraction >= 0.30
        verdict = classify_pace(
            pace,
            resets_at=resets,
            waste_alert_fraction=0.30,
            min_elapsed_fraction=0.15,
            conserve_min_lead_hours=4.0,
            has_learned_rate=True,
        )
        assert verdict == "burn"


def test_short_burst_without_multiday_span_does_not_fabricate_weekly_rate(tmp_path: Path):
    """5 hours of 10-minute snapshots alone must not fabricate a weekly daily burn rate."""
    with patch("aiuse.analysis.history.snapshot_dir", return_value=tmp_path):
        now = _now()
        resets = now + timedelta(days=2)
        for i in range(1, 31):
            rem = 58.0 + (i * 0.4)
            _write_ts_snapshot(
                tmp_path,
                now - timedelta(minutes=10 * i),
                [
                    {
                        "provider": "antigravity",
                        "account": None,
                        "windows": [
                            {
                                "label": "Gemini weekly",
                                "remaining_percent": rem,
                                "window_minutes": 10080,
                                "resets_at": resets.isoformat(),
                            }
                        ],
                    }
                ],
            )
        current = Snapshot(
            collected_at=now,
            accounts=[
                AccountUsage(
                    source="codexbar",
                    provider="antigravity",
                    account=None,
                    billing_kind=BillingKind.SUBSCRIPTION_WINDOW,
                    windows=[
                        QuotaWindow(
                            label="Gemini weekly",
                            remaining_percent=58.0,
                            resets_at=resets,
                            window_minutes=10080,
                        )
                    ],
                )
            ],
        )
        rates = compute_learned_burn_rates(current=current, retention_days=90, min_snapshots=2)
        assert "antigravity:gemini:weekly" not in rates


def test_zero_burn_idle_intervals_dilute_active_bursts(tmp_path: Path):
    """Idle intervals with remaining > 0 must count toward the denominator, not be skipped."""
    with patch("aiuse.analysis.history.snapshot_dir", return_value=tmp_path):
        now = _now()
        resets = now + timedelta(days=2)
        # Idle at 80% for 3 days, then 20% burned on the final day -> ~5%/day average (not 20%/day).
        for ago, rem in [(4.0, 80.0), (3.0, 80.0), (2.0, 80.0), (1.0, 80.0)]:
            _write_ts_snapshot(
                tmp_path,
                now - timedelta(days=ago),
                [
                    {
                        "provider": "codex",
                        "account": "u@example.com",
                        "windows": [
                            {
                                "label": "weekly",
                                "remaining_percent": rem,
                                "window_minutes": 10080,
                                "resets_at": resets.isoformat(),
                            }
                        ],
                    }
                ],
            )
        current = Snapshot(
            collected_at=now,
            accounts=[
                AccountUsage(
                    source="codexbar",
                    provider="codex",
                    account="u@example.com",
                    billing_kind=BillingKind.SUBSCRIPTION_WINDOW,
                    windows=[
                        QuotaWindow(
                            label="weekly",
                            remaining_percent=60.0,
                            resets_at=resets,
                            window_minutes=10080,
                        )
                    ],
                )
            ],
        )
        rates = compute_learned_burn_rates(current=current, retention_days=90, min_snapshots=2)
        rate, n = rates["codex:-:weekly"]
        assert 0.04 <= rate <= 0.08
        assert n == 4


def test_censored_empty_intervals_excluded_from_burn_rate(tmp_path: Path):
    """Days spent already at 0% remaining are right-censored and must not dilute burn rate."""
    with patch("aiuse.analysis.history.snapshot_dir", return_value=tmp_path):
        now = _now()
        resets = now + timedelta(days=1)
        # Burned 100% -> 0% over 2 days (50%/day), then sat exhausted at 0% for 2 more days.
        for ago, rem in [(4.0, 100.0), (3.0, 50.0), (2.0, 0.0), (1.0, 0.0)]:
            _write_ts_snapshot(
                tmp_path,
                now - timedelta(days=ago),
                [
                    {
                        "provider": "claude",
                        "account": "u@example.com",
                        "windows": [
                            {
                                "label": "Claude Code weekly",
                                "remaining_percent": rem,
                                "window_minutes": 10080,
                                "resets_at": resets.isoformat(),
                            }
                        ],
                    }
                ],
            )
        current = Snapshot(
            collected_at=now,
            accounts=[
                AccountUsage(
                    source="cswap",
                    provider="claude",
                    account="u@example.com",
                    billing_kind=BillingKind.SUBSCRIPTION_WINDOW,
                    windows=[
                        QuotaWindow(
                            label="Claude Code weekly",
                            remaining_percent=0.0,
                            resets_at=resets,
                            window_minutes=10080,
                        )
                    ],
                )
            ],
        )
        rates = compute_learned_burn_rates(current=current, retention_days=90, min_snapshots=2)
        rate, n = rates["claude:-:weekly"]
        assert rate == pytest.approx(0.50, abs=0.02)
        assert n == 2


def test_reset_boundary_does_not_invent_phantom_burn(tmp_path: Path):
    """Unspent quota expiring at a reset must not be counted as burned right before reset."""
    with patch("aiuse.analysis.history.snapshot_dir", return_value=tmp_path):
        now = _now()
        prev_reset = now - timedelta(days=2) + timedelta(hours=1)
        curr_reset = now + timedelta(days=5)
        # Previous cycle burned ~5%/day and expired with 75% unused 1h before reset.
        # New cycle also burns 5%/day (95% -> 90%).
        points = [
            (3.0, 80.0, prev_reset),
            (2.0, 75.0, prev_reset),
            (1.0, 95.0, curr_reset),
        ]
        for ago, rem, r_at in points:
            _write_ts_snapshot(
                tmp_path,
                now - timedelta(days=ago),
                [
                    {
                        "provider": "codex",
                        "account": "u@example.com",
                        "windows": [
                            {
                                "label": "weekly",
                                "remaining_percent": rem,
                                "window_minutes": 10080,
                                "resets_at": r_at.isoformat(),
                            }
                        ],
                    }
                ],
            )
        current = Snapshot(
            collected_at=now,
            accounts=[
                AccountUsage(
                    source="codexbar",
                    provider="codex",
                    account="u@example.com",
                    billing_kind=BillingKind.SUBSCRIPTION_WINDOW,
                    windows=[
                        QuotaWindow(
                            label="weekly",
                            remaining_percent=90.0,
                            resets_at=curr_reset,
                            window_minutes=10080,
                        )
                    ],
                )
            ],
        )
        rates = compute_learned_burn_rates(current=current, retention_days=90, min_snapshots=2)
        rate, n = rates["codex:-:weekly"]
        assert rate == pytest.approx(0.05, abs=0.01)
        assert n == 2


def test_learned_burn_rates_excludes_switched_account_history(tmp_path: Path):
    """Historical readings for a retired named account must not bleed into a newly active account."""
    with patch("aiuse.analysis.history.snapshot_dir", return_value=tmp_path):
        now = _now()
        resets = now + timedelta(days=4)
        for ago, rem in [(3.0, 90.0), (2.0, 60.0), (1.0, 30.0)]:
            _write_ts_snapshot(
                tmp_path,
                now - timedelta(days=ago),
                [
                    {
                        "provider": "codex",
                        "account": "old@example.com",
                        "windows": [
                            {
                                "label": "weekly",
                                "remaining_percent": rem,
                                "window_minutes": 10080,
                                "resets_at": resets.isoformat(),
                            }
                        ],
                    }
                ],
            )
        current = Snapshot(
            collected_at=now,
            accounts=[
                AccountUsage(
                    source="codexbar",
                    provider="codex",
                    account="new@example.com",
                    billing_kind=BillingKind.SUBSCRIPTION_WINDOW,
                    windows=[
                        QuotaWindow(
                            label="weekly",
                            remaining_percent=95.0,
                            resets_at=resets,
                            window_minutes=10080,
                        )
                    ],
                )
            ],
        )
        rates = compute_learned_burn_rates(current=current, retention_days=90, min_snapshots=2)
        assert "codex:-:weekly" not in rates

        # Anonymous history (e.g. provider-scoped OpenUsage) still joins an unambiguous sole live account.
        for ago, rem in [(2.0, 90.0), (1.0, 80.0)]:
            _write_ts_snapshot(
                tmp_path,
                now - timedelta(days=ago) + timedelta(minutes=5),
                [
                    {
                        "provider": "codex",
                        "account": None,
                        "windows": [
                            {
                                "label": "weekly",
                                "remaining_percent": rem,
                                "window_minutes": 10080,
                                "resets_at": resets.isoformat(),
                            }
                        ],
                    }
                ],
            )
        current_after = Snapshot(
            collected_at=now,
            accounts=[
                AccountUsage(
                    source="codexbar",
                    provider="codex",
                    account="new@example.com",
                    billing_kind=BillingKind.SUBSCRIPTION_WINDOW,
                    windows=[
                        QuotaWindow(
                            label="weekly",
                            remaining_percent=70.0,
                            resets_at=resets,
                            window_minutes=10080,
                        )
                    ],
                )
            ],
        )
        rates_anon = compute_learned_burn_rates(current=current_after, retention_days=90, min_snapshots=2)
        assert "codex:-:weekly" in rates_anon
        rate, n = rates_anon["codex:-:weekly"]
        assert rate == pytest.approx(0.10, abs=0.01)
        assert n == 2
