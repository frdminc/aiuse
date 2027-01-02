import json
from types import SimpleNamespace

import pytest
import requests

from aiuse.collectors.base import CollectorError
from aiuse.collectors.muse import collect_muse
from aiuse.models import AccountUsage, BillingKind, UsageCredits


def test_collect_muse_is_quiet_until_key_is_explicitly_supplied():
    assert collect_muse(environ={}) == []


def test_collect_muse_returns_balance_via_override_url(monkeypatch):
    calls: list[tuple[str, dict]] = []

    class FakeResponse:
        status_code = 200

        def json(self):
            return {"data": {"total_credits": 50.0, "total_usage": 10.5}}

        def raise_for_status(self):
            pass

    def fake_get(url, timeout, headers):
        calls.append((url, headers))
        assert timeout == 12
        return FakeResponse()

    monkeypatch.setattr(requests, "get", fake_get)

    accounts = collect_muse(
        timeout=12,
        environ={
            "AIUSE_MUSE_API_KEY": "sk-test",
            "AIUSE_MUSE_API_URL": "https://api.meta.ai/v1/usage",
        },
    )

    assert len(calls) == 1
    assert calls[0][0] == "https://api.meta.ai/v1/usage"
    assert calls[0][1]["Authorization"] == "Bearer sk-test"
    assert len(accounts) == 1
    assert accounts[0].provider == "muse"
    assert accounts[0].source == "muse"
    assert accounts[0].billing_kind in (BillingKind.PREPAID_BALANCE, BillingKind.PAYG_API)
    assert accounts[0].balance_usd == pytest.approx(39.5)


def test_collect_muse_handles_generic_balance_shape(monkeypatch):
    class FakeResponse:
        status_code = 200

        def json(self):
            return {"balance": 18.25}

        def raise_for_status(self):
            pass

    monkeypatch.setattr(requests, "get", lambda *a, **k: FakeResponse())
    accounts = collect_muse(
        environ={
            "META_API_KEY": "sk-meta",
            "AIUSE_MUSE_API_URL": "https://api.meta.ai/v1/credits",
        }
    )
    assert accounts[0].balance_usd == pytest.approx(18.25)


def test_collect_muse_handles_windows_shape(monkeypatch):
    class FakeResponse:
        status_code = 200

        def json(self):
            return {
                "limits": [
                    {"type": "five_hour", "percentUsed": 12.0, "resetsAt": "2026-08-21T20:00:00Z"},
                    {"type": "weekly", "percentUsed": 45.0, "resetsAt": "2026-08-28T00:00:00Z"},
                ]
            }

        def raise_for_status(self):
            pass

    monkeypatch.setattr(requests, "get", lambda *a, **k: FakeResponse())
    accounts = collect_muse(
        environ={"AIUSE_MUSE_API_KEY": "sk-test", "AIUSE_MUSE_API_URL": "https://api.meta.ai/v1/usage"}
    )
    assert len(accounts) == 1
    assert accounts[0].billing_kind == BillingKind.SUBSCRIPTION_WINDOW
    assert len(accounts[0].windows) == 2
    labels = [w.label for w in accounts[0].windows]
    assert "Muse 5-hour" in labels
    assert "Muse weekly" in labels


def test_collect_muse_handles_401_403(monkeypatch):
    class FakeResponse401:
        status_code = 401

        def json(self):
            return {}

        def raise_for_status(self):
            raise requests.HTTPError("401")

    def fake_get(*args, **kwargs):
        return FakeResponse401()

    monkeypatch.setattr(requests, "get", fake_get)

    accounts = collect_muse(environ={"AIUSE_MUSE_API_KEY": "bad", "AIUSE_MUSE_API_URL": "https://api.meta.ai/v1/usage"})
    assert len(accounts) == 1
    assert accounts[0].error is not None
    assert "rejected the key" in accounts[0].error.lower() or "401" in accounts[0].error


def test_collect_muse_probes_candidates(monkeypatch):
    calls: list[str] = []

    class Fake404:
        status_code = 404

        def json(self):
            return {}

        def raise_for_status(self):
            raise requests.HTTPError("404")

    class FakeOK:
        status_code = 200

        def json(self):
            return {"data": {"total_credits": 20, "total_usage": 5}}

        def raise_for_status(self):
            pass

    def fake_get(url, timeout, headers):
        calls.append(url)
        if url.endswith("/billing/usage"):
            return FakeOK()
        if url.endswith("/usage"):
            return Fake404()
        return Fake404()

    monkeypatch.setattr(requests, "get", fake_get)
    accounts = collect_muse(environ={"META_API_KEY": "sk-test"})
    assert any(u.endswith("/billing/usage") for u in calls)
    assert accounts[0].balance_usd == pytest.approx(15.0)


def test_collect_muse_negative_balance_clamped(monkeypatch):
    class FakeResponse:
        status_code = 200

        def json(self):
            return {"data": {"total_credits": 10, "total_usage": 20}}

        def raise_for_status(self):
            pass

    monkeypatch.setattr(requests, "get", lambda *a, **k: FakeResponse())
    accounts = collect_muse(
        environ={"AIUSE_MUSE_API_KEY": "sk-test", "AIUSE_MUSE_API_URL": "https://api.meta.ai/v1/usage"}
    )
    assert accounts[0].balance_usd == pytest.approx(0.0)


def test_collect_muse_uses_secretspec_key_when_no_override(monkeypatch):
    seen: list[list[str]] = []

    def fake_run(command, **_kwargs):
        seen.append(command)
        return SimpleNamespace(returncode=0, stdout="sk-secretspec\n")

    class FakeResponse:
        status_code = 200

        def json(self):
            return {"data": {"total_credits": 100, "total_usage": 0}}

        def raise_for_status(self):
            pass

    def fake_get(url, timeout, headers):
        assert headers["Authorization"] == "Bearer sk-secretspec"
        return FakeResponse()

    monkeypatch.setattr("aiuse.collectors.muse.shutil.which", lambda _name: "/usr/bin/secretspec")
    monkeypatch.setattr("aiuse.collectors.muse.subprocess.run", fake_run)
    monkeypatch.setattr(requests, "get", fake_get)

    monkeypatch.setenv("SECRETSPEC_FILE", "/tmp/aiuse-secretspec.toml")
    accounts = collect_muse()

    assert any("MUSE_API_KEY" in cmd or "META_API_KEY" in cmd for cmd in seen[0])
    assert accounts[0].balance_usd == pytest.approx(100.0)


def test_collect_muse_raises_on_unrecognizable_payload(monkeypatch):
    class FakeResponse:
        status_code = 200

        def json(self):
            return {"data": {"unknown_field": 123}}

        def raise_for_status(self):
            pass

    monkeypatch.setattr(requests, "get", lambda *a, **k: FakeResponse())
    with pytest.raises(CollectorError):
        collect_muse(environ={"AIUSE_MUSE_API_KEY": "sk-test", "AIUSE_MUSE_API_URL": "https://api.meta.ai/v1/usage"})


