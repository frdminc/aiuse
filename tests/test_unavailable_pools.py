"""`unavailable[]` in `aiuse --available --json` (schema 1.8).

`available` lists only usable_now pools and `excluded` the operator-ruled-out
ones, so an exhausted, near-empty or rate-gated pool appeared in neither and a
consumer could not tell "empty until Monday" from "missing". `unavailable`
names every other pool entry, why it is out, which window binds and when the
whole pool is usable again.
"""

from __future__ import annotations

import json
import re
from datetime import timedelta
from pathlib import Path

import pytest

from aiuse import cli
from aiuse.analysis import history
from aiuse.analysis.selfdescribe import (
    SEMANTICS,
    UNAVAILABLE_REASONS,
    available_pools,
    enrich_snapshot,
    unavailable_pools,
)
from aiuse.models import Snapshot, parse_dt, utcnow

NOW = utcnow()
R_DOCS = Path(__file__).resolve().parents[1] / "docs"


def _window(
    label: str, remaining: float | None, days: float, minutes: int | None, window_id: str | None = None
) -> dict:
    window: dict = {"label": label, "window_minutes": minutes, "window_id": window_id}
    if remaining is not None:
        window["used_percent"] = 100.0 - remaining
        window["remaining_percent"] = remaining
        window["resets_at"] = (NOW + timedelta(days=days)).isoformat()
    return window


def _account(provider: str, account: str | None, *windows: dict, **extra: object) -> dict:
    return {
        "provider": provider,
        "account": account,
        "source": "codexbar",
        "billing_kind": "subscription_window",
        "collected_at": NOW.isoformat(),
        "windows": list(windows),
        **extra,
    }


def _snap(*accounts: dict) -> dict:
    return enrich_snapshot({"collected_at": NOW.isoformat(), "accounts": list(accounts)}, now=NOW)


def _by_provider(items: list[dict]) -> dict[str, dict]:
    return {i["provider"]: i for i in items}


def _same(a: str | None, b: str) -> bool:
    return a is not None and parse_dt(a) == parse_dt(b)


def test_exhausted_weekly_names_its_window_reset_and_zero_headroom():
    weekly = _window("Codex weekly", 0.0, 3, 10080)
    snap = _snap(_account("codex", "me", _window("Codex 5-hour", 80.0, 0.1, 300), weekly))
    (item,) = unavailable_pools(snap, now=NOW)
    assert item["provider"] == "codex"
    assert item["account"] == "me"
    assert item["reason"] == "exhausted"
    assert item["binding_window"] == "Codex weekly"
    assert _same(item["available_at"], weekly["resets_at"])
    assert item["headroom_percent"] == 0.0
    assert item["pool_id"] == "openai:codex"
    assert "rate_gated_by" not in item
    assert available_pools(snap) == []


def test_near_empty_is_its_own_reason():
    weekly = _window("Weekly", 2.0, 2, 10080)
    snap = _snap(_account("opencode-go", "t-e", weekly, _window("Monthly", 70.0, 6, 43200)))
    (item,) = unavailable_pools(snap, now=NOW)
    assert item["reason"] == "near_empty"
    assert item["binding_window"] == "Weekly"
    assert item["headroom_percent"] == pytest.approx(2.0)
    assert _same(item["available_at"], weekly["resets_at"])


def test_monthly_binds_over_a_daily_that_resets_first():
    daily = _window("Daily", 0.0, 1, 1440)
    monthly = _window("Monthly", 0.0, 6, 43200)
    (item,) = unavailable_pools(_snap(_account("opencode-go", "t-e", daily, monthly)), now=NOW)
    assert item["reason"] == "exhausted"
    assert item["binding_window"] == "Monthly"
    assert _same(item["available_at"], monthly["resets_at"])


def test_near_empty_weekly_with_exhausted_monthly_is_exhausted_and_monthly_binds():
    weekly = _window("Weekly", 2.0, 2, 10080)
    monthly = _window("Monthly", 0.0, 6, 43200)
    (item,) = unavailable_pools(_snap(_account("opencode-go", "t-e", weekly, monthly)), now=NOW)
    assert item["reason"] == "exhausted"
    assert item["binding_window"] == "Monthly"


