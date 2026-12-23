"""CodexBar offline rows are errors, and a closed CodexBar.app is reported."""

from __future__ import annotations

from datetime import timedelta
from pathlib import Path

from aiuse.analysis.selfdescribe import available_pools, enrich_snapshot, pool_entries
from aiuse.collectors import codexbar
from aiuse.collectors.base import CollectorNotInstalled
from aiuse.collectors.codexbar import _codexbar_app_running as real_app_probe  # conftest stubs the module attribute
from aiuse.collectors.codexbar import _from_row, _usable_usage_payload, codexbar_not_running_error
from aiuse.collectors.runner import run_collectors
from aiuse.models import AccountUsage, BillingKind, QuotaWindow, Snapshot, utcnow
from aiuse.report import render_clock_matrix, render_stderr_meta

SIGNED_OUT_DIAGNOSTIC = (
    "Live Antigravity usage is unavailable; showing offline data. "
    "Antigravity CLI is signed out. Run agy in a terminal to sign in, then retry."
)
SIGNED_OUT_MESSAGE = "Antigravity CLI is signed out. Run `agy` in a terminal to sign in, then retry."


def _offline_antigravity_row() -> dict:
    """The row `codexbar usage --provider antigravity` returns on a signed-out host."""
    return {
        "diagnostic": SIGNED_OUT_DIAGNOSTIC,
        "provider": "antigravity",
        "usage": {
            "extraRateWindows": [
                {
                    "usageKnown": False,
                    "window": {"usedPercent": 0},
                    "id": "antigravity-offline-conversations",
                    "title": "Offline · 111 conversations",
                }
            ],
            "identity": {"providerID": "antigravity", "loginMethod": "offline"},
            "updatedAt": "2026-12-22T10:00:00Z",
            "tertiary": None,
            "loginMethod": "offline",
            "secondary": None,
            "primary": None,
        },
        "source": "offline",
    }


def _live_antigravity_row() -> dict:
    return {
        "provider": "antigravity",
        "source": "oauth",
        "usage": {
            "loginMethod": "Google AI Pro",
            "updatedAt": "2026-12-22T10:00:00Z",
            "primary": {"usedPercent": 20, "resetDescription": "Resets in 3h"},
            "secondary": {"usedPercent": 5, "resetDescription": "Resets in 3h"},
        },
    }


def test_signed_out_antigravity_is_an_error_row_not_a_blank_ok_window():
    account = _from_row(_offline_antigravity_row())

    assert account.provider == "antigravity"
    assert account.error == SIGNED_OUT_MESSAGE
    assert account.windows == []
    assert account.notes == [f"provider message: {SIGNED_OUT_DIAGNOSTIC}"]


def test_offline_source_alone_is_an_error_even_without_a_diagnostic():
    row = _offline_antigravity_row()
    del row["diagnostic"]

    account = _from_row(row)

    assert account.error and "no known usage" in account.error
    assert "offline" not in account.error.lower()
    assert account.windows == []


def test_offline_login_method_without_offline_source_is_an_error():
    row = _offline_antigravity_row()
    row["source"] = "oauth"

    assert _from_row(row).error == SIGNED_OUT_MESSAGE


def test_generic_provider_diagnostic_with_unknown_usage_is_an_error():
    account = _from_row(
        {
            "provider": "cursor",
            "source": "web",
            "diagnostic": "Live Cursor usage is unavailable; showing offline data. Session cookie expired.",
            "usage": {
                "extraRateWindows": [{"usageKnown": False, "window": {"usedPercent": 0}, "id": "x", "title": "x"}],
                "primary": None,
            },
        }
    )

    assert account.error == "Session cookie expired."
    assert account.windows == []


def test_unknown_usage_windows_alone_are_an_error_without_a_diagnostic():
    account = _from_row(
        {
            "provider": "cursor",
            "source": "web",
            "usage": {"extraRateWindows": [{"usageKnown": False, "window": {"usedPercent": 0}, "id": "x"}]},
        }
    )

    assert account.error
    assert account.windows == []


def test_live_antigravity_data_is_unchanged_and_ignores_unknown_extras():
    row = _live_antigravity_row()
    row["usage"]["extraRateWindows"] = [
        {"usageKnown": False, "window": {"usedPercent": 0}, "id": "antigravity-offline-conversations", "title": "x"}
    ]

    account = _from_row(row)

    assert account.error is None
    assert [round(w.used_percent or 0) for w in account.windows] == [20, 5]


def test_diagnostic_beside_live_windows_keeps_the_row():
    row = _live_antigravity_row()
    row["diagnostic"] = "Live Antigravity usage is partial."

    account = _from_row(row)

    assert account.error is None
    assert len(account.windows) == 2


def _reset_only_window(pool_id: str, title: str) -> dict:
    """A live pool CodexBar knows the reset of but not the remaining fraction."""
    return {
        "usageKnown": False,
        "id": pool_id,
        "title": title,
        "window": {"usedPercent": 100, "resetsAt": "2026-12-25T10:00:00Z", "resetDescription": "Resets in 3d"},
    }


