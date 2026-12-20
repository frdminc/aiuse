"""Self-describing semantics (schema 1.2) — the 2026-10-03 misread-proofing.

Golden fixtures mirror the three real failure modes:
1. codex 5-hour 100% used + weekly 35% used read as "100% free" / usable.
2. agy Claude/GPT exhausted while its Gemini pool still had headroom.
3. null/null windows read as ok instead of unknown.
"""

from __future__ import annotations

import json
from datetime import timedelta

from aiuse.models import (
    AccountUsage,
    BillingKind,
    QuotaWindow,
    Snapshot,
    utcnow,
)


def _codex_fixture() -> dict:
    now = utcnow()
    return {
        "collected_at": now.isoformat(),
        "accounts": [
            {
                "provider": "codex",
                "account": "djbclark@gmail.com",
                "source": "codexbar",
                "billing_kind": "subscription_window",
                "cli_binary": "codex",
                "windows": [
                    {
                        "label": "Codex 5-hour quota (1)",
                        "used_percent": 100.0,
                        "remaining_percent": 0.0,
                        "resets_at": (now + timedelta(hours=3, minutes=42)).isoformat(),
                        "window_minutes": 300,
                    },
                    {
                        "label": "Codex weekly quota (2)",
                        "used_percent": 35.0,
                        "remaining_percent": 65.0,
                        "resets_at": (now + timedelta(days=4)).isoformat(),
                        "window_minutes": 10080,
                    },
                ],
            }
        ],
    }


def _antigravity_fixture() -> dict:
    now = utcnow()
    return {
        "collected_at": now.isoformat(),
        "accounts": [
            {
                "provider": "antigravity",
                "account": None,
                "source": "codexbar",
                "billing_kind": "subscription_window",
                "cli_binary": "agy",
                "windows": [
                    {
                        "label": "Gemini 5-hour",
                        "used_percent": 25.0,
                        "remaining_percent": 75.0,
                        "resets_at": (now + timedelta(minutes=30)).isoformat(),
                        "window_minutes": 300,
                    },
                    {
                        "label": "Gemini weekly",
                        "used_percent": 28.5,
                        "remaining_percent": 71.5,
                        "resets_at": (now + timedelta(days=3)).isoformat(),
                        "window_minutes": 10080,
                    },
                    {
                        "label": "Claude/GPT 5-hour",
                        "used_percent": 100.0,
                        "remaining_percent": 0.0,
                        "resets_at": (now + timedelta(hours=2)).isoformat(),
                        "window_minutes": 300,
                    },
                    {
                        "label": "Claude/GPT weekly",
                        "used_percent": 51.1,
                        "remaining_percent": 48.9,
                        "resets_at": (now + timedelta(days=6)).isoformat(),
                        "window_minutes": 10080,
                    },
                ],
            }
        ],
    }


def _snapshot_from_fixture(fix: dict) -> Snapshot:
    accounts = []
    for a in fix["accounts"]:
        windows = [
            QuotaWindow(
                label=w["label"],
                used_percent=w.get("used_percent"),
                remaining_percent=w.get("remaining_percent"),
                resets_at=None,
                window_minutes=w.get("window_minutes"),
            )
            for w in a["windows"]
        ]
        accounts.append(
            AccountUsage(
                source=a["source"],
                provider=a["provider"],
                account=a.get("account"),
                billing_kind=BillingKind.SUBSCRIPTION_WINDOW,
                windows=windows,
            )
        )
    return Snapshot(collected_at=utcnow(), accounts=accounts)


# ── window state ────────────────────────────────────────────────────────────


def test_window_state_thresholds():
    from aiuse.analysis.selfdescribe import window_state

    assert window_state({"used_percent": 100.0, "remaining_percent": 0.0}) == "exhausted"
    assert window_state({"used_percent": 99.5, "remaining_percent": 0.5}) == "exhausted"
    assert window_state({"used_percent": 90.0, "remaining_percent": 10.0}) == "tight"
    assert window_state({"used_percent": 85.0, "remaining_percent": 15.0}) == "ok"  # <15 is tight, 15 is ok
    assert window_state({"used_percent": None, "remaining_percent": None}) == "unknown"
    # one-sided: derive from whichever number exists
    assert window_state({"used_percent": 100.0, "remaining_percent": None}) == "exhausted"
    assert window_state({"used_percent": None, "remaining_percent": 40.0}) == "ok"


def test_null_windows_are_unknown_never_ok():
    from aiuse.analysis.selfdescribe import enrich_snapshot

    snap = enrich_snapshot(
        {
            "collected_at": utcnow().isoformat(),
            "accounts": [
                {
                    "provider": "qwencloud",
                    "source": "qwencloud",
                    "windows": [{"label": "Qwen monthly", "used_percent": None, "remaining_percent": None}],
                }
            ],
        }
    )
    window = snap["accounts"][0]["windows"][0]
    assert window["state"] == "unknown"
    assert window["headroom_percent"] is None
    assert snap["accounts"][0]["usable_now"] is False  # no evidence of headroom
    assert "UNKNOWN (no data)" in snap["summary_lines"][0]