def test_rate_gated_omp_carries_the_gate_and_its_reset():
    gate_reset = (NOW + timedelta(days=4)).isoformat()
    omp = _account(
        "omp",
        "grant",
        _window("credits", 60.0, 18, None, window_id="claude-cloud-credits"),
    )
    snap = _snap(omp)
    # enrichment recomputes the gate from the Claude windows; set the derived result directly
    snap["accounts"][0]["rate_gated_by"] = {
        "provider": "claude",
        "account": "me",
        "window_label": "Claude Code weekly",
        "resets_at": gate_reset,
        "evidence": "test",
    }
    (item,) = unavailable_pools(snap, now=NOW)
    assert item["provider"] == "omp"
    assert item["reason"] == "rate_gated"
    assert item["binding_window"] == "Claude Code weekly"
    assert _same(item["available_at"], gate_reset)
    assert item["rate_gated_by"]["window_label"] == "Claude Code weekly"
    assert item["headroom_percent"] == pytest.approx(60.0)


def test_unmeasured_pool_is_no_reading_with_null_reset_and_headroom():
    snap = _snap(_account("zai", None, _window("weekly", None, 0, 10080)))
    (item,) = unavailable_pools(snap, now=NOW)
    assert item["reason"] == "no_reading"
    assert item["available_at"] is None
    assert item["headroom_percent"] is None


def test_headroom_is_the_smallest_remaining_across_windows():
    weekly = _window("Weekly", 30.0, 2, 10080)
    monthly = _window("Monthly", 0.0, 6, 43200)
    (item,) = unavailable_pools(_snap(_account("opencode-go", "a", weekly, monthly)), now=NOW)
    assert item["headroom_percent"] == 0.0


def test_usable_pools_are_not_listed_and_the_empty_case_is_an_empty_list():
    snap = _snap(_account("codex", "me", _window("Codex weekly", 60.0, 3, 10080)))
    assert unavailable_pools(snap, now=NOW) == []


def test_operator_excluded_pool_is_not_listed():
    snap = _snap(
        _account("codex", "me", _window("Codex weekly", 0.0, 3, 10080)),
        _account("opencode-go", "a", _window("Weekly", 0.0, 2, 10080)),
    )
    items = unavailable_pools(snap, now=NOW, exclusions={"codex": "operator said no"})
    assert [i["provider"] for i in items] == ["opencode-go"]


def test_wanted_filter_narrows_the_list():
    snap = _snap(
        _account("codex", "me", _window("Codex weekly", 0.0, 3, 10080)),
        _account("opencode-go", "a", _window("Weekly", 0.0, 2, 10080)),
    )
    items = unavailable_pools(snap, now=NOW, wanted=lambda p: p.get("provider") == "codex")
    assert [i["provider"] for i in items] == ["codex"]


def _cursor_snapshot() -> dict:
    windows = [
        _window("total", 0.0, 21, 43200, "primary"),
        _window("auto", 0.0, 21, 43200, "secondary"),
        _window("third-party", 0.0, 21, 43200, "tertiary"),
        _window("grok-bot", 80.0, 5, 10080, "cursor-grok-bot"),
    ]
    return _snap(_account("cursor", "me", *windows))


def test_hidden_total_ceiling_row_is_omitted_by_default():
    items = unavailable_pools(_cursor_snapshot(), now=NOW)
    assert sorted(i["pool_family"] for i in items) == ["auto", "third_party"]
    assert all(i["reason"] == "exhausted" for i in items)


def test_total_row_is_listed_when_the_operator_shows_total_rows():
    items = unavailable_pools(_cursor_snapshot(), now=NOW, show_total_rows=True)
    assert "total" in {i["pool_family"] for i in items}


def test_items_sort_soonest_reset_first_and_unknown_last():
    soon = _window("Weekly", 0.0, 1, 10080)
    later = _window("Weekly", 0.0, 5, 10080)
    snap = _snap(
        _account("zai", None, _window("weekly", None, 0, 10080)),
        _account("opencode-go", "late", later),
        _account("codex", "soon", soon),
    )
    assert [i["provider"] for i in unavailable_pools(snap, now=NOW)] == ["codex", "opencode-go", "zai"]


