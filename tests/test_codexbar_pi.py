"""CodexBar's OpenAI API costs belong to Pi, never Codex subscription quota."""

import json
from datetime import UTC, datetime, timedelta

import pytest

from aiuse import credits_override as co
from aiuse.analysis.pace import matrix_pool_scope
from aiuse.collectors import codexbar as cb
from aiuse.models import BillingKind, Snapshot, canonical_provider
from aiuse.report import render_clock_matrix

NOW = datetime(2026, 11, 3, 12, tzinfo=UTC)


def row(used=2.8, limit=0, period="Last 30 days"):
    return {
        "provider": "openai",
        "source": "admin-api",
        "account": "CodexBar",
        "usage": {
            "updatedAt": NOW.isoformat(),
            "providerCost": {"used": used, "limit": limit, "currencyCode": "USD", "period": period},
            "primary": {"usedPercent": 0},
            "openAIAPIUsage": {"historyDays": 30},
        },
    }


@pytest.mark.parametrize("used,limit", [(2.8, 0), (0, 0), (2.8, 200)])
def test_api_costs_are_not_prepaid_balance_or_subscription_quota(used, limit):
    account = cb._from_row(row(used, limit))
    assert account.provider == "pi"
    assert account.billing_kind == BillingKind.PAYG_API
    assert account.spent_usd == used
    assert account.usage_credits.used == used
    assert account.usage_credits.limit is None
    assert account.balance_usd is None
    assert account.windows == []
    assert account.collected_at == NOW
    assert matrix_pool_scope("", provider=account.provider) == "api-spend"
    assert canonical_provider("openai") == "pi"
    assert canonical_provider("openai-codex") == "codex"


@pytest.mark.parametrize("used", [True, -1, float("inf"), None])
def test_bad_api_costs_remain_unknown(used):
    account = cb._from_row(row(used))
    assert account.error
    assert account.balance_usd is None
    assert account.spent_usd is None
    assert account.usage_credits is None


def test_requested_pi_queries_openai_not_codex_or_pi(monkeypatch):
    queried = []
    monkeypatch.setattr(cb, "which", lambda name: "/bin/codexbar")

    def collect(providers, **kwargs):
        queried.extend(providers)
        return [cb._from_row(row())], []

    monkeypatch.setattr(cb, "_collect_live", collect)
    accounts = cb.collect_codexbar(providers=["pi"], timeout_backoff=None)
    assert queried == ["openai"]
    assert accounts[0].provider == "pi"


def test_disabled_sweep_maps_openai_to_known_pi_and_respects_visibility():
    catalog = [{"provider": "openai", "enabled": False}]
    assert cb._disabled_known_query_ids(catalog, already=set(), skip=frozenset()) == ["openai"]
    assert cb._disabled_known_query_ids(catalog, already=set(), skip=frozenset({"pi"})) == []


def test_verified_grant_overrides_cost_meter_without_making_a_second_wallet():
    account = cb._from_row(row()).to_dict()
    override = {
        "total_usd": 100,
        "remaining_usd": 70,
        "observed_at": NOW.isoformat(),
        "expires_at": None,
        "source": "operator-override",
    }
    snap = {"accounts": [account]}
    co.apply_credit_overrides(snap, {"pi": override}, now=NOW)
    assert account["balance_usd"] == 70
    assert account["usage_credits"] is None
    assert account["billing_kind"] == "prepaid_balance"


@pytest.mark.parametrize("gated", [False, True])
def test_pi_spend_only_and_explanatory_rows_keep_scope(gated):
    now = datetime.now(UTC)
    account = cb._from_row(row())
    account.collected_at = now
    if gated:
        account.rate_gated_by = {
            "provider": "pi",
            "account": "CodexBar",
            "window_label": "API rate",
            "resets_at": (now + timedelta(hours=1)).isoformat(),
            "evidence": "synthetic test rate gate",
        }
    text = render_clock_matrix([], snapshot=Snapshot(collected_at=now, accounts=[account]), color=False, width=160)
    line = next(line for line in text.splitlines() if "openai-api" in line)
    assert "openai-api" in line
    if gated:
        assert line.index("openai-api") < line.index("rate-gated until")
    else:
        assert "$2.80" in line
        assert "↓" not in line  # Spend is not a countdown balance.


