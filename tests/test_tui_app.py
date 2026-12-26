"""Unit tests for aiuse.tui.app markup, coercion, generator, and width guards."""

from __future__ import annotations

import io
from datetime import timedelta
from types import MappingProxyType
from typing import Any

import pytest
from rich.console import Console
from rich.text import Text

from aiuse.models import (
    AccountUsage,
    BillingKind,
    QuotaWindow,
    Snapshot,
    Urgency,
    UseOrLoseAlert,
    utcnow,
)
from aiuse.tui import app as tui_app
from aiuse.tui.builders import ReportSection


def _render_to_str(renderable: Any, *, width: int = 80) -> str:
    buf = io.StringIO()
    console = Console(file=buf, width=width, highlight=False, soft_wrap=True, emoji=False, color_system=None)
    console.print(renderable)
    return buf.getvalue()


def _sample_snapshot() -> Snapshot:
    return Snapshot(
        collected_at=utcnow(),
        accounts=[
            AccountUsage(
                source="codexbar",
                provider="codex",
                billing_kind=BillingKind.SUBSCRIPTION_WINDOW,
                windows=[
                    QuotaWindow(
                        label="Codex weekly quota",
                        used_percent=20,
                        remaining_percent=80,
                        resets_at=utcnow() + timedelta(days=2),
                        window_minutes=10080,
                    )
                ],
            )
        ],
    )


def _sample_alert(window_label: str = "Codex weekly quota") -> UseOrLoseAlert:
    return UseOrLoseAlert(
        urgency=Urgency.HIGH,
        provider="codex",
        account="user@example.com",
        window_label=window_label,
        remaining_percent=80.0,
        days_until_reset=2.0,
        plan=None,
        message="use it",
        source="codexbar",
        score=75.0,
        kind="burn",
    )


def test_as_text_preserves_ansi_styles_and_plain_text():
    text = tui_app._as_text("\033[1;31mAlert\033[0m [/unmatched]")
    assert isinstance(text, Text)
    assert text.plain == "Alert [/unmatched]"
    assert text.spans
    assert _render_to_str(text).strip() == "Alert [/unmatched]"


@pytest.mark.parametrize("raw", ["[bold]", "[/unmatched]", "[bold]hi[/other]"])
def test_as_text_renders_rich_like_brackets_literally(raw):
    text = tui_app._as_text(raw)
    assert isinstance(text, Text)
    assert text.plain == raw
    assert text.spans == []
    assert _render_to_str(text).strip() == raw


def test_as_text_scrubs_unsafe_controls_and_preserves_esc_and_tab():
    raw = "a\x00b\x07c\x7fd\x1fe\rf\ng\th\033[32mok\033[0m"
    text = tui_app._as_text(raw)
    assert text.plain == "abcde f g\thok"
    assert text.spans
    for bad in ("\x00", "\x07", "\x7f", "\x1f", "\r", "\n"):
        assert bad not in text.plain
    assert "\t" in text.plain


def test_as_text_handles_none_and_non_string():
    assert tui_app._as_text(None) == Text("")
    assert tui_app._as_text(12345) == Text("12345")


@pytest.mark.parametrize("bad_lines", [None, "single", b"bytes", bytearray(b"array"), memoryview(b"mv"), 99])
def test_body_group_rejects_non_line_iterables(bad_lines):
    group = tui_app._body_group(bad_lines)
    assert len(group.renderables) == 1
    assert group.renderables[0] == Text("")


def test_body_group_empty_and_mixed_lines():
    empty = tui_app._body_group([])
    assert empty.renderables == [Text("")]

    mixed = tui_app._body_group(["", "plain", "[/bad]", "[bold]lit", None, 42, "x\x00\ry\nz", "\033[33mwarn\033[0m"])
    assert len(mixed.renderables) == 8
    assert all(isinstance(part, Text) for part in mixed.renderables)
    rendered = _render_to_str(mixed)
    assert "[/bad]" in rendered
    assert "[bold]lit" in rendered
    assert "42" in rendered
    assert "x y z" in rendered
    assert "warn" in rendered


@pytest.mark.parametrize("bad_alerts", [None, "abc", b"abc", bytearray(b"abc"), memoryview(b"abc"), 42])
def test_coerce_alerts_rejects_invalid_values(bad_alerts):
    assert tui_app._coerce_alerts(bad_alerts) == []


