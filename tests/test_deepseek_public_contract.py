"""Offline contract tests for the shipped native DeepSeek collector (issue #16).

Complements ``tests/test_deepseek.py`` using fake credentials and mocked HTTP /
SecretSpec calls only (never hits the live DeepSeek API). Contracts exercised
against https://api-docs.deepseek.com/api/get-user-balance:

- empty, zero, and negative balance handling (and current clamping semantics),
- dual-currency / non-USD / optional-field payload normalization and schema check,
- credential precedence (env over SecretSpec), SecretSpec invocation/timeout/
  opt-out, and bearer-key redaction across rows, HTTP 403, and RequestException,
- prepaid informational row preservation end-to-end (``n_a`` / non-suggestible),
- CodexBar cross-check selection, agreement, disagreement, and peer error paths.
"""

from __future__ import annotations

import json
import subprocess
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest
import requests

from aiuse.analysis.ranking import alert_priority_band
from aiuse.analysis.suggest import pick_suggestion
from aiuse.analysis.use_or_lose import analyze_use_or_lose
from aiuse.collectors.base import CollectorError
from aiuse.collectors.deepseek import collect_deepseek
from aiuse.collectors.runner import _has_live_data, _select_and_cross_check
from aiuse.models import AccountUsage, BillingKind, Snapshot, Urgency
from aiuse.secretspec import ensure_manifest

ROOT = Path(__file__).resolve().parents[1]
ACCOUNT_SCHEMA = ROOT / "docs" / "shared-quota-semantics" / "schemas" / "account.schema.json"
FAKE_ENV_KEY = "sk-ds-fake-env-0000000000"
FAKE_SECRET_KEY = "sk-ds-fake-secret-1111111111"
_NOW = datetime(2026, 12, 19, 12, 0, 0, tzinfo=timezone.utc)
_BAND_NAMES = {0: "error", 1: "empty", 2: "n_a", 3: "slow", 4: "mid", 5: "use"}


class _FakeResponse:
    def __init__(self, payload: object, status_code: int = 200) -> None:
        self._payload = payload
        self.status_code = status_code
        self.text = f"raw body containing {FAKE_ENV_KEY}"

    def json(self) -> object:
        if isinstance(self._payload, Exception):
            raise self._payload
        return self._payload

    def raise_for_status(self) -> None:
        if self.status_code >= 400:
            raise requests.HTTPError(f"HTTP {self.status_code} {FAKE_ENV_KEY}", response=self)


def _serve(monkeypatch: pytest.MonkeyPatch, payload: object, status_code: int = 200) -> list[tuple[str, dict, float]]:
    calls: list[tuple[str, dict, float]] = []

    def fake_get(url: str, timeout: float, headers: dict[str, str]) -> _FakeResponse:
        calls.append((url, headers, timeout))
        return _FakeResponse(payload, status_code=status_code)

    monkeypatch.setattr(requests, "get", fake_get)
    return calls


def test_empty_balance_infos_raises_collector_error(monkeypatch: pytest.MonkeyPatch) -> None:
    _serve(monkeypatch, {"is_available": False, "balance_infos": []})
    with pytest.raises(CollectorError, match="no numeric total_balance"):
        collect_deepseek(environ={"AIUSE_DEEPSEEK_API_KEY": FAKE_ENV_KEY})


def test_zero_usd_balance_preserves_live_prepaid_row(monkeypatch: pytest.MonkeyPatch) -> None:
    jsonschema = pytest.importorskip("jsonschema")
    _serve(
        monkeypatch,
        {
            "is_available": False,
            "balance_infos": [
                {
                    "currency": "USD",
                    "total_balance": "0.00",
                    "granted_balance": "0.00",
                    "topped_up_balance": "0.00",
                }
            ],
        },
    )
    [account] = collect_deepseek(environ={"AIUSE_DEEPSEEK_API_KEY": FAKE_ENV_KEY})
    assert account.billing_kind == BillingKind.PREPAID_BALANCE
    assert account.balance_usd == 0.0
    assert account.credits_remaining is None
    assert _has_live_data(account) is True
    assert any("0.00 USD total, 0.00 topped up, 0.00 granted." in note for note in account.notes)
    assert any("is_available: false" in note for note in account.notes)
    schema = json.loads(ACCOUNT_SCHEMA.read_text(encoding="utf-8"))
    serialized = account.to_dict()
    jsonschema.Draft202012Validator(schema).validate(serialized)
    assert "raw" not in serialized