@pytest.mark.parametrize("provider", ["pi", "openai", "PI", "OpenAI"])
@pytest.mark.parametrize("all_accounts", ["pi", "openai"])
@pytest.mark.parametrize("response_provider", ["pi", "openai"])
def test_all_account_aliases_query_openai_and_keep_each_account(monkeypatch, provider, all_accounts, response_provider):
    calls = []
    monkeypatch.setattr(cb, "which", lambda name: "/bin/codexbar")
    monkeypatch.setattr(cb, "_codexbar_bin", lambda: "/bin/codexbar")

    def usage(argv, **kwargs):
        calls.append(argv)
        return [dict(row(used), provider=response_provider, account=name) for name, used in [("a", 2), ("b", 3)]]

    monkeypatch.setattr(cb, "_run_codexbar_usage", usage)
    accounts = cb.collect_codexbar(
        providers=[provider], all_accounts_providers=frozenset({all_accounts}), timeout_backoff=None
    )
    assert len(calls) == 1
    assert calls[0][calls[0].index("--provider") + 1] == "openai"
    assert "--all-accounts" in calls[0]
    assert [(a.provider, a.account, a.spent_usd) for a in accounts] == [("pi", "a", 2), ("pi", "b", 3)]


@pytest.mark.parametrize("providers", ["enabled", ["pi", "codex"], ["openai", "codex"]])
@pytest.mark.parametrize("all_accounts", ["pi", "openai"])
def test_cache_supplement_queries_vendor_alias_and_replaces_single_cached_account(
    tmp_path, monkeypatch, providers, all_accounts
):
    now = datetime.now(UTC)
    cache = tmp_path / "widget.json"
    cache.write_text(
        json.dumps(
            {
                "generatedAt": now.isoformat(),
                "entries": [
                    {"provider": "codex", "quotaOwnerKey": "subscription", "updatedAt": now.isoformat()},
                    {
                        "provider": "openai",
                        "quotaOwnerKey": "cached-active",
                        "updatedAt": now.isoformat(),
                        "providerCost": row()["usage"]["providerCost"],
                    },
                ],
            }
        )
    )
    calls = []
    monkeypatch.setattr(cb, "_codexbar_bin", lambda: "/bin/codexbar")

    def usage(argv, **kwargs):
        calls.append(argv)
        return [dict(row(), account=name) for name in ("a", "b")]

    monkeypatch.setattr(cb, "_run_codexbar_usage", usage)
    accounts = cb.collect_codexbar(
        providers=providers,
        use_cache=True,
        cache_path=cache,
        all_accounts_providers=frozenset({all_accounts}),
        skip_providers=frozenset({"omp", "bedrock"}),
        timeout_backoff=None,
    )
    assert len(calls) == 1
    assert calls[0][calls[0].index("--provider") + 1] == "openai"
    assert "--all-accounts" in calls[0]
    assert [(a.provider, a.account) for a in accounts] == [("codex", "subscription"), ("pi", "a"), ("pi", "b")]


def test_plan_monthly_spend_limit_and_validation():
    from aiuse.config import plan_monthly_spend_limit, validate_config

    plans = {
        "pi": {
            "monthly_spend_limit": 100,
            "team@x.com": {"monthly_spend_limit": 250},
        }
    }
    assert plan_monthly_spend_limit(plans, "pi") == 100.0
    assert plan_monthly_spend_limit(plans, "pi", "team@x.com") == 250.0
    assert plan_monthly_spend_limit(plans, "pi", "TEAM@X.COM") == 250.0
    assert plan_monthly_spend_limit(plans, "pi", "other@x.com") == 100.0
    assert plan_monthly_spend_limit({}, "pi") is None

    # Validation
    assert validate_config({"plans": plans}) == []
    issues = validate_config({"plans": {"pi": {"monthly_spend_limit": -10}}})
    assert any("monthly_spend_limit must be a non-negative number" in i for i in issues)
    issues_sub = validate_config({"plans": {"pi": {"sub": {"monthly_spend_limit": "bad"}}}})
    assert any("monthly_spend_limit must be a non-negative number" in i for i in issues_sub)


