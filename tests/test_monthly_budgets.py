import json
import math
from datetime import datetime, timedelta, timezone

import pytest

from aiuse import cli, serve
from aiuse.analysis import history, monthly_budgets
from aiuse.analysis.selfdescribe import available_pools, enrich_snapshot, pool_entries, unavailable_pools
from aiuse.config import canonical_operator_gated, routing_policy_errors

NOW = datetime(2026, 1, 12, 12, tzinfo=timezone.utc)
SELECTOR = "codex:openai_api"


def _snapshot(now=NOW):
    return {
        "collected_at": now.isoformat(),
        "accounts": [
            {
                "provider": "codex",
                "account": "example-account",
                "source": "codexbar",
                "windows": [
                    {"label": "Codex weekly quota", "used_percent": 20},
                    {"label": "OpenAI API credits", "used_percent": 40},
                ],
            }
        ],
    }


def _write_counter(path, now=NOW, **overrides):
    record = {
        "provider": "codex",
        "pool_family": "openai_api",
        "account": "example-account",
        "currency": "USD",
        "complete": True,
        "period_start": now.replace(day=1, hour=0, minute=0, second=0, microsecond=0).isoformat(),
        "observed_at": now.isoformat(),
        "consumed_usd": 12.50,
        **overrides,
    }
    path.write_text(json.dumps(record), encoding="utf-8")


def _config(counter, **opts):
    return {"budgets": {SELECTOR: {"monthly_usd": 25, "counter_file": str(counter)}}, **opts}