def test_live_reset_only_pool_beside_a_known_window_stays_exhausted_with_its_reset():
    row = _live_antigravity_row()
    row["usage"]["primary"] = {"usedPercent": 20, "resetDescription": "Resets in 3h"}
    row["usage"]["secondary"] = None
    row["usage"]["extraRateWindows"] = [_reset_only_window("antigravity-claude-gpt", "Claude/GPT")]

    account = _from_row(row)

    assert account.error is None
    assert len(account.windows) == 2
    pool = next(w for w in account.windows if w.window_id == "antigravity-claude-gpt")
    assert pool.used_percent == 100.0
    assert pool.remaining_percent == 0.0
    assert pool.resets_at is not None


def test_live_reset_only_pool_alone_is_a_window_not_an_offline_error():
    row = {
        "provider": "antigravity",
        "source": "oauth",
        "usage": {
            "loginMethod": "Google AI Pro",
            "updatedAt": "2026-12-22T10:00:00Z",
            "primary": None,
            "extraRateWindows": [_reset_only_window("antigravity-claude-gpt", "Claude/GPT")],
        },
    }

    account = _from_row(row)

    assert account.error is None
    assert [(w.used_percent, w.remaining_percent) for w in account.windows] == [(100.0, 0.0)]
    assert account.windows[0].resets_at is not None


def test_reset_only_pool_is_unavailable_with_available_at_in_routing():
    row = {
        "provider": "antigravity",
        "source": "oauth",
        "usage": {
            "loginMethod": "Google AI Pro",
            "updatedAt": utcnow().isoformat(),
            "extraRateWindows": [
                {
                    "usageKnown": False,
                    "id": "antigravity-claude-gpt",
                    "title": "Claude/GPT",
                    "window": {
                        "usedPercent": 100,
                        "resetsAt": (utcnow() + timedelta(days=3)).isoformat(),
                    },
                }
            ],
        },
    }
    snapshot = Snapshot(collected_at=utcnow(), accounts=[_from_row(row)])

    enriched = enrich_snapshot(snapshot.to_dict(), credit_overrides={})

    assert available_pools(enriched) == []
    entries = pool_entries(enriched)
    assert entries and not any(p.get("usable_now") for p in entries)
    assert any(p.get("available_at") for p in entries)


def test_offline_payload_is_not_a_usable_answer_for_backoff():
    offline = _offline_antigravity_row()
    # Even a payload that also carries a primary block stays unusable while offline.
    offline["usage"]["primary"] = {"usedPercent": 0}

    assert _usable_usage_payload([offline]) is False
    assert _usable_usage_payload([_live_antigravity_row()]) is True


def test_signed_out_antigravity_is_not_routable_in_available():
    snapshot = Snapshot(collected_at=utcnow(), accounts=[_from_row(_offline_antigravity_row())])

    enriched = enrich_snapshot(snapshot.to_dict(), credit_overrides={})

    assert available_pools(enriched) == []
    assert not any(p.get("usable_now") for p in pool_entries(enriched))


def test_signed_out_antigravity_renders_the_message_in_the_report():
    snapshot = Snapshot(collected_at=utcnow(), accounts=[_from_row(_offline_antigravity_row())])

    matrix = render_clock_matrix([], snapshot=snapshot, color=False, width=160)

    assert "Run `agy` in a terminal to sign in" in matrix
    assert "Offline" not in matrix


# --- CodexBar.app not running -------------------------------------------------


def _app(tmp_path: Path) -> tuple[Path, ...]:
    bundle = tmp_path / "CodexBar.app"
    bundle.mkdir()
    return (bundle,)


def _never(*_args, **_kwargs):
    raise AssertionError("must not be consulted")


def test_not_running_app_is_reported_on_macos(tmp_path):
    message = codexbar_not_running_error(platform="darwin", app_paths=_app(tmp_path), process_running=lambda: False)

    assert message is not None
    assert message.startswith("CodexBar.app is not running; launch it")
    assert "browser cookies" in message


def test_running_app_is_not_reported(tmp_path):
    assert codexbar_not_running_error(platform="darwin", app_paths=_app(tmp_path), process_running=lambda: True) is None


def test_headless_and_linux_hosts_are_never_reported(tmp_path):
    assert codexbar_not_running_error(platform="linux", app_paths=_app(tmp_path), process_running=_never) is None
    # macOS with only the standalone CLI installed (no app bundle).
    assert (
        codexbar_not_running_error(platform="darwin", app_paths=(tmp_path / "missing.app",), process_running=_never)
        is None
    )


def test_healthy_http_server_counts_as_running(tmp_path):
    seen: list[tuple[str | None, str | None]] = []

    def up(url, token):
        seen.append((url, token))
        return True

    message = codexbar_not_running_error(
        http_url="http://127.0.0.1:1",
        http_token="t",
        platform="darwin",
        app_paths=_app(tmp_path),
        process_running=lambda: False,
        server_up=up,
    )

    assert message is None
    assert seen == [("http://127.0.0.1:1", "t")]


def test_down_http_server_does_not_hide_a_closed_app(tmp_path):
    message = codexbar_not_running_error(
        http_url="http://127.0.0.1:1",
        platform="darwin",
        app_paths=_app(tmp_path),
        process_running=lambda: False,
        server_up=lambda *_: False,
    )

    assert message is not None


