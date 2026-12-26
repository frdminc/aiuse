"""Local runtime probe (issue #7) — advisory only."""

from __future__ import annotations

import math
import socket
from types import MappingProxyType
from typing import Any

import pytest

from aiuse.analysis.local_runtimes import _subscriptions_look_empty, _tcp_open, maybe_local_runtime_alerts
from aiuse.models import AccountUsage, BillingKind, QuotaWindow, Snapshot, utcnow


def _empty_snap() -> Snapshot:
    return Snapshot(
        collected_at=utcnow(),
        accounts=[
            AccountUsage(
                source="cswap",
                provider="claude",
                billing_kind=BillingKind.SUBSCRIPTION_WINDOW,
                windows=[QuotaWindow(label="weekly", remaining_percent=0.0, window_minutes=10080)],
            )
        ],
    )


def _headroom_snap() -> Snapshot:
    return Snapshot(
        collected_at=utcnow(),
        accounts=[
            AccountUsage(
                source="cswap",
                provider="claude",
                billing_kind=BillingKind.SUBSCRIPTION_WINDOW,
                windows=[QuotaWindow(label="weekly", remaining_percent=40.0, window_minutes=10080)],
            )
        ],
    )


def test_disabled_by_default():
    snap = Snapshot(
        collected_at=utcnow(),
        accounts=[
            AccountUsage(
                source="cswap",
                provider="claude",
                billing_kind=BillingKind.SUBSCRIPTION_WINDOW,
                windows=[
                    QuotaWindow(label="weekly", remaining_percent=0.0, window_minutes=10080),
                ],
            )
        ],
    )
    assert maybe_local_runtime_alerts(snap, config={}) == []


def test_probes_when_empty_and_enabled(monkeypatch):
    snap = Snapshot(
        collected_at=utcnow(),
        accounts=[
            AccountUsage(
                source="cswap",
                provider="claude",
                billing_kind=BillingKind.SUBSCRIPTION_WINDOW,
                windows=[
                    QuotaWindow(label="weekly", remaining_percent=0.0, window_minutes=10080),
                ],
            )
        ],
    )
    monkeypatch.setattr(
        "aiuse.analysis.local_runtimes._tcp_open",
        lambda host, port, timeout=0.35: port == 11434,
    )
    cfg = {
        "analysis": {
            "local_runtimes": {
                "enabled": True,
                "when": "empty",
                "endpoints": [{"name": "Ollama", "host": "127.0.0.1", "port": 11434}],
            }
        }
    }
    alerts = maybe_local_runtime_alerts(snap, config=cfg)
    assert len(alerts) == 1
    assert alerts[0].provider == "local"
    assert "Ollama" in alerts[0].message
    assert alerts[0].urgency.value == "info"
    assert alerts[0].kind == "prepaid"


def test_skips_when_subscription_still_has_headroom(monkeypatch):
    snap = Snapshot(
        collected_at=utcnow(),
        accounts=[
            AccountUsage(
                source="cswap",
                provider="claude",
                billing_kind=BillingKind.SUBSCRIPTION_WINDOW,
                windows=[
                    QuotaWindow(label="weekly", remaining_percent=40.0, window_minutes=10080),
                ],
            )
        ],
    )
    monkeypatch.setattr("aiuse.analysis.local_runtimes._tcp_open", lambda *a, **k: True)
    cfg = {"analysis": {"local_runtimes": {"enabled": True, "when": "empty"}}}
    assert maybe_local_runtime_alerts(snap, config=cfg) == []


def test_refuses_non_loopback_by_default(monkeypatch):
    snap = Snapshot(
        collected_at=utcnow(),
        accounts=[
            AccountUsage(
                source="cswap",
                provider="claude",
                billing_kind=BillingKind.SUBSCRIPTION_WINDOW,
                windows=[QuotaWindow(label="w", remaining_percent=0.0)],
            )
        ],
    )
    monkeypatch.setattr("aiuse.analysis.local_runtimes._tcp_open", lambda *a, **k: True)
    cfg = {
        "analysis": {
            "local_runtimes": {
                "enabled": True,
                "when": "empty",
                "endpoints": [{"name": "Remote", "host": "10.0.0.5", "port": 11434}],
            }
        }
    }
    assert maybe_local_runtime_alerts(snap, config=cfg) == []


@pytest.mark.parametrize("bad_cfg", [None, "bad", 123, []])
def test_non_mapping_root_config_ignored(bad_cfg: Any):
    assert maybe_local_runtime_alerts(_empty_snap(), config=bad_cfg) == []


@pytest.mark.parametrize("bad_section", [None, "bad", 123, []])
def test_non_mapping_analysis_and_local_runtimes_ignored(bad_section: Any):
    assert maybe_local_runtime_alerts(_empty_snap(), config={"analysis": bad_section}) == []
    assert maybe_local_runtime_alerts(_empty_snap(), config={"analysis": {"local_runtimes": bad_section}}) == []


