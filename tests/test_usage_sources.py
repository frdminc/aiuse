"""Hardening tests for aiuse.usage_sources."""

from __future__ import annotations

import math
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import MappingProxyType
from typing import Any, cast

import pytest

from aiuse.collectors.acp_usage import AcpReading, AcpScan
from aiuse.usage_sources import (
    _acp_by_provider,
    _acp_detail,
    _as_sequence,
    pinned_usage_source,
    render_usage_sources,
    usage_source_report,
)


def _source_row(report: dict[str, Any], provider: str, source_id: str) -> dict[str, Any]:
    provider_row = next(row for row in report["providers"] if row["provider"] == provider)
    return next(src for src in provider_row["sources"] if src["id"] == source_id)


def _reading(
    *,
    provider: str = "claude",
    agent: str = "claude",
    measured_at: datetime,
    used: Any = 10,
    size: Any = 100,
    stale: bool = False,
    signals: tuple[str, ...] = ("usage_update",),
) -> AcpReading:
    return AcpReading(
        agent=agent,
        provider=provider,
        log_path=Path("20261220-120000-claude-1.jsonl"),
        measured_at=measured_at,
        used=used,
        size=size,
        signals=signals,
        stale=stale,
    )


def test_pinned_usage_source_mapping_and_invalid_inputs():
    pins = MappingProxyType({"claude": "cswap", "Gemini": "acp", "codex": "BLEND"})
    assert pinned_usage_source(pins, "claude") == "cswap"
    assert pinned_usage_source(pins, "antigravity") == "acp"
    assert pinned_usage_source(pins, "codex") is None

    assert pinned_usage_source(MappingProxyType({"claude": "  Blend  "}), "claude") is None
    assert pinned_usage_source(cast(Any, {123: "cswap", "claude": "codexbar"}), "claude") == "codexbar"
    assert pinned_usage_source(cast(Any, ["claude"]), "claude") is None
    assert pinned_usage_source(None, "claude") is None
    assert pinned_usage_source(pins, cast(Any, None)) is None
    assert pinned_usage_source(pins, cast(Any, 123)) is None
    assert pinned_usage_source(pins, "") is None
    assert pinned_usage_source(pins, "   ") is None


def test_usage_source_report_non_mapping_config_and_environ(tmp_path):
    for bad_cfg in (cast(Any, ["bad"]), cast(Any, 123), None):
        report = usage_source_report(bad_cfg, log_dir=tmp_path, which_fn=lambda _name: None, environ={})
        assert report["providers"]
        assert _source_row(report, "deepseek", "deepseek")["status"] == "enabled"

    malformed_cfg: dict[str, Any] = {
        "collectors": 123,
        "usage_sources": ["bad"],
    }
    report = usage_source_report(malformed_cfg, log_dir=tmp_path, which_fn=lambda _name: None, environ=cast(Any, 42))
    assert _source_row(report, "deepseek", "deepseek")["status"] == "enabled"
    assert _source_row(report, "sipb", "sipb")["status"] == "enabled"

    bad_env: dict[str, Any] = {
        "AIUSE_DEEPSEEK_API_KEY": None,
        "AIUSE_OPENROUTER_MANAGEMENT_KEY": 123,
        "MIT_SIPB_API_KEY": "   ",
        "AIUSE_RFAB_API_KEY": "configured",
    }
    env_report = usage_source_report({}, log_dir=tmp_path, which_fn=lambda _name: None, environ=bad_env)
    assert _source_row(env_report, "deepseek", "deepseek")["status"] == "enabled"
    assert _source_row(env_report, "openrouter", "openrouter")["status"] == "enabled"
    assert _source_row(env_report, "sipb", "sipb")["status"] == "enabled"
    assert _source_row(env_report, "rfab", "rfab")["status"] == "active"

    proxy_cfg = MappingProxyType(
        {
            "collectors": MappingProxyType(
                {
                    "acp": MappingProxyType({"enabled": None, "log_dir": str(tmp_path)}),
                    "cswap": MappingProxyType({"enabled": False}),
                }
            ),
            "usage_sources": MappingProxyType({"claude": "BLEND"}),
        }
    )
    proxy_report = usage_source_report(proxy_cfg, which_fn=lambda _name: "/usr/bin/tool", environ={})
    claude = next(row for row in proxy_report["providers"] if row["provider"] == "claude")
    assert claude["mode"] == "blend"
    assert _source_row(proxy_report, "claude", "cswap")["status"] == "disabled"
    assert _source_row(proxy_report, "claude", "acp")["status"] == "inactive"