def test_pi_spend_limit_from_config_anchors_a_billing_month_meter():
    from aiuse.analysis.use_or_lose import analyze_use_or_lose
    from aiuse.serve import _snapshot_from_accounts_dict

    # A figure for the calendar/billing month is what a monthly cap measures.
    account = cb._from_row(row(used=125.55, limit=0, period="This month")).to_dict()
    snap = {"collected_at": NOW.isoformat(), "accounts": [account]}
    cfg = {"plans": {"pi": {"monthly_spend_limit": 100.0}}}

    co.apply_credit_overrides(snap, {}, now=NOW, config=cfg)
    acc = snap["accounts"][0]
    assert acc["usage_credits"]["limit"] == 100.0
    assert acc["usage_credits"]["used"] == 125.55
    assert acc["usage_credits"]["remaining"] == 0.0
    assert acc["usage_credits"]["used_percent"] == 125.55

    windows = acc["windows"]
    assert len(windows) == 1
    assert windows[0]["window_id"] == "pi-spend-limit"
    assert windows[0]["label"] == "monthly-spend"
    assert windows[0]["window_minutes"] == 43200
    assert windows[0]["used_percent"] == 125.55
    assert windows[0]["remaining_percent"] == 0.0

    # Test matrix rendering
    snapshot = _snapshot_from_accounts_dict(snap)
    alerts = analyze_use_or_lose(snapshot, cfg)
    matrix = render_clock_matrix(alerts, snapshot=snapshot, config=cfg)
    assert "openai-api" in matrix
    assert "126u/0l" in matrix
    assert "cap left" in matrix
    assert "n/a" not in matrix


# CodexBar's cached OpenAI organization row on `mac`, 2026-12-22: $200.14 over a
# ROLLING 30 days, a $200 monthly_spend_limit equal to the Pro API grant size, and
# a grant that renewed around the 16th.
MAC_ROW = row(used=200.14, limit=0, period="Last 30 days")
MAC_CFG = {"plans": {"pi": {"monthly_spend_limit": 200}}}


def _mac_snapshot():
    account = cb._from_row(MAC_ROW).to_dict()
    return {"collected_at": NOW.isoformat(), "accounts": [account]}


@pytest.mark.parametrize(
    "period,rolling",
    [
        ("Last 30 days", "last 30d"),
        ("last 7 days", "last 7d"),
        ("Past 30 days", "last 30d"),
        ("30-day", "last 30d"),
        ("Last 4 weeks", "last 4w"),
        ("Rolling", "rolling"),
        ("This month", None),
        ("Monthly", None),
        ("December 2026", None),
        ("", None),
        (None, None),
    ],
)
def test_rolling_spend_period_names_only_trailing_windows(period, rolling):
    from aiuse.models import rolling_spend_period

    assert rolling_spend_period(period) == rolling


def test_rolling_30_day_spend_is_not_measured_against_a_monthly_cap():
    from aiuse.analysis.use_or_lose import analyze_use_or_lose
    from aiuse.serve import _snapshot_from_accounts_dict

    snap = _mac_snapshot()
    co.apply_credit_overrides(snap, {}, now=NOW, config=MAC_CFG)
    acc = snap["accounts"][0]
    # Spend stays; the cap, the percent and the headroom do not exist.
    assert acc["spent_usd"] == 200.14
    assert acc["usage_credits"]["used"] == 200.14
    assert acc["usage_credits"]["limit"] is None
    assert acc["usage_credits"]["remaining"] is None
    assert acc["usage_credits"]["used_percent"] is None
    assert acc["windows"] == []
    assert any("not applied" in n and "last 30d" in n for n in acc["notes"])

    snapshot = _snapshot_from_accounts_dict(snap)
    matrix = render_clock_matrix(analyze_use_or_lose(snapshot, MAC_CFG), snapshot=snapshot, config=MAC_CFG, width=200)
    line = next(line for line in matrix.splitlines() if "openai-api" in line)
    assert "↑ $200.14 last 30d" in line
    for banned in ("cap left", "100u", "0l", "empty"):
        assert banned not in line