def test_pgrep_probe_uses_exact_name_and_fails_open(monkeypatch):
    calls: list[list[str]] = []

    class Done:
        def __init__(self, code: int) -> None:
            self.returncode = code

    def no_such_process(argv, **_kwargs):
        calls.append(argv)
        return Done(1)

    monkeypatch.setattr(codexbar.subprocess, "run", no_such_process)
    assert real_app_probe() is False
    assert calls == [["pgrep", "-x", "CodexBar"]]

    monkeypatch.setattr(codexbar.subprocess, "run", lambda *_a, **_k: Done(0))
    assert real_app_probe() is True

    def missing(*_a, **_k):
        raise FileNotFoundError("pgrep")

    monkeypatch.setattr(codexbar.subprocess, "run", missing)
    assert real_app_probe() is True


def test_default_health_check_reuses_the_collects_own_probe(monkeypatch, tmp_path):
    probes: list[str | None] = []

    def probe(url, token):
        probes.append(url)
        return None

    monkeypatch.setattr(codexbar, "_probe_codexbar_http", probe)
    codexbar._HTTP_HEALTH_RESULTS.clear()
    url = "http://127.0.0.1:1"

    assert codexbar._codexbar_http_if_up(url, None) is None  # the collect's probe
    message = codexbar_not_running_error(
        http_url=url, platform="darwin", app_paths=_app(tmp_path), process_running=lambda: False
    )

    assert message is not None
    assert probes == [url]  # no second /health request


def _stub_other_collectors(monkeypatch) -> None:
    for name in (
        "collect_cswap",
        "collect_tokscale",
        "collect_google_developer",
        "collect_caut",
        "collect_caam",
        "collect_openusage_ai",
        "collect_openusage_sh",
        "collect_opencode_zen",
        "collect_opencode_go",
        "collect_clinepass",
        "collect_openrouter",
        "collect_deepseek",
        "collect_rfab",
        "collect_hermes",
        "collect_muse",
        "collect_qwencloud",
        "collect_bailian",
        "collect_acp",
        "collect_sipb",
        "collect_paseo",
        "collect_grok",
    ):
        monkeypatch.setattr(f"aiuse.collectors.runner.{name}", lambda **_k: [])


def test_runner_adds_one_collector_error_when_the_app_is_not_running(monkeypatch):
    _stub_other_collectors(monkeypatch)
    row = AccountUsage(
        source="codexbar",
        provider="codex",
        account="a",
        billing_kind=BillingKind.SUBSCRIPTION_WINDOW,
        windows=[QuotaWindow(label="5h", used_percent=1, remaining_percent=99)],
    )
    monkeypatch.setattr("aiuse.collectors.runner.collect_codexbar", lambda **_k: [row])
    calls: list[dict] = []

    def fake_check(**kwargs):
        calls.append(kwargs)
        return codexbar.CODEXBAR_NOT_RUNNING_MESSAGE

    monkeypatch.setattr("aiuse.collectors.runner.codexbar_not_running_error", fake_check)

    snapshot = run_collectors({"collectors": {"codexbar": {"http_url": "http://127.0.0.1:9"}}})

    assert snapshot.collector_errors == [f"codexbar: {codexbar.CODEXBAR_NOT_RUNNING_MESSAGE}"]
    assert calls == [{"http_url": "http://127.0.0.1:9", "http_token": None}]
    assert snapshot.to_dict()["collector_errors"] == snapshot.collector_errors


def test_runner_stays_quiet_when_the_app_runs_or_the_collector_is_off(monkeypatch):
    _stub_other_collectors(monkeypatch)
    monkeypatch.setattr("aiuse.collectors.runner.collect_codexbar", lambda **_k: [])
    monkeypatch.setattr("aiuse.collectors.runner.codexbar_not_running_error", lambda **_k: None)
    assert run_collectors({}).collector_errors == []

    monkeypatch.setattr("aiuse.collectors.runner.codexbar_not_running_error", _never)
    assert run_collectors({"collectors": {"codexbar": {"enabled": False}}}).collector_errors == []


def test_runner_skips_the_check_when_codexbar_is_not_installed(monkeypatch):
    _stub_other_collectors(monkeypatch)

    def missing(**_k):
        raise CollectorNotInstalled("codexbar not found on PATH")

    monkeypatch.setattr("aiuse.collectors.runner.collect_codexbar", missing)
    monkeypatch.setattr("aiuse.collectors.runner.codexbar_not_running_error", _never)

    snapshot = run_collectors({})

    assert "codexbar" in snapshot.uninstalled_tools
    assert snapshot.collector_errors == []


def test_collector_errors_reach_the_report():
    snapshot = Snapshot(collected_at=utcnow(), collector_errors=[f"codexbar: {codexbar.CODEXBAR_NOT_RUNNING_MESSAGE}"])

    meta = render_stderr_meta(snapshot, [], color=False, ai_note=False)

    assert "Collector errors:" in meta
    assert "codexbar: CodexBar.app is not running" in meta