def test_negative_balances_clamp_to_zero(monkeypatch: pytest.MonkeyPatch) -> None:
    _serve(monkeypatch, {"is_available": False, "balance_infos": [{"currency": "USD", "total_balance": "-1.25"}]})
    [usd_account] = collect_deepseek(environ={"AIUSE_DEEPSEEK_API_KEY": FAKE_ENV_KEY})
    assert usd_account.balance_usd == 0.0
    assert usd_account.credits_remaining is None

    _serve(monkeypatch, {"is_available": False, "balance_infos": [{"currency": "CNY", "total_balance": "-0.75"}]})
    [cny_account] = collect_deepseek(environ={"AIUSE_DEEPSEEK_API_KEY": FAKE_ENV_KEY})
    assert cny_account.balance_usd is None
    assert cny_account.credits_remaining == 0.0


def test_dual_currency_prefers_usd_without_conversion_or_summing(monkeypatch: pytest.MonkeyPatch) -> None:
    _serve(
        monkeypatch,
        {
            "is_available": True,
            "extra_field": "ignored",
            "balance_infos": [
                "not-a-dict",
                {"currency": "", "total_balance": "999.00"},
                {"currency": " cny ", "total_balance": "100.00"},
                {
                    "currency": " usd ",
                    "total_balance": "12.50",
                    "granted_balance": "n/a",
                    "topped_up_balance": "12.50",
                },
            ],
        },
    )
    [account] = collect_deepseek(environ={"AIUSE_DEEPSEEK_API_KEY": FAKE_ENV_KEY})
    assert account.balance_usd == 12.5
    assert account.credits_remaining is None
    cny_note = next(note for note in account.notes if "CNY total" in note)
    usd_note = next(note for note in account.notes if "USD total" in note)
    assert account.notes.index(cny_note) < account.notes.index(usd_note)
    assert cny_note == "DeepSeek balance: 100.00 CNY total."
    assert usd_note == "DeepSeek balance: 12.50 USD total, 12.50 topped up."
    assert "raw" not in account.to_dict()


def test_other_currency_stays_in_credits_remaining(monkeypatch: pytest.MonkeyPatch) -> None:
    _serve(monkeypatch, {"is_available": True, "balance_infos": [{"currency": "eur", "total_balance": "25.00"}]})
    [account] = collect_deepseek(environ={"AIUSE_DEEPSEEK_API_KEY": FAKE_ENV_KEY})
    assert account.balance_usd is None
    assert account.credits_remaining == 25.0
    assert any("25.00 EUR total" in note for note in account.notes)


