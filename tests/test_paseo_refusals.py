"""Paseo agent errors mark pools exhausted (or throttled, never exhausted).

Evidence 2026-11-12: Paseo agents saw "Individual quota reached. Please
upgrade your subscription to increase your limits. Resets in 141h24m34s."
(antigravity Gemini Argon) and "... Resets in 42h10m16s." (Claude/GPT) while
aiuse still reported 36%/31% left; a Pi z.ai agent saw a short 429
(``code 1302``) that must never flip a pool.
"""

from __future__ import annotations

import json
import os
import time
from datetime import datetime, timedelta, timezone
from typing import Any

import aiuse.paseo_refusals as paseo_refusals
from aiuse import agent_notes, cli
from aiuse.agent_notes import load_active_notes
from aiuse.client_limits import load_client_limits
from aiuse.models import parse_dt, utcnow
from aiuse.paseo_refusals import (
    _MAX_AGENT_FILE_BYTES,
    _MAX_WALK_DEPTH,
    _recent_files,
    parse_resets_in_horizon,
    parse_zai_usage_limit,
    scan_antigravity_capacity,
    scan_paseo_quota_refusals,
    scan_paseo_throttle,
)


def _write_agent(slug: str, agent_id: str, doc: dict) -> None:
    # Through the module attribute: the conftest autouse fixture patches
    # paseo_refusals.paseo_agents_dir, and a from-import would bypass it.
    directory = paseo_refusals.paseo_agents_dir() / slug
    directory.mkdir(parents=True, exist_ok=True)
    (directory / f"{agent_id}.json").write_text(json.dumps(doc))


def _agent(
    provider: str,
    model: str,
    error: str,
    *,
    now,
    status: str = "error",
    age: timedelta = timedelta(minutes=2),
) -> dict:
    return {
        "provider": provider,
        "lastStatus": status,
        "lastError": error,
        "updatedAt": (now - age).isoformat().replace("+00:00", "Z"),
        "runtimeInfo": {"provider": provider, "model": model},
    }


AGY_GPT = "Individual quota reached. Please upgrade your subscription to increase your limits. Resets in 42h10m16s."
AGY_ARGON = "Individual quota reached. Please upgrade your subscription to increase your limits. Resets in 141h24m34s."
ZAI_429 = '429: {"code":"1302","message":"Rate limit reached for requests"}'


# ── reset parsing ───────────────────────────────────────────────────────────


def test_resets_in_horizon_parses_hours_minutes_seconds():
    assert parse_resets_in_horizon(AGY_ARGON) == timedelta(hours=141, minutes=24, seconds=34)
    assert parse_resets_in_horizon(AGY_GPT) == timedelta(hours=42, minutes=10, seconds=16)
    assert parse_resets_in_horizon("no reset here") is None


# ── exhausted refusals ──────────────────────────────────────────────────────


def test_agy_claude_gpt_refusal_marks_claude_gpt_pool(tmp_path):
    now = utcnow()
    _write_agent("proj", "aaaa-1", _agent("antigravity", "claude-sonnet-5-5-medium", AGY_GPT, now=now))
    refusals = scan_paseo_quota_refusals(now=now)
    assert len(refusals) == 1
    refusal = refusals[0]
    assert refusal["provider"] == "antigravity"
    assert refusal["pool_family"] == "claude_gpt"
    assert parse_dt(refusal["resets_at"]) is not None
    assert "paseo agent error" in refusal["reason"]


def test_reset_is_anchored_to_the_error_time_not_the_scan(tmp_path):
    now = utcnow()
    doc = _agent("antigravity", "claude-sonnet-5-5-medium", AGY_GPT, now=now)
    event = parse_dt(doc["updatedAt"])
    assert event is not None
    _write_agent("proj", "aaaa-2", doc)
    refusal = scan_paseo_quota_refusals(now=now)[0]
    assert parse_dt(refusal["resets_at"]) == event + timedelta(hours=42, minutes=10, seconds=16)


def test_agy_argon_refusal_marks_gemini_argon_pool():
    now = utcnow()
    _write_agent("proj", "bbbb-1", _agent("antigravity", "gemini-4-argon-high", AGY_ARGON, now=now))
    refusals = scan_paseo_quota_refusals(now=now)
    assert [(r["provider"], r["pool_family"]) for r in refusals] == [("antigravity", "gemini_argon")]


def test_two_agents_same_pool_deduplicate_newest_wins():
    now = utcnow()
    _write_agent(
        "proj", "cccc-1", _agent("antigravity", "claude-sonnet-5-5-medium", AGY_GPT, now=now, age=timedelta(minutes=30))
    )
    _write_agent("proj", "cccc-2", _agent("antigravity", "claude-sonnet-5-5-medium", AGY_GPT, now=now))
    assert len(scan_paseo_quota_refusals(now=now)) == 1