@pytest.mark.parametrize(
    "bad_value",
    [10**400, True, False, math.nan, math.inf, -math.inf, -1, -0.5, "invalid", [], None],
)
def test_usage_source_report_max_age_hours_invalid_falls_back(monkeypatch, tmp_path, bad_value):
    seen: list[float] = []

    def fake_scan(*, log_dir=None, max_age_hours=168.0):
        seen.append(max_age_hours)
        return AcpScan(log_dir=tmp_path, log_dir_present=True)

    monkeypatch.setattr("aiuse.usage_sources.scan_acp_logs", fake_scan)

    if bad_value is not None:
        usage_source_report({}, log_dir=tmp_path, max_age_hours=cast(Any, bad_value), environ={})
    usage_source_report(
        {"collectors": {"acp": {"log_dir": str(tmp_path), "max_age_hours": bad_value}}},
        environ={},
    )
    assert seen
    assert all(value == 168.0 for value in seen)


@pytest.mark.parametrize(
    ("raw_value", "expected"),
    [(0, 0.0), (0.0, 0.0), (-0.0, 0.0), ("0", 0.0), ("24.5", 24.5), (12, 12.0)],
)
def test_usage_source_report_max_age_hours_preserves_zero_and_positive(monkeypatch, tmp_path, raw_value, expected):
    seen: list[float] = []

    def fake_scan(*, log_dir=None, max_age_hours=168.0):
        seen.append(max_age_hours)
        return AcpScan(log_dir=tmp_path, log_dir_present=True)

    monkeypatch.setattr("aiuse.usage_sources.scan_acp_logs", fake_scan)

    usage_source_report({}, log_dir=tmp_path, max_age_hours=cast(Any, raw_value), environ={})
    usage_source_report(
        {"collectors": {"acp": {"log_dir": str(tmp_path), "max_age_hours": raw_value}}},
        environ={},
    )
    assert seen == [expected, expected]
    assert not any(math.copysign(1.0, value) < 0 for value in seen)


@pytest.mark.parametrize(
    "bad_dir",
    [123, "", "   ", "bad\x00path", Path("bad\x00path")],
)
def test_usage_source_report_invalid_log_dir_becomes_none(monkeypatch, bad_dir):
    seen: list[str | Path | None] = []

    def fake_scan(*, log_dir=None, max_age_hours=168.0):
        seen.append(log_dir)
        return AcpScan(log_dir=None, log_dir_present=False)

    monkeypatch.setattr("aiuse.usage_sources.scan_acp_logs", fake_scan)

    usage_source_report({}, log_dir=cast(Any, bad_dir), environ={})
    usage_source_report({"collectors": {"acp": {"log_dir": bad_dir}}}, environ={})
    assert seen == [None, None]


def test_usage_source_report_valid_log_dir_is_stripped_or_preserved(monkeypatch, tmp_path):
    seen: list[str | Path | None] = []

    def fake_scan(*, log_dir=None, max_age_hours=168.0):
        seen.append(log_dir)
        return AcpScan(log_dir=tmp_path, log_dir_present=True)

    monkeypatch.setattr("aiuse.usage_sources.scan_acp_logs", fake_scan)

    usage_source_report({"collectors": {"acp": {"log_dir": "  relative/acp-logs  "}}}, environ={})
    usage_source_report({}, log_dir=tmp_path, environ={})
    assert seen == ["relative/acp-logs", tmp_path]


def test_quota_availability_fs_errors_and_lookup_edge_cases(monkeypatch, tmp_path):
    def raising_home():
        raise RuntimeError("HOME not set")

    def raising_is_file(self: Path) -> bool:
        raise OSError("unreadable path")

    monkeypatch.setattr(Path, "home", raising_home)
    monkeypatch.setattr(Path, "is_file", raising_is_file)

    report = usage_source_report({}, log_dir=tmp_path, which_fn=lambda _name: "   ", environ={})
    assert _source_row(report, "claude", "hermes")["status"] == "inactive"
    assert _source_row(report, "claude", "openusage_ai")["status"] == "inactive"
    assert _source_row(report, "claude", "cswap")["status"] == "inactive"

    bool_true_report = usage_source_report(
        {},
        log_dir=tmp_path,
        which_fn=cast(Any, lambda name: name in {"cswap", "openusage"}),
        environ={},
    )
    assert _source_row(bool_true_report, "claude", "cswap")["status"] == "active"
    assert _source_row(bool_true_report, "claude", "openusage_ai")["status"] == "active"
    assert _source_row(bool_true_report, "claude", "codexbar")["status"] == "inactive"