def test_env_var_takes_precedence_over_secretspec(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("AIUSE_DEEPSEEK_API_KEY", f"  {FAKE_ENV_KEY}  ")
    monkeypatch.setattr("aiuse.collectors.deepseek.shutil.which", lambda _name: "/usr/bin/secretspec")
    monkeypatch.setattr(
        "aiuse.collectors.deepseek.subprocess.run",
        lambda *a, **k: pytest.fail("secretspec must not run when AIUSE_DEEPSEEK_API_KEY is set"),
    )
    calls = _serve(monkeypatch, {"is_available": True, "balance_infos": [{"currency": "USD", "total_balance": "5.00"}]})
    [account] = collect_deepseek(timeout=15)
    assert calls[0][1]["Authorization"] == f"Bearer {FAKE_ENV_KEY}"
    assert FAKE_ENV_KEY not in str(account)
    assert FAKE_ENV_KEY not in json.dumps(account.to_dict())


def test_secretspec_fallback_redacts_key_and_caps_timeout(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    manifest = tmp_path / "secretspec.toml"
    ensure_manifest(manifest)
    assert "DEEPSEEK_API_KEY = {" in manifest.read_text(encoding="utf-8")
    assert "required = false" in manifest.read_text(encoding="utf-8").split("DEEPSEEK_API_KEY")[1].splitlines()[0]

    monkeypatch.setenv("AIUSE_DEEPSEEK_API_KEY", "   ")
    monkeypatch.setenv("SECRETSPEC_FILE", str(manifest))
    monkeypatch.setattr("aiuse.collectors.deepseek.shutil.which", lambda _name: "/usr/bin/secretspec")

    seen: list[tuple[list[str], dict[str, object]]] = []

    def fake_run(command: list[str], **kwargs: object) -> SimpleNamespace:
        seen.append((command, kwargs))
        return SimpleNamespace(returncode=0, stdout=f"{FAKE_SECRET_KEY}\n")

    monkeypatch.setattr("aiuse.collectors.deepseek.subprocess.run", fake_run)
    calls = _serve(
        monkeypatch, {"is_available": True, "balance_infos": [{"currency": "USD", "total_balance": "15.00"}]}
    )

    [account] = collect_deepseek(timeout=45)
    assert len(seen) == 1
    cmd, kwargs = seen[0]
    assert cmd == [
        "/usr/bin/secretspec",
        "get",
        "--file",
        str(manifest),
        "--reason",
        "aiuse DeepSeek balance collection",
        "DEEPSEEK_API_KEY",
    ]
    assert FAKE_SECRET_KEY not in " ".join(cmd)
    assert kwargs["stdin"] is subprocess.DEVNULL
    assert kwargs["stderr"] is subprocess.DEVNULL
    assert kwargs["timeout"] == 5.0
    assert calls[0][1]["Authorization"] == f"Bearer {FAKE_SECRET_KEY}"
    assert FAKE_SECRET_KEY not in str(account)
    assert FAKE_SECRET_KEY not in json.dumps(account.to_dict())


@pytest.mark.parametrize(
    ("which_val", "run_side_effect"),
    [
        (None, None),
        ("/usr/bin/secretspec", SimpleNamespace(returncode=1, stdout=FAKE_SECRET_KEY)),
        ("/usr/bin/secretspec", SimpleNamespace(returncode=0, stdout="   \n")),
        ("/usr/bin/secretspec", OSError("missing binary")),
        ("/usr/bin/secretspec", subprocess.TimeoutExpired(cmd=["secretspec"], timeout=5.0)),
    ],
)
def test_secretspec_unavailable_or_failing_opts_out_quietly(
    monkeypatch: pytest.MonkeyPatch,
    which_val: str | None,
    run_side_effect: object,
) -> None:
    monkeypatch.delenv("AIUSE_DEEPSEEK_API_KEY", raising=False)
    monkeypatch.setattr("aiuse.collectors.deepseek.shutil.which", lambda _name: which_val)
    monkeypatch.setattr(requests, "get", lambda *a, **k: pytest.fail("no request when key resolution fails"))

    def fake_run(*_args: object, **_kwargs: object) -> object:
        if isinstance(run_side_effect, Exception):
            raise run_side_effect
        return run_side_effect

    monkeypatch.setattr("aiuse.collectors.deepseek.subprocess.run", fake_run)
    assert collect_deepseek() == []


def test_http_403_and_errors_redact_key(monkeypatch: pytest.MonkeyPatch) -> None:
    _serve(monkeypatch, {"error": f"forbidden {FAKE_ENV_KEY}"}, status_code=403)
    [account] = collect_deepseek(environ={"AIUSE_DEEPSEEK_API_KEY": FAKE_ENV_KEY})
    assert account.provider == "deepseek"
    assert account.source == "deepseek"
    assert account.billing_kind == BillingKind.PREPAID_BALANCE
    assert account.error is not None and "HTTP 403" in account.error
    assert "AIUSE_DEEPSEEK_API_KEY" in account.error and "DEEPSEEK_API_KEY" in account.error
    assert FAKE_ENV_KEY not in account.error
    assert FAKE_ENV_KEY not in json.dumps(account.to_dict())

    def fail_conn(*_args: object, **_kwargs: object) -> None:
        raise requests.ConnectionError(f"failed with Authorization: Bearer {FAKE_ENV_KEY}")

    monkeypatch.setattr(requests, "get", fail_conn)
    with pytest.raises(CollectorError, match="ConnectionError") as exc_info:
        collect_deepseek(environ={"AIUSE_DEEPSEEK_API_KEY": FAKE_ENV_KEY})
    assert FAKE_ENV_KEY not in str(exc_info.value)

    _serve(monkeypatch, {"error": FAKE_ENV_KEY}, status_code=502)
    with pytest.raises(CollectorError, match="HTTP 502") as http_exc:
        collect_deepseek(environ={"AIUSE_DEEPSEEK_API_KEY": FAKE_ENV_KEY})
    assert FAKE_ENV_KEY not in str(http_exc.value)


def test_native_usd_balance_stays_informational_prepaid_row(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("aiuse.analysis.use_or_lose.utcnow", lambda: _NOW)
    monkeypatch.setattr("aiuse.models.utcnow", lambda: _NOW)
    _serve(
        monkeypatch,
        {
            "is_available": True,
            "balance_infos": [
                {
                    "currency": "USD",
                    "total_balance": "42.00",
                    "granted_balance": "2.00",
                    "topped_up_balance": "40.00",
                }
            ],
        },
    )
    [account] = collect_deepseek(environ={"AIUSE_DEEPSEEK_API_KEY": FAKE_ENV_KEY})
    alerts = analyze_use_or_lose(
        Snapshot(collected_at=_NOW, accounts=[account]),
        {"analysis": {"scoring_mode": "pace", "learn_from_history": False}},
    )
    assert len(alerts) == 1
    assert alerts[0].kind == "prepaid"
    assert alerts[0].urgency == Urgency.INFO
    assert alerts[0].score == 0.0
    assert _BAND_NAMES[alert_priority_band(alerts[0])] == "n_a"
    assert pick_suggestion(alerts) is None


@pytest.mark.parametrize(
    ("currency", "total", "is_available"),
    [
        ("USD", "4.99", True),
        ("USD", "0.00", False),
        ("CNY", "110.00", True),
    ],
)
def test_sub_threshold_zero_and_cny_never_alert_or_suggest(
    monkeypatch: pytest.MonkeyPatch,
    currency: str,
    total: str,
    is_available: bool,
) -> None:
    monkeypatch.setattr("aiuse.analysis.use_or_lose.utcnow", lambda: _NOW)
    monkeypatch.setattr("aiuse.models.utcnow", lambda: _NOW)
    _serve(
        monkeypatch,
        {"is_available": is_available, "balance_infos": [{"currency": currency, "total_balance": total}]},
    )
    [account] = collect_deepseek(environ={"AIUSE_DEEPSEEK_API_KEY": FAKE_ENV_KEY})
    alerts = analyze_use_or_lose(
        Snapshot(collected_at=_NOW, accounts=[account]),
        {"analysis": {"scoring_mode": "pace", "learn_from_history": False}},
    )
    assert alerts == []
    assert pick_suggestion(alerts) is None


def test_cross_check_consistent_within_tolerance() -> None:
    codexbar = AccountUsage(
        source="codexbar", provider="deepseek", billing_kind=BillingKind.PREPAID_BALANCE, balance_usd=10.40
    )
    native = AccountUsage(
        source="deepseek", provider="deepseek", billing_kind=BillingKind.PREPAID_BALANCE, balance_usd=10.00
    )
    selected, checks = _select_and_cross_check([codexbar, native], cswap_authoritative=True)
    assert [a.source for a in selected] == ["deepseek"]
    [check] = [c for c in checks if c.provider == "deepseek"]
    assert check.status == "consistent"
    assert check.sources == ["CodexBar", "DeepSeek (native)"]
    assert "1 overlapping live quota measurement" in check.message


def test_cross_check_surfaces_balance_disagreement() -> None:
    codexbar = AccountUsage(
        source="codexbar", provider="deepseek", billing_kind=BillingKind.PREPAID_BALANCE, balance_usd=12.50
    )
    native = AccountUsage(
        source="deepseek", provider="deepseek", billing_kind=BillingKind.PREPAID_BALANCE, balance_usd=10.00
    )
    selected, checks = _select_and_cross_check([codexbar, native], cswap_authoritative=True)
    assert [a.source for a in selected] == ["deepseek"]
    [check] = [c for c in checks if c.provider == "deepseek"]
    assert check.status == "warning"
    assert "$2.50" in check.message
    assert "codexbar $12.50" in check.message
    assert "deepseek $10.00" in check.message


def test_cross_check_warns_when_codexbar_errors_while_native_is_live() -> None:
    codexbar = AccountUsage(
        source="codexbar",
        provider="deepseek",
        billing_kind=BillingKind.PREPAID_BALANCE,
        error="codexbar timed out",
    )
    native = AccountUsage(
        source="deepseek", provider="deepseek", billing_kind=BillingKind.PREPAID_BALANCE, balance_usd=10.00
    )
    selected, checks = _select_and_cross_check([codexbar, native], cswap_authoritative=True)
    assert [a.source for a in selected] == ["deepseek"]
    [check] = [c for c in checks if c.provider == "deepseek"]
    assert check.status == "warning"
    assert "codexbar timed out" in check.message


def test_cross_check_cny_only_vs_codexbar_usd_pins_zero_overlap_behavior() -> None:
    """Pins current runner behavior: CNY-only native vs USD CodexBar has no USD overlap."""
    codexbar = AccountUsage(
        source="codexbar", provider="deepseek", billing_kind=BillingKind.PREPAID_BALANCE, balance_usd=15.00
    )
    native = AccountUsage(
        source="deepseek",
        provider="deepseek",
        billing_kind=BillingKind.PREPAID_BALANCE,
        balance_usd=None,
        credits_remaining=110.00,
    )
    selected, checks = _select_and_cross_check([codexbar, native], cswap_authoritative=True)
    assert [a.source for a in selected] == ["deepseek"]
    [check] = [c for c in checks if c.provider == "deepseek"]
    assert check.status == "consistent"
    assert "0 overlapping live quota measurements" in check.message