def test_short_reset_is_never_an_exhaustion():
    now = utcnow()
    _write_agent(
        "proj",
        "dddd-1",
        _agent("antigravity", "claude-sonnet-5-5-medium", "Individual quota reached. Resets in 2h30m.", now=now),
    )
    assert scan_paseo_quota_refusals(now=now) == []


def test_already_reset_refusal_is_ignored():
    now = utcnow()
    _write_agent(
        "proj",
        "eeee-1",
        _agent("antigravity", "claude-sonnet-5-5-medium", AGY_GPT, now=now, age=timedelta(days=3)),
    )
    assert scan_paseo_quota_refusals(now=now) == []


def test_non_error_and_malformed_files_are_ignored():
    now = utcnow()
    _write_agent("proj", "ffff-1", _agent("antigravity", "claude-sonnet-5-5-medium", AGY_GPT, now=now, status="idle"))
    (paseo_refusals.paseo_agents_dir() / "proj").mkdir(exist_ok=True)
    (paseo_refusals.paseo_agents_dir() / "proj" / "ffff-2.json").write_text("{not json")
    assert scan_paseo_quota_refusals(now=now) == []


def test_missing_agents_dir_is_empty(tmp_path):
    assert scan_paseo_quota_refusals(agents_dir=tmp_path / "absent", now=utcnow()) == []


# ── metered OpenAI platform (pi + openai/*) ────────────────────────────────


SPEND_LIMIT = (
    "[System Error] Your organization has reached its configured enforced spend limit. "
    "Update your limit at https://platform.openai.com/settings/organization/limits."
)


def test_pi_openai_spend_limit_marks_openai_api_pool_never_codex():
    now = utcnow()
    _write_agent("proj", "llll-1", _agent("pi", "openai/gpt-6.1-sol", SPEND_LIMIT, now=now))
    refusals = scan_paseo_quota_refusals(now=now)
    assert [(r["provider"], r["pool_family"]) for r in refusals] == [("pi", "openai_api")]
    assert not any(r["provider"] == "codex" for r in refusals)


def test_spend_limit_without_reset_gets_a_bounded_fallback_and_says_so():
    now = utcnow()
    _write_agent("proj", "mmmm-1", _agent("pi", "openai/gpt-6.1-sol", SPEND_LIMIT, now=now))
    refusal = scan_paseo_quota_refusals(now=now)[0]
    resets = parse_dt(refusal["resets_at"])
    assert resets is not None
    delta = resets - now
    assert timedelta(hours=23, minutes=55) <= delta <= timedelta(hours=24, minutes=5)
    assert "operator" in refusal["reason"]


def test_spend_limit_is_not_a_throttle_and_models_map_explicitly():
    now = utcnow()
    _write_agent("proj", "nnnn-1", _agent("pi", "openai/gpt-6.1-sol", SPEND_LIMIT, now=now))
    assert scan_paseo_throttle(now=now) is None
    from aiuse.paseo_refusals import refusal_target

    # pi is a transport: the model namespace decides the billing pool.
    assert refusal_target("pi", "openai/gpt-6.1-sol") == ("pi", "openai_api")
    assert refusal_target("pi", "zai/glm-5.3-flash") == ("zai", None)
    assert refusal_target("pi", "cursor/composer-2.5") == ("cursor", None)
    assert refusal_target("pi", "antigravity/gemini-4-argon-high") == ("antigravity", "gemini_argon")
    assert refusal_target("antigravity", "claude-sonnet-5-5-medium") == ("antigravity", "claude_gpt")
    assert refusal_target("antigravity", "gemini-4-argon-high") == ("antigravity", "gemini_argon")
    # a Fable refusal is its own sublimit: it must never flip the shared Claude pool
    assert refusal_target("claude", "claude-fable-5") == ("claude", "fable")
    assert refusal_target("claude", "claude-sonnet-5-5") == ("claude", None)


# ── z.ai 429 code 1308: quota exhaustion, absolute local reset ──────────────


ZAI_1308 = (
    '429: {"code":"1308","message":"Usage limit reached for 5 hour. Your limit will reset at 2026-11-13 06:14:11"}'
)


def test_zai_1308_parses_as_utc_plus_eight():
    from aiuse.paseo_refusals import parse_zai_usage_limit

    parsed = parse_zai_usage_limit(ZAI_1308)
    assert parsed is not None
    family, reset = parsed
    assert family == "5h"
    # 06:14:11 in z.ai local time (UTC+8) is 22:14:11Z the day before — the
    # same reset aiuse reads from CodexBar.
    assert reset.isoformat() == "2026-11-12T22:14:11+00:00"