def test_rolling_spend_is_unknown_headroom_not_exhausted_in_routing_json():
    from aiuse.analysis.selfdescribe import available_pools, enrich_snapshot, pool_entries, unavailable_pools

    enriched = enrich_snapshot(_mac_snapshot(), now=NOW, config=MAC_CFG)
    account = enriched["accounts"][0]
    # Unknown headroom: no window, no 0% figure, no binding clock, no reset to wait for.
    assert account["windows"] == []
    assert account["binding_window"] is None and account["binding_headroom_percent"] is None
    assert account["available_at"] is None
    assert account["spent_usd"] == 200.14
    # No fabricated 0%-left pool for --available / unavailable[] to report as exhausted.
    for listing in (pool_entries(enriched, now=NOW), available_pools(enriched), unavailable_pools(enriched)):
        assert [p for p in listing if p.get("provider") == "pi"] == []


def test_rolling_spend_strips_a_cap_already_stored_in_a_cached_snapshot():
    snap = _mac_snapshot()
    acc = snap["accounts"][0]
    acc["usage_credits"] = {"used": 200.14, "limit": 200.0, "remaining": 0.0, "currency": "USD", "used_percent": 100.07}
    acc["windows"] = [{"label": "monthly-spend", "window_id": "pi-spend-limit", "used_percent": 100.07}]
    co.apply_credit_overrides(snap, {}, now=NOW, config=MAC_CFG)
    acc = snap["accounts"][0]
    assert acc["usage_credits"]["limit"] is None and acc["usage_credits"]["used_percent"] is None
    assert acc["windows"] == []
    co.apply_credit_overrides(snap, {}, now=NOW, config=MAC_CFG)  # idempotent
    assert len([n for n in snap["accounts"][0]["notes"] if "not applied" in n]) == 1


def test_pi_spend_limit_and_grant_coexist():
    from aiuse.analysis.use_or_lose import analyze_use_or_lose
    from aiuse.serve import _snapshot_from_accounts_dict

    account = cb._from_row(row(used=125.55, limit=0, period="This month")).to_dict()
    override = {
        "total_usd": 154.0,
        "remaining_usd": 28.45,
        "observed_at": NOW.isoformat(),
        "expires_at": (NOW + timedelta(days=390)).isoformat(),
        "source": "operator-override",
    }
    snap = {"collected_at": NOW.isoformat(), "accounts": [account]}
    cfg = {"plans": {"pi": {"monthly_spend_limit": 100.0}}}

    co.apply_credit_overrides(snap, {"pi": override}, now=NOW, config=cfg)
    acc = snap["accounts"][0]
    assert acc["balance_usd"] == 28.45
    assert acc["spent_usd"] == 125.55

    window_ids = [w["window_id"] for w in acc["windows"]]
    assert "openai-api-credits" in window_ids
    assert "pi-spend-limit" in window_ids

    snapshot = _snapshot_from_accounts_dict(snap)
    alerts = analyze_use_or_lose(snapshot, cfg)
    matrix = render_clock_matrix(alerts, snapshot=snapshot, config=cfg)
    assert "openai-api" in matrix
    assert "126u/0l" in matrix
    assert "↓$28.45/$154.00 plan" in matrix


def test_rolling_spend_with_a_verified_grant_keeps_the_grant_and_drops_only_the_cap():
    snap = _mac_snapshot()
    override = {
        "total_usd": 200.0,
        "remaining_usd": 140.0,
        "observed_at": NOW.isoformat(),
        "expires_at": (NOW + timedelta(days=24)).isoformat(),
        "source": "operator-override",
    }
    co.apply_credit_overrides(snap, {"pi": override}, now=NOW, config=MAC_CFG)
    acc = snap["accounts"][0]
    assert acc["balance_usd"] == 140.0
    assert [w["window_id"] for w in acc["windows"]] == ["openai-api-credits"]
    assert acc["usage_credits"] is None
