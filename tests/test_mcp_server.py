"""Read-only MCP stdio server tests (issue #11)."""

from __future__ import annotations

import builtins
import json
import os
import socket
import sys
import threading
from datetime import timedelta
from pathlib import Path
from typing import Any
from urllib.request import urlopen

import pytest

from aiuse import cli as cli_mod
from aiuse import mcp_server
from aiuse.models import (
    AccountUsage,
    BillingKind,
    QuotaWindow,
    Snapshot,
    Urgency,
    UseOrLoseAlert,
    utcnow,
)
from aiuse.serve import _ServeState, run_serve


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _fixture_row() -> dict[str, Any]:
    now = utcnow()
    reset = (now + timedelta(days=3)).isoformat()
    return {
        "aiuse_version": "5.11.3",
        "collected_at": now.isoformat(),
        "accounts": [
            {
                "source": "codexbar",
                "provider": "codex",
                "account": "alice@example.com",
                "plan": "Pro",
                "billing_kind": "subscription_window",
                "collected_at": now.isoformat(),
                "windows": [
                    {
                        "label": "weekly",
                        "used_percent": 20.0,
                        "remaining_percent": 80.0,
                        "resets_at": reset,
                        "window_minutes": 10080,
                    }
                ],
            }
        ],
        "alerts": [
            {
                "urgency": "high",
                "provider": "codex",
                "account": "alice@example.com",
                "window_label": "weekly",
                "remaining_percent": 80.0,
                "days_until_reset": 3.0,
                "plan": "Pro",
                "message": "burn codex weekly",
                "source": "codexbar",
                "score": 82.0,
                "kind": "burn",
            }
        ],
        "disabled_services": {},
        "hidden_pools": {},
    }


def _mocked_state(monkeypatch: pytest.MonkeyPatch, row: dict[str, Any]) -> _ServeState:
    monkeypatch.setattr("aiuse.serve._clock", lambda: 1_800_000_000.0)
    monkeypatch.setattr("aiuse.serve.load_recent_snapshots", lambda **_k: [row])
    monkeypatch.setattr("aiuse.watch.overlay_burst_samples_dict", lambda _snap: [])
    return _ServeState(config={"analysis": {"learn_from_history": False}}, max_age_seconds=3600.0)


def _seed_home(tmp_path: Path, row: dict[str, Any]) -> dict[str, str]:
    snap_dir = tmp_path / ".cache" / "aiuse" / "snapshots"
    snap_dir.mkdir(parents=True, exist_ok=True)
    text = json.dumps(row, indent=2)
    (snap_dir / "latest.json").write_text(text, encoding="utf-8")
    (snap_dir / "2026-12-19T120000.000000Z.json").write_text(text, encoding="utf-8")

    cfg_dir = tmp_path / ".config" / "aiuse"
    cfg_dir.mkdir(parents=True, exist_ok=True)
    (cfg_dir / "config.toml").write_text(
        "[analysis]\nlearn_from_history = false\npersist_snapshots = false\n",
        encoding="utf-8",
    )

    env = dict(os.environ)
    env["HOME"] = str(tmp_path)
    env["XDG_CONFIG_HOME"] = str(cfg_dir.parent)
    env["XDG_CACHE_HOME"] = str(tmp_path / ".cache")
    return env


def test_cli_routes_mcp_subcommand() -> None:
    assert cli_mod._normalize_argv(["mcp", "--max-age", "120"]) == ["--mcp", "--max-age", "120"]


def test_cli_rejects_include_exclude_with_mcp(capsys: pytest.CaptureFixture[str]) -> None:
    code = cli_mod._main_inner(["mcp", "--include", "claude"])
    assert code == 2
    assert "do not apply to serve, mcp, or sample" in capsys.readouterr().err