def test_zai_1308_marks_the_five_hour_pool_exhausted_until_the_reset():
    now = parse_dt("2026-11-12T17:45:00+00:00")
    assert now is not None
    # The agent that hit 1308 runs through Pi; the exhausted pool is zai's.
    _write_agent("proj", "oooo-1", _agent("pi", "zai/glm-5.3-flash", ZAI_1308, now=now))
    refusals = scan_paseo_quota_refusals(now=now)
    assert [(r["provider"], r["pool_family"]) for r in refusals] == [("zai", "5h")]
    assert parse_dt(refusals[0]["resets_at"]) == parse_dt("2026-11-12T22:14:11+00:00")
    # quota exhaustion, never the throttle path (that is code 1302)
    assert scan_paseo_throttle(now=now) is None


def test_live_1308_evidence_keeps_the_note():
    now = parse_dt("2026-11-12T17:45:00+00:00")
    assert now is not None
    doc = _agent("pi", "zai/glm-5.3-flash", ZAI_1308, now=now)
    _write_agent("proj", "qqqq-1", doc)
    path = paseo_refusals.paseo_agents_dir() / "proj" / "qqqq-1.json"
    notes = load_active_notes(now=now)
    assert any(n.get("provider") == "zai" and n.get("pool_family") == "5h" for n in notes)
    assert not paseo_refusals.paseo_note_evidence_gone(str(path))
    notes = load_active_notes(now=now + timedelta(minutes=5))
    assert any(n.get("pool_family") == "5h" for n in notes)


def test_zai_1308_past_reset_is_ignored():
    now = parse_dt("2026-11-13T00:00:00+00:00")
    assert now is not None
    _write_agent("proj", "pppp-1", _agent("pi", "zai/glm-5.3-flash", ZAI_1308, now=now))
    assert scan_paseo_quota_refusals(now=now) == []


# ── short rate limit: throttled, never exhausted ────────────────────────────


def test_zai_429_is_throttled_and_never_exhausted():
    now = utcnow()
    _write_agent("proj", "gggg-1", _agent("pi", "zai/glm-5.3-flash", ZAI_429, now=now))
    assert scan_paseo_quota_refusals(now=now) == []
    entry = scan_paseo_throttle(now=now)
    assert entry is not None
    assert entry["client"] == "paseo-agent"
    assert entry["state"] == "limited"
    assert entry["provider_hint"] == "pi"
    event = parse_dt(entry["last_limited_at"])
    assert event is not None
    assert parse_dt(entry["cooldown_until"]) == event + timedelta(minutes=10)


def test_throttle_ages_out_of_the_cooldown():
    now = utcnow()
    _write_agent(
        "proj",
        "hhhh-1",
        _agent("pi", "zai/glm-5.3-flash", ZAI_429, now=now, age=timedelta(minutes=45)),
    )
    assert scan_paseo_throttle(now=now) is None
    assert scan_paseo_quota_refusals(now=now) == []


def test_quota_refusal_is_not_mistaken_for_a_throttle():
    now = utcnow()
    _write_agent("proj", "iiii-1", _agent("antigravity", "claude-sonnet-5-5-medium", AGY_GPT, now=now))
    assert scan_paseo_throttle(now=now) is None


# ── integration: notes + client_limits ──────────────────────────────────────


def test_load_active_notes_persists_the_paseo_refusal():
    now = utcnow()
    _write_agent("proj", "jjjj-1", _agent("antigravity", "gemini-4-argon-high", AGY_ARGON, now=now))
    notes = load_active_notes(now=now)
    argon = [n for n in notes if n.get("provider") == "antigravity" and n.get("pool_family") == "gemini_argon"]
    assert len(argon) == 1
    assert argon[0]["source"] == "agent-reported"
    assert "paseo agent error" in argon[0]["reason"]
    assert (agent_notes.notes_dir() / "antigravity-gemini_argon.json").is_file()


def test_load_client_limits_surfaces_the_paseo_throttle_on_pi():
    now = utcnow()
    _write_agent("proj", "kkkk-1", _agent("pi", "zai/glm-5.3-flash", ZAI_429, now=now))
    limits = load_client_limits({})
    assert [entry["client"] for entry in limits.get("pi", [])] == ["paseo-agent"]
    # quota-based fields are untouched by construction: no usable_now key on the entry
    assert all("usable_now" not in entry for entry in limits["pi"])


def test_load_client_limits_without_paseo_errors_has_no_pi_entry():
    limits = load_client_limits({})
    assert "pi" not in limits


# ── the 2026-11-12 repro: refusal beats an optimistic reading ───────────────