def test_mapping_proxy_type_and_non_mapping_entries(monkeypatch):
    monkeypatch.setattr("aiuse.analysis.local_runtimes._tcp_open", lambda *a, **k: True)
    cfg = MappingProxyType(
        {
            "analysis": MappingProxyType(
                {
                    "local_runtimes": MappingProxyType(
                        {
                            "enabled": True,
                            "when": "empty",
                            "endpoints": (
                                None,
                                "not-a-mapping",
                                42,
                                [],
                                MappingProxyType({"name": "ProxyOllama", "host": "127.0.0.1", "port": 11434}),
                            ),
                        }
                    )
                }
            )
        }
    )
    alerts = maybe_local_runtime_alerts(_empty_snap(), config=cfg)
    assert len(alerts) == 1
    assert alerts[0].window_label == "ProxyOllama @ 127.0.0.1:11434"


@pytest.mark.parametrize("bad_enabled", [1, "true", ["yes"], False, None, 0])
def test_enabled_requires_exact_true(monkeypatch, bad_enabled: Any):
    called = False

    def fake_probe(*_a: Any, **_k: Any) -> bool:
        nonlocal called
        called = True
        return True

    monkeypatch.setattr("aiuse.analysis.local_runtimes._tcp_open", fake_probe)
    cfg = {"analysis": {"local_runtimes": {"enabled": bad_enabled}}}
    assert maybe_local_runtime_alerts(_empty_snap(), config=cfg) == []
    assert not called


@pytest.mark.parametrize(
    "bad_when",
    [None, 123, ["always"], "invalid"],
)
def test_when_falls_back_to_empty(monkeypatch, bad_when: Any):
    monkeypatch.setattr("aiuse.analysis.local_runtimes._tcp_open", lambda *a, **k: True)
    cfg = {
        "analysis": {
            "local_runtimes": {
                "enabled": True,
                "when": bad_when,
                "endpoints": [{"name": "Local", "host": "127.0.0.1", "port": 11434}],
            }
        }
    }
    assert maybe_local_runtime_alerts(_headroom_snap(), config=cfg) == []
    assert len(maybe_local_runtime_alerts(_empty_snap(), config=cfg)) == 1


def test_when_always_trimmed_and_case_insensitive(monkeypatch):
    monkeypatch.setattr("aiuse.analysis.local_runtimes._tcp_open", lambda *a, **k: True)
    cfg = {
        "analysis": {
            "local_runtimes": {
                "enabled": True,
                "when": "  ALWAYS  ",
                "endpoints": [{"name": "Local", "host": "127.0.0.1", "port": 11434}],
            }
        }
    }
    assert len(maybe_local_runtime_alerts(_headroom_snap(), config=cfg)) == 1


@pytest.mark.parametrize(
    "bad_endpoints",
    ["http://127.0.0.1:11434", b"abc", bytearray(b"abc"), memoryview(b"abc"), [], (), {}, 123, None],
)
def test_invalid_endpoints_fall_back_to_defaults(monkeypatch, bad_endpoints: Any):
    probed: list[tuple[str, int]] = []

    def fake_probe(host: str, port: int, *, timeout: float) -> bool:
        probed.append((host, port))
        return False

    monkeypatch.setattr("aiuse.analysis.local_runtimes._tcp_open", fake_probe)
    cfg = {"analysis": {"local_runtimes": {"enabled": True, "endpoints": bad_endpoints}}}
    assert maybe_local_runtime_alerts(_empty_snap(), config=cfg) == []
    assert probed == [("127.0.0.1", 11434), ("127.0.0.1", 1234)]


@pytest.mark.parametrize(
    "bad_timeout",
    ["bad", 10**400, 60.1, 1e308, True, False, -1, 0, float("nan"), float("inf"), float("-inf"), [], "", None],
)
def test_invalid_probe_timeout_falls_back(monkeypatch, bad_timeout: Any):
    seen_timeouts: list[float] = []

    def fake_probe(host: str, port: int, *, timeout: float) -> bool:
        seen_timeouts.append(timeout)
        return True

    monkeypatch.setattr("aiuse.analysis.local_runtimes._tcp_open", fake_probe)
    cfg = {
        "analysis": {
            "local_runtimes": {
                "enabled": True,
                "probe_timeout_seconds": bad_timeout,
                "endpoints": [{"name": "Ollama", "host": "127.0.0.1", "port": 11434}],
            }
        }
    }
    assert len(maybe_local_runtime_alerts(_empty_snap(), config=cfg)) == 1
    assert seen_timeouts == [0.35]