def test_collect_muse_reads_cli_auth_json(tmp_path, monkeypatch):
    auth_path = tmp_path / "auth.json"
    auth_path.write_text(
        json.dumps(
            {
                "schema_version": 1,
                "providers": {
                    "meta": {
                        "api_key": "LLM|from-cli",
                        "user_email": "muse-user@example.com",
                    }
                },
            }
        ),
        encoding="utf-8",
    )

    calls: list[str] = []

    class Fake404:
        status_code = 404

        def raise_for_status(self):
            raise requests.HTTPError("404")

        def json(self):
            return {}

    class FakeModels:
        status_code = 200

        def raise_for_status(self):
            pass

        def json(self):
            return {"object": "list", "data": []}

    def fake_get(url, timeout, headers):
        calls.append(url)
        assert headers["Authorization"] == "Bearer LLM|from-cli"
        if url.endswith("/models"):
            return FakeModels()
        return Fake404()

    monkeypatch.setattr(requests, "get", fake_get)
    # Live-mode (environ=None) so auth.json is consulted; point it at the fixture.
    monkeypatch.setenv("MUSE_AUTH_PATH", str(auth_path))
    monkeypatch.delenv("AIUSE_MUSE_API_KEY", raising=False)
    monkeypatch.delenv("META_API_KEY", raising=False)
    monkeypatch.setattr("aiuse.collectors.muse.shutil.which", lambda _name: None)

    accounts = collect_muse(timeout=5)
    assert len(accounts) == 1
    assert accounts[0].provider == "muse"
    assert accounts[0].account == "muse-user@example.com"
    assert accounts[0].balance_usd is None
    assert accounts[0].billing_kind == BillingKind.PAYG_API
    assert any("billing endpoint" in n for n in accounts[0].notes)
    assert "LLM|from-cli" not in str(accounts[0])
    assert any(u.endswith("/models") for u in calls)


def test_collect_muse_soft_inventory_when_billing_paths_404(monkeypatch):
    class Fake404:
        status_code = 404

        def raise_for_status(self):
            raise requests.HTTPError("404")

        def json(self):
            return {}

    class FakeModels:
        status_code = 200

        def raise_for_status(self):
            pass

        def json(self):
            return {"object": "list", "data": []}

    def fake_get(url, timeout, headers):
        if url.endswith("/models"):
            return FakeModels()
        return Fake404()

    monkeypatch.setattr(requests, "get", fake_get)
    accounts = collect_muse(environ={"META_API_KEY": "sk-test"})
    assert len(accounts) == 1
    assert accounts[0].balance_usd is None
    assert "prepaid" in accounts[0].billing_kind.value or accounts[0].billing_kind == BillingKind.PAYG_API
    assert any("credential refresh muse" in n for n in accounts[0].notes)


def test_collect_muse_ignores_auth_json_when_environ_override(tmp_path, monkeypatch):
    auth_path = tmp_path / "auth.json"
    auth_path.write_text(
        json.dumps({"providers": {"meta": {"api_key": "LLM|should-not-use"}}}),
        encoding="utf-8",
    )
    monkeypatch.setenv("MUSE_AUTH_PATH", str(auth_path))
    assert collect_muse(environ={}) == []


def test_accounts_from_billing_banner_graphql_free_credits_without_spend():
    from aiuse.collectors.muse import _accounts_from_billing_graphql

    payload = {
        "data": {
            "team": {
                "id": "1483959756871752",
                "free_money_remaining_currency_amount": {
                    "amount_with_offset": "1850",
                    "currency": "USD",
                },
                "free_money_granted_currency_amount": {
                    "amount_with_offset": "2000",
                    "currency": "USD",
                },
                "has_usable_payment_method": False,
            }
        }
    }
    accounts = _accounts_from_billing_graphql(payload, "https://dev.meta.ai/api/graphql/")
    assert len(accounts) == 1
    assert accounts[0].balance_usd == 18.50
    assert accounts[0].billing_kind == BillingKind.PREPAID_BALANCE
    assert any("18.50" in n for n in accounts[0].notes)


def test_accounts_from_muse_cookie_prefers_mtd_spend_over_free_credits():
    from datetime import date

    from aiuse.collectors.muse import _accounts_from_muse_cookie_payloads

    day = date.today().isoformat()
    banner = {
        "data": {
            "team": {
                "id": "1",
                "free_money_remaining_currency_amount": None,
                "has_usable_payment_method": True,
            }
        }
    }
    spend = {
        "data": {
            "team": {
                "spend_cost_metrics": [
                    {
                        "type": "TOTAL",
                        "categorical_data": [
                            {"category": day, "value": {"amount_with_offset": "30", "currency": "USD"}},
                        ],
                    }
                ]
            }
        }
    }
    accounts = _accounts_from_muse_cookie_payloads(
        banner,
        spend_usd=0.30,
        spend_raw=spend,
        url="https://dev.meta.ai/api/graphql/",
    )
    assert accounts[0].balance_usd is None
    assert accounts[0].usage_credits is not None
    assert accounts[0].usage_credits.used == 0.30
    assert accounts[0].billing_kind == BillingKind.PAYG_API
    assert any("counts up" in n for n in accounts[0].notes)


def test_accounts_from_billing_banner_graphql_null_free_money_needs_spend_or_raises():
    import pytest

    from aiuse.collectors.base import CollectorError
    from aiuse.collectors.muse import _accounts_from_billing_graphql

    payload = {
        "data": {
            "team": {
                "id": "1",
                "free_money_remaining_currency_amount": None,
                "free_money_granted_currency_amount": None,
                "has_usable_payment_method": True,
            }
        }
    }
    with pytest.raises(CollectorError, match="MTD spend"):
        _accounts_from_billing_graphql(payload, "https://dev.meta.ai/api/graphql/")


def test_collect_via_cookie_uses_team_id_and_spend_query(monkeypatch):
    from datetime import date

    from aiuse.collectors import muse as muse_mod

    html = '["DTSGInitialData",[],{"token":"NAfTEST:14:1"}],["LSD",[],{"token":"LSDTOKEN"}]'
    posted: list[dict[str, object]] = []
    day = date.today().isoformat()

    class FakeGet:
        status_code = 200
        url = "https://dev.meta.ai/usage/?team_id=1483959756871752"
        text = html

        def raise_for_status(self):
            pass

    class FakePost:
        status_code = 200

        def __init__(self, payload):
            self._payload = payload
            self.text = json.dumps(payload)

        def raise_for_status(self):
            pass

        def json(self):
            return self._payload

    banner = {
        "data": {
            "team": {
                "id": "1483959756871752",
                "free_money_remaining_currency_amount": None,
                "has_usable_payment_method": True,
            }
        }
    }
    spend = {
        "data": {
            "team": {
                "spend_cost_metrics": [
                    {
                        "type": "TOTAL",
                        "categorical_data": [
                            {"category": day, "value": {"amount_with_offset": "30", "currency": "USD"}},
                        ],
                    }
                ]
            }
        }
    }

    def fake_get(url, timeout, allow_redirects=True, headers=None):
        if "/api/" in url:
            # Portal routes absent: collector falls back to the Relay HTML scrape.
            class NoPortal:
                status_code = 404
                text = ""
                headers = {"content-type": "text/html"}

                def __init__(self, final_url: str):
                    self.url = final_url

                def raise_for_status(self):
                    pass

                def json(self):
                    raise ValueError("no portal")

            return NoPortal(url)
        assert "team_id=1483959756871752" in url
        return FakeGet()

    def fake_post(url, headers=None, data=None, timeout=None):
        posted.append({"url": url, "data": data, "headers": headers})
        doc = (data or {}).get("doc_id")
        if doc == muse_mod._BILLING_DOC_ID:
            return FakePost(banner)
        return FakePost(spend)

    monkeypatch.setattr(requests, "get", fake_get)
    monkeypatch.setattr(requests, "post", fake_post)
    accounts = muse_mod._collect_via_cookie(
        "llm_sess=abc",
        {"AIUSE_MUSE_TEAM_ID": "1483959756871752"},
        5.0,
    )
    assert accounts[0].balance_usd is None
    assert accounts[0].usage_credits is not None
    assert accounts[0].usage_credits.used == 0.30
    assert {p["data"]["doc_id"] for p in posted} == {
        muse_mod._BILLING_DOC_ID,
        muse_mod._SPEND_DOC_ID,
    }