def test_stale_gated_reading_carries_the_refresh_gate_fields():
    stale_at = (NOW - timedelta(seconds=700)).isoformat()
    agy = _account("antigravity", None, _window("Gemini weekly", 0.0, 2, 10080), collected_at=stale_at)
    snap = enrich_snapshot(
        {"collected_at": NOW.isoformat(), "accounts": [agy]},
        now=NOW,
        config={"analysis": {"fresh_threshold_seconds_by_provider": {"antigravity": 600.0}}},
    )
    (item,) = unavailable_pools(snap, now=NOW)
    assert item["refresh_blocked_by_gate"] is True
    assert item["gate_remaining_seconds"] == pytest.approx(200.0, abs=1.0)
    assert item["refreshable_at"]


def test_every_item_field_is_documented_in_the_semantics_map():
    gate_reset = (NOW + timedelta(days=4)).isoformat()
    omp = _account(
        "omp",
        "grant",
        _window("credits", 60.0, 18, None),
    )
    stale = _account(
        "antigravity",
        None,
        _window("Gemini weekly", 0.0, 2, 10080),
        collected_at=(NOW - timedelta(seconds=700)).isoformat(),
    )
    snap = enrich_snapshot({"collected_at": NOW.isoformat(), "accounts": [omp, stale]}, now=NOW)
    snap["accounts"][0]["rate_gated_by"] = {
        "provider": "claude",
        "window_label": "w",
        "resets_at": gate_reset,
        "evidence": "t",
    }
    text = SEMANTICS["unavailable"]
    keys = {key for item in unavailable_pools(snap, now=NOW) for key in item}
    assert {"provider", "account", "pool_family", "pool_id", "reason", "binding_window", "available_at"} <= keys
    contract = (R_DOCS / "json-contract.md").read_text(encoding="utf-8")
    section = contract[contract.index("### `unavailable[]`") : contract.index("### Headroom floors")]
    for key in keys:
        assert re.search(rf"(?<![\w]){re.escape(key)}(?![\w])", text), key
        assert f"`{key}`" in section, f"json-contract's unavailable[] section lacks `{key}`"
    for reason in UNAVAILABLE_REASONS:
        assert reason in SEMANTICS["unavailable_reason"]


# ── envelope ────────────────────────────────────────────────────────────────


def _write_cache(accounts: list[dict]) -> None:
    snap = {"collected_at": utcnow().isoformat(), "accounts": accounts}
    cache = history.snapshot_dir()
    cache.mkdir(parents=True, exist_ok=True)
    (cache / "latest.json").write_text(json.dumps(snap))


def _payload(tmp_path, capsys, config_text: str = "", *, rc: int = 0) -> dict:
    config = tmp_path / "config.toml"
    config.write_text(config_text)
    assert cli.main(["--available", "--json", "-q", "--config", str(config)]) == rc
    return json.loads(capsys.readouterr().out)


def test_envelope_lists_unavailable_beside_available_and_keeps_fresh(tmp_path, capsys):
    _write_cache(
        [
            _account("codex", "me", _window("Codex weekly", 70.0, 3, 10080)),
            _account("opencode-go", "t-e", _window("Weekly", 2.0, 2, 10080), _window("Monthly", 0.0, 6, 43200)),
        ]
    )
    payload = _payload(tmp_path, capsys)
    assert payload["schema_version"] == "1.10"
    assert [p["provider"] for p in payload["available"]] == ["codex"]
    assert payload["excluded"] == []
    (item,) = payload["unavailable"]
    assert item["provider"] == "opencode-go"
    assert item["reason"] == "exhausted"
    assert item["binding_window"] == "Monthly"
    assert payload["fresh"] is True
    assert payload["stale_pools"] == []
    assert "unavailable" in payload["semantics"]


def test_envelope_unavailable_is_an_empty_list_when_everything_is_usable(tmp_path, capsys):
    _write_cache([_account("codex", "me", _window("Codex weekly", 70.0, 3, 10080))])
    payload = _payload(tmp_path, capsys)
    assert payload["unavailable"] == []