def _optimistic_cache() -> dict:
    """What aiuse showed today: agy pools with headroom, hours-old cache."""
    now = utcnow()
    return {
        "collected_at": (now - timedelta(minutes=14)).isoformat(),
        "accounts": [
            {
                "provider": "antigravity",
                "account": None,
                "source": "codexbar",
                "billing_kind": "subscription_window",
                "cli_binary": "agy",
                "windows": [
                    {
                        "label": "Claude/GPT weekly",
                        "used_percent": 64.0,
                        "remaining_percent": 36.0,
                        "resets_at": (now + timedelta(days=6)).isoformat(),
                        "window_minutes": 10080,
                    },
                    {
                        "label": "Gemini weekly",
                        "used_percent": 20.0,
                        "remaining_percent": 80.0,
                        "resets_at": (now + timedelta(days=3)).isoformat(),
                        "window_minutes": 10080,
                    },
                ],
            }
        ],
    }


def _available_families(tmp_path, capsys):
    config = tmp_path / "config.toml"
    config.write_text("")
    assert cli.main(["--available", "--json", "-q", "--config", str(config)]) == 0
    payload = json.loads(capsys.readouterr().out)
    return {p["pool_family"] or "default": p for p in payload["available"] if p["provider"] == "antigravity"}


def test_refusal_beats_optimistic_reading_until_reset(tmp_path, capsys):
    from aiuse.analysis import history

    snap = _optimistic_cache()
    cache = history.snapshot_dir()
    cache.mkdir(parents=True, exist_ok=True)
    (cache / "latest.json").write_text(json.dumps(snap))

    # Before the refusal: the optimistic reading lists both pools.
    families = _available_families(tmp_path, capsys)
    assert set(families) == {"claude_gpt", "gemini"}
    assert families["claude_gpt"]["headroom_percent"] > 30

    # A paseo agent hits Individual quota reached on the Claude/GPT pool.
    now = utcnow()
    _write_agent("proj", "rrrr-1", _agent("antigravity", "claude-sonnet-5-5-medium", AGY_GPT, now=now))

    # After: claude_gpt is out of the routing shortlist, gemini stays, and the
    # persisted note is what holds it out (visible to every later read).
    families = _available_families(tmp_path, capsys)
    assert set(families) == {"gemini"}
    assert (agent_notes.notes_dir() / "antigravity-claude_gpt.json").is_file()


def test_note_is_pruned_when_a_fresh_probe_succeeds():
    now = utcnow()
    evidence_file = paseo_refusals.paseo_agents_dir() / "proj" / "ssss-1.json"
    doc = _agent("pi", "openai/gpt-6.1-sol", SPEND_LIMIT, now=now)
    _write_agent("proj", "ssss-1", doc)
    notes = load_active_notes(now=now)
    assert any(n.get("pool_family") == "openai_api" for n in notes)
    assert (agent_notes.notes_dir() / "pi-openai_api.json").is_file()

    # The operator raises the limit; the agent's next run succeeds: the daemon
    # state file no longer carries the refusal.
    doc["lastStatus"] = "idle"
    doc["lastError"] = None
    doc["updatedAt"] = (now + timedelta(minutes=5)).isoformat().replace("+00:00", "Z")
    evidence_file.write_text(json.dumps(doc))

    # No reset in the refusal text — only the fresh successful probe clears it.
    assert paseo_refusals.paseo_note_evidence_gone(str(evidence_file))
    notes = load_active_notes(now=now + timedelta(minutes=6))
    assert not any(n.get("pool_family") == "openai_api" for n in notes)
    assert not (agent_notes.notes_dir() / "pi-openai_api.json").exists()


# ── antigravity per-model capacity error (2026-11-21) ───────────────────────

AGY_CAPACITY = (
    "Antigravity API error (request-failed, endpoint=https://cloudcode-pa.googleapis.com, "
    "project=aicode-consumers, runtimeModel=claude-sonnet-5-5-low, matched=static:claude-sonnet-5-5-high): "
    "This model is unavailable right now (Resource has been exhausted (e.g. check quota).). "
    "Next: switch to gemini-3.8-flash or another Flash model. This is not necessarily an account quota wall. "
    "(stopReason=error, model=antigravity/claude-sonnet-5-5)"
)


def test_antigravity_capacity_error_is_a_cooldown_never_an_exhaustion():
    from aiuse.paseo_refusals import scan_antigravity_capacity

    now = utcnow()
    _write_agent("proj", "cap-1", _agent("pi", "antigravity/claude-sonnet-5-5", AGY_CAPACITY, now=now))
    # Not a pool exhaustion note, and not the z.ai 1302 throttle either.
    assert scan_paseo_quota_refusals(now=now) == []
    assert scan_paseo_throttle(now=now) is None
    entry = scan_antigravity_capacity(now=now)
    assert entry is not None
    assert entry["state"] == "limited"
    assert entry["kind"] == "capacity"
    assert entry["provider_hint"] == "antigravity"
    assert entry["models"] == ["claude-sonnet-5-5"]
    assert "not necessarily an account quota wall" in entry["message"]
    event = parse_dt(entry["last_limited_at"])
    assert event is not None
    assert parse_dt(entry["cooldown_until"]) == event + timedelta(minutes=10)