def _json_response(payload, *, status_code=200, url="https://dev.meta.ai/api/auth/me"):
    class Response:
        headers = {"content-type": "application/json"}
        text = json.dumps(payload)

        def __init__(self):
            self.status_code = status_code
            self.url = url

        def raise_for_status(self):
            if self.status_code >= 400:
                raise requests.HTTPError(response=self)

        def json(self):
            return payload

    return Response()


def test_collect_via_cookie_portal_spend_and_session_label(monkeypatch):
    from datetime import date

    from aiuse.collectors import muse as muse_mod

    day = date.today().isoformat()
    seen: list[str] = []

    def fake_get(url, timeout, allow_redirects=True, headers=None):
        seen.append(url)
        if url.endswith("/api/auth/me"):
            return _json_response({"email": "muse-user@example.com"}, url=url)
        if url.endswith("/api/portal/teams"):
            return _json_response({"teams": [{"id": "1483959756871752", "name": "personal"}]}, url=url)
        if url.endswith("/billing-banner"):
            return _json_response(
                {"kind": "free_partial", "remaining_minor_units": 250, "currency": "USD"},
                url=url,
            )
        if "/usage?" in url:
            assert "metric=USAGE_BILLABLE_COST" in url
            return _json_response(
                {
                    "currency": {"code": "USD", "symbol": "$", "format": "{symbol}{amount}", "offset": 100},
                    "series": [
                        {
                            "type": "TOTAL",
                            "data_points": [{"date": day, "amount": "30"}],
                        }
                    ],
                },
                url=url,
            )
        raise AssertionError(url)

    monkeypatch.setattr(requests, "get", fake_get)
    accounts = muse_mod._collect_via_cookie("llm_sess=abc", {}, 5.0)
    assert accounts[0].account == "muse-user@example.com"
    assert accounts[0].balance_usd is None
    assert accounts[0].usage_credits is not None
    assert accounts[0].usage_credits.used == 0.30
    assert accounts[0].billing_kind == BillingKind.PAYG_API
    assert any("/api/auth/me" in url for url in seen)
    assert all("/api/graphql" not in url for url in seen)


def test_collect_via_cookie_portal_free_credits_when_usage_empty(monkeypatch):
    from aiuse.collectors import muse as muse_mod

    def fake_get(url, timeout, allow_redirects=True, headers=None):
        if url.endswith("/api/auth/me"):
            return _json_response({"email": "muse-user@example.com"}, url=url)
        if url.endswith("/api/portal/teams"):
            return _json_response({"teams": [{"id": "99"}]}, url=url)
        if url.endswith("/billing-banner"):
            return _json_response({"kind": "free_untouched", "grant_minor_units": 500}, url=url)
        if "/usage?" in url:
            return _json_response({"series": []}, url=url)
        raise AssertionError(url)

    monkeypatch.setattr(requests, "get", fake_get)
    accounts = muse_mod._collect_via_cookie("dh_sess=abc", {}, 5.0)
    assert accounts[0].balance_usd == 5.0
    assert accounts[0].usage_credits is None
    assert accounts[0].billing_kind == BillingKind.PREPAID_BALANCE


def test_collect_via_cookie_rejected_session_does_not_scrape_html(monkeypatch):
    from aiuse.collectors import muse as muse_mod

    seen: list[str] = []

    def fake_get(url, timeout, allow_redirects=True, headers=None):
        seen.append(url)
        return _json_response({"error": "Not authenticated"}, status_code=401, url=url)

    monkeypatch.setattr(requests, "get", fake_get)
    with pytest.raises(CollectorError, match="api/auth/login"):
        muse_mod._collect_via_cookie("llm_sess=stale", {}, 5.0)
    assert seen == ["https://dev.meta.ai/api/auth/me"]


def test_windows_from_subs_usage_maps_five_hour_and_weekly():
    from aiuse.collectors import muse as muse_mod

    windows = muse_mod._windows_from_subs_usage(
        {
            "is_subs_active": True,
            "subs_tier_name": "Everyday Usage",
            "subs_usage": {
                "window": {
                    "used_percent": 12,
                    "resets_at": 1788431188,
                    "window_duration_mins": 300,
                },
                "weekly": {"used_percent": 4, "resets_at": 1788739200},
            },
        }
    )
    by_label = {window.label: window for window in windows}
    assert set(by_label) == {"Muse 5-hour", "Muse weekly"}
    assert by_label["Muse 5-hour"].used_percent == 12
    assert by_label["Muse 5-hour"].remaining_percent == 88
    assert by_label["Muse 5-hour"].window_minutes == 300
    assert by_label["Muse 5-hour"].resets_at is not None
    assert by_label["Muse weekly"].used_percent == 4
    assert by_label["Muse weekly"].window_minutes == 10080


def test_windows_from_subs_usage_keeps_zero_and_drops_inactive_payload():
    from aiuse.collectors import muse as muse_mod

    untouched = muse_mod._windows_from_subs_usage(
        {"subs_usage": {"window": {"used_percent": 0, "window_duration_mins": 300}}}
    )
    assert untouched[0].used_percent == 0
    assert untouched[0].remaining_percent == 100
    assert muse_mod._windows_from_subs_usage({"is_subs_active": False, "subs_usage": None}) == []
    note = muse_mod._plan_note_from_key_payload({"is_subs_active": False}, [])
    assert note is not None
    assert "no plan usage percent" in note


