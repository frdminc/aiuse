"""Report sections for the styled pretty display (ANSI-colored, plan-glance last)."""

from __future__ import annotations

import math
import numbers
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from typing import Any

from aiuse.analysis.history import (
    compute_learned_burn_rates,
    history_section_lines,
    should_learn_from_history,
)
from aiuse.models import Snapshot, Urgency, UseOrLoseAlert, provider_display_name
from aiuse.report import (
    ACTION_PLAN_MAX_LINES,
    ACTION_PLAN_WIDTH,
    URGENCY_ICON,
    _capacity_summary_line,
    _human_deadline,
    _physical_line_count,
    _render_account,
    _render_action_plan,
    _render_brief_action_plan,
    _render_cross_checks,
    _sorted_accounts,
    _Style,
    _tips_lines,
    collected_meta_line,
)

_DEFAULT_WAKING_HOURS = 16.0
_DEFAULT_RETENTION_DAYS = 90
_MAX_RETENTION_DAYS = 3650
_MAX_GLANCE_WIDTH = 1000


def _finite_float(value: object) -> float | None:
    """Return a finite float (normalizing -0.0 to 0.0), or None for invalid inputs."""
    if value is None or isinstance(value, bool) or not isinstance(value, numbers.Real):
        return None
    try:
        num = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    if not math.isfinite(num):
        return None
    return 0.0 if num == 0.0 else num


def _single_line_text(value: object, fallback: str = "") -> str:
    """Return single-line sanitized text with ASCII control characters replaced by spaces."""
    if not isinstance(value, str):
        return fallback
    cleaned = "".join(" " if ord(c) < 32 or ord(c) == 127 else c for c in value)
    collapsed = " ".join(cleaned.split())
    return collapsed or fallback


def _valid_waking_hours(value: object) -> float:
    """Return waking hours in (0, 24], defaulting to 16.0 for invalid values."""
    if isinstance(value, bool):
        return _DEFAULT_WAKING_HOURS
    if isinstance(value, str):
        try:
            val = float(value.strip())
        except (ValueError, OverflowError):
            return _DEFAULT_WAKING_HOURS
    else:
        parsed = _finite_float(value)
        if parsed is None:
            return _DEFAULT_WAKING_HOURS
        val = parsed
    if math.isfinite(val) and 0.0 < val <= 24.0:
        return val
    return _DEFAULT_WAKING_HOURS


def _valid_retention_days(value: object) -> int:
    """Return retention days in [1, 3650], defaulting to 90 for invalid values."""
    if isinstance(value, bool):
        return _DEFAULT_RETENTION_DAYS
    if isinstance(value, int):
        val = value
    elif isinstance(value, str):
        try:
            val = int(value.strip())
        except (ValueError, OverflowError):
            return _DEFAULT_RETENTION_DAYS
    else:
        return _DEFAULT_RETENTION_DAYS
    if 1 <= val <= _MAX_RETENTION_DAYS:
        return val
    return _DEFAULT_RETENTION_DAYS


def _valid_width(value: object) -> int:
    """Return a display width in [1, 1000], defaulting to ACTION_PLAN_WIDTH."""
    if isinstance(value, int) and not isinstance(value, bool) and 1 <= value <= _MAX_GLANCE_WIDTH:
        return value
    return ACTION_PLAN_WIDTH


def _coerce_alerts(alerts: object) -> list[UseOrLoseAlert]:
    """Materialize alerts once into a list; treat None, text/bytes, or non-iterables as empty."""
    if alerts is None or isinstance(alerts, (str, bytes, bytearray, memoryview)):
        return []
    if not isinstance(alerts, Iterable):
        return []
    return list(alerts)


def _coerce_config(config: object) -> dict[str, Any] | None:
    """Convert any Mapping config to a plain dict, or return None."""
    return dict(config) if isinstance(config, Mapping) else None


def _urgency_icon(urgency: object) -> str:
    """Return the stripped urgency icon, or '·' for unknown/invalid urgency values."""
    if not isinstance(urgency, Urgency):
        return "·"
    return URGENCY_ICON.get(urgency, "   ").strip() or "·"


def _provider_label(provider: object) -> str:
    """Return a sanitized display name for a provider string, or 'unknown'."""
    raw = provider_display_name(provider) if isinstance(provider, str) else ""
    return _single_line_text(raw, "unknown")


@dataclass(frozen=True)
class ReportSection:
    """One titled block of lines (may include ANSI) for display."""

    title: str
    lines: list[str] = field(default_factory=list)
    kind: str = "body"  # header | providers | plan | plan-glance | errors | meta | tips | footer
    # Title may also carry ANSI when set via Style.
    title_ansi: str | None = None