def test_envelope_keeps_a_named_account_when_the_collector_has_no_windows(tmp_path, capsys):
    _write_cache(
        [
            _account("clinepass", "primary", error="ClinePass API error: HTTP 404"),
            _account("clinepass", "ready", _window("ClinePass 5-hour", 80.0, 0.1, 300)),
            _account("clinepass", "spent", _window("ClinePass 5-hour", 0.0, 0.1, 300)),
            _account("codex", None, error="CodexBar is not installed"),
        ]
    )
    payload = _payload(tmp_path, capsys)
    assert [pool["account"] for pool in payload["available"]] == ["ready"]
    spent, primary = payload["unavailable"]
    assert spent["account"] == "spent"
    assert spent["reason"] == "exhausted"
    assert primary["provider"] == "clinepass"
    assert primary["account"] == "primary"
    assert primary["reason"] == "no_reading"
    assert primary["recovery"] == "unknown"
    assert primary["binding_window"] is None
    assert primary["headroom_percent"] is None
    assert primary["available_at"] is None


def test_envelope_does_not_duplicate_an_excluded_pool(tmp_path, capsys):
    _write_cache(
        [
            _account("codex", "me", _window("Codex weekly", 70.0, 3, 10080)),
            _account("opencode-go", "t-e", _window("Weekly", 0.0, 2, 10080)),
        ]
    )
    cfg = '[analysis.excluded_pools]\n"opencode-go" = "no thanks"\ncodex = "also no"\n'
    payload = _payload(tmp_path, capsys, cfg, rc=3)
    assert payload["available"] == []
    assert [e["provider"] for e in payload["excluded"]] == ["codex"]
    assert payload["unavailable"] == []