def test_antigravity_capacity_error_is_seen_when_the_agent_is_closed():
    """Real 2026-11-19/21 shape: the error text stays in lastError but lastStatus is 'closed'."""
    from aiuse.paseo_refusals import scan_antigravity_capacity

    now = utcnow()
    doc = _agent("pi", "antigravity/gemini-3.8-flash", AGY_CAPACITY, now=now, status="closed")
    _write_agent("proj", "cap-closed", doc)
    entry = scan_antigravity_capacity(now=now)
    assert entry is not None
    assert entry["kind"] == "capacity"
    assert entry["evidence"].endswith("cap-closed.json")
    # The z.ai throttle and refusal scans keep their error-status-only reading.
    assert scan_paseo_throttle(now=now) is None


def test_antigravity_capacity_error_ages_out_of_the_cooldown():
    from aiuse.paseo_refusals import scan_antigravity_capacity

    now = utcnow()
    _write_agent(
        "proj",
        "cap-2",
        _agent("pi", "antigravity/gemini-3.8-flash", AGY_CAPACITY, now=now, age=timedelta(minutes=45)),
    )
    assert scan_antigravity_capacity(now=now) is None


def test_antigravity_quota_refusal_is_not_a_capacity_error():
    from aiuse.paseo_refusals import scan_antigravity_capacity

    now = utcnow()
    _write_agent("proj", "cap-3", _agent("antigravity", "claude-sonnet-5-5-medium", AGY_GPT, now=now))
    assert scan_antigravity_capacity(now=now) is None


def test_load_client_limits_surfaces_the_antigravity_capacity_error():
    now = utcnow()
    _write_agent("proj", "cap-4", _agent("pi", "antigravity/claude-sonnet-5-5", AGY_CAPACITY, now=now))
    limits = load_client_limits({})
    entries = limits.get("antigravity", [])
    assert [entry["kind"] for entry in entries if entry.get("kind")] == ["capacity"]
    # Quota-based fields stay untouched: the entry never carries usable_now.
    assert all("usable_now" not in entry for entry in entries)
    assert "pi" not in limits


# ── hardening: bounds, I/O, paths, timezones, and control chars ─────────────


def test_parse_resets_in_horizon_bounds_and_invalid_inputs():
    non_str: Any = 123
    assert parse_resets_in_horizon(non_str) is None
    assert parse_resets_in_horizon("") is None
    assert parse_resets_in_horizon("Resets in 0s.") is None
    assert parse_resets_in_horizon("Resets in 366d.") is None
    assert parse_resets_in_horizon("Resets in 99999999999999d.") is None
    assert parse_resets_in_horizon("Resets in " + "9" * 5000 + "d.") is None
    assert parse_resets_in_horizon("Resets in 365d.") == timedelta(days=365)


def test_parse_zai_usage_limit_underflow_backtracking_and_non_str():
    non_str: Any = b"Usage limit reached for 5 hour."
    assert parse_zai_usage_limit(non_str) is None
    assert parse_zai_usage_limit("") is None
    underflow = "Usage limit reached for 5 hour. Your limit will reset at 0001-01-01 00:00:00"
    assert parse_zai_usage_limit(underflow) is None
    # Multi-MB pathological input must stay bounded and return quickly.
    huge = "Usage limit reached for 5 hour. " * 100_000
    start = time.monotonic()
    assert parse_zai_usage_limit(huge) is None
    assert time.monotonic() - start < 1.0


def test_recent_files_skips_symlinks_caps_depth_and_guards_limit_and_tz(tmp_path):
    root = tmp_path / "agents"
    root.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    outside_file = outside / "ext.json"
    outside_file.write_text("{}")

    proj = root / "proj"
    proj.mkdir()
    real_file = proj / "ok.json"
    real_file.write_text("{}")
    os.symlink(outside_file, proj / "link.json")
    os.symlink(outside, root / "linkdir")

    # Depth == _MAX_WALK_DEPTH is included; _MAX_WALK_DEPTH + 1 is skipped.
    deep_ok = root
    for i in range(_MAX_WALK_DEPTH):
        deep_ok = deep_ok / f"d{i}"
    deep_ok.mkdir(parents=True)
    ok_depth_file = deep_ok / "at_cap.json"
    ok_depth_file.write_text("{}")

    too_deep = deep_ok / "extra"
    too_deep.mkdir()
    (too_deep / "beyond_cap.json").write_text("{}")

    naive_since = datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(hours=1)
    found = _recent_files(root, naive_since, limit=20)
    assert real_file in found
    assert ok_depth_file in found
    assert proj / "link.json" not in found
    assert (root / "linkdir" / "ext.json") not in found
    assert (too_deep / "beyond_cap.json") not in found

    for bad_limit in (True, False, 0, -5):
        assert _recent_files(root, naive_since, limit=bad_limit) == []