def test_coerce_config_copies_mapping_and_rejects_non_mapping():
    raw = MappingProxyType({"analysis": {"waking_hours_per_day": 14}})
    copied = tui_app._coerce_config(raw)
    assert isinstance(copied, dict)
    assert copied == {"analysis": {"waking_hours_per_day": 14}}
    assert tui_app._coerce_config(["not", "a", "mapping"]) is None
    assert tui_app._coerce_config("invalid") is None
    assert tui_app._coerce_config(None) is None


@pytest.mark.parametrize(
    ("raw", "subtract", "expected"),
    [
        (True, 0, 80),
        (False, 0, 80),
        (0, 0, 80),
        (-5, 0, 80),
        ("120", 0, 80),
        (None, 0, 80),
        (10, 0, 40),
        (42, 4, 40),
        (80, 4, 76),
        (10000, 0, 1000),
        (10000, 4, 1000),
    ],
)
def test_safe_width_clamps_and_defaults(raw, subtract, expected):
    assert tui_app._safe_width(raw, subtract=subtract) == expected


@pytest.mark.parametrize(
    ("kind", "title"),
    [
        ("header", "Header [/bad] [bold]"),
        ("plan-glance", "Glance [/bad] [red]"),
        ("meta", "Capacity"),
        ("body", "Default [/bad] [dim]"),
    ],
)
def test_print_section_variants_render_literal_brackets(kind, title):
    buf = io.StringIO()
    console = Console(file=buf, width=80, highlight=False, soft_wrap=True, emoji=False, color_system=None)
    section = ReportSection(
        title=title,
        title_ansi=None if kind == "meta" else f"\033[1m{title}\033[0m",
        lines=["body line [/unmatched]", "[bold]kept literally", ""],
        kind=kind,
    )
    tui_app._print_section(console, section)
    out = buf.getvalue()
    assert "body line [/unmatched]" in out
    assert "[bold]kept literally" in out
    if kind != "meta":
        assert title in out


def test_run_usage_app_materializes_generator_alerts_for_both_passes(monkeypatch):
    snap = _sample_snapshot()
    alerts_data = [_sample_alert("w1"), _sample_alert("w2")]
    seen: dict[str, Any] = {}

    def fake_meta(snapshot, alerts, *, color=None):
        seen["meta_alerts"] = list(alerts)
        seen["meta_color"] = color
        return "meta [/bad]\nline2"

    def fake_matrix(alerts, *, snapshot=None, config=None, color=None, width=None, ai_note=True):
        seen["matrix_alerts"] = list(alerts)
        seen["matrix_config"] = config
        seen["matrix_color"] = color
        seen["matrix_width"] = width
        seen["matrix_ai_note"] = ai_note
        return "row [/bad]\n\nrow2"

    monkeypatch.setattr(tui_app, "render_stderr_meta", fake_meta)
    monkeypatch.setattr(tui_app, "render_clock_matrix", fake_matrix)

    stdout = io.StringIO()
    stderr = io.StringIO()
    monkeypatch.setattr(tui_app.sys, "stderr", stderr)

    def make_console(*, file=None, **_kwargs):
        return Console(
            file=stderr if file is stderr else stdout,
            width=95,
            highlight=False,
            soft_wrap=True,
            emoji=False,
            color_system=None,
        )

    monkeypatch.setattr(tui_app, "Console", make_console)

    tui_app.run_usage_app(
        snap,
        (alert for alert in alerts_data),
        config=MappingProxyType({"k": "v"}),
        full=False,
        quiet=False,
        color=False,
    )

    assert seen["meta_alerts"] == alerts_data
    assert seen["matrix_alerts"] == alerts_data
    assert seen["meta_color"] is False
    assert seen["matrix_color"] is False
    assert isinstance(seen["matrix_config"], dict)
    assert seen["matrix_config"] == {"k": "v"}
    assert seen["matrix_width"] == 95
    assert seen["matrix_ai_note"] is False
    assert "meta [/bad]" in stderr.getvalue()
    assert "row [/bad]" in stdout.getvalue()
    assert "row2" in stdout.getvalue()


def test_run_usage_app_quiet_skips_stderr_meta(monkeypatch):
    meta_called = False
    captured: dict[str, Any] = {}

    def fake_meta(*_args, **_kwargs):
        nonlocal meta_called
        meta_called = True
        return "should not run"

    def fake_matrix(alerts, **kwargs):
        captured["alerts"] = list(alerts)
        captured["ai_note"] = kwargs["ai_note"]
        return "table ok"

    monkeypatch.setattr(tui_app, "render_stderr_meta", fake_meta)
    monkeypatch.setattr(tui_app, "render_clock_matrix", fake_matrix)

    tui_app.run_usage_app(_sample_snapshot(), [_sample_alert()], full=False, quiet=True)
    assert meta_called is False
    assert captured["ai_note"] is True
    assert len(captured["alerts"]) == 1