def test_missing_mcp_sdk_reports_clear_error(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    real_import = builtins.__import__

    def _block_mcp(name: str, *args: Any, **kwargs: Any) -> Any:
        if name == "mcp" or name.startswith("mcp."):
            raise ModuleNotFoundError("No module named 'mcp'", name="mcp")
        return real_import(name, *args, **kwargs)

    for key in list(sys.modules):
        if key == "mcp" or key.startswith("mcp."):
            monkeypatch.delitem(sys.modules, key, raising=False)
    monkeypatch.setattr(builtins, "__import__", _block_mcp)

    code = mcp_server.run_mcp_stdio()
    assert code == 1
    assert "aiuse[mcp]" in capsys.readouterr().err


def test_tool_registration_and_annotations() -> None:
    anyio = pytest.importorskip("anyio")
    pytest.importorskip("mcp")
    from mcp import types

    state = _ServeState(config={}, max_age_seconds=3600.0)
    server = mcp_server.create_server(state)

    async def _run() -> list[Any]:
        handler = server.request_handlers[types.ListToolsRequest]
        res = await handler(types.ListToolsRequest(method="tools/list"))
        return list(res.root.tools)

    tools = anyio.run(_run)
    names = [t.name for t in tools]
    assert names == ["health", "suggest", "ladder", "status", "snapshot", "available"]

    by_name = {t.name: t for t in tools}
    assert by_name["health"].inputSchema["properties"] == {}
    assert by_name["health"].annotations.readOnlyHint is True
    assert by_name["health"].annotations.openWorldHint is False

    for name in ("suggest", "ladder", "status", "snapshot", "available"):
        tool = by_name[name]
        assert tool.inputSchema["properties"]["refresh"]["type"] == "boolean"
        assert tool.inputSchema["additionalProperties"] is False
        assert tool.annotations.readOnlyHint is True
        assert tool.annotations.destructiveHint is False
        assert tool.annotations.openWorldHint is True


def test_shape_parity_with_serve_endpoints(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    row = _fixture_row()
    fixed_now = utcnow()
    row["collected_at"] = fixed_now.isoformat()
    row["accounts"][0]["collected_at"] = fixed_now.isoformat()
    row["accounts"][0]["windows"][0]["resets_at"] = (fixed_now + timedelta(days=3)).isoformat()
    monkeypatch.setattr("aiuse.models.utcnow", lambda: fixed_now)
    monkeypatch.setattr("aiuse.serve.utcnow", lambda: fixed_now)
    monkeypatch.setattr("aiuse.analysis.selfdescribe.utcnow", lambda: fixed_now)

    env = _seed_home(tmp_path, row)
    for k, v in env.items():
        if k in ("HOME", "XDG_CONFIG_HOME", "XDG_CACHE_HOME"):
            monkeypatch.setenv(k, v)
    monkeypatch.setattr("aiuse.serve.load_recent_snapshots", lambda **_k: [row])
    monkeypatch.setattr("aiuse.watch.overlay_burst_samples_dict", lambda _snap: [])

    port = _free_port()
    config_path = str(tmp_path / ".config" / "aiuse" / "config.toml")
    thread = threading.Thread(
        target=run_serve,
        kwargs={"host": "127.0.0.1", "port": port, "config_path": config_path, "max_age_seconds": 3600.0},
        daemon=True,
    )
    thread.start()

    # Wait briefly for loopback listener (in-process thread only).
    base = f"http://127.0.0.1:{port}"
    http_health: dict[str, Any] | None = None
    for _ in range(50):
        try:
            with urlopen(f"{base}/v1/health", timeout=1.0) as resp:  # noqa: S310
                http_health = json.loads(resp.read().decode("utf-8"))
                break
        except OSError:
            threading.Event().wait(0.05)
    assert http_health is not None and http_health["service"] == "aiuse"

    state = _mocked_state(monkeypatch, row)
    assert mcp_server.build_tool_payload(state, "health") == http_health

    for name in ("suggest", "ladder", "status", "snapshot"):
        with urlopen(f"{base}/v1/{name}", timeout=2.0) as resp:  # noqa: S310
            http_body = json.loads(resp.read().decode("utf-8"))
        mcp_body = json.loads(json.dumps(mcp_server.build_tool_payload(state, name), default=str))
        assert set(mcp_body.keys()) == set(http_body.keys()), f"key mismatch for {name}"
        assert mcp_body == http_body


def test_available_shape_parity_with_cli(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    row = _fixture_row()
    env = _seed_home(tmp_path, row)
    for k, v in env.items():
        if k in ("HOME", "XDG_CONFIG_HOME", "XDG_CACHE_HOME"):
            monkeypatch.setenv(k, v)
    monkeypatch.setattr("aiuse.serve.load_recent_snapshots", lambda **_k: [row])
    monkeypatch.setattr("aiuse.watch.overlay_burst_samples_dict", lambda _snap: [])
    monkeypatch.setattr("aiuse.analysis.history.snapshot_dir", lambda: tmp_path / ".cache" / "aiuse" / "snapshots")

    config_path = str(tmp_path / ".config" / "aiuse" / "config.toml")
    args = cli_mod.build_parser().parse_args(["--config", config_path, "--available", "--json"])
    code = cli_mod._run_available(args)
    assert code == 0
    cli_body = json.loads(capsys.readouterr().out)

    state = _mocked_state(monkeypatch, row)
    mcp_body = json.loads(json.dumps(mcp_server.build_tool_payload(state, "available"), default=str))

    assert set(mcp_body.keys()) == set(cli_body.keys())
    for key in (
        "schema_version",
        "aiuse_version",
        "contract_url",
        "contract_command",
        "source",
        "burst_overlay",
        "fresh",
        "stale_pools",
        "excluded",
        "unavailable",
        "hidden_pools",
        "disabled_services",
        "agent_notes",
        "semantics",
    ):
        assert mcp_body[key] == cli_body[key], f"mismatch for available.{key}"
    assert len(mcp_body["available"]) == len(cli_body["available"]) == 1
    assert mcp_body["available"][0]["provider"] == "codex"
    assert mcp_body["available"][0]["account"] == "alice@example.com"


def test_call_tool_happy_path_and_errors(monkeypatch: pytest.MonkeyPatch) -> None:
    anyio = pytest.importorskip("anyio")
    pytest.importorskip("mcp")
    from mcp import types

    row = _fixture_row()
    state = _mocked_state(monkeypatch, row)
    server = mcp_server.create_server(state)

    async def _call(name: str, arguments: dict[str, Any]) -> Any:
        handler = server.request_handlers[types.CallToolRequest]
        req = types.CallToolRequest(
            method="tools/call",
            params=types.CallToolRequestParams(name=name, arguments=arguments),
        )
        return (await handler(req)).root

    async def _exercise() -> None:
        list_handler = server.request_handlers[types.ListToolsRequest]
        await list_handler(types.ListToolsRequest(method="tools/list"))

        ok = await _call("suggest", {})
        assert ok.isError is False
        assert ok.structuredContent["source"] == "cache"
        assert ok.structuredContent["suggestion"]["provider"] == "codex"
        assert json.loads(ok.content[0].text) == ok.structuredContent

        bad_arg = await _call("suggest", {"refresh": "not-a-bool"})
        assert bad_arg.isError is True

        unknown = await _call("no_such_tool", {})
        assert unknown.isError is True

    anyio.run(_exercise)


def test_call_tool_surfaces_collect_error_as_is_error(monkeypatch: pytest.MonkeyPatch) -> None:
    anyio = pytest.importorskip("anyio")
    pytest.importorskip("mcp")
    from mcp import types

    monkeypatch.setattr("aiuse.serve.load_recent_snapshots", lambda **_k: [])

    def _boom(_cfg: dict[str, Any]) -> Snapshot:
        raise RuntimeError("collector exploded")

    monkeypatch.setattr("aiuse.serve.run_collectors", _boom)
    state = _ServeState(config={}, max_age_seconds=3600.0)
    server = mcp_server.create_server(state)

    async def _run() -> Any:
        await server.request_handlers[types.ListToolsRequest](types.ListToolsRequest(method="tools/list"))
        res = await server.request_handlers[types.CallToolRequest](
            types.CallToolRequest(
                method="tools/call",
                params=types.CallToolRequestParams(name="ladder", arguments={"refresh": True}),
            )
        )
        return res.root

    result = anyio.run(_run)
    assert result.isError is True
    assert "collector exploded" in result.content[0].text


def test_live_refresh_uses_serve_state_collect_path(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("aiuse.serve._clock", lambda: 1_800_000_000.0)
    snap = Snapshot(
        collected_at=utcnow(),
        accounts=[
            AccountUsage(
                source="codexbar",
                provider="codex",
                billing_kind=BillingKind.SUBSCRIPTION_WINDOW,
                windows=[
                    QuotaWindow(
                        label="weekly",
                        remaining_percent=65.0,
                        resets_at=utcnow() + timedelta(days=2),
                        window_minutes=10080,
                    )
                ],
            )
        ],
    )
    alerts = [
        UseOrLoseAlert(
            urgency=Urgency.HIGH,
            provider="codex",
            account=None,
            window_label="weekly",
            remaining_percent=65.0,
            days_until_reset=2.0,
            plan=None,
            message="burn",
            source="codexbar",
            score=77.0,
            kind="burn",
        )
    ]
    calls: list[int] = []

    def _run_collectors(_c: dict[str, Any] | None = None) -> Snapshot:
        calls.append(1)
        return snap

    monkeypatch.setattr("aiuse.serve.run_collectors", _run_collectors)
    monkeypatch.setattr("aiuse.serve.analyze_use_or_lose", lambda _s, _c: list(alerts))
    monkeypatch.setattr("aiuse.serve.maybe_local_runtime_alerts", lambda *_a, **_k: [])
    monkeypatch.setattr("aiuse.serve.should_persist_snapshots", lambda _c: False)
    monkeypatch.setattr("aiuse.serve.load_recent_snapshots", lambda **_k: [])

    state = _ServeState(config={}, max_age_seconds=3600.0)
    suggest = mcp_server.build_tool_payload(state, "suggest", refresh=True)
    ladder = mcp_server.build_tool_payload(state, "ladder", refresh=False)
    assert suggest["source"] == "live"
    assert suggest["suggestion"]["score"] == 77.0
    assert ladder["source"] == "live"
    assert len(ladder["alerts"]) == 1
    assert calls == [1]


def test_stdio_subprocess_end_to_end(tmp_path: Path) -> None:
    anyio = pytest.importorskip("anyio")
    pytest.importorskip("mcp")
    from mcp import ClientSession, StdioServerParameters
    from mcp.client.stdio import stdio_client

    env = _seed_home(tmp_path, _fixture_row())
    params = StdioServerParameters(
        command=sys.executable,
        args=["-m", "aiuse", "mcp"],
        env=env,
    )

    async def _run() -> None:
        async with stdio_client(params) as (read, write):
            async with ClientSession(read, write) as session:
                init = await session.initialize()
                assert init.serverInfo.name == "aiuse"

                listed = await session.list_tools()
                assert [t.name for t in listed.tools] == [
                    "health",
                    "suggest",
                    "ladder",
                    "status",
                    "snapshot",
                    "available",
                ]

                health = await session.call_tool("health", {})
                assert health.isError is False
                assert health.structuredContent is not None
                assert health.structuredContent["service"] == "aiuse"

                suggest = await session.call_tool("suggest", {})
                assert suggest.isError is False
                assert suggest.structuredContent is not None
                assert suggest.structuredContent["source"] == "cache"
                assert suggest.structuredContent["suggestion"]["provider"] == "codex"

                available = await session.call_tool("available", {})
                assert available.isError is False
                assert available.structuredContent is not None
                assert available.structuredContent["available"][0]["provider"] == "codex"

    anyio.run(_run)


def test_cli_rejects_providers_with_mcp_serve_sample(capsys: pytest.CaptureFixture[str]) -> None:
    for subcmd in ("mcp", "serve", "sample"):
        code = cli_mod._main_inner([subcmd, "--providers", "codex"])
        assert code == 2
        assert "do not apply to serve, mcp, or sample" in capsys.readouterr().err


def test_run_mcp_stdio_validates_max_age_and_timeout(capsys: pytest.CaptureFixture[str]) -> None:
    for bad_age in (-1.0, float("nan"), float("inf"), float("-inf")):
        assert mcp_server.run_mcp_stdio(max_age_seconds=bad_age) == 2
        assert "--max-age" in capsys.readouterr().err

    for bad_timeout in (0.0, -5.0, float("nan"), float("inf")):
        assert mcp_server.run_mcp_stdio(timeout_override=bad_timeout) == 2
        assert "--timeout" in capsys.readouterr().err


def test_timeout_override_persists_across_config_reload(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    cfg_path = tmp_path / "config.toml"
    cfg_path.write_text(
        "[timeouts]\ndefault = 45\ncodexbar = 60\n[analysis]\nlearn_from_history = false\npersist_snapshots = false\n",
        encoding="utf-8",
    )
    snap = Snapshot(collected_at=utcnow(), accounts=[])
    seen_timeouts: list[dict[str, Any]] = []

    def _capture_collect(cfg: dict[str, Any]) -> Snapshot:
        seen_timeouts.append(dict(cfg.get("timeouts") or {}))
        return snap

    monkeypatch.setattr("aiuse.serve.run_collectors", _capture_collect)
    monkeypatch.setattr("aiuse.serve.analyze_use_or_lose", lambda _s, _c: [])
    monkeypatch.setattr("aiuse.serve.maybe_local_runtime_alerts", lambda *_a, **_k: [])
    monkeypatch.setattr("aiuse.serve.should_persist_snapshots", lambda _c: False)
    monkeypatch.setattr("aiuse.serve.load_recent_snapshots", lambda **_k: [])

    initial_cfg = mcp_server.load_config(str(cfg_path))
    state = mcp_server._McpServeState(
        config=initial_cfg,
        max_age_seconds=3600.0,
        config_path=str(cfg_path),
        timeout_override=7.5,
    )
    mcp_server.build_tool_payload(state, "suggest", refresh=True)
    cfg_path.write_text(
        "[timeouts]\ndefault = 90\n[analysis]\nlearn_from_history = false\npersist_snapshots = false\n",
        encoding="utf-8",
    )
    mcp_server.build_tool_payload(state, "suggest", refresh=True)

    assert len(seen_timeouts) == 2
    for t_cfg in seen_timeouts:
        assert t_cfg["force"] == 7.5
        assert t_cfg["default"] == 7.5


def test_available_applies_fresh_threshold_and_providers_without_burst(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    fixed_now = utcnow()
    stale_at = (fixed_now - timedelta(seconds=120)).isoformat()
    reset = (fixed_now + timedelta(days=3)).isoformat()
    row = {
        "aiuse_version": "5.11.3",
        "collected_at": stale_at,
        "accounts": [
            {
                "source": "codexbar",
                "provider": "codex",
                "account": "alice@example.com",
                "plan": "Pro",
                "billing_kind": "subscription_window",
                "collected_at": stale_at,
                "windows": [
                    {
                        "label": "weekly",
                        "used_percent": 20.0,
                        "remaining_percent": 80.0,
                        "resets_at": reset,
                        "window_minutes": 10080,
                    }
                ],
            },
            {
                "source": "codexbar",
                "provider": "claude",
                "account": "bob@example.com",
                "plan": "Max",
                "billing_kind": "subscription_window",
                "collected_at": stale_at,
                "windows": [
                    {
                        "label": "weekly",
                        "used_percent": 10.0,
                        "remaining_percent": 90.0,
                        "resets_at": reset,
                        "window_minutes": 10080,
                    }
                ],
            },
        ],
        "alerts": [],
        "disabled_services": {},
        "hidden_pools": {},
    }

    monkeypatch.setattr("aiuse.models.utcnow", lambda: fixed_now)
    monkeypatch.setattr("aiuse.serve.utcnow", lambda: fixed_now)
    monkeypatch.setattr("aiuse.analysis.selfdescribe.utcnow", lambda: fixed_now)

    env = _seed_home(tmp_path, row)
    cfg_path = tmp_path / ".config" / "aiuse" / "config.toml"
    cfg_path.write_text(
        "[analysis]\nlearn_from_history = false\npersist_snapshots = false\nfresh_threshold_seconds = 60\n"
        '[collectors.codexbar]\nproviders = "codex"\n',
        encoding="utf-8",
    )
    from aiuse.config import collection_policy_fingerprint

    cfg = cli_mod.load_config(str(cfg_path))
    row["config_fingerprint"] = collection_policy_fingerprint(cfg)
    (tmp_path / ".cache" / "aiuse" / "snapshots" / "latest.json").write_text(json.dumps(row), encoding="utf-8")

    for k, v in env.items():
        if k in ("HOME", "XDG_CONFIG_HOME", "XDG_CACHE_HOME"):
            monkeypatch.setenv(k, v)
    monkeypatch.setattr("aiuse.serve.load_recent_snapshots", lambda **_k: [row])
    monkeypatch.setattr("aiuse.watch.overlay_burst_samples_dict", lambda _snap: [])
    monkeypatch.setattr("aiuse.analysis.history.snapshot_dir", lambda: tmp_path / ".cache" / "aiuse" / "snapshots")

    args = cli_mod.build_parser().parse_args(["--config", str(cfg_path), "--available", "--json"])
    assert cli_mod._run_available(args) == 0
    cli_body = json.loads(capsys.readouterr().out)

    state = mcp_server._McpServeState(config=cfg, max_age_seconds=3600.0, config_path=str(cfg_path))
    mcp_body = json.loads(json.dumps(mcp_server.build_tool_payload(state, "available"), default=str))

    assert mcp_body["burst_overlay"] == []
    assert [p["provider"] for p in mcp_body["available"]] == ["codex"]
    assert mcp_body["fresh"] is False
    assert mcp_body["fresh"] == cli_body["fresh"]
    assert mcp_body["stale_pools"] == cli_body["stale_pools"]
    assert len(mcp_body["stale_pools"]) == 1
    assert mcp_body["available"][0]["fresh"] is False


def test_run_mcp_stdio_isolates_fd0_and_survives_broken_pipe(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    pytest.importorskip("anyio")
    pytest.importorskip("mcp")

    cfg_path = tmp_path / "config.toml"
    cfg_path.write_text("[analysis]\nlearn_from_history = false\npersist_snapshots = false\n", encoding="utf-8")

    saved_in = os.dup(0)
    saved_out = os.dup(1)
    in_r, in_w = os.pipe()
    out_r, out_w = os.pipe()
    try:
        os.write(in_w, b'{"jsonrpc":"2.0"}\n')
        os.close(in_w)
        in_w = -1
        # Close reader before server flushes/closes buffered stdout so flush & close hit EPIPE.
        os.close(out_r)
        out_r = -1

        os.dup2(in_r, 0)
        os.dup2(out_w, 1)
        expected_in_stat = (os.fstat(0).st_dev, os.fstat(0).st_ino)
        expected_out_stat = (os.fstat(1).st_dev, os.fstat(1).st_ino)

        observed: dict[str, Any] = {}

        async def _fake_serve(_server: Any, proto_in_text: Any = None, proto_text: Any = None) -> None:
            # Inherited fd 0 must be /dev/null (EOF), not the live MCP input pipe.
            observed["fd0_read"] = os.read(0, 64)
            observed["proto_in_line"] = proto_in_text.readline()
            # Buffer data into proto_raw without flushing to the closed pipe until finally: runs.
            proto_text.buffer.write(b"buffered-jsonrpc-response\n")

        monkeypatch.setattr(mcp_server, "_serve_async", _fake_serve)
        rc = mcp_server.run_mcp_stdio(config_path=str(cfg_path), max_age_seconds=60.0, timeout_override=5.0)
        assert rc == 0
        assert observed["fd0_read"] == b""
        assert observed["proto_in_line"] == '{"jsonrpc":"2.0"}\n'
        assert (os.fstat(0).st_dev, os.fstat(0).st_ino) == expected_in_stat
        assert (os.fstat(1).st_dev, os.fstat(1).st_ino) == expected_out_stat
    finally:
        os.dup2(saved_in, 0)
        os.dup2(saved_out, 1)
        os.close(saved_in)
        os.close(saved_out)
        for fd in (in_r, in_w, out_r, out_w):
            if fd >= 0:
                try:
                    os.close(fd)
                except OSError:
                    pass