# ── golden: codex-shaped (failure mode 1 and 3) ─────────────────────────────


def test_codex_fixture_golden():
    from aiuse.analysis.selfdescribe import enrich_snapshot

    snap = enrich_snapshot(_codex_fixture())
    account = snap["accounts"][0]
    assert account["usable_now"] is False
    assert account["binding_window"] == "Codex 5-hour quota (1)"
    assert account["available_at"] is not None
    line = snap["summary_lines"][0]
    assert line.startswith("codex default:")
    assert "EXHAUSTED (100% used / 0% left" in line
    assert "35% used / 65% left" in line
    assert line.rstrip().endswith("NOT usable now")
    # semantics ships inside the snapshot itself
    assert snap["semantics"]["used_percent"].startswith("share CONSUMED")


def test_near_empty_window_is_not_usable_and_reports_its_reset():
    """2026-11-21: OpenCode Go weekly read 2% left and "usable"; the next run hit the wall.

    Under 5% left the window stays `tight` but the pool is not usable_now, and
    that window's reset is when it becomes available again. 5% and above is
    still usable.
    """
    from aiuse.analysis.selfdescribe import enrich_snapshot, window_depleted

    fixture = _codex_fixture()
    weekly_reset = fixture["accounts"][0]["windows"][1]["resets_at"]
    fixture["accounts"][0]["windows"][0].update(used_percent=10.0, remaining_percent=90.0)
    fixture["accounts"][0]["windows"][1].update(used_percent=98.0, remaining_percent=2.0)
    account = enrich_snapshot(fixture)["accounts"][0]
    states = {w["label"]: w["state"] for w in account["windows"]}
    assert states["Codex weekly quota (2)"] == "tight"
    assert account["usable_now"] is False
    assert account["binding_window"] == "Codex weekly quota (2)"
    assert account["available_at"] == weekly_reset

    fixture["accounts"][0]["windows"][1].update(used_percent=95.0, remaining_percent=5.0)
    assert enrich_snapshot(fixture)["accounts"][0]["usable_now"] is True

    assert window_depleted({"remaining_percent": 4.9}) is True
    assert window_depleted({"remaining_percent": 5.0}) is False
    assert window_depleted({"remaining_percent": None, "used_percent": None}) is False


# ── golden: antigravity family split (failure mode 2) ───────────────────────


def test_codex_family_split():
    from aiuse.analysis.selfdescribe import pool_family_id

    assert pool_family_id("codex", "Codex 5-hour quota (1)", "primary") == "default"
    assert pool_family_id("codex", "Codex weekly quota (2)", "secondary") == "default"
    assert pool_family_id("codex", "Codex monthly quota (1)", "tertiary") == "default"
    assert pool_family_id("codex", "OpenAI API credits", "codex-api-credits") == "openai_api"


def test_antigravity_fixture_family_split():
    from aiuse.analysis.selfdescribe import available_pools, enrich_snapshot, pool_entries

    snap = enrich_snapshot(_antigravity_fixture())
    windows = {w["label"]: w for w in snap["accounts"][0]["windows"]}
    assert windows["Gemini 5-hour"]["pool_family"] == "gemini"
    assert windows["Gemini 5-hour"]["state"] == "ok"
    assert windows["Claude/GPT 5-hour"]["pool_family"] == "claude_gpt"
    assert windows["Claude/GPT 5-hour"]["state"] == "exhausted"
    assert windows["Gemini 5-hour"]["models_hint"]
    # the account as a whole is not usable (claude_gpt binds), …
    assert snap["accounts"][0]["usable_now"] is False
    # … but the gemini family is, and --available lists only it
    pools = {p["pool_family"]: p for p in pool_entries(snap)}
    assert pools["gemini"]["usable_now"] is True
    assert pools["claude_gpt"]["usable_now"] is False
    available = available_pools(snap)
    assert [p["pool_family"] for p in available] == ["gemini"]
    assert available[0]["models_hint"]
    gemini_line = next(line for line in snap["summary_lines"] if "gemini" in line)
    assert "ok (25% used / 75% left" in gemini_line
    assert "NOT usable now" not in gemini_line


def test_available_pools_sorted_by_headroom():
    from aiuse.analysis.selfdescribe import available_pools, enrich_snapshot

    snap = enrich_snapshot(_codex_fixture())
    fix2 = _antigravity_fixture()
    snap["accounts"].extend(enrich_snapshot(fix2)["accounts"])
    pools = available_pools(snap)
    headrooms = [p["headroom_percent"] for p in pools]
    assert headrooms == sorted(headrooms, reverse=True)
    assert all(p["usable_now"] for p in pools)


# ── agent notes ─────────────────────────────────────────────────────────────