def test_run_usage_app_full_materializes_alerts_copies_config_and_clamps_width(monkeypatch):
    alerts_data = [_sample_alert("w1"), _sample_alert("w2")]
    raw_cfg = MappingProxyType({"analysis": {"waking_hours_per_day": 12}})
    captured: dict[str, Any] = {}

    def fake_build(snapshot, alerts, **kwargs):
        captured["alerts"] = alerts
        captured["config"] = kwargs["config"]
        captured["glance_width"] = kwargs["glance_width"]
        return [ReportSection(title="T", lines=["ok [/bad]"], kind="header")]

    class FakeConsole:
        width = 10000

        def __init__(self, **_kwargs):
            self.printed: list[Any] = []

        def print(self, *args, **_kwargs):
            self.printed.extend(args)

    monkeypatch.setattr(tui_app, "build_report_sections", fake_build)
    monkeypatch.setattr(tui_app, "Console", FakeConsole)

    tui_app.run_usage_app(_sample_snapshot(), (a for a in alerts_data), config=raw_cfg, full=True)

    assert captured["alerts"] == alerts_data
    assert isinstance(captured["config"], dict)
    assert captured["config"] == {"analysis": {"waking_hours_per_day": 12}}
    assert captured["glance_width"] == 1000


def test_run_usage_app_guards_non_mapping_config_non_bool_color_and_bad_widths(monkeypatch):
    captured: dict[str, Any] = {}

    def fake_meta(snapshot, alerts, *, color=None):
        captured["meta_color"] = color
        return "meta"

    def fake_matrix(alerts, *, snapshot=None, config=None, color=None, width=None, ai_note=True):
        captured["config"] = config
        captured["color"] = color
        captured["width"] = width
        return "table"

    monkeypatch.setattr(tui_app, "render_stderr_meta", fake_meta)
    monkeypatch.setattr(tui_app, "render_clock_matrix", fake_matrix)

    for bad_width, expected_default, expected_full in [
        (True, 80, 76),
        (0, 80, 76),
        (-5, 80, 76),
        (10000, 1000, 1000),
    ]:

        class FakeConsole:
            width = bad_width

            def __init__(self, **_kwargs):
                pass

            def print(self, *_args, **_kwargs):
                pass

        monkeypatch.setattr(tui_app, "Console", FakeConsole)
        bad_cfg: Any = "not-a-mapping"
        bad_color: Any = "always"
        tui_app.run_usage_app(
            _sample_snapshot(),
            [_sample_alert()],
            config=bad_cfg,
            full=False,
            color=bad_color,
        )
        assert captured["config"] is None
        assert captured["meta_color"] is None
        assert captured["color"] is None
        assert captured["width"] == expected_default

        full_captured: dict[str, Any] = {}

        def fake_build(snapshot, alerts, **kwargs):
            full_captured.update(kwargs)
            return []

        monkeypatch.setattr(tui_app, "build_report_sections", fake_build)
        bad_cfg_full: Any = 123
        bad_color_full: Any = 1
        tui_app.run_usage_app(
            _sample_snapshot(),
            [_sample_alert()],
            config=bad_cfg_full,
            full=True,
            color=bad_color_full,
        )
        assert full_captured["config"] is None
        assert full_captured["glance_width"] == expected_full


@pytest.mark.parametrize("bad_output", [None, 123, ["line1", "line2"]])
def test_run_usage_app_handles_non_string_meta_and_table(monkeypatch, bad_output):
    printed: list[Any] = []

    class FakeConsole:
        width = 80

        def __init__(self, **_kwargs):
            pass

        def print(self, *args, **_kwargs):
            printed.extend(args)

    monkeypatch.setattr(tui_app, "Console", FakeConsole)
    monkeypatch.setattr(tui_app, "render_stderr_meta", lambda *_a, **_kw: bad_output)
    monkeypatch.setattr(tui_app, "render_clock_matrix", lambda *_a, **_kw: bad_output)

    tui_app.run_usage_app(_sample_snapshot(), [_sample_alert()], full=False, quiet=False)
    assert printed == []