def test_omp_monthly_spend_cap_note_uses_earlier_reset_and_preserves_grant_and_siblings():
    grant_expiry = "2027-01-08T00:00:00+00:00"
    spend_reset = "2027-01-01T00:00:00+00:00"
    now = parse_dt("2026-12-20T14:20:00+00:00")
    assert now is not None

    def _omp_grant(org: str) -> dict:
        return {
            "provider": "omp",
            "account": org,
            "console_organization": org,
            "source": "codexbar",
            "billing_kind": "subscription_window",
            "balance_usd": 149.46,
            "spent_usd": 50.54,
            "collected_at": now.isoformat(),
            "windows": [
                {
                    "label": "credits",
                    "used_percent": 25.27,
                    "remaining_percent": 74.73,
                    "resets_at": grant_expiry,
                    "window_minutes": 43200,
                    "window_id": "claude-cloud-credits",
                    "refill_capacity": 200.0,
                    "refill_capacity_unit": "usd",
                }
            ],
        }

    omp_openai = {
        "provider": "omp",
        "account": "OpenAI API key",
        "source": "omp_models_yml",
        "billing_kind": "payg_api",
        "collected_at": now.isoformat(),
        "api_key_pool": {"usable": True, "available_at": None, "reason": None},
        "windows": [
            {
                "label": "OpenAI API key",
                "pool_family": "openai_api",
                "window_id": "omp-openai-api-key",
            }
        ],
    }
    claude_sub = {
        "provider": "claude",
        "account": "me@example.com",
        "source": "cswap",
        "billing_kind": "subscription_window",
        "collected_at": now.isoformat(),
        "windows": [
            {
                "label": "Claude Code weekly",
                "used_percent": 20.0,
                "remaining_percent": 80.0,
                "resets_at": "2026-12-25T10:00:00+00:00",
                "window_minutes": 10080,
            }
        ],
    }
    opencode = {
        "provider": "opencode-go",
        "account": "dclark",
        "source": "opencode_go",
        "billing_kind": "subscription_window",
        "collected_at": now.isoformat(),
        "windows": [
            {
                "label": "OpenCode Go weekly",
                "used_percent": 40.0,
                "remaining_percent": 60.0,
                "resets_at": "2026-12-21T00:00:00+00:00",
                "window_minutes": 10080,
            }
        ],
    }

    org_note = {
        "provider": "omp",
        "pool_family": "claude",
        "resets_at": spend_reset,
        "reason": "Anthropic organization API spend limit",
        "refusal_kind": "monthly_spend_limit",
        "scope": "organization",
        "organization": "Freedom Included",
        "source": "agent-reported",
    }
    snap = enrich_snapshot(
        {
            "collected_at": now.isoformat(),
            "accounts": [_omp_grant("Freedom Included"), _omp_grant("Other Org"), omp_openai, claude_sub, opencode],
        },
        now=now,
        notes=[org_note],
    )
    (unavail,) = unavailable_pools(snap, now=now)
    assert unavail["provider"] == "omp"
    assert unavail["account"] == "Freedom Included"
    assert unavail["reason"] == "exhausted"
    assert unavail["recovery"] == "reset"
    assert _same(unavail["available_at"], spend_reset)
    assert unavail["headroom_percent"] == pytest.approx(74.73)

    # Grant balance and expiry remain preserved on the underlying account/window.
    freedom_acct = snap["accounts"][0]
    assert freedom_acct["balance_usd"] == pytest.approx(149.46)
    assert _same(freedom_acct["windows"][0]["resets_at"], grant_expiry)
    assert _same(freedom_acct["available_at"], spend_reset)

    # Other org, omp openai_api, claude subscription, and opencode-go remain available.
    avail_keys = {(p["provider"], p["account"], p["pool_family"]) for p in available_pools(snap)}
    assert ("omp", "Other Org", "claude") in avail_keys
    assert ("omp", "OpenAI API key", "openai_api") in avail_keys
    assert ("claude", "me@example.com", "default") in avail_keys
    assert ("opencode-go", "dclark", None) in avail_keys

    # Manual note-exhausted without refusal_kind/organization also uses the earlier reset.
    manual_note = {
        "provider": "omp",
        "pool_family": "claude",
        "resets_at": spend_reset,
        "reason": "manual note",
        "source": "agent-reported",
    }
    manual_snap = enrich_snapshot(
        {"collected_at": now.isoformat(), "accounts": [_omp_grant("Freedom Included")]}, now=now, notes=[manual_note]
    )
    (manual_unavail,) = unavailable_pools(manual_snap, now=now)
    assert _same(manual_unavail["available_at"], spend_reset)
    assert manual_unavail["recovery"] == "reset"
    assert manual_unavail["headroom_percent"] == pytest.approx(74.73)

    # Workspace-scoped note must not block an org-level omp account without a matching workspace.
    ws_note = {
        "provider": "omp",
        "pool_family": "claude",
        "resets_at": spend_reset,
        "reason": "workspace limit",
        "scope": "workspace",
        "workspace": "Default",
        "source": "agent-reported",
    }
    ws_snap = enrich_snapshot(
        {"collected_at": now.isoformat(), "accounts": [_omp_grant("Freedom Included")]}, now=now, notes=[ws_note]
    )
    assert unavailable_pools(ws_snap, now=now) == []
    assert len(available_pools(ws_snap)) == 1


def test_envelope_names_collector_errors_and_keeps_them_over_a_cadence_skip(tmp_path, capsys):
    error = "clinepass: ClinePass: no active plan on this account (HTTP 404)"
    codex = _account("codex", "me", _window("Codex weekly", 70.0, 3, 10080))
    _write_cache([codex])
    latest = history.snapshot_dir() / "latest.json"
    latest.write_text(json.dumps({**json.loads(latest.read_text()), "collector_errors": [error]}))
    assert _payload(tmp_path, capsys)["collector_errors"] == [error]

    history.save_snapshot(Snapshot(collected_at=utcnow()), [], carry_providers=["clinepass"])
    assert json.loads(latest.read_text())["collector_errors"] == [error]

    renamed = "grok_billing: HTTP 401"
    latest.write_text(json.dumps({**json.loads(latest.read_text()), "collector_errors": [renamed]}))
    history.save_snapshot(Snapshot(collected_at=utcnow()), [], carry_providers=["grok"])
    assert json.loads(latest.read_text())["collector_errors"] == [renamed]