def test_scans_ignore_symlink_fifo_oversized_deep_json_and_bad_utf8(tmp_path):
    now = utcnow()
    proj = paseo_refusals.paseo_agents_dir() / "proj"
    proj.mkdir(parents=True, exist_ok=True)
    doc = _agent("antigravity", "claude-sonnet-5-5-medium", AGY_GPT, now=now)

    # Symlinked JSON pointing outside root.
    outside = tmp_path / "ext.json"
    outside.write_text(json.dumps(doc))
    os.symlink(outside, proj / "sym.json")

    # FIFO must not block or be read.
    if hasattr(os, "mkfifo"):
        os.mkfifo(proj / "pipe.json")

    # Oversized JSON (> _MAX_AGENT_FILE_BYTES).
    (proj / "big.json").write_text(json.dumps({**doc, "pad": "x" * (_MAX_AGENT_FILE_BYTES + 10)}))

    # Deeply nested JSON triggering RecursionError.
    nested = '{"a":' + "[" * 2000 + "]" * 2000 + "}"
    (proj / "nested.json").write_text(nested)

    # Invalid UTF-8 bytes.
    (proj / "badutf8.json").write_bytes(b"\xff\xfe\x00not-utf8")

    assert scan_paseo_quota_refusals(now=now) == []
    assert scan_antigravity_capacity(now=now) is None
    assert scan_paseo_throttle(now=now) is None


def test_scans_guard_home_tilde_and_invalid_agents_dir(monkeypatch):
    now = utcnow()
    bad_bytes: Any = b"agent.json"
    bad_bool: Any = True

    class _BadFspath:
        def __fspath__(self) -> str:
            raise ValueError("bad path")

    bad_obj: Any = _BadFspath()

    for bad_dir in (bad_bytes, bad_bool, bad_obj, "", "   ", " ~/agents", "~nonexistent_user_xyz/agents"):
        assert scan_paseo_quota_refusals(agents_dir=bad_dir, now=now) == []
        assert scan_antigravity_capacity(agents_dir=bad_dir, now=now) is None
        assert scan_paseo_throttle(agents_dir=bad_dir, now=now) is None

    for empty_home in ("", "   "):
        monkeypatch.setenv("HOME", empty_home)
        assert paseo_refusals._coerce_path_str("~/agents") is None
        assert paseo_refusals._coerce_path_str("~") is None
        assert scan_paseo_quota_refusals(agents_dir="~/agents", now=now) == []
        assert scan_antigravity_capacity(agents_dir="~/agents", now=now) is None
        assert scan_paseo_throttle(agents_dir="~/agents", now=now) is None

    monkeypatch.delenv("HOME", raising=False)
    assert scan_paseo_quota_refusals(agents_dir="~/agents", now=now) == []
    assert scan_antigravity_capacity(agents_dir="~/agents", now=now) is None
    assert scan_paseo_throttle(agents_dir="~/agents", now=now) is None

    def _raise_home() -> Any:
        raise RuntimeError("Could not determine home directory")

    monkeypatch.setattr(paseo_refusals, "paseo_agents_dir", _raise_home)
    assert scan_paseo_quota_refusals(now=now) == []
    assert scan_antigravity_capacity(now=now) is None
    assert scan_paseo_throttle(now=now) is None


def test_scans_handle_naive_now_timedelta_max_and_extreme_event_timestamps():
    now = utcnow()
    naive_now = now.replace(tzinfo=None)
    _write_agent("proj", "ref-ok", _agent("antigravity", "claude-sonnet-5-5-medium", AGY_GPT, now=now))
    _write_agent("proj", "cap-ok", _agent("pi", "antigravity/claude-sonnet-5-5", AGY_CAPACITY, now=now))
    _write_agent("proj", "throttle-ok", _agent("pi", "zai/glm-5.3-flash", ZAI_429, now=now))

    # Extreme timestamps that overflow delta addition or astimezone conversion.
    for name, stamp in (
        ("max-ref", "9999-12-31T23:59:59+00:00"),
        ("tz-overflow", "9999-12-31T23:59:59-14:00"),
    ):
        _write_agent(
            "proj",
            name,
            {
                "provider": "antigravity",
                "lastStatus": "error",
                "lastError": AGY_GPT,
                "updatedAt": stamp,
                "runtimeInfo": {"provider": "antigravity", "model": "gemini-4-argon-high"},
            },
        )
        _write_agent(
            "proj",
            f"{name}-cap",
            {
                "provider": "pi",
                "lastStatus": "error",
                "lastError": AGY_CAPACITY,
                "updatedAt": stamp,
                "runtimeInfo": {"provider": "pi", "model": "antigravity/gemini-3.8-flash"},
            },
        )
        _write_agent(
            "proj",
            f"{name}-throttle",
            {
                "provider": "pi",
                "lastStatus": "error",
                "lastError": ZAI_429,
                "updatedAt": stamp,
                "runtimeInfo": {"provider": "pi", "model": "zai/glm-5.3-flash"},
            },
        )

    assert len(scan_paseo_quota_refusals(now=naive_now)) == 1
    cap = scan_antigravity_capacity(now=naive_now)
    assert cap is not None and cap["failed_attempts"] == 1
    throttle = scan_paseo_throttle(now=naive_now)
    assert throttle is not None

    assert scan_paseo_quota_refusals(lookback=timedelta.max, now=now) == []
    assert scan_antigravity_capacity(cooldown=timedelta.max, now=now) is None
    assert scan_paseo_throttle(cooldown=timedelta.max, now=now) is None
    assert scan_paseo_quota_refusals(lookback=timedelta(0), now=now) == []
    assert scan_antigravity_capacity(cooldown=timedelta(0), now=now) is None
    assert scan_paseo_throttle(cooldown=timedelta(0), now=now) is None