def test_merge_subscription_windows_promotes_spend_row(monkeypatch):
    from aiuse.collectors import muse as muse_mod

    windows = muse_mod._windows_from_subs_usage(
        {
            "subs_usage": {
                "window": {"used_percent": 20, "window_duration_mins": 300},
                "weekly": {"used_percent": 7},
            }
        }
    )
    monkeypatch.setattr(
        muse_mod,
        "_subscription_windows_for_local_login",
        lambda _timeout: (windows, "Muse Code plan: Everyday Usage."),
    )
    row = AccountUsage(
        source="muse",
        provider="muse",
        billing_kind=BillingKind.PAYG_API,
        usage_credits=UsageCredits(used=0.30, currency="USD"),
        notes=["spent already"],
    )
    merged = muse_mod._merge_subscription_windows([row], 5.0, allow_local=True)
    assert merged[0].billing_kind == BillingKind.SUBSCRIPTION_WINDOW
    assert merged[0].usage_credits is not None
    assert merged[0].usage_credits.used == 0.30
    assert [window.label for window in merged[0].windows] == ["Muse 5-hour", "Muse weekly"]
    assert "Muse Code plan: Everyday Usage." in merged[0].notes

    untouched = AccountUsage(
        source="muse",
        provider="muse",
        billing_kind=BillingKind.PAYG_API,
        usage_credits=UsageCredits(used=1.0, currency="USD"),
    )
    skipped = muse_mod._merge_subscription_windows([untouched], 5.0, allow_local=False)
    assert skipped[0].billing_kind == BillingKind.PAYG_API
    assert skipped[0].windows == []


def test_read_muse_keychain_access_token_skips_security_without_opt_in(monkeypatch):
    from aiuse.collectors import muse as muse_mod

    called = []

    def fake_run(*args, **kwargs):
        called.append(args)
        raise AssertionError("subprocess.run must not be called without opt-in")

    monkeypatch.setattr(muse_mod.subprocess, "run", fake_run)
    # Default: unset
    assert muse_mod._read_muse_keychain_access_token({}) is None
    assert muse_mod._read_muse_keychain_access_token({"AIUSE_MUSE_KEYCHAIN": "0"}) is None
    assert muse_mod._read_muse_keychain_access_token({"AIUSE_MUSE_KEYCHAIN": "false"}) is None
    assert called == []


def test_read_muse_keychain_access_token_runs_security_with_opt_in(monkeypatch):
    from aiuse.collectors import muse as muse_mod

    class FakeCompleted:
        returncode = 0
        stdout = json.dumps({"access_token": "dca:keychain-token"})

    def fake_run(cmd, stdin, capture_output, text, encoding, errors, timeout, check):
        assert cmd[0] == "security"
        assert "ai.meta.dev.credentials" in cmd
        assert stdin is muse_mod.subprocess.DEVNULL
        assert capture_output is True
        assert text is True
        assert encoding == "utf-8"
        assert errors == "replace"
        assert timeout == 5.0
        assert check is False
        return FakeCompleted()

    monkeypatch.setattr(muse_mod.subprocess, "run", fake_run)
    token = muse_mod._read_muse_keychain_access_token({"AIUSE_MUSE_KEYCHAIN": "1"})
    assert token == "dca:keychain-token"


def test_resolve_muse_access_token_precedence(tmp_path):
    from aiuse.collectors import muse as muse_mod

    auth_path = tmp_path / "auth.json"

    # 1. Environment variable override takes highest priority
    token, active = muse_mod._resolve_muse_access_token({"AIUSE_MUSE_ACCESS_TOKEN": "dca:env-token"})
    assert token == "dca:env-token"
    assert active is True

    # 2. auth.json with subs_active: False returns None, False (skip probing)
    auth_path.write_text(
        json.dumps({"providers": {"meta": {"subs_active": False, "access_token": "dca:old"}}}),
        encoding="utf-8",
    )
    token, active = muse_mod._resolve_muse_access_token({"MUSE_AUTH_PATH": str(auth_path)})
    assert token is None
    assert active is False

    # 3. auth.json with inline access_token and active sub
    auth_path.write_text(
        json.dumps({"providers": {"meta": {"subs_active": True, "access_token": "dca:auth-token"}}}),
        encoding="utf-8",
    )
    token, active = muse_mod._resolve_muse_access_token({"MUSE_AUTH_PATH": str(auth_path)})
    assert token == "dca:auth-token"
    assert active is True


def test_subscription_windows_for_local_login_handles_inactive_and_active(monkeypatch, tmp_path):
    from aiuse.collectors import muse as muse_mod

    # Clear cache
    with muse_mod._subs_cache_lock:
        muse_mod._subs_cache.clear()

    auth_path = tmp_path / "auth.json"
    auth_path.write_text(
        json.dumps({"providers": {"meta": {"subs_active": False}}}),
        encoding="utf-8",
    )

    # Inactive subscription: returns empty windows and inactive note without network call
    windows, note = muse_mod._subscription_windows_for_local_login(
        5.0,
        env={"AIUSE_TEST_MUSE_SUBS": "1", "MUSE_AUTH_PATH": str(auth_path)},
    )
    assert windows == []
    assert note is not None
    assert "inactive" in note.lower()

    # Clear cache again
    with muse_mod._subs_cache_lock:
        muse_mod._subs_cache.clear()

    # Active subscription with env token
    fake_payload = {
        "is_subs_active": True,
        "subs_tier_name": "Pro Plan",
        "subs_usage": {
            "window": {"used_percent": 15, "window_duration_mins": 300},
            "weekly": {"used_percent": 5},
        },
    }
    monkeypatch.setattr(muse_mod, "_fetch_muse_code_key", lambda token, timeout: fake_payload)
    windows, note = muse_mod._subscription_windows_for_local_login(
        5.0,
        env={"AIUSE_TEST_MUSE_SUBS": "1", "AIUSE_MUSE_ACCESS_TOKEN": "dca:test"},
    )
    assert len(windows) == 2
    assert note == "Muse Code plan: Pro Plan."


def test_collect_muse_soft_from_key_fallback_passes_env(monkeypatch):
    from aiuse.collectors import muse as muse_mod

    soft_row = AccountUsage(
        source="muse",
        provider="muse",
        billing_kind=BillingKind.PAYG_API,
    )
    captured: list[dict[str, object]] = []

    monkeypatch.setattr(muse_mod, "_collect_via_api_key", lambda *_a, **_k: [soft_row])
    monkeypatch.setattr(muse_mod, "_collect_via_cookie", lambda *_a, **_k: [])

    def fake_merge(accounts, timeout, *, allow_local, env=None):
        captured.append({"accounts": accounts, "timeout": timeout, "allow_local": allow_local, "env": env})
        return accounts

    monkeypatch.setattr(muse_mod, "_merge_subscription_windows", fake_merge)
    custom_env = {"AIUSE_MUSE_API_KEY": "sk-soft-test", "AIUSE_MUSE_COOKIE": "llm_sess=cookieval"}
    result = collect_muse(timeout=7.5, environ=custom_env)
    assert result == [soft_row]
    assert len(captured) == 1
    assert captured[0]["env"] is custom_env
    assert captured[0]["timeout"] == 7.5
    assert captured[0]["allow_local"] is False