def test_render_usage_sources_guards_and_valid_output(tmp_path):
    assert render_usage_sources(cast(Any, None)) == ""
    assert render_usage_sources(cast(Any, ["bad"])) == ""
    assert render_usage_sources(cast(Any, "bad")) == ""

    malformed = {
        "aiuse_version": "9.9.9",
        "providers": [
            "not-a-mapping",
            {
                "provider": "claude",
                "sources": ["not-a-mapping", {"id": "cswap"}],
            },
        ],
        "acp_agents_without_usage": "goose",
        "acp_log_dir": None,
        "acp_log_dir_present": False,
    }
    rendered = render_usage_sources(malformed)
    assert rendered.splitlines()[0] == "usage sources (aiuse 9.9.9)"
    assert "1. claude (claude)  blend" in rendered
    assert "1.1 cswap          ?          ?" in rendered
    assert "g, o, o, s, e" not in rendered
    assert "ACP log directory is absent (None)." in rendered

    bytes_missing = render_usage_sources({"acp_agents_without_usage": b"goose", "acp_log_dir_present": True})
    assert "ACP servers with no usage fields" not in bytes_missing

    mixed_missing = render_usage_sources(
        {"acp_agents_without_usage": ["", "   ", 123, "cursor"], "acp_log_dir_present": True}
    )
    assert "cursor." in mixed_missing

    valid = usage_source_report(
        {"usage_sources": {"claude": "cswap"}},
        log_dir=tmp_path / "missing",
        which_fn=lambda name: "/usr/bin/" + name,
        environ={},
    )
    valid_text = render_usage_sources(valid)
    assert f"usage sources (aiuse {valid['aiuse_version']})" in valid_text
    assert "pinned:cswap" in valid_text
    assert "ACP log directory is absent" in valid_text


def test_acp_by_provider_mixed_naive_and_aware_datetimes():
    base = datetime(2026, 12, 20, 12, 0, tzinfo=timezone.utc)
    older_naive = _reading(provider="claude", measured_at=datetime(2026, 12, 20, 11, 0), used=10, size=100)
    newer_aware = _reading(
        provider="claude",
        measured_at=datetime(2026, 12, 20, 18, 0, tzinfo=timezone(timedelta(hours=5))),  # 13:00 UTC
        used=20,
        size=100,
    )
    newer_naive = _reading(provider="codex", measured_at=datetime(2026, 12, 20, 14, 0), used=30, size=100)
    older_aware = _reading(provider="codex", measured_at=base, used=40, size=100)

    fresh, stale = _acp_by_provider([older_naive, newer_aware, older_aware, newer_naive])
    assert stale == {}
    assert fresh["claude"] is newer_aware
    assert fresh["codex"] is newer_naive


@pytest.mark.parametrize(
    ("used", "size", "expected"),
    [
        (True, 100, "no context used/size"),
        (10, True, "no context used/size"),
        (False, 100, "no context used/size"),
        (10, False, "no context used/size"),
        (10, 0, "no context used/size"),
        (10, -5, "no context used/size"),
        (10.5, 100, "no context used/size"),
        (10, 100.0, "no context used/size"),
        (0, 100, "0/100 context tokens"),
        (25, 200, "25/200 context tokens"),
    ],
)
def test_acp_detail_guards_bool_and_non_positive_size(used, size, expected):
    reading = _reading(measured_at=datetime(2026, 12, 20, 12, 0, tzinfo=timezone.utc), used=used, size=size)
    assert expected in _acp_detail(reading)


def test_as_sequence_and_render_ignore_memoryview():
    assert _as_sequence(memoryview(b"ab")) == ()
    rendered = render_usage_sources(
        {"acp_agents_without_usage": memoryview(b"ab"), "providers": memoryview(b"ab"), "acp_log_dir_present": True}
    )
    assert rendered == "usage sources (aiuse ?)\n"