def test_measured_budget_and_operator_gate_are_scoped_in_cli(tmp_path, monkeypatch, capsys):
    now = datetime.now(timezone.utc)
    counter = tmp_path / "counter.json"
    _write_counter(counter, now=now)
    monkeypatch.setattr(cli, "load_config", lambda _path: _config(counter, operator_gated={SELECTOR: True}))
    cache = tmp_path / "snapshots"
    cache.mkdir()
    monkeypatch.setattr(history, "snapshot_dir", lambda: cache)
    (cache / "latest.json").write_text(json.dumps(_snapshot(now)), encoding="utf-8")

    assert cli.main(["--available", "--json"]) == 0
    payload = json.loads(capsys.readouterr().out)
    by_family = {row["pool_family"]: row for row in payload["available"]}
    subscription = by_family["default"]
    metered = by_family["openai_api"]
    assert "budget_usd" not in subscription
    assert "requires_operator_approval" not in subscription
    assert metered["requires_operator_approval"] is True
    assert metered["budget_usd"] == 25
    assert metered["consumed_usd"] == 12.50
    assert metered["budget_remaining_usd"] == 12.50
    assert metered["budget_basis"] == "caller_counter"
    assert metered["headroom_percent"] == 60

    _write_counter(counter, now=now, consumed_usd=25)
    assert cli.main(["--available", "--json"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert [row["pool_family"] for row in payload["available"]] == ["default"]
    metered = payload["unavailable"][0]
    assert metered["requires_operator_approval"] is True
    assert metered["reason"] == "exhausted"
    assert metered["binding_window"] == "monthly budget"
    assert metered["budget_remaining_usd"] == 0


@pytest.mark.parametrize(
    "overrides",
    [
        {"account": "another-account"},
        {"provider": "pi"},
        {"pool_family": "default"},
        {"currency": "EUR"},
        {"complete": False},
        {"period_start": "2025-12-01T00:00:00Z"},
        {"observed_at": "2026-01-12T11:54:59Z"},
        {"observed_at": "2026-01-12T12:00:01Z"},
        {"consumed_usd": True},
        {"consumed_usd": -1},
    ],
)
def test_untrusted_evidence_closes_only_the_configured_pool(tmp_path, overrides):
    counter = tmp_path / "counter.json"
    _write_counter(counter, **overrides)
    snapshot = enrich_snapshot(_snapshot(), config=_config(counter), now=NOW)
    [metered] = unavailable_pools(snapshot, now=NOW)
    assert metered["pool_family"] == "openai_api"
    assert metered["reason"] == "no_reading"
    assert metered["available_at"] is None
    assert metered["budget_basis"] == "config"
    assert metered["consumed_usd"] is None
    assert metered["budget_remaining_usd"] is None
    assert next(row for row in pool_entries(snapshot, now=NOW) if row["pool_family"] == "default")["usable_now"]


def test_cache_expires_budget_and_config_reload_clears_policy(tmp_path):
    counter = tmp_path / "counter.json"
    _write_counter(counter, consumed_usd=0)
    snapshot = enrich_snapshot(_snapshot(), config=_config(counter, operator_gated={SELECTOR: True}), now=NOW)
    metered = next(row for row in pool_entries(snapshot, now=NOW) if row["pool_family"] == "openai_api")
    assert metered["consumed_usd"] == 0
    assert metered["budget_remaining_usd"] == 25
    assert unavailable_pools(snapshot, now=NOW + timedelta(minutes=6))[0]["consumed_usd"] is None

    enrich_snapshot(snapshot, config={}, now=NOW)
    metered = next(row for row in pool_entries(snapshot, now=NOW) if row["pool_family"] == "openai_api")
    assert "requires_operator_approval" not in metered
    assert "budget_usd" not in metered


def test_counter_does_not_replace_provider_quota(tmp_path):
    counter = tmp_path / "counter.json"
    _write_counter(counter)
    snapshot = _snapshot()
    snapshot["accounts"][0]["windows"][1]["used_percent"] = 100
    enrich_snapshot(snapshot, config=_config(counter), now=NOW)
    [metered] = unavailable_pools(snapshot, now=NOW)
    assert metered["budget_remaining_usd"] == 12.5
    assert metered["binding_window"] == "OpenAI API credits"


def test_duplicate_accounts_cannot_share_one_counter(tmp_path):
    counter = tmp_path / "counter.json"
    _write_counter(counter)
    snapshot = _snapshot()
    snapshot["accounts"].extend(_snapshot()["accounts"])
    enrich_snapshot(snapshot, config=_config(counter), now=NOW)
    assert len(unavailable_pools(snapshot, now=NOW)) == 2
    assert all(row["consumed_usd"] is None for row in unavailable_pools(snapshot, now=NOW))


def test_budget_for_spend_only_account_does_not_create_usable_pool():
    snapshot = _snapshot()
    snapshot["accounts"][0].update(provider="pi", windows=[])
    enrich_snapshot(snapshot, config={"budgets": {"pi": {"monthly_usd": 25}}}, now=NOW)
    assert not available_pools(snapshot)
    [metered] = unavailable_pools(snapshot, now=NOW)
    assert metered["budget_usd"] == 25
    assert metered["budget_basis"] == "config"


@pytest.mark.parametrize("key", ["openai_api", "codex:", "codex:unrecognized"])
def test_invalid_budget_selectors_report_errors(key):
    assert routing_policy_errors({"budgets": {key: {"monthly_usd": 25}}})


def test_legacy_provider_and_new_family_gates_are_distinct():
    config = {"operator_gated": {"cursor:third_party": True, "codex": True}}
    assert not routing_policy_errors(config)
    assert canonical_operator_gated(config) == {"codex": "operator gated"}


def test_serve_memory_cache_rereads_spend_counter(tmp_path, monkeypatch):
    now = datetime.now(timezone.utc)
    counter = tmp_path / "counter.json"
    _write_counter(counter, now=now)
    config = _config(counter)
    state = serve._ServeState(config=config, max_age_seconds=300)
    monkeypatch.setattr(state, "_from_disk_if_fresh", lambda: None)
    state._cache = {"snapshot": enrich_snapshot(_snapshot(now), config=config, now=now)}
    state._cache_overrides_sig = serve._cache_stamp()
    assert len(available_pools(state.get_payload(refresh=False)["snapshot"])) == 2

    _write_counter(counter, now=now, consumed_usd=26)
    payload = state.get_payload(refresh=False)["snapshot"]
    assert [row["pool_family"] for row in available_pools(payload)] == ["default"]
    assert unavailable_pools(payload)[0]["consumed_usd"] == 26


def test_available_rejects_misspelled_budget_provider(monkeypatch, capsys):
    monkeypatch.setattr(cli, "load_config", lambda _path: {"budgets": {"openai_api": {"monthly_usd": 25}}})
    with pytest.raises(SystemExit, match="budgets.openai_api needs a known provider"):
        cli.main(["--available", "--json"])
    assert not capsys.readouterr().out


def test_budget_and_gate_accept_dynamic_antigravity_family():
    selector = "antigravity:gemini_carbon"
    config = {"budgets": {selector: {"monthly_usd": 25}}, "operator_gated": {selector: True}}
    assert not routing_policy_errors(config)
    snapshot = _snapshot()
    snapshot["accounts"][0].update(
        provider="antigravity", windows=[{"label": "Gemini 4 Carbon weekly", "used_percent": 20}]
    )
    enrich_snapshot(snapshot, config=config, now=NOW)
    [carbon] = unavailable_pools(snapshot, now=NOW)
    assert carbon["pool_family"] == "gemini_carbon"
    assert carbon["requires_operator_approval"] is True
    assert carbon["budget_usd"] == 25


def test_amount_normalizes_negative_zero():
    result = monthly_budgets.amount(-0.0)
    assert result == 0.0
    assert math.copysign(1.0, result) > 0


def test_naive_now_treated_as_utc(tmp_path):
    naive_now = NOW.replace(tzinfo=None)
    expected_start = datetime(2026, 1, 1, 0, 0, tzinfo=timezone.utc)
    expected_observed = NOW

    assert monthly_budgets._month_start(naive_now) == expected_start
    assert (
        monthly_budgets._current_observation(expected_start.isoformat(), expected_observed.isoformat(), naive_now)
        == expected_observed
    )

    counter = tmp_path / "counter.json"
    _write_counter(counter, now=NOW)
    account = {
        "provider": "codex",
        "account": "example-account",
        "windows": [{"pool_family": "openai_api", "used_percent": 40}],
    }
    monthly_budgets.apply_monthly_budgets([account], _config(counter), now=naive_now)
    applied = account["budget_by_pool_family"]["openai_api"]
    assert applied["budget_basis"] == "caller_counter"
    assert applied["budget_period_start"] == expected_start.isoformat()
    assert applied["budget_observed_at"] == expected_observed.isoformat()

    rechecked = monthly_budgets.pool_budget(account, "openai_api", naive_now)
    assert rechecked["budget_basis"] == "caller_counter"
    assert rechecked["consumed_usd"] == 12.5

    expired = monthly_budgets.pool_budget(account, "openai_api", naive_now + timedelta(minutes=6))
    assert expired["budget_basis"] == "config"
    assert expired["consumed_usd"] is None
    assert expired["budget_period_start"] == expected_start.isoformat()


@pytest.mark.parametrize(
    ("start", "observed", "now"),
    [
        ("0001-01-01T00:00:00Z", "0001-01-01T00:00:00Z", datetime.min.replace(tzinfo=timezone(timedelta(hours=1)))),
        ("9999-12-01T00:00:00Z", "9999-12-31T23:59:59Z", datetime.max.replace(tzinfo=timezone(timedelta(hours=-1)))),
        ("0001-01-01T00:00:00+01:00", NOW.isoformat(), NOW),
        (NOW.replace(day=1, hour=0, minute=0, second=0, microsecond=0).isoformat(), "9999-12-31T23:59:59-01:00", NOW),
    ],
)
def test_current_observation_handles_extreme_datetime_overflow(start, observed, now):
    assert monthly_budgets._current_observation(start, observed, now) is None


@pytest.mark.parametrize(
    "extreme",
    [
        datetime.min.replace(tzinfo=timezone(timedelta(hours=1))),
        datetime.max.replace(tzinfo=timezone(timedelta(hours=-1))),
    ],
)
def test_current_observation_handles_parsed_datetime_overflow(monkeypatch, extreme):
    monkeypatch.setattr(monthly_budgets, "parse_dt", lambda _value: extreme)
    assert monthly_budgets._current_observation("start", "observed", NOW) is None


@pytest.mark.parametrize(
    "extreme",
    [
        datetime.min.replace(tzinfo=timezone(timedelta(hours=1))),
        datetime.max.replace(tzinfo=timezone(timedelta(hours=-1))),
    ],
)
def test_budget_fields_and_pool_budget_handle_extreme_datetime_overflow(tmp_path, extreme):
    counter = {
        "provider": "codex",
        "pool_family": "openai_api",
        "account": "example-account",
        "currency": "USD",
        "complete": True,
        "period_start": NOW.replace(day=1, hour=0, minute=0, second=0, microsecond=0).isoformat(),
        "observed_at": NOW.isoformat(),
        "consumed_usd": 12.5,
    }
    expected = {
        "budget_usd": 25.0,
        "consumed_usd": None,
        "budget_remaining_usd": None,
        "budget_basis": "config",
        "budget_period_start": None,
        "budget_observed_at": None,
    }
    assert monthly_budgets._budget_fields(25.0, counter, "codex", "openai_api", "example-account", extreme) == expected

    counter_path = tmp_path / "counter.json"
    _write_counter(counter_path, now=NOW)
    account = {
        "provider": "codex",
        "account": "example-account",
        "windows": [{"pool_family": "openai_api", "used_percent": 40}],
    }
    monthly_budgets.apply_monthly_budgets([account], _config(counter_path), now=NOW)
    assert account["budget_by_pool_family"]["openai_api"]["budget_basis"] == "caller_counter"
    assert monthly_budgets.pool_budget(account, "openai_api", extreme) == expected

    monthly_budgets.apply_monthly_budgets([account], _config(counter_path), now=extreme)
    assert account["budget_by_pool_family"]["openai_api"] == expected


@pytest.mark.parametrize("bad_config", [None, 123, "bad", ["bad"]])
def test_apply_monthly_budgets_guards_non_mapping_config_and_non_dict_accounts(bad_config):
    account = {"provider": "codex", "account": "example-account", "budget_by_pool_family": {"default": {}}}
    accounts = ["bad", 123, None, account]
    monthly_budgets.apply_monthly_budgets(accounts, bad_config, now=NOW)
    assert "budget_by_pool_family" not in account


def test_apply_monthly_budgets_skips_non_dict_accounts_with_valid_config():
    account = {"provider": "pi", "account": "example-account", "windows": []}
    accounts = ["bad", 123, None, account]
    monthly_budgets.apply_monthly_budgets(accounts, {"budgets": {"pi": {"monthly_usd": 25}}}, now=NOW)
    assert account["budget_by_pool_family"]["default"]["budget_usd"] == 25


@pytest.mark.parametrize("bad_windows", [123, True, "bad"])
def test_apply_monthly_budgets_guards_non_list_windows(bad_windows):
    account = {"provider": "pi", "account": "example-account", "windows": bad_windows}
    monthly_budgets.apply_monthly_budgets([account], {"budgets": {"pi": {"monthly_usd": 25}}}, now=NOW)
    assert account["budget_by_pool_family"]["default"]["budget_usd"] == 25


@pytest.mark.parametrize("bad_account", [None, 123, "bad", []])
def test_pool_budget_guards_non_mapping_account(bad_account):
    assert monthly_budgets.pool_budget(bad_account, "default", NOW) == {}


def test_budget_fields_guards_non_finite_remaining():
    counter = {
        "provider": "codex",
        "pool_family": "openai_api",
        "account": "example-account",
        "currency": "USD",
        "complete": True,
        "period_start": NOW.replace(day=1, hour=0, minute=0, second=0, microsecond=0).isoformat(),
        "observed_at": NOW.isoformat(),
        "consumed_usd": 12.5,
    }
    result = monthly_budgets._budget_fields(math.inf, counter, "codex", "openai_api", "example-account", NOW)
    assert result["budget_basis"] == "config"
    assert result["consumed_usd"] is None
    assert result["budget_remaining_usd"] is None
    assert result["budget_observed_at"] is None