def test_paseo_note_evidence_gone_guards_traversal_symlinks_home_and_corrupt(tmp_path, monkeypatch):
    root = paseo_refusals.paseo_agents_dir()
    proj = root / "proj"
    proj.mkdir(parents=True, exist_ok=True)
    outside = tmp_path / "outside"
    outside.mkdir()
    outside_file = outside / "secret.json"
    outside_file.write_text(json.dumps({"lastStatus": "idle"}))

    non_str_values: list[Any] = [None, 123, b"agent.json"]
    for bad in non_str_values:
        assert paseo_refusals.paseo_note_evidence_gone(bad) is False

    # Missing file inside root still counts as gone.
    assert paseo_refusals.paseo_note_evidence_gone(str(proj / "deleted.json")) is True

    # Directory itself is not a gone file.
    assert paseo_refusals.paseo_note_evidence_gone(str(root)) is False
    assert paseo_refusals.paseo_note_evidence_gone(str(proj)) is False

    # Path traversal outside root is refused.
    assert paseo_refusals.paseo_note_evidence_gone(str(root / ".." / "outside" / "secret.json")) is False

    # Symlinked evidence file and symlinked parent escaping root are refused.
    sym_file = proj / "sym.json"
    os.symlink(outside_file, sym_file)
    assert paseo_refusals.paseo_note_evidence_gone(str(sym_file)) is False

    sym_dir = root / "symdir"
    os.symlink(outside, sym_dir)
    assert paseo_refusals.paseo_note_evidence_gone(str(sym_dir / "secret.json")) is False

    # Symlinked parent pointing inside root is also refused.
    sym_in = root / "symin"
    os.symlink(proj, sym_in)
    assert paseo_refusals.paseo_note_evidence_gone(str(sym_in / "deleted.json")) is False

    # Corrupt, oversized, non-UTF-8, and FIFO files must keep the note intact.
    corrupt = proj / "corrupt.json"
    corrupt.write_text("{broken")
    assert paseo_refusals.paseo_note_evidence_gone(str(corrupt)) is False

    oversized = proj / "oversized.json"
    oversized.write_text(json.dumps({"lastStatus": "idle", "pad": "x" * (_MAX_AGENT_FILE_BYTES + 10)}))
    assert paseo_refusals.paseo_note_evidence_gone(str(oversized)) is False

    bad_utf8 = proj / "badutf8.json"
    bad_utf8.write_bytes(b"\xff\xfe")
    assert paseo_refusals.paseo_note_evidence_gone(str(bad_utf8)) is False

    if hasattr(os, "mkfifo"):
        fifo = proj / "pipe.json"
        os.mkfifo(fifo)
        assert paseo_refusals.paseo_note_evidence_gone(str(fifo)) is False

    # Tilde traversal and HOME="" / unset HOME guards.
    home_agents = tmp_path / ".paseo" / "agents"
    home_agents.mkdir(parents=True)
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setattr(paseo_refusals, "paseo_agents_dir", lambda: home_agents)
    assert paseo_refusals.paseo_note_evidence_gone("~/.paseo/agents/../../etc/passwd") is False
    assert paseo_refusals.paseo_note_evidence_gone(" ~/.paseo/agents/proj/a.json") is False

    for empty_home in ("", "   "):
        monkeypatch.setenv("HOME", empty_home)
        assert paseo_refusals.paseo_note_evidence_gone("~/.paseo/agents/proj/a.json") is False
        assert paseo_refusals.paseo_note_evidence_gone("~/agents") is False
        assert paseo_refusals.paseo_note_evidence_gone("~") is False

    monkeypatch.delenv("HOME", raising=False)
    assert paseo_refusals.paseo_note_evidence_gone("~/.paseo/agents/proj/a.json") is False

    def _raise_home() -> Any:
        raise RuntimeError("no home")

    monkeypatch.setattr(paseo_refusals, "paseo_agents_dir", _raise_home)
    assert paseo_refusals.paseo_note_evidence_gone(str(proj / "deleted.json")) is False