def build_report_sections(
    snapshot: Snapshot,
    alerts: Iterable[UseOrLoseAlert],
    *,
    config: Mapping[str, Any] | None = None,
    full: bool = False,
    brief: bool = False,
    traditional_summary: bool = False,
    glance_width: int | None = None,
) -> list[ReportSection]:
    """Build sections for the styled report.

    Default is glance-first; ``full=True`` is the long report. ``brief`` is an
    alias of default (ignored when ``full=True``). Glance is always last.
    """
    del brief, traditional_summary
    s = _Style(True)
    sections: list[ReportSection] = []
    alert_list = _coerce_alerts(alerts)
    cfg = _coerce_config(config)
    accounts = _sorted_accounts(snapshot.accounts)
    n_accounts = len(accounts)
    n_actionable = sum(1 for a in alert_list if a.urgency not in (Urgency.INFO, Urgency.NONE))
    width = _valid_width(glance_width) if glance_width is not None else ACTION_PLAN_WIDTH

    meta = collected_meta_line(snapshot, n_accounts, n_actionable)
    raw_analysis = (cfg or {}).get("analysis")
    analysis_cfg: dict[str, Any] = dict(raw_analysis) if isinstance(raw_analysis, Mapping) else {}
    hist_lines = [s.dim(meta)]
    title = "AI USAGE — USE IT OR LOSE IT"
    if full:
        title += " (full)"
    sections.append(
        ReportSection(
            title=title,
            title_ansi=s.bold(s.cyan(title)),
            lines=hist_lines,
            kind="header",
        )
    )

    if snapshot.collector_errors:
        sections.append(
            ReportSection(
                title="Collector errors",
                title_ansi=s.bold(s.red("Collector errors")),
                lines=[s.red(f"- {_single_line_text(err, 'unknown error')}") for err in snapshot.collector_errors],
                kind="errors",
            )
        )

    waking_hours = _valid_waking_hours(analysis_cfg.get("waking_hours_per_day", 16))
    learned_burn_rates: dict[str, tuple[float, int]] = {}
    if full and should_learn_from_history(analysis_cfg):
        retention = _valid_retention_days(analysis_cfg.get("snapshot_retention_days", 90))
        learned_burn_rates = compute_learned_burn_rates(current=snapshot, retention_days=retention)

    if full:
        sections.append(
            ReportSection(
                title="History",
                title_ansi=s.bold(s.cyan("History")),
                lines=[s.dim(line) for line in history_section_lines(snapshot, analysis_cfg=analysis_cfg)],
                kind="meta",
            )
        )

        provider_lines: list[str] = []
        if accounts:
            for acc in accounts:
                provider_lines.extend(_render_account(acc, s, config=cfg, learned_burn_rates=learned_burn_rates))
        else:
            provider_lines.append(s.dim("(no provider data collected)"))
        sections.append(
            ReportSection(
                title="Per-provider usage",
                title_ansi=s.bold(s.cyan("Per-provider usage")),
                lines=provider_lines,
                kind="providers",
            )
        )

        cross_lines = [
            s.dim(
                "Tools poll at different times; multi-account Claude is cswap-only. "
                "Gaps rarely mean both tools are wrong."
            )
        ]
        if snapshot.cross_checks:
            cross_lines.extend(_render_cross_checks(snapshot.cross_checks, s))
        else:
            cross_lines.append(s.dim("(no overlapping live measurements were available)"))
        sections.append(
            ReportSection(
                title="Cross-checks (informational)",
                title_ansi=s.bold(s.magenta("Cross-checks (informational)")),
                lines=cross_lines,
                kind="meta",
            )
        )
        sections.append(
            ReportSection(
                title="Tips",
                title_ansi=s.bold(s.cyan("Tips")),
                lines=list(_tips_lines(s)),
                kind="tips",
            )
        )
        detailed = _render_action_plan(alert_list, s, width=width, waking_hours_per_day=waking_hours)
        detailed_lines = [line for line in detailed if line is not None]
        # Match classic full report: single plan when it fits; else detailed + glance.
        header_rows = 2  # title + rule in classic path
        if _physical_line_count(detailed_lines) + header_rows <= ACTION_PLAN_MAX_LINES:
            sections.append(
                ReportSection(
                    title="Action plan — use these before they reset",
                    title_ansi=s.bold(s.yellow("Action plan — use these before they reset")),
                    lines=detailed_lines,
                    kind="plan",
                )
            )
            return sections
        sections.append(
            ReportSection(
                title="Action plan (detailed)",
                title_ansi=s.bold(s.yellow("Action plan (detailed)")),
                lines=detailed_lines,
                kind="plan",
            )
        )

    else:
        capacity = _capacity_summary_line(alert_list, s)
        if capacity:
            sections.append(
                ReportSection(
                    title="Capacity",
                    title_ansi=s.dim("Capacity"),
                    lines=[capacity],
                    kind="meta",
                )
            )

    # Here the rule width and the usable width are the same thing: the panel
    # already spans the console, so `width` is a truthful clamp.
    glance = _render_brief_action_plan(alert_list, s, clamp_width=width, max_lines=ACTION_PLAN_MAX_LINES - 2)
    sections.append(
        ReportSection(
            title="Action plan — at a glance",
            title_ansi=s.bold(s.yellow("Action plan — at a glance")),
            lines=[line for line in glance if line is not None],
            kind="plan-glance",
        )
    )
    return sections


def alert_headline(alert: UseOrLoseAlert) -> str:
    """One-line headline for an alert (plain text)."""
    icon = _urgency_icon(alert.urgency)
    provider_name = _provider_label(alert.provider)
    who = _single_line_text(alert.account, "default")
    label = _single_line_text(alert.window_label, "window")
    if alert.kind == "prepaid":
        return f"{icon} {provider_name} · {who} · {label}"
    when_val = _finite_float(alert.days_until_reset)
    when = _human_deadline(when_val, estimated=bool(alert.deadline_is_estimated))
    rem = _finite_float(alert.remaining_percent)
    if rem is None:
        rem_text = "?% left"
    else:
        rem_clamped = 0.0 if rem <= 0.0 else rem
        rem_text = f"{rem_clamped:.0f}% left"
    verb = "pace" if alert.kind == "conserve" else "use"
    return f"{icon} {provider_name} · {who} · {label}: {rem_text} · {verb} {when}"
