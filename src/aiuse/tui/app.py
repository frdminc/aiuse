"""Styled static pretty report via Rich (full scrollback; no Textual/Layout)."""

from __future__ import annotations

import sys
from collections.abc import Iterable, Mapping
from typing import Any

from rich.console import Console, Group
from rich.panel import Panel
from rich.rule import Rule
from rich.text import Text

from aiuse.models import Snapshot, UseOrLoseAlert
from aiuse.report import render_clock_matrix, render_stderr_meta
from aiuse.tui.builders import ReportSection, build_report_sections

# Panel chrome (borders + padding) eats columns from glance clamp width.
_PANEL_CHROME = 4


def _strip_unsafe_controls(value: str) -> str:
    """Replace CR/LF with spaces and drop C0/DEL control chars except ESC and TAB."""
    return "".join(
        " " if ch in ("\r", "\n") else ch
        for ch in value
        if ch in ("\r", "\n", "\033", "\t") or (ord(ch) >= 32 and ch != "\x7f")
    )


def _as_text(value: object) -> Text:
    """Return a Rich ``Text`` object without interpreting Rich ``[tag]`` markup."""
    raw = "" if value is None else value if isinstance(value, str) else str(value)
    cleaned = _strip_unsafe_controls(raw)
    if "\033" in cleaned:
        return Text.from_ansi(cleaned)
    return Text(cleaned)


def _coerce_lines(lines: object) -> list[str]:
    """Coerce an iterable of lines to strings, rejecting scalar and byte values."""
    if lines is None or isinstance(lines, (str, bytes, bytearray, memoryview)) or not isinstance(lines, Iterable):
        return []
    return ["" if item is None else item if isinstance(item, str) else str(item) for item in lines]


def _coerce_alerts(alerts: object) -> list[UseOrLoseAlert]:
    """Materialize an alert iterable once so repeated render passes see every alert."""
    if alerts is None or isinstance(alerts, (str, bytes, bytearray, memoryview)) or not isinstance(alerts, Iterable):
        return []
    return list(alerts)


def _coerce_config(config: object) -> dict[str, Any] | None:
    """Return a shallow dict copy for mapping configs, or ``None`` otherwise."""
    if isinstance(config, Mapping):
        return dict(config)
    return None


def _safe_width(raw: object, *, subtract: int = 0) -> int:
    """Clamp console width to [40, 1000], falling back to 80 for invalid inputs."""
    base = raw if isinstance(raw, int) and not isinstance(raw, bool) and raw > 0 else 80
    return max(40, min(base - subtract, 1000))


def _body_group(lines: object) -> Group:
    parts = [_as_text(line) for line in _coerce_lines(lines)]
    return Group(*parts) if parts else Group(Text(""))


def _print_section(console: Console, section: ReportSection) -> None:
    title = _as_text(section.title_ansi or section.title or "")
    body = _body_group(section.lines)

    if section.kind == "header":
        console.print(title)
        console.print(body)
        console.print()
        return

    if section.kind == "plan-glance":
        console.print(
            Panel(
                body,
                title=title,
                border_style="yellow",
                padding=(0, 1),
            )
        )
        console.print()
        return

    if section.kind == "meta" and section.title == "Capacity":
        console.print(body)
        console.print()
        return

    console.print(Rule(title, style="dim"))
    console.print(body)
    console.print()


def run_usage_app(
    snapshot: Snapshot,
    alerts: Iterable[UseOrLoseAlert],
    *,
    config: Mapping[str, Any] | None = None,
    full: bool = False,
    brief: bool = False,
    traditional_summary: bool = False,
    quiet: bool = False,
    color: bool | None = None,
) -> None:
    """Print the styled report (default: usage table on stdout, meta on stderr)."""
    alert_list = _coerce_alerts(alerts)
    cfg = _coerce_config(config)
    color_flag = color if isinstance(color, bool) else None

    if not full:
        out = Console(highlight=False, soft_wrap=True, emoji=False)
        width = _safe_width(out.width)
        if not quiet:
            err = Console(file=sys.stderr, highlight=False, soft_wrap=True, emoji=False)
            meta: object = render_stderr_meta(snapshot, alert_list, color=color_flag)
            if isinstance(meta, str):
                for line in meta.splitlines():
                    err.print(_as_text(line))
        table: object = render_clock_matrix(
            alert_list,
            snapshot=snapshot,
            config=cfg,
            color=color_flag,
            width=width,
            # The stderr meta already led with the AI line; -q keeps it under the table.
            ai_note=quiet,
        )
        if isinstance(table, str):
            for line in table.splitlines():
                out.print(_as_text(line))
        return

    console = Console(highlight=False, soft_wrap=True, emoji=False)
    glance_width = _safe_width(console.width, subtract=_PANEL_CHROME)
    sections = build_report_sections(
        snapshot,
        alert_list,
        config=cfg,
        full=True,
        brief=brief,
        traditional_summary=traditional_summary,
        glance_width=glance_width,
    )
    for section in sections:
        _print_section(console, section)