def test_muse_cli_auth_path_and_meta_home_edge_cases(tmp_path):
    from aiuse.collectors import muse as muse_mod

    assert muse_mod._muse_cli_auth_path({}) is None
    assert muse_mod._muse_cli_auth_path({"HOME": ""}) is None
    assert muse_mod._muse_cli_auth_path({"HOME": "   "}) is None
    assert muse_mod._muse_cli_auth_path({"HOME": "/valid\x00path"}) is None
    assert muse_mod._muse_cli_auth_path({"MUSE_AUTH_PATH": f"{tmp_path}/auth.json/"}) is None
    assert muse_mod._muse_cli_auth_path({"MUSE_AUTH_PATH": f"{tmp_path}/auth\n.json"}) is None
    assert muse_mod._muse_cli_auth_path({"MUSE_AUTH_PATH": "~/auth.json"}) is None
    assert muse_mod._muse_cli_auth_path({"MUSE_AUTH_PATH": "~/auth.json", "HOME": "   "}) is None
    assert muse_mod._muse_cli_auth_path({"MUSE_AUTH_PATH": "~other/auth.json", "HOME": str(tmp_path)}) is None
    assert muse_mod._muse_cli_auth_path({"MUSE_AUTH_PATH": "~/auth.json", "HOME": str(tmp_path)}) == (
        tmp_path / "auth.json"
    )
    assert muse_mod._muse_cli_auth_path({"XDG_CONFIG_HOME": "~/cfg", "HOME": " "}) is None
    assert muse_mod._muse_cli_auth_path({"XDG_CONFIG_HOME": f"{tmp_path}/cfg\r"}) is None
    assert muse_mod._muse_cli_auth_path({"XDG_CONFIG_HOME": f"{tmp_path}/cfg/", "HOME": ""}) == (
        tmp_path / "cfg" / "muse" / "auth.json"
    )
    assert muse_mod._read_muse_cli_meta({}) == {}
    assert muse_mod._read_muse_cli_meta({"HOME": "   "}) == {}


def test_read_muse_cli_meta_rejects_unsafe_files_and_bad_json(tmp_path):
    import os

    from aiuse.collectors import muse as muse_mod

    real = tmp_path / "real.json"
    real.write_text(json.dumps({"providers": {"meta": {"api_key": "LLM|real"}}}), encoding="utf-8")
    link = tmp_path / "link.json"
    link.symlink_to(real)
    assert muse_mod._read_muse_cli_meta({"MUSE_AUTH_PATH": str(link)}) == {}

    if hasattr(os, "mkfifo"):
        fifo = tmp_path / "fifo.json"
        os.mkfifo(fifo)
        assert muse_mod._read_muse_cli_meta({"MUSE_AUTH_PATH": str(fifo)}) == {}

    oversized = tmp_path / "big.json"
    oversized.write_bytes(b" " * (muse_mod._MAX_AUTH_BYTES + 1))
    assert muse_mod._read_muse_cli_meta({"MUSE_AUTH_PATH": str(oversized)}) == {}

    assert muse_mod._read_muse_cli_meta({"MUSE_AUTH_PATH": f"{real}/"}) == {}

    invalid_utf8 = tmp_path / "bad_utf8.json"
    invalid_utf8.write_bytes(b"\xff\xfe")
    assert muse_mod._read_muse_cli_meta({"MUSE_AUTH_PATH": str(invalid_utf8)}) == {}

    for name, body in (
        ("dup.json", '{"providers": {"meta": {"api_key": "a"}}, "providers": {}}'),
        ("nan.json", '{"providers": {"meta": {"x": NaN}}}'),
        ("inf.json", '{"providers": {"meta": {"x": Infinity}}}'),
        ("huge.json", '{"providers": {"meta": {"x": 1e999}}}'),
        ("deep.json", "[" * 2000 + "]" * 2000),
    ):
        bad = tmp_path / name
        bad.write_text(body, encoding="utf-8")
        assert muse_mod._read_muse_cli_meta({"MUSE_AUTH_PATH": str(bad)}) == {}


def test_keychain_and_secretspec_subprocess_hygiene(monkeypatch, tmp_path):
    from aiuse.collectors import muse as muse_mod

    # Keychain rejects oversized output, non-finite JSON, duplicate keys, and CRLF token.
    for payload_text in (
        "x" * (muse_mod._MAX_KEYCHAIN_BYTES + 1),
        '{"access_token": "dca:a", "access_token": "dca:b"}',
        '{"access_token": "dca:ok", "extra": NaN}',
        '{"access_token": "dca:ok", "extra": 1e999}',
        json.dumps({"access_token": "dca:bad\r\nX-Evil: 1"}),
        json.dumps({"access_token": "dca:bad\n"}),
        json.dumps({"access_token": "dca:bad\x00"}),
        json.dumps({"access_token": "dca:bad\x7f"}),
        json.dumps({"access_token": "dca:bad\x85"}),
    ):
        monkeypatch.setattr(
            muse_mod.subprocess,
            "run",
            lambda *_a, _out=payload_text, **_k: SimpleNamespace(returncode=0, stdout=_out),
        )
        assert muse_mod._read_muse_keychain_access_token({"AIUSE_MUSE_KEYCHAIN": "1"}) is None

    # Secretspec & sudo-secretspec enforce encoding/errors and reject CRLF secrets.
    manifest = tmp_path / "secretspec.toml"
    manifest.write_text("", encoding="utf-8")
    seen_kwargs: list[dict[str, object]] = []

    def fake_bad_run(_cmd, **kwargs):
        seen_kwargs.append(kwargs)
        return SimpleNamespace(returncode=0, stdout="sk-evil\r\nX-Injected: 1\n")

    monkeypatch.setattr(muse_mod.shutil, "which", lambda name: "/usr/bin/secretspec" if name == "secretspec" else None)
    monkeypatch.setattr(muse_mod.subprocess, "run", fake_bad_run)
    assert muse_mod._resolve_key_via_secretspec({"SECRETSPEC_FILE": str(manifest)}, float("nan")) is None
    assert muse_mod._resolve_cookie({"SECRETSPEC_FILE": str(manifest)}, float("inf")) is None
    assert seen_kwargs
    for kw in seen_kwargs:
        assert kw["stdin"] is muse_mod.subprocess.DEVNULL
        assert kw["encoding"] == "utf-8"
        assert kw["errors"] == "replace"
        assert kw["timeout"] == muse_mod._SECRETSPEC_TIMEOUT

    sudo_kwargs: list[dict[str, object]] = []

    def fake_sudo_run(_cmd, **kwargs):
        sudo_kwargs.append(kwargs)
        return SimpleNamespace(returncode=0, stdout="cookie=bad\nInjected: 1\n")

    monkeypatch.setattr(
        muse_mod.shutil,
        "which",
        lambda name: "/usr/bin/sudo-secretspec" if name == "sudo-secretspec" else None,
    )
    monkeypatch.setattr(muse_mod.subprocess, "run", fake_sudo_run)
    assert muse_mod._resolve_via_sudo_secretspec("/usr/bin/sudo-secretspec", -5.0) is None
    assert muse_mod._resolve_cookie({}, 0.0) is None
    for kw in sudo_kwargs:
        assert kw["stdin"] is muse_mod.subprocess.DEVNULL
        assert kw["encoding"] == "utf-8"
        assert kw["errors"] == "replace"
        assert kw["timeout"] == muse_mod._SECRETSPEC_TIMEOUT

    # Guard resolve_manifest_path raising RuntimeError when HOME is blank.
    def boom_manifest(_env):
        raise RuntimeError("Could not determine home directory")

    monkeypatch.setattr(muse_mod.shutil, "which", lambda name: "/usr/bin/secretspec" if name == "secretspec" else None)
    monkeypatch.setattr(muse_mod, "resolve_manifest_path", boom_manifest)
    assert muse_mod._resolve_key_via_secretspec({}, 5.0) is None
    assert muse_mod._resolve_cookie({}, 5.0) is None