@pytest.mark.parametrize(("raw_timeout", "expected"), [("0.75", 0.75), (2, 2.0), (0.5, 0.5), (60.0, 60.0)])
def test_valid_probe_timeout_accepted(monkeypatch, raw_timeout: Any, expected: float):
    seen_timeouts: list[float] = []

    def fake_probe(host: str, port: int, *, timeout: float) -> bool:
        seen_timeouts.append(timeout)
        return True

    monkeypatch.setattr("aiuse.analysis.local_runtimes._tcp_open", fake_probe)
    cfg = {
        "analysis": {
            "local_runtimes": {
                "enabled": True,
                "probe_timeout_seconds": raw_timeout,
                "endpoints": [{"name": "Ollama", "host": "127.0.0.1", "port": 11434}],
            }
        }
    }
    assert len(maybe_local_runtime_alerts(_empty_snap(), config=cfg)) == 1
    assert seen_timeouts == [expected]


@pytest.mark.parametrize(
    "bad_port",
    [
        True,
        False,
        1234.5,
        float("inf"),
        float("nan"),
        0,
        -1,
        65536,
        10**400,
        "abc",
        "²²",
        "123456",
        "11434\n",
        " 11434 ",
        "",
        None,
        [],
    ],
)
def test_invalid_ports_rejected(monkeypatch, bad_port: Any):
    called = False

    def fake_probe(*_a: Any, **_k: Any) -> bool:
        nonlocal called
        called = True
        return True

    monkeypatch.setattr("aiuse.analysis.local_runtimes._tcp_open", fake_probe)
    cfg = {
        "analysis": {
            "local_runtimes": {
                "enabled": True,
                "endpoints": [{"name": "Ollama", "host": "127.0.0.1", "port": bad_port}],
            }
        }
    }
    assert maybe_local_runtime_alerts(_empty_snap(), config=cfg) == []
    assert not called


@pytest.mark.parametrize(
    ("raw_port", "expected"), [(11434, 11434), ("11434", 11434), ("00080", 80), (1, 1), (65535, 65535)]
)
def test_valid_ports_accepted(monkeypatch, raw_port: Any, expected: int):
    seen_ports: list[int] = []

    def fake_probe(host: str, port: int, *, timeout: float) -> bool:
        seen_ports.append(port)
        return True

    monkeypatch.setattr("aiuse.analysis.local_runtimes._tcp_open", fake_probe)
    cfg = {
        "analysis": {
            "local_runtimes": {
                "enabled": True,
                "endpoints": [{"name": "Ollama", "host": "127.0.0.1", "port": raw_port}],
            }
        }
    }
    assert len(maybe_local_runtime_alerts(_empty_snap(), config=cfg)) == 1
    assert seen_ports == [expected]


@pytest.mark.parametrize("bad_flag", ["false", "true", 1, 0, None, False])
def test_allow_non_loopback_requires_exact_true(monkeypatch, bad_flag: Any):
    monkeypatch.setattr("aiuse.analysis.local_runtimes._tcp_open", lambda *a, **k: True)
    cfg = {
        "analysis": {
            "local_runtimes": {
                "enabled": True,
                "allow_non_loopback": bad_flag,
                "endpoints": [{"name": "Remote", "host": "10.0.0.5", "port": 11434}],
            }
        }
    }
    assert maybe_local_runtime_alerts(_empty_snap(), config=cfg) == []


def test_allow_non_loopback_true_permits_remote(monkeypatch):
    monkeypatch.setattr("aiuse.analysis.local_runtimes._tcp_open", lambda *a, **k: True)
    cfg = {
        "analysis": {
            "local_runtimes": {
                "enabled": True,
                "allow_non_loopback": True,
                "endpoints": [{"name": "Remote", "host": "10.0.0.5", "port": 11434}],
            }
        }
    }
    alerts = maybe_local_runtime_alerts(_empty_snap(), config=cfg)
    assert len(alerts) == 1
    assert alerts[0].window_label == "Remote @ 10.0.0.5:11434"


@pytest.mark.parametrize(
    "bad_host",
    ["127.0.0.1\n", "127.0.0.1\r\n", "127.0.0.1\x00", "127.0.0.1\x7f", "127.0.0.1 80", " 127.0.0.1 ", "   ", "", 123],
)
def test_invalid_host_skipped(monkeypatch, bad_host: Any):
    called = False

    def fake_probe(*_a: Any, **_k: Any) -> bool:
        nonlocal called
        called = True
        return True

    monkeypatch.setattr("aiuse.analysis.local_runtimes._tcp_open", fake_probe)
    cfg = {
        "analysis": {
            "local_runtimes": {
                "enabled": True,
                "allow_non_loopback": True,
                "endpoints": [{"name": "Bad", "host": bad_host, "port": 11434}],
            }
        }
    }
    assert maybe_local_runtime_alerts(_empty_snap(), config=cfg) == []
    assert not called