def test_control_chars_are_sanitized_in_refusal_capacity_and_throttle_outputs():
    now = utcnow()
    noisy_refusal = "Individual quota reached.\x1b[31m\n\t\x00\x85Resets in 42h10m16s."
    _write_agent("proj", "ctrl-ref", _agent("antigravity", "claude-sonnet-5-5-medium", noisy_refusal, now=now))
    refusal = scan_paseo_quota_refusals(now=now)[0]
    assert not paseo_refusals._has_control_chars(refusal["reason"])
    assert "[31m" in refusal["reason"]

    noisy_capacity = (
        "Antigravity API error: This model is unavailable right now "
        "(Resource has been exhausted (e.g. check quota).).\x1b[2J\r\n\x00\x9f "
        "This is not necessarily an account quota wall."
    )
    _write_agent("proj", "ctrl-cap", _agent("pi", "antigravity/claude\x1b[31m\nsonnet", noisy_capacity, now=now))
    cap = scan_antigravity_capacity(now=now)
    assert cap is not None
    assert not paseo_refusals._has_control_chars(cap["message"])
    assert not paseo_refusals._has_control_chars(cap["error"])
    assert all(not paseo_refusals._has_control_chars(m) for m in cap["models"])
    assert "not necessarily an account quota wall" in cap["message"]

    noisy_throttle = '429: {"code":"1302","message":"Rate limit reached for requests"}\x1b[31m\n\x00'
    _write_agent("proj", "ctrl-throttle", _agent("pi", "zai/glm\x1b\tflash", noisy_throttle, now=now))
    throttle = scan_paseo_throttle(now=now)
    assert throttle is not None
    assert not paseo_refusals._has_control_chars(throttle["message"])
    assert not paseo_refusals._has_control_chars(throttle["error"])


def test_duplicate_json_keys_and_nonfinite_constants_are_rejected():
    now = utcnow()
    stamp = now.isoformat().replace("+00:00", "Z")
    proj = paseo_refusals.paseo_agents_dir() / "proj"
    proj.mkdir(parents=True, exist_ok=True)

    dup_status = proj / "dup-status.json"
    dup_status.write_text(
        json.dumps(
            {
                "provider": "antigravity",
                "lastError": AGY_GPT,
                "updatedAt": stamp,
                "runtimeInfo": {"provider": "antigravity", "model": "claude-sonnet-5-5-medium"},
            }
        )[:-1]
        + ', "lastStatus": "idle", "lastStatus": "error"}'
    )

    nested_dup = proj / "dup-nested.json"
    nested_dup.write_text(
        '{"provider": "pi", "lastStatus": "error", '
        f'"lastError": {json.dumps(AGY_CAPACITY)}, "updatedAt": {json.dumps(stamp)}, '
        '"runtimeInfo": {"provider": "pi", "model": "antigravity/claude-sonnet-5-5", '
        '"model": "antigravity/gemini-3.8-flash"}}'
    )

    dup_throttle = proj / "dup-throttle.json"
    dup_throttle.write_text(
        '{"provider": "pi", "lastStatus": "idle", "lastStatus": "error", '
        f'"lastError": {json.dumps(ZAI_429)}, "updatedAt": {json.dumps(stamp)}, '
        '"runtimeInfo": {"provider": "pi", "model": "zai/glm-5.3-flash"}}'
    )

    nan_doc = proj / "nan.json"
    nan_doc.write_text(
        '{"provider": "antigravity", "lastStatus": "error", '
        f'"lastError": {json.dumps(AGY_GPT)}, "updatedAt": {json.dumps(stamp)}, '
        '"extra": NaN, "runtimeInfo": {"provider": "antigravity", "model": "claude-sonnet-5-5-medium"}}'
    )

    inf_doc = proj / "inf.json"
    inf_doc.write_text(
        '{"provider": "antigravity", "lastStatus": "error", '
        f'"lastError": {json.dumps(AGY_GPT)}, "updatedAt": {json.dumps(stamp)}, '
        '"extra": Infinity, "runtimeInfo": {"provider": "antigravity", "model": "claude-sonnet-5-5-medium"}}'
    )

    for bad_path in (dup_status, nested_dup, dup_throttle, nan_doc, inf_doc):
        assert paseo_refusals._read_json_regular(bad_path) == ("error", None)
        assert paseo_refusals.paseo_note_evidence_gone(str(bad_path)) is False

    assert scan_paseo_quota_refusals(now=now) == []
    assert scan_antigravity_capacity(now=now) is None
    assert scan_paseo_throttle(now=now) is None