def test_header_team_id_and_override_url_validation(monkeypatch):
    from aiuse.collectors import muse as muse_mod

    # Env key/cookie/access_token CRLF injection rejected without fallback.
    assert muse_mod._resolve_key_and_account(
        {"AIUSE_MUSE_API_KEY": "sk-bad\r\nX: 1", "META_API_KEY": "sk-good"}, 5.0
    ) == (
        None,
        None,
    )
    assert muse_mod._resolve_key_and_account({"META_API_KEY": "sk-bad\x00"}, 5.0) == (None, None)
    assert muse_mod._resolve_cookie({"AIUSE_MUSE_COOKIE": "llm_sess=abc\r\nX: 1"}, 5.0) is None
    assert muse_mod._resolve_cookie({"AIUSE_MUSE_COOKIE": "\n"}, 5.0) is None
    assert muse_mod._resolve_muse_access_token(
        {"AIUSE_MUSE_ACCESS_TOKEN": "dca:bad\n", "MUSE_ACCESS_TOKEN": "dca:good"}
    ) == (None, True)
    assert muse_mod._fetch_muse_code_key("dca:bad\r\n", 5.0) is None
    assert muse_mod._api_key_validates("sk-bad\r\n", 5.0) is False

    # team_id delimiter/whitespace/control injection rejected.
    for bad_team in (
        "",
        "   ",
        "123/456",
        "123?a=1",
        "123#frag",
        "123&x=1",
        "123@host",
        "123 456",
        "123\r\n",
        "123\x7f",
    ):
        assert muse_mod._clean_team_id(bad_team) is None
    assert muse_mod._clean_team_id(123) is None
    assert muse_mod._clean_team_id("  1483959756871752  ") == "1483959756871752"

    # AIUSE_MUSE_API_URL scheme/ctrl/whitespace/credential/port checks.
    for bad_url in (
        "",
        "http://api.meta.ai/v1/usage",
        "file:///etc/passwd",
        "https://api.meta.ai/v1/usage\r\n",
        "https://api.meta.ai/v1/bad path",
        "https://user:pass@api.meta.ai/v1/usage",
        "https://user@api.meta.ai/v1/usage",
        "https://",
        "https://api.meta.ai:notaport/v1/usage",
    ):
        with pytest.raises(CollectorError):
            muse_mod._clean_override_url(bad_url)
    assert muse_mod._clean_override_url("https://api.meta.ai/v1/usage") == "https://api.meta.ai/v1/usage"

    # Portal and legacy reject poisoned team_id env.
    monkeypatch.setattr(
        requests,
        "get",
        lambda url, **_k: _json_response(
            {"email": "u@example.com"} if url.endswith("/api/auth/me") else {"teams": [{"id": "99"}]},
            url=url,
        ),
    )
    with pytest.raises(CollectorError, match="AIUSE_MUSE_TEAM_ID"):
        muse_mod._collect_via_portal("llm_sess=valid", {"AIUSE_MUSE_TEAM_ID": "99/evil"}, 5.0)
    with pytest.raises(CollectorError, match="AIUSE_MUSE_TEAM_ID"):
        muse_mod._collect_via_legacy_cookie("llm_sess=valid", {"AIUSE_MUSE_TEAM_ID": "99&evil"}, 5.0)


def test_safe_timeout_and_secret_scrubbing(monkeypatch):
    from aiuse.collectors import muse as muse_mod

    for bad_timeout in (float("nan"), float("inf"), float("-inf"), 0, -1.5, True, False, 10**400, "10", None):
        assert muse_mod._safe_timeout(bad_timeout) == muse_mod._DEFAULT_TIMEOUT
    assert muse_mod._safe_timeout(12) == 12.0
    assert muse_mod._safe_timeout(0.25) == 0.25

    assert muse_mod._scrub_secrets("leak sk-supersecret here", "sk-supersecret") == "leak [REDACTED] here"
    assert muse_mod._scrub_secrets("abc", "abc") == "[REDACTED]"
    assert muse_mod._scrub_secrets("HTTP 401 rejected", "401") == "HTTP 401 rejected"

    secret_key = "sk-very-secret-key-value"
    secret_cookie = "llm_sess=very-secret-cookie-value"

    # 401 error row scrubs key/cookie and strips control chars.
    monkeypatch.setattr(
        muse_mod,
        "_collect_via_api_key",
        lambda *_a, **_k: (_ for _ in ()).throw(CollectorError(f"HTTP 401\r\nbad {secret_key}")),
    )
    rows = collect_muse(environ={"AIUSE_MUSE_API_KEY": secret_key})
    assert len(rows) == 1
    assert rows[0].error is not None
    assert secret_key not in rows[0].error
    assert "\r" not in rows[0].error and "\n" not in rows[0].error
    assert "[REDACTED]" in rows[0].error
    assert all(secret_key not in note for note in rows[0].notes)

    # Dual failure raises scrubbed CollectorError.
    monkeypatch.setattr(
        muse_mod,
        "_collect_via_cookie",
        lambda *_a, **_k: (_ for _ in ()).throw(CollectorError(f"cookie failed {secret_cookie}\x00")),
    )
    with pytest.raises(CollectorError) as exc_info:
        collect_muse(environ={"AIUSE_MUSE_API_KEY": secret_key, "AIUSE_MUSE_COOKIE": secret_cookie})
    message = str(exc_info.value)
    assert secret_key not in message
    assert secret_cookie not in message
    assert "\x00" not in message
    assert message.count("[REDACTED]") == 2