def test_note_exhausted_write_apply_and_label(tmp_path, monkeypatch, capsys):
    from aiuse import agent_notes
    from aiuse.analysis.selfdescribe import enrich_snapshot

    monkeypatch.setattr(agent_notes, "notes_dir", lambda: tmp_path / "agent-notes")

    code = agent_notes.run_note_exhausted(["codex", "--resets-in", "4h53m", "--reason", "You've hit your usage limit"])
    assert code == 0
    notes = agent_notes.load_active_notes()
    assert len(notes) == 1
    assert notes[0]["provider"] == "codex"
    assert notes[0]["source"] == "agent-reported"

    snap = enrich_snapshot(_codex_fixture(), notes=notes)
    weekly = snap["accounts"][0]["windows"][1]  # 35% used — note flips it
    assert weekly["state"] == "exhausted"
    assert weekly["state_source"] == "agent-reported"
    assert snap["accounts"][0]["usable_now"] is False
    assert snap["agent_notes"][0]["source"] == "agent-reported"
    line = snap["summary_lines"][0]
    assert "[agent-reported]" in line


def test_note_exhaustion_flips_healthy_pool(tmp_path, monkeypatch):
    from aiuse import agent_notes
    from aiuse.analysis.selfdescribe import enrich_snapshot

    monkeypatch.setattr(agent_notes, "notes_dir", lambda: tmp_path / "agent-notes")
    # healthy codex: 9% used
    fix = _codex_fixture()
    fix["accounts"][0]["windows"][0].update(used_percent=9.0, remaining_percent=91.0)
    fix["accounts"][0]["windows"][1].update(used_percent=37.0, remaining_percent=63.0)

    notes = [
        {
            "provider": "codex",
            "pool_family": None,
            "resets_at": (utcnow() + timedelta(hours=4)).isoformat(),
            "reason": "429",
            "source": "agent-reported",
        }
    ]
    snap = enrich_snapshot(fix, notes=notes)
    assert snap["accounts"][0]["usable_now"] is False
    assert snap["accounts"][0]["windows"][0]["state"] == "exhausted"


def test_expired_note_is_advisory_only(tmp_path, monkeypatch):
    from aiuse import agent_notes
    from aiuse.analysis.selfdescribe import enrich_snapshot

    ndir = tmp_path / "agent-notes"
    ndir.mkdir()
    (ndir / "codex.json").write_text(
        json.dumps(
            {
                "provider": "codex",
                "pool_family": None,
                "resets_at": (utcnow() - timedelta(minutes=1)).isoformat(),
                "reason": "429",
                "source": "agent-reported",
            }
        )
    )
    monkeypatch.setattr(agent_notes, "notes_dir", lambda: ndir)
    assert agent_notes.load_active_notes() == []  # expired note pruned
    assert not (ndir / "codex.json").exists()

    fix = _codex_fixture()
    fix["accounts"][0]["windows"][0].update(used_percent=9.0, remaining_percent=91.0)
    fix["accounts"][0]["windows"][1].update(used_percent=37.0, remaining_percent=63.0)
    snap = enrich_snapshot(fix, notes=[])
    assert snap["accounts"][0]["usable_now"] is True


def test_parse_resets_in():
    from aiuse.agent_notes import parse_resets_in

    assert parse_resets_in("4h53m") == timedelta(hours=4, minutes=53)
    assert parse_resets_in("90m") == timedelta(minutes=90)
    assert parse_resets_in("2h") == timedelta(hours=2)
    assert parse_resets_in("1d2h") == timedelta(days=1, hours=2)
    try:
        parse_resets_in("soon")
    except ValueError:
        pass
    else:
        raise AssertionError("expected ValueError")


# ── --available CLI ─────────────────────────────────────────────────────────