def test_uppercase_localhost_ipv6_default_host_and_name_sanitization(monkeypatch):
    probed: list[tuple[str, int]] = []

    def fake_probe(host: str, port: int, *, timeout: float) -> bool:
        probed.append((host, port))
        return True

    monkeypatch.setattr("aiuse.analysis.local_runtimes._tcp_open", fake_probe)
    cfg = {
        "analysis": {
            "local_runtimes": {
                "enabled": True,
                "endpoints": [
                    {"name": "Ollama\x00\x1b\n  Local\t\x7f", "host": "LOCALHOST", "port": 11434},
                    {"name": "\x00\x1f  \x7f", "host": "::1", "port": 1234},
                    {"name": 999, "port": 8080},
                ],
            }
        }
    }
    alerts = maybe_local_runtime_alerts(_empty_snap(), config=cfg)
    assert probed == [("LOCALHOST", 11434), ("::1", 1234), ("127.0.0.1", 8080)]
    assert [a.window_label for a in alerts] == [
        "Ollama Local @ LOCALHOST:11434",
        "local @ ::1:1234",
        "local @ 127.0.0.1:8080",
    ]
    assert "Ollama Local" in alerts[0].message


def _make_snap_with_remaining(values: list[Any]) -> Snapshot:
    windows = [QuotaWindow(label=f"w{i}", remaining_percent=v) for i, v in enumerate(values)]
    return Snapshot(
        collected_at=utcnow(),
        accounts=[
            AccountUsage(
                source="cswap",
                provider="claude",
                billing_kind=BillingKind.SUBSCRIPTION_WINDOW,
                windows=windows,
            )
        ],
    )


def test_subscriptions_look_empty_ignores_non_finite_bool_and_overflow():
    invalid_values: list[Any] = [float("nan"), float("inf"), float("-inf"), True, False, 10**400, "0"]
    assert _subscriptions_look_empty(_make_snap_with_remaining(invalid_values)) is False
    assert _subscriptions_look_empty(_make_snap_with_remaining([*invalid_values, 0.0])) is True
    assert _subscriptions_look_empty(_make_snap_with_remaining([*invalid_values, 50.0])) is False
    assert _subscriptions_look_empty(_make_snap_with_remaining([0, 1])) is True


def test_tcp_open_guards_and_error_handling(monkeypatch):
    calls: list[tuple[tuple[str, int], float]] = []

    class _DummyConn:
        def __enter__(self) -> _DummyConn:
            return self

        def __exit__(self, *_a: object) -> None:
            return None

    def fake_connect(address: tuple[str, int], timeout: float) -> _DummyConn:
        calls.append((address, timeout))
        return _DummyConn()

    monkeypatch.setattr("aiuse.analysis.local_runtimes.socket.create_connection", fake_connect)

    bad_host: Any = 123
    bad_port_bool: Any = True
    bad_port_float: Any = 1234.5
    assert _tcp_open("127.0.0.1\x00evil", 11434, timeout=0.35) is False
    assert _tcp_open("127.0.0.1\n", 11434, timeout=0.35) is False
    assert _tcp_open("", 11434, timeout=0.35) is False
    assert _tcp_open(bad_host, 11434, timeout=0.35) is False
    assert _tcp_open("127.0.0.1", 0, timeout=0.35) is False
    assert _tcp_open("127.0.0.1", 65536, timeout=0.35) is False
    assert _tcp_open("127.0.0.1", bad_port_bool, timeout=0.35) is False
    assert _tcp_open("127.0.0.1", bad_port_float, timeout=0.35) is False
    assert calls == []

    for bad_timeout in (float("nan"), float("inf"), -1.0, 60.1, 1e308, True, "bad", 10**400):
        timeout_arg: Any = bad_timeout
        assert _tcp_open("127.0.0.1", 11434, timeout=timeout_arg) is True
        assert calls[-1] == (("127.0.0.1", 11434), 0.35)
        assert math.isfinite(calls[-1][1])

    for exc in (OSError("refused"), ValueError("bad"), OverflowError("too big")):

        def raise_exc(*_a: Any, _exc: BaseException = exc, **_k: Any) -> _DummyConn:
            raise _exc

        monkeypatch.setattr("aiuse.analysis.local_runtimes.socket.create_connection", raise_exc)
        assert _tcp_open("127.0.0.1", 11434, timeout=0.35) is False


def test_tcp_open_large_timeout_connects_to_real_loopback_socket():
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as server:
        server.bind(("127.0.0.1", 0))
        server.listen(1)
        port = server.getsockname()[1]
        assert _tcp_open("127.0.0.1", port, timeout=1e308) is True