def test_post_muse_graphql_and_json_error_guards(monkeypatch):
    from aiuse.collectors import muse as muse_mod

    # Non-finite variables rejected by allow_nan=False.
    with pytest.raises(CollectorError, match="variables"):
        muse_mod._post_muse_graphql(
            "llm_sess=secretcookie",
            "lsdtoken123",
            "dtsgtoken123",
            "1483959756871752",
            5.0,
            doc_id="1",
            friendly="TestQuery",
            variables={"bad": float("nan")},
        )

    # CRLF cookie/lsd/team_id rejected.
    with pytest.raises(CollectorError):
        muse_mod._post_muse_graphql(
            "llm_sess=bad\r\n",
            "lsd",
            "dtsg",
            "123",
            5.0,
            doc_id="1",
            friendly="TestQuery",
            variables={},
        )
    with pytest.raises(CollectorError):
        muse_mod._post_muse_graphql(
            "llm_sess=good",
            "lsd\r\n",
            "dtsg",
            "123",
            5.0,
            doc_id="1",
            friendly="TestQuery",
            variables={},
        )
    with pytest.raises(CollectorError):
        muse_mod._post_muse_graphql(
            "llm_sess=good",
            "lsd",
            "dtsg",
            "123/evil",
            5.0,
            doc_id="1",
            friendly="TestQuery",
            variables={},
        )

    # Non-list errors (dict/str/int) + secret scrubbing + control-char sanitization.
    cookie = "llm_sess=graphqlsecretcookie"
    for errs in (
        {"message": f"boom\r\n{cookie}\x00"},
        f"string-err\t{cookie}",
        42,
        [{"message": f"list-err\n{cookie}"}],
    ):

        class ErrResp:
            status_code = 200

            def __init__(self, _errs=errs):
                self._errs = _errs
                self.text = json.dumps({"errors": _errs})

            def raise_for_status(self):
                pass

            def json(self):
                return {"errors": self._errs}

        monkeypatch.setattr(requests, "post", lambda *_a, _r=ErrResp(), **_k: _r)
        with pytest.raises(CollectorError) as exc_info:
            muse_mod._post_muse_graphql(
                cookie,
                "lsdtoken123",
                "dtsgtoken123",
                "1483959756871752",
                5.0,
                doc_id="1",
                friendly="TestQuery",
                variables={"ok": 1},
            )
        err_text = str(exc_info.value)
        assert cookie not in err_text
        assert "\r" not in err_text and "\n" not in err_text and "\x00" not in err_text

    # RecursionError on resp.json() handled across HTTP helpers.
    class RecurResp:
        status_code = 200
        url = "https://dev.meta.ai/api/auth/me"
        text = "[[["

        def raise_for_status(self):
            pass

        def json(self):
            raise RecursionError("too deep")

    monkeypatch.setattr(requests, "post", lambda *_a, **_k: RecurResp())
    with pytest.raises(CollectorError, match="invalid JSON"):
        muse_mod._post_muse_graphql(
            "llm_sess=good",
            "lsd",
            "dtsg",
            "123",
            5.0,
            doc_id="1",
            friendly="TestQuery",
            variables={},
        )
    assert muse_mod._fetch_muse_code_key("dca:good", 5.0) is None

    monkeypatch.setattr(requests, "get", lambda *_a, **_k: RecurResp())
    with pytest.raises(CollectorError, match="invalid JSON"):
        muse_mod._fetch_json("https://api.meta.ai/v1/usage", "sk-good", 5.0)
    with pytest.raises(muse_mod._PortalUnavailable):
        muse_mod._portal_get("llm_sess=good", "/api/auth/me", 5.0)


def test_numeric_and_timestamp_guards(monkeypatch):
    import math

    from aiuse.collectors import muse as muse_mod

    # _minor_to_usd and _pe_currency_usd
    assert muse_mod._minor_to_usd(True) is None
    assert muse_mod._minor_to_usd(float("nan")) is None
    assert muse_mod._minor_to_usd(float("inf")) is None
    assert muse_mod._minor_to_usd(10**400) is None
    assert muse_mod._minor_to_usd(100, offset=0) is None
    assert muse_mod._minor_to_usd(100, offset=-10) is None
    assert muse_mod._minor_to_usd(100, offset=True) is None
    assert muse_mod._minor_to_usd(100, offset=float("nan")) is None
    neg_zero = muse_mod._minor_to_usd(-0.0)
    assert neg_zero == 0.0 and math.copysign(1.0, neg_zero) == 1.0

    assert muse_mod._pe_currency_usd(True) is None
    assert muse_mod._pe_currency_usd({"amount_with_offset": False}) is None
    assert muse_mod._pe_currency_usd({"amount_with_offset": float("nan")}) is None
    assert muse_mod._pe_currency_usd({"amount_with_offset": float("inf")}) is None
    assert muse_mod._pe_currency_usd({"amount_with_offset": 10**400}) is None
    assert muse_mod._free_remaining_usd({"kind": "free_partial", "remaining_minor_units": True}) is None

    # _balance_from_payload, _usage_credits_from_payload, _windows_from_payload
    assert muse_mod._balance_from_payload({"total_credits": True, "total_usage": False}) is None
    assert muse_mod._balance_from_payload({"balance": float("nan")}) is None
    assert muse_mod._balance_from_payload({"balance": float("inf")}) is None
    assert muse_mod._balance_from_payload({"balance": 10**400}) is None
    assert muse_mod._balance_from_payload({"total_credits": 1e308, "total_usage": -1e308}) is None

    assert muse_mod._usage_credits_from_payload({"used": True, "limit": False}) is None
    assert muse_mod._usage_credits_from_payload({"used": float("nan"), "limit": float("inf")}) is None
    assert muse_mod._usage_credits_from_payload({"used": 10**400}) is None
    overflow_accounts = muse_mod._account_from_payload(
        {"used": -1e308, "limit": 1e308},
        "https://api.meta.ai/v1/usage",
    )
    assert overflow_accounts[0].usage_credits is not None
    assert overflow_accounts[0].usage_credits.remaining is None

    assert (
        muse_mod._windows_from_payload(
            {
                "limits": [
                    {"type": "five_hour", "percentUsed": True},
                    {"type": "five_hour", "percentUsed": float("nan")},
                    {"type": "five_hour", "percentUsed": float("inf")},
                    {"type": "five_hour", "percentUsed": 10**400},
                    {"type": "five_hour", "used": True, "limit": 100},
                ]
            }
        )
        == []
    )
    valid_windows = muse_mod._windows_from_payload(
        {"limits": [{"type": "five_hour", "percentUsed": -0.0, "window_minutes": float("nan")}]}
    )
    assert len(valid_windows) == 1
    assert math.copysign(1.0, valid_windows[0].used_percent) == 1.0
    assert valid_windows[0].window_minutes == 300

    # _quota_window_from_subs_spec
    assert muse_mod._quota_window_from_subs_spec({"used_percent": True}, label="Muse", minutes=300) is None
    assert muse_mod._quota_window_from_subs_spec({"used_percent": float("nan")}, label="Muse", minutes=300) is None
    assert muse_mod._quota_window_from_subs_spec({"used_percent": 10**400}, label="Muse", minutes=300) is None
    spec_win = muse_mod._quota_window_from_subs_spec(
        {"used_percent": 25, "window_duration_mins": float("inf"), "resets_at": 1e20},
        label="Muse 5-hour",
        minutes=300,
    )
    assert spec_win is not None
    assert spec_win.window_minutes == 300
    assert spec_win.resets_at is None

    # _epoch_to_utc
    for bad_ts in (True, False, float("nan"), float("inf"), float("-inf"), 10**400, 1e20, -1, 0):
        assert muse_mod._epoch_to_utc(bad_ts) is None

    # _accounts_from_legacy_billing_info rejects bool/NaN/inf/10**400
    with pytest.raises(CollectorError):
        muse_mod._accounts_from_legacy_billing_info(
            {"balance": True, "credit_limit": float("nan"), "remaining_budget": 10**400},
            {},
            "https://dev.meta.ai/api/graphql/",
        )

    # _subscription_windows_for_local_login handles non-finite/bool cached_at without crashing
    for bad_at in (True, float("nan"), float("inf")):
        with muse_mod._subs_cache_lock:
            muse_mod._subs_cache["at"] = bad_at
            muse_mod._subs_cache["payload"] = {
                "subs_usage": {"window": {"used_percent": 99, "window_duration_mins": 300}}
            }
        monkeypatch.setattr(muse_mod, "_fetch_muse_code_key", lambda _t, _to: None)
        windows, _note = muse_mod._subscription_windows_for_local_login(
            float("nan"),
            env={"AIUSE_TEST_MUSE_SUBS": "1", "AIUSE_MUSE_ACCESS_TOKEN": "dca:test"},
        )
        assert windows == []