def test_cli_available_reads_cache_and_filters(tmp_path, monkeypatch, capsys):
    from aiuse.analysis import history
    from aiuse.cli import main

    cache = tmp_path / "snapshots"
    cache.mkdir()
    (cache / "latest.json").write_text(json.dumps(_antigravity_fixture()))
    monkeypatch.setattr(history, "snapshot_dir", lambda: cache)

    assert main(["--available", "--json", "-q"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["source"] == "cache"
    assert payload["schema_version"] == "1.10"
    assert [p["pool_family"] for p in payload["available"]] == ["gemini"]
    assert payload["available"][0]["provider"] == "antigravity"
    assert payload["semantics"]["used_percent"]
    assert payload["age_seconds"] is not None
    assert payload["agent_notes"] == []


def test_cli_available_exit_three_when_nothing_usable(tmp_path, monkeypatch, capsys):
    from aiuse.analysis import history
    from aiuse.cli import main

    cache = tmp_path / "snapshots"
    cache.mkdir()
    (cache / "latest.json").write_text(json.dumps(_codex_fixture()))
    monkeypatch.setattr(history, "snapshot_dir", lambda: cache)

    assert main(["--available", "--json", "-q"]) == 3
    payload = json.loads(capsys.readouterr().out)
    assert payload["available"] == []


def _grok_fixture() -> dict:
    now = utcnow()
    return {
        "collected_at": now.isoformat(),
        "accounts": [
            {
                "provider": "grok",
                "account": "djbclark@gmail.com",
                "source": "tokscale",
                "billing_kind": "subscription_window",
                "cli_binary": "grok",
                "windows": [
                    {
                        "label": "Grok weekly quota",
                        "used_percent": 1.0,
                        "remaining_percent": 99.0,
                        "resets_at": (now + timedelta(days=6)).isoformat(),
                        "window_minutes": 10080,
                    }
                ],
            }
        ],
    }


def test_cli_available_honours_disabled_services(tmp_path, monkeypatch, capsys):
    from aiuse.analysis import history
    from aiuse.cli import main

    cache = tmp_path / "snapshots"
    cache.mkdir()
    (cache / "latest.json").write_text(json.dumps(_grok_fixture()))
    monkeypatch.setattr(history, "snapshot_dir", lambda: cache)
    config = tmp_path / "config.toml"
    config.write_text('[disabled_services]\n"grok" = "operator: vendor shelved"\n')

    assert main(["--config", str(config), "--available", "--json", "-q"]) == 3
    payload = json.loads(capsys.readouterr().out)
    assert payload["available"] == []
    assert [(e["provider"], e["reason"]) for e in payload["excluded"]] == [("grok", "operator: vendor shelved")]
    assert payload["disabled_services"] == {}


def test_cli_available_honours_excluded_pools(tmp_path, monkeypatch, capsys):
    from aiuse.analysis import history
    from aiuse.cli import main

    cache = tmp_path / "snapshots"
    cache.mkdir()
    (cache / "latest.json").write_text(json.dumps(_antigravity_fixture()))
    monkeypatch.setattr(history, "snapshot_dir", lambda: cache)
    config = tmp_path / "config.toml"
    config.write_text('[analysis.excluded_pools]\n"antigravity/gemini" = "operator: not now"\n')

    assert main(["--config", str(config), "--available", "--json", "-q"]) == 3
    payload = json.loads(capsys.readouterr().out)
    assert payload["available"] == []
    assert [(e["provider"], e["pool_family"], e["reason"]) for e in payload["excluded"]] == [
        ("antigravity", "gemini", "operator: not now")
    ]

    assert main(["--config", str(config), "--available", "-q"]) == 3
    assert "excluded by operator: antigravity gemini (operator: not now)" in capsys.readouterr().err


def test_apply_exclusions_matches_provider_or_family():
    from aiuse.analysis.selfdescribe import apply_exclusions

    pools = [
        {"provider": "grok", "pool_family": None, "headroom_percent": 19.0},
        {"provider": "cursor", "pool_family": "grok", "headroom_percent": 50.0},
        {"provider": "antigravity", "pool_family": "gemini", "headroom_percent": 70.0},
        {"provider": "antigravity", "pool_family": "claude_gpt", "headroom_percent": 40.0},
    ]
    kept, excluded = apply_exclusions(pools, {"Grok": True, "antigravity/claude_gpt": "burst limit"})
    assert [(p["provider"], p["pool_family"]) for p in kept] == [("cursor", "grok"), ("antigravity", "gemini")]
    assert [(e["provider"], e["reason"]) for e in excluded] == [
        ("grok", "excluded by operator"),
        ("antigravity", "burst limit"),
    ]
    assert apply_exclusions(pools, None) == (pools, [])
    kept, _ = apply_exclusions(pools, {"grok/default": "x"})
    assert ("grok", None) not in [(p["provider"], p["pool_family"]) for p in kept]


def test_cli_note_exhausted_dispatch(tmp_path, monkeypatch, capsys):
    from aiuse import agent_notes
    from aiuse.cli import main

    monkeypatch.setattr(agent_notes, "notes_dir", lambda: tmp_path / "agent-notes")
    monkeypatch.setattr("aiuse.agent_notes.notes_dir", lambda: tmp_path / "agent-notes")
    assert main(["note-exhausted", "codex", "--resets-in", "1h", "--reason", "429"]) == 0
    out = capsys.readouterr().out
    assert "noted: codex exhausted until" in out


# ── cache file shape: flat + snapshot mirror ────────────────────────────────


def test_save_snapshot_writes_enriched_flat_and_mirror(tmp_path, monkeypatch):
    from aiuse.analysis import history

    monkeypatch.setattr(history, "snapshot_dir", lambda: tmp_path)
    snap = _snapshot_from_fixture(_codex_fixture())
    path = history.save_snapshot(snap, [])
    data = json.loads(path.read_text())
    assert data["schema_version"] == "1.10"
    # flat path still works (aiuse-pools reads .accounts[])
    assert data["accounts"][0]["windows"][0]["state"] == "exhausted"
    assert data["accounts"][0]["usable_now"] is False
    # envelope path now works on the cache file too
    assert data["snapshot"]["accounts"][0]["windows"][0]["state"] == "exhausted"
    assert data["semantics"]["used_percent"]
    assert data["summary_lines"]
    latest = json.loads((tmp_path / "latest.json").read_text())
    assert latest["snapshot"]["accounts"] == latest["accounts"]


# ── freshness ───────────────────────────────────────────────────────────────


def test_freshness_threshold():
    from aiuse.analysis.selfdescribe import freshness

    now = utcnow()
    assert freshness((now - timedelta(minutes=5)).isoformat(), now=now) == {
        "age_seconds": 300.0,
        "fresh": True,
    }
    result = freshness((now - timedelta(minutes=40)).isoformat(), now=now)
    assert result["fresh"] is False
    assert freshness(None) == {"age_seconds": None, "fresh": False}


def test_stale_account_is_flagged_and_marked_in_summary():
    from aiuse.analysis.selfdescribe import enrich_snapshot, pool_entries
    from aiuse.models import parse_dt
    from aiuse.timefmt import format_as_of

    now = utcnow()
    fix = _antigravity_fixture()
    # Age the account's *reading* (CodexBar updatedAt), not the snapshot: this
    # is exactly the 2.5-hour-old figure that must stop looking current.
    fix["accounts"][0]["collected_at"] = (now - timedelta(minutes=40)).isoformat()
    snap = enrich_snapshot(fix, now=now)

    account = snap["accounts"][0]
    assert 2390 <= account["age_seconds"] <= 2410
    assert account["fresh"] is False
    assert account["stale"] is True

    pools = {p["pool_family"]: p for p in pool_entries(snap)}
    assert pools["gemini"]["stale"] is True
    assert pools["gemini"]["fresh"] is False
    assert pools["claude_gpt"]["stale"] is True

    gemini_line = next(line for line in snap["summary_lines"] if "gemini" in line)
    measured = parse_dt(account["collected_at"])
    assert measured is not None
    assert format_as_of(measured) in gemini_line
    assert "STALE" not in gemini_line


def test_fresh_account_has_no_stale_marker():
    from aiuse.analysis.selfdescribe import enrich_snapshot

    snap = enrich_snapshot(_antigravity_fixture())
    account = snap["accounts"][0]
    assert account["fresh"] is True
    assert account["stale"] is False
    assert not any("as of" in line for line in snap["summary_lines"])


def test_stale_pool_names_why_it_is_stale():
    from aiuse.analysis.selfdescribe import enrich_snapshot, pool_entries
    from aiuse.models import REUSED_QUERY_NOTE_MARKER

    now = utcnow()
    fix = _antigravity_fixture()
    fix["accounts"][0]["collected_at"] = (now - timedelta(minutes=40)).isoformat()
    fix["accounts"][0]["notes"] = [
        f"antigravity quota queried at most every 15m (next allowed in 4m); {REUSED_QUERY_NOTE_MARKER} 11/02 11:14pm."
    ]
    snap = enrich_snapshot(fix, now=now)

    pools = {p["pool_family"]: p for p in pool_entries(snap)}
    reason = pools["gemini"]["stale_reason"]
    assert "40 minutes old" in reason
    assert "queried at most every 15m" in reason
    assert any(f"[stale: {reason}]" in line for line in snap["summary_lines"])


def test_fresh_pool_has_no_stale_reason():
    from aiuse.analysis.selfdescribe import enrich_snapshot, pool_entries

    snap = enrich_snapshot(_antigravity_fixture())
    assert all("stale_reason" not in pool for pool in pool_entries(snap))
    assert "stale_reason" not in snap["accounts"][0]


# ── human output never prints a bare percentage ─────────────────────────────


def test_plain_output_never_bare_percentage():
    import re

    from aiuse.analysis.suggest import format_suggestion_line
    from aiuse.models import Urgency, UseOrLoseAlert
    from aiuse.report import render_report, render_status_line

    alert = UseOrLoseAlert(
        urgency=Urgency.HIGH,
        provider="codex",
        account="djbclark@gmail.com",
        window_label="Codex 5-hour quota (1)",
        remaining_percent=0.0,
        days_until_reset=0.25,
        plan="plus",
        message="burn",
        source="codexbar",
        score=80.0,
        kind="burn",
    )
    snap = _snapshot_from_fixture(_codex_fixture())
    outputs = [
        render_report(snap, [alert], color=False),
        render_status_line(snap, [alert]),
        format_suggestion_line(alert),
    ]
    bare = re.compile(r"\d+(?:\.\d+)?%")
    labeled = re.compile(r"%\s*(used|left|waste)")
    for text in outputs:
        for line in text.splitlines():
            for match in bare.finditer(line):
                tail = line[match.start() :]
                assert labeled.search(tail), f"bare percentage {match.group()!r} in line: {line!r}"


def test_summary_line_names_the_binary_when_it_differs_from_the_provider_id():
    from aiuse.analysis.selfdescribe import summary_line

    window = {"label": "Cursor Auto", "state": "ok", "used_percent": 1.0, "headroom_percent": 99.0}
    cursor = {"provider": "cursor", "pool_family": "auto", "cli_binary": "cursor-agent", "windows": [window]}
    assert summary_line(cursor).startswith("cursor auto [cursor-agent]: Cursor Auto: ok")
    codex = {"provider": "codex", "pool_family": None, "cli_binary": "codex", "windows": [window]}
    assert summary_line(codex).startswith("codex: ")


def test_reset_times_are_local_twelve_hour():
    from datetime import timedelta

    from aiuse.analysis.selfdescribe import _reset_fragment
    from aiuse.models import utcnow
    from aiuse.timefmt import format_clock

    soon, later = utcnow() + timedelta(hours=3), utcnow() + timedelta(days=4)
    assert _reset_fragment(soon.isoformat()) == f", resets {format_clock(soon)}"
    assert _reset_fragment(later.isoformat()) == f", resets {format_clock(later, date=True)}"
    assert _reset_fragment(soon.isoformat()).endswith(("am", "pm"))


# ── hardening: non-finite numbers, datetimes, shapes, ANSI/control chars ────


def test_nonfinite_and_bool_numeric_guards():
    import math
    from datetime import datetime, timezone
    from typing import Any

    from aiuse.analysis.selfdescribe import (
        _fmt_pct,
        _grant_fragment,
        burn_before_reset,
        freshness,
        project_window,
        summary_line,
        window_depleted,
        window_remaining,
    )

    bad_values: list[Any] = [True, False, float("nan"), float("inf"), float("-inf"), 10**400, -(10**400), "50"]
    for bad in bad_values:
        assert window_remaining({"remaining_percent": bad}) is None
        assert window_remaining({"used_percent": bad}) is None
        assert window_remaining({"remaining_percent": bad, "used_percent": 30.0}) is None
        assert window_depleted({"projected_remaining_percent": bad}) is False
        assert _fmt_pct(bad) == "?"
        assert _grant_fragment({"spent_usd": bad, "balance_usd": 10.0}, {}) == ""

    assert math.copysign(1.0, window_remaining({"remaining_percent": -0.0}) or 0.0) == 1.0
    assert math.copysign(1.0, window_remaining({"used_percent": 100.0}) or 0.0) == 1.0
    assert _fmt_pct(-0.0) == "0"
    assert (
        _grant_fragment(
            {"spent_usd": -0.0, "balance_usd": -0.0}, {"refill_capacity": True, "refill_capacity_unit": "usd"}
        )
        == ", ↑ $0.00 spent · ↓ $0.00 left plan"
    )

    now = datetime(2026, 12, 19, 13, 10, tzinfo=timezone.utc)
    read_at = datetime(2026, 12, 19, 12, 59, tzinfo=timezone.utc)
    resets = (read_at + timedelta(hours=4)).isoformat()
    for bad in bad_values:
        win = {
            "label": "5h",
            "used_percent": 40.0,
            "remaining_percent": 60.0,
            "window_minutes": bad,
            "resets_at": resets,
        }
        project_window(win, read_at=read_at, now=now)
        assert "projected_remaining_percent" not in win
        win2 = {"label": "5h", "remaining_percent": bad, "window_minutes": 300, "resets_at": resets}
        project_window(win2, read_at=read_at, now=now)
        assert "projected_remaining_percent" not in win2
        assert freshness(read_at.isoformat(), now=now, threshold_seconds=bad) == {
            "age_seconds": 660.0,
            "fresh": True,
        }
        acct = {"provider": "omp", "expires_at": (now + timedelta(days=5)).isoformat(), "balance_usd": bad}
        assert burn_before_reset(acct, 80.0, now=now) is None
        acct_ok = {"provider": "omp", "expires_at": (now + timedelta(days=5)).isoformat(), "balance_usd": 50.0}
        assert burn_before_reset(acct_ok, bad, now=now) is None

    # Huge finite float product / -0.0 in burn_before_reset and summary_line
    win_neg_zero = {"label": "5h", "used_percent": -0.0, "headroom_percent": -0.0, "state": "ok"}
    line = summary_line({"provider": "codex", "windows": [win_neg_zero], "spent_usd": -0.0, "balance_usd": -0.0})
    assert "0% used / 0% left" in line
    assert "-0" not in line
    assert "$-0.00" not in line
    bad_line = summary_line(
        {
            "provider": "codex",
            "windows": [
                {
                    "label": "W",
                    "used_percent": float("nan"),
                    "headroom_percent": True,
                    "pace_percent": 12.5,
                    "state": "ok",
                }
            ],
            "budget_usd": True,
            "budget_remaining_usd": float("inf"),
        }
    )
    assert "W: UNKNOWN (no data)" in bad_line
    assert "monthly budget" not in bad_line

    burn = burn_before_reset(
        {"provider": "omp", "expires_at": (now + timedelta(days=5)).isoformat(), "balance_usd": -0.0},
        80.0,
        now=now,
    )
    assert burn is not None
    assert math.copysign(1.0, burn["remaining_usd"]) == 1.0
    assert "$-0.00" not in burn["suggestion"]


def test_naive_and_overflow_datetimes():
    from datetime import datetime, timedelta, timezone, tzinfo

    from aiuse.analysis.selfdescribe import (
        _apply_refresh_gate,
        enrich_account,
        freshness,
        project_window,
        summary_line,
    )

    class _OverflowTZ(tzinfo):
        def utcoffset(self, dt: datetime | None) -> timedelta:
            return timedelta(days=500000)

        def dst(self, dt: datetime | None) -> timedelta:
            return timedelta(0)

        def tzname(self, dt: datetime | None) -> str:
            return "OVF"

    naive_read = datetime(2026, 12, 19, 12, 59, 4)
    aware_now = datetime(2026, 12, 19, 13, 10, 4, tzinfo=timezone.utc)
    resets = datetime(2026, 12, 19, 17, 41, 44, tzinfo=timezone.utc).isoformat()
    win = {
        "label": "OpenCode Go 5-hour",
        "used_percent": 47.0,
        "remaining_percent": 53.0,
        "window_minutes": 300,
        "resets_at": resets,
    }
    project_window(win, read_at=naive_read, now=aware_now)
    assert win["projected_remaining_percent"] == 23.2

    overflow_dt = datetime(9999, 12, 31, 23, 59, 59, tzinfo=_OverflowTZ())
    project_window(win, read_at=overflow_dt, now=aware_now)
    assert "projected_remaining_percent" not in win

    acct = {
        "provider": "antigravity",
        "collected_at": "2026-12-19T12:00:00",
        "windows": [{"label": "Gemini 5-hour", "used_percent": 10.0, "remaining_percent": 90.0}],
    }
    enrich_account(acct, now=aware_now)
    assert acct["age_seconds"] == 4204.0
    assert acct["stale"] is True

    acct_overflow = {
        "provider": "antigravity",
        "collected_at": "0001-01-01T00:00:00+14:00",
        "windows": [{"label": "Gemini 5-hour", "used_percent": 10.0, "remaining_percent": 90.0}],
    }
    enrich_account(acct_overflow, now=aware_now)
    assert acct_overflow["age_seconds"] is None
    assert acct_overflow["fresh"] is False

    # _apply_refresh_gate with naive datetimes and overflowing next_query_at / extreme read_at
    gate_acct: dict = {"provider": "antigravity"}
    _apply_refresh_gate(
        gate_acct,
        "antigravity",
        datetime(2026, 12, 19, 12, 0, 0),
        aware_now,
        {"antigravity": 900.0},
        next_query_at=lambda _p, _i: overflow_dt,
    )
    assert gate_acct["refresh_blocked_by_gate"] is False

    extreme_acct: dict = {"provider": "antigravity"}
    _apply_refresh_gate(
        extreme_acct,
        "antigravity",
        datetime(9999, 12, 31, 23, 59, 0, tzinfo=timezone.utc),
        aware_now,
        {"antigravity": 900.0},
    )
    assert "refreshable_at" not in extreme_acct

    assert freshness("2026-12-19T13:05:04", now=aware_now) == {"age_seconds": 300.0, "fresh": True}
    assert freshness("0001-01-01T00:00:00+14:00", now=aware_now) == {"age_seconds": None, "fresh": False}

    line = summary_line(
        {
            "provider": "antigravity",
            "stale": True,
            "collected_at": "9999-12-31T23:59:59+00:00",
            "windows": [
                {
                    "label": "Gemini",
                    "used_percent": 10.0,
                    "headroom_percent": 90.0,
                    "state": "ok",
                    "resets_at": "0001-01-01T00:00:00+14:00",
                }
            ],
            "client_limits": [
                {
                    "client": "cli",
                    "state": "limited",
                    "failed_attempts": 2,
                    "last_limited_at": "2026-12-19T13:00:00",
                }
            ],
        }
    )
    assert "last " in line and "m ago" in line


def test_nan_min_poisoning_guarded_in_enrich_account_and_pool_entries():
    from aiuse.analysis.selfdescribe import enrich_account, pool_entries

    acct = {
        "provider": "codex",
        "collected_at": utcnow().isoformat(),
        "windows": [
            {"label": "Bad NaN", "remaining_percent": float("nan")},
            {"label": "Good", "remaining_percent": 42.0, "used_percent": 58.0},
        ],
    }
    enrich_account(acct)
    assert acct["binding_window"] == "Good"
    assert acct["binding_headroom_percent"] == 42.0

    snap = {
        "accounts": [
            {
                "provider": "claude",
                "windows": [
                    {
                        "label": "NaN first",
                        "pool_family": "default",
                        "state": "ok",
                        "headroom_percent": float("nan"),
                        "used_percent": 10.0,
                    },
                    {
                        "label": "Bad share",
                        "pool_family": "default",
                        "state": "ok",
                        "headroom_percent": 80.0,
                        "max_share_of_parent_percent": float("nan"),
                    },
                    {
                        "label": "Valid",
                        "pool_family": "default",
                        "state": "ok",
                        "headroom_percent": 35.0,
                        "projected_remaining_percent": float("nan"),
                    },
                ],
            }
        ]
    }
    (entry,) = pool_entries(snap)
    assert entry["binding_window"] == "Valid"
    assert entry["headroom_percent"] == 35.0
    assert "projected_headroom_percent" not in entry


def test_non_mapping_config_and_sub_sections_do_not_crash():
    from datetime import datetime, timezone
    from typing import Any

    from aiuse.analysis.selfdescribe import (
        FRESH_THRESHOLD_SECONDS_DEFAULT,
        _apply_refresh_gate,
        _provider_fresh_limit,
        apply_hidden_pools_dict,
        apply_operator_gates_dict,
        enrich_snapshot,
        filter_ceiling_pools,
    )

    now = datetime(2026, 12, 19, 13, 0, tzinfo=timezone.utc)
    bad_configs: list[Any] = [
        "bad",
        ["list"],
        123,
        {"analysis": "bad"},
        {"analysis": {"fresh_threshold_seconds_by_provider": ["bad"], "waking_hours_per_day": True}},
        {"floors": "bad", "plans": 42, "collectors": ["bad"]},
    ]
    for cfg in bad_configs:
        snap = {
            "collected_at": now.isoformat(),
            "accounts": [
                {
                    "provider": "codex",
                    "windows": [{"label": "5h", "used_percent": 10.0, "remaining_percent": 90.0}],
                }
            ],
        }
        enriched = enrich_snapshot(snap, now=now, config=cfg, min_frozen_seconds=float("nan"))
        assert enriched["accounts"][0]["usable_now"] is True
        apply_operator_gates_dict(snap, cfg)
        assert apply_hidden_pools_dict(snap, cfg) == {}

    gate_acct: dict[str, Any] = {"provider": "antigravity"}
    not_a_mapping: Any = "not-a-mapping"
    _apply_refresh_gate(gate_acct, "antigravity", now, now, not_a_mapping)
    assert "refreshable_at" not in gate_acct
    bad_intervals: list[Any] = [True, False, float("nan"), float("inf"), 10**400, -1]
    for bad_interval in bad_intervals:
        _apply_refresh_gate(gate_acct, "antigravity", now, now, {"antigravity": bad_interval})
        assert "refreshable_at" not in gate_acct

    bad_bool: Any = True
    bad_huge: Any = 10**400
    assert _provider_fresh_limit("codex", 120.0, not_a_mapping) == 120.0
    assert _provider_fresh_limit("codex", bad_bool, {"codex": float("nan")}) == FRESH_THRESHOLD_SECONDS_DEFAULT
    assert _provider_fresh_limit("codex", 120.0, {"codex": float("inf")}) == 120.0
    assert _provider_fresh_limit("codex", 120.0, {"codex": bad_huge}) == 120.0

    # Non-sequence accounts / windows sub-fields
    bad_snap: dict = {"accounts": "not-a-list"}
    apply_operator_gates_dict(bad_snap, {"operator_gated": {"codex": True}})
    assert apply_hidden_pools_dict(bad_snap, {"hidden_pools": {"codex": "hide"}}) == {}

    kept = filter_ceiling_pools(
        [{"provider": "cursor", "pool_family": "total", "windows": "not-a-list"}],
        show_total_rows=False,
    )
    assert len(kept) == 1


def test_summary_line_and_unavailable_strip_ansi_and_control_chars():
    from aiuse.analysis.selfdescribe import summary_line, unavailable_pools

    line = summary_line(
        {
            "provider": "\x1b[31mcodex\x1b[0m",
            "pool_family": "def\x00ault\x7f",
            "cli_binary": "\x1b]0;evil\x07codex-cli\r\n",
            "stale": True,
            "stale_reason": "old\x1b[2J\x9b31m note\x85\x9f",
            "rate_gated_by": {"window_label": "\x1b[1mWeekly\x1b[0m\x00"},
            "windows": [
                {
                    "label": "\x1b[32m5-hour\x1b[0m\x1b]8;;https://example.com\x1b\\x\x07\x7f",
                    "state": "ok",
                    "used_percent": 10.0,
                    "headroom_percent": 90.0,
                }
            ],
            "client_limits": [
                {
                    "client": "\x1b[33mcli\x1b[0m",
                    "state": "limited",
                    "failed_attempts": "3\r\n",
                }
            ],
        }
    )
    assert "\x1b" not in line
    assert "\x00" not in line
    assert "\x07" not in line
    assert "\r" not in line
    assert "\n" not in line
    assert "\x7f" not in line
    assert "\x85" not in line
    assert "\x9b" not in line
    assert "\x9f" not in line
    assert "codex default [codex-cli]: 5-hourx: GATED" in line
    assert "[stale: old note]" in line
    assert "[rate-gated: Weekly exhausted" in line
    assert "[cli cli rate-limited: 429 x3;" in line

    snap = {
        "accounts": [
            {
                "provider": "codex",
                "usable_now": False,
                "windows": [
                    {
                        "label": "\x1b[31mExhausted\x1b[0m\x00\x9f",
                        "state": "exhausted",
                        "used_percent": 100.0,
                        "headroom_percent": 0.0,
                    }
                ],
                "rate_gated_by": {"window_label": "\x1b[31mGate\x1b[0m\x7f"},
            }
        ]
    }
    (item,) = unavailable_pools(snap)
    assert item["binding_window"] == "Exhausted"
    assert item["rate_gated_by"]["window_label"] == "Gate"