def test_collect_via_api_key_scrubs_override_url_secrets_in_notes_and_errors(monkeypatch):
    from aiuse.collectors import muse as muse_mod

    secret = "SUPERSECRETKEY123"
    query_url = f"https://example.com/u?k={secret}#frag-{secret}"
    path_url = f"https://example.com/{secret}/u?k={secret}"

    class OkResp:
        status_code = 200

        def __init__(self, payload: dict):
            self.text = json.dumps(payload)
            self._payload = payload

        def raise_for_status(self):
            pass

        def json(self):
            return self._payload

    for payload in (
        {"balance": 12.5},
        {"limits": [{"type": "five_hour", "percentUsed": 10.0}]},
        {"used": 2.0, "limit": 10.0},
    ):
        for target_url in (query_url, path_url):
            monkeypatch.setattr(requests, "get", lambda *_a, _p=payload, **_k: OkResp(_p))
            rows = muse_mod._collect_via_api_key(
                secret,
                {"AIUSE_MUSE_API_URL": target_url},
                10.0,
            )
            assert len(rows) == 1
            assert rows[0].error is None
            assert all(secret not in note for note in rows[0].notes)
            assert "?k=" not in " ".join(rows[0].notes)
            assert "#frag-" not in " ".join(rows[0].notes)

    monkeypatch.setattr(requests, "get", lambda *_a, **_k: OkResp({"unknown": 1}))
    with pytest.raises(CollectorError) as exc_info:
        muse_mod._collect_via_api_key(secret, {"AIUSE_MUSE_API_URL": query_url}, 10.0)
    assert secret not in str(exc_info.value)
    assert "?k=" not in str(exc_info.value)

    # Direct calls to _account_from_payload and _accounts_from_muse_cookie_payloads strip query/fragment too.
    direct_rows = muse_mod._account_from_payload({"balance": 5.0}, query_url)
    assert all(secret not in note and "?k=" not in note for note in direct_rows[0].notes)

    cookie_rows = muse_mod._accounts_from_muse_cookie_payloads(
        {
            "data": {
                "team": {
                    "free_money_remaining_currency_amount": {"amount_with_offset": "500"},
                }
            }
        },
        spend_usd=None,
        spend_raw=None,
        url=query_url,
    )
    assert all(secret not in note and "?k=" not in note for note in cookie_rows[0].notes)


def test_http_json_decoders_reject_nonfinite_and_duplicate_keys(monkeypatch):
    from aiuse.collectors import muse as muse_mod

    class RawTextResp:
        status_code = 200
        url = "https://dev.meta.ai/api/auth/me"

        def __init__(self, body: str):
            self.text = body

        def raise_for_status(self):
            pass

        def json(self):
            return {"balance": 10.0}

    class JsonOnlyResp:
        status_code = 200
        url = "https://dev.meta.ai/api/auth/me"

        def __init__(self, payload: object):
            self._payload = payload

        def raise_for_status(self):
            pass

        def json(self):
            return self._payload

    bad_texts = (
        '{"balance": 10.0, "extra": 1e999}',
        '{"balance": 10.0, "extra": NaN}',
        '{"balance": 10.0, "extra": Infinity}',
        '{"balance": 10.0, "balance": 20.0}',
    )
    cyclic: dict[str, object] = {}
    cyclic["self"] = cyclic
    bad_objects: tuple[object, ...] = (
        {"balance": 10.0, "extra": float("inf")},
        {"balance": 10.0, "extra": float("-inf")},
        {"balance": 10.0, "extra": float("nan")},
        cyclic,
    )
    bad_responses = [RawTextResp(body) for body in bad_texts] + [JsonOnlyResp(obj) for obj in bad_objects]

    for resp in bad_responses:
        monkeypatch.setattr(requests, "get", lambda *_a, _r=resp, **_k: _r)
        with pytest.raises(muse_mod._PortalUnavailable):
            muse_mod._portal_get("llm_sess=good", "/api/auth/me", 5.0)
        assert muse_mod._portal_get("llm_sess=good", "/api/portal/teams/1/billing-banner", 5.0, missing_ok=True) is None
        with pytest.raises(CollectorError, match="invalid JSON"):
            muse_mod._fetch_json("https://api.meta.ai/v1/usage", "sk-good", 5.0)

        monkeypatch.setattr(requests, "post", lambda *_a, _r=resp, **_k: _r)
        with pytest.raises(CollectorError, match="invalid JSON"):
            muse_mod._post_muse_graphql(
                "llm_sess=good",
                "lsd",
                "dtsg",
                "123",
                5.0,
                doc_id="1",
                friendly="TestQuery",
                variables={},
            )
        assert muse_mod._fetch_muse_code_key("dca:good", 5.0) is None


def test_subprocess_rejects_non_int_returncode_and_graphql_rejects_bad_dtsg(monkeypatch, tmp_path):
    from aiuse.collectors import muse as muse_mod

    manifest = tmp_path / "secretspec.toml"
    manifest.write_text("", encoding="utf-8")

    for bad_rc in (False, True, 0.0, "0"):
        monkeypatch.setattr(
            muse_mod.subprocess,
            "run",
            lambda *_a, _rc=bad_rc, **_k: SimpleNamespace(
                returncode=_rc,
                stdout=json.dumps({"access_token": "dca:should-reject"}),
            ),
        )
        assert muse_mod._read_muse_keychain_access_token({"AIUSE_MUSE_KEYCHAIN": "1"}) is None

        monkeypatch.setattr(
            muse_mod.subprocess,
            "run",
            lambda *_a, _rc=bad_rc, **_k: SimpleNamespace(returncode=_rc, stdout="sk-should-reject\n"),
        )
        monkeypatch.setattr(
            muse_mod.shutil, "which", lambda name: "/usr/bin/secretspec" if name == "secretspec" else None
        )
        assert muse_mod._resolve_key_via_secretspec({"SECRETSPEC_FILE": str(manifest)}, 5.0) is None
        assert muse_mod._resolve_cookie({"SECRETSPEC_FILE": str(manifest)}, 5.0) is None

        monkeypatch.setattr(
            muse_mod.shutil,
            "which",
            lambda name: "/usr/bin/sudo-secretspec" if name == "sudo-secretspec" else None,
        )
        assert muse_mod._resolve_via_sudo_secretspec("/usr/bin/sudo-secretspec", 5.0) is None
        assert muse_mod._resolve_cookie({}, 5.0) is None

    for bad_dtsg in ("dtsg\r\nX-Evil: 1", "dtsg\n", "dtsg\x00", "", "   "):
        with pytest.raises(CollectorError, match="fb_dtsg"):
            muse_mod._post_muse_graphql(
                "llm_sess=good",
                "lsd",
                bad_dtsg,
                "123",
                5.0,
                doc_id="1",
                friendly="TestQuery",
                variables={},
            )
