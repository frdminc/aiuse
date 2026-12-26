"""Deterministic rich chat-format renderer (``--for-chat`` / ``--format chat``).

Produces a structured, emoji-classified report suitable for Telegram, Discord,
Slack, and other messaging clients.  No ANSI escape sequences, no hard wraps,
no LLM tokens — pure code rendering from the same ``Snapshot`` + ``alerts``
data the pretty terminal renderer uses.

Spec: https://github.com/frdminc/aiuse/issues/29
"""

from __future__ import annotations

import math
import re
from datetime import datetime, timezone
from typing import Any, Mapping

from aiuse.analysis.pace import (
    cursor_breakdown_window,
    format_pace,
    human_window_label,
    independent_pool_key,
    is_cursor_on_demand_window,
    overall_pace,
    pool_key_for_window,
    pool_scope_label,
    window_pace,
)
from aiuse.models import (
    OPERATOR_APPROVAL_NOTICE,
    AccountUsage,
    BillingKind,
    PaceProfile,
    QuotaWindow,
    RoutingContext,
    Snapshot,
    UseOrLoseAlert,
    canonical_provider,
    classify_window_minutes,
    claude_model_scope,
    parse_dt,
    provider_display_name,
)
from aiuse.timefmt import exhaustion_lead_seconds, format_clock, lead_phrase

# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

EMOJI_GREEN = "🟢"
EMOJI_YELLOW = "🟡"
EMOJI_ORANGE = "🟠"
EMOJI_RED = "🔴"
EMOJI_PREPAID = "💳"
EMOJI_INFO = "ℹ️"

# Severity ordering (higher = worse).
_SEVERITY = {EMOJI_GREEN: 0, EMOJI_YELLOW: 1, EMOJI_ORANGE: 2, EMOJI_RED: 3}

# Maximum action items in the ACTION section.
MAX_ACTION_ITEMS = 5

# Window-duration sort order (shorter first).
_DURATION_ORDER = {"5h": 0, "daily": 1, "weekly": 2, "monthly": 3}

# Strip ANSI OSC/CSI/ESC sequences before stripping remaining C0/DEL/C1 controls.
_ANSI_RE = re.compile(
    r"\x1b\][^\x07\x1b]*(?:\x07|\x1b\\|$)"
    r"|\x9d[^\x07\x9c\x1b]*(?:\x07|\x9c|\x1b\\|$)"
    r"|\x1b\[[0-?]*[ -/]*[@-~]"
    r"|\x9b[0-?]*[ -/]*[@-~]"
    r"|\x1b[@-Z\\-_]"
)
_LINE_CTRL_RE = re.compile(r"[\r\n\t]+")
_CONTROL_CHAR_RE = re.compile(r"[\x00-\x1f\x7f-\x9f]")


def _finite_float(value: object) -> float | None:
    """Return a finite float, rejecting bool, non-numeric, NaN/inf, and overflow; normalize -0.0."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    try:
        num = float(value)
    except OverflowError:
        return None
    if not math.isfinite(num):
        return None
    if num == 0.0:
        return 0.0
    return num


def _normalize_utc(dt: datetime) -> datetime | None:
    """Normalize naive or aware datetimes to UTC, returning None on invalid tzinfo."""
    try:
        if dt.tzinfo is None or dt.tzinfo.utcoffset(dt) is None:
            return dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc)
    except (TypeError, OverflowError, ValueError):
        return None


def _safe_dt_lt(a: datetime | None, b: datetime | None) -> bool:
    """Compare datetimes safely, normalizing inputs to UTC."""
    if a is None or b is None:
        return False
    try:
        na = _normalize_utc(a)
        nb = _normalize_utc(b)
        if na is None or nb is None:
            return False
        return na < nb
    except (TypeError, OverflowError, ValueError):
        return False


def _safe_timestamp(dt: datetime | None) -> float:
    """Return POSIX timestamp for sorting, mapping None or invalid dates to +inf."""
    if dt is None:
        return float("inf")
    try:
        norm = _normalize_utc(dt)
        if norm is None:
            return float("inf")
        ts = norm.timestamp()
    except (OverflowError, OSError, TypeError, ValueError):
        return float("inf")
    return ts if math.isfinite(ts) else float("inf")


def _safe_format_clock(
    when: datetime | None,
    *,
    date: bool = False,
    weekday: bool = False,
) -> str:
    """Format a datetime for display without raising on invalid or extreme values."""
    if when is None:
        return "?"
    try:
        norm = _normalize_utc(when)
        if norm is None:
            return "?"
        return _sanitize_text(format_clock(norm, date=date, weekday=weekday))
    except (OverflowError, OSError, TypeError, ValueError):
        return "?"


def _safe_exhaustion_lead_seconds(
    exhaust_at: datetime | None,
    resets_at: datetime | None,
) -> float | None:
    """Compute exhaustion lead seconds safely across naive and aware datetimes."""
    if exhaust_at is None or resets_at is None:
        return None
    try:
        norm_exhaust = _normalize_utc(exhaust_at)
        norm_resets = _normalize_utc(resets_at)
        if norm_exhaust is None or norm_resets is None:
            return None
        return _finite_float(exhaustion_lead_seconds(norm_exhaust, norm_resets))
    except (TypeError, OverflowError, ValueError):
        return None


def _safe_lead_phrase(seconds: float | None) -> str:
    """Format lead_phrase safely for finite positive seconds."""
    secs = _finite_float(seconds)
    if secs is None or secs <= 0 or secs >= 1e10:
        return ""
    try:
        return lead_phrase(secs)
    except (OverflowError, ValueError):
        return ""


def _safe_days_until_reset(window: QuotaWindow, now: datetime | None) -> float | None:
    """Compute days until reset safely across naive and aware datetimes."""
    if window.resets_at is None:
        return None
    try:
        ref = _normalize_utc(now) if now is not None else datetime.now(timezone.utc)
        resets = _normalize_utc(window.resets_at)
        if ref is None or resets is None:
            return None
        return _finite_float((resets - ref).total_seconds() / 86400.0)
    except (TypeError, OverflowError, ValueError):
        return None


def _safe_window_pace(window: QuotaWindow, now: datetime | None) -> tuple[int | None, bool]:
    """Compute window pace safely when timestamps are naive or values are non-finite."""
    if now is None:
        return None, False
    rem = _finite_float(window.remaining())
    if rem is None or rem <= 0 or window.resets_at is None:
        return None, False
    try:
        norm_now = _normalize_utc(now)
        norm_reset = _normalize_utc(window.resets_at)
        if norm_now is None or norm_reset is None:
            return None, False
        if norm_reset is not window.resets_at:
            from dataclasses import replace

            window = replace(window, resets_at=norm_reset)
        return window_pace(window, norm_now)
    except (TypeError, OverflowError, ValueError):
        return None, False


def _safe_overall_pace(windows: list[QuotaWindow], now: datetime | None) -> tuple[int | None, bool]:
    """Compute overall pace safely across windows with possibly naive or non-finite fields."""
    if now is None or not windows:
        return None, False
    try:
        norm_now = _normalize_utc(now)
        if norm_now is None:
            return None, False
        safe_windows: list[QuotaWindow] = []
        for window in windows:
            rem = _finite_float(window.remaining())
            if rem is None or rem <= 0 or window.resets_at is None:
                continue
            norm_reset = _normalize_utc(window.resets_at)
            if norm_reset is None:
                continue
            if norm_reset is not window.resets_at:
                from dataclasses import replace

                safe_windows.append(replace(window, resets_at=norm_reset))
            else:
                safe_windows.append(window)
        if not safe_windows:
            return None, False
        return overall_pace(safe_windows, norm_now)
    except (TypeError, OverflowError, ValueError):
        return None, False


def _safe_score(value: object) -> float:
    """Return a comparable finite score, mapping non-finite values to -inf."""
    score = _finite_float(value)
    return score if score is not None else float("-inf")


def _sanitize_text(value: object) -> str:
    """Strip ANSI CSI/OSC escapes and C0/DEL/C1 control characters from display text."""
    if value is None:
        return ""
    text = value if isinstance(value, str) else str(value)
    if not text:
        return ""
    text = _ANSI_RE.sub("", text)
    text = _LINE_CTRL_RE.sub(" ", text)
    return _CONTROL_CHAR_RE.sub("", text)


def _format_english_list(items: list[str]) -> str:
    """Format a list of strings into proper English (e.g., A, B, and C)."""
    if not items:
        return ""
    if len(items) == 1:
        return items[0]
    if len(items) == 2:
        return f"{items[0]} and {items[1]}"
    return f"{', '.join(items[:-1])}, and {items[-1]}"


# ---------------------------------------------------------------------------
# Status emoji helpers
# ---------------------------------------------------------------------------


def _remaining_emoji(remaining: float) -> str:
    """Emoji from remaining-% bands."""
    value = _finite_float(remaining)
    if value is None:
        return EMOJI_RED
    if value < 10:
        return EMOJI_RED
    if value < 25:
        return EMOJI_ORANGE
    if value < 70:
        return EMOJI_YELLOW
    return EMOJI_GREEN


def _pace_emoji(pace_ratio: float | None) -> str | None:
    """Emoji override from pace ratio (may be None = no override)."""
    ratio = _finite_float(pace_ratio)
    if ratio is None:
        return None
    if ratio > 1.30:
        return EMOJI_ORANGE
    if ratio > 1.10:
        return EMOJI_YELLOW
    if ratio < 0.80:
        return EMOJI_GREEN
    return None


def _worst_emoji(a: str, b: str | None) -> str:
    """Return the more-severe of two emoji statuses."""
    if b is None:
        return a
    return a if _SEVERITY.get(a, 0) >= _SEVERITY.get(b, 0) else b


def status_emoji(
    remaining: float,
    pace_ratio: float | None = None,
) -> str:
    """Composite status emoji using severity aggregation."""
    rem_emoji = _remaining_emoji(remaining)
    pce_emoji = _pace_emoji(pace_ratio)
    return _worst_emoji(rem_emoji, pce_emoji)


# ---------------------------------------------------------------------------
# Pace interpretation language
# ---------------------------------------------------------------------------


def _projected_exhaustion_before_reset(
    pace: PaceProfile | None,
    resets_at: datetime | None,
) -> bool:
    """Whether the pace data projects exhaustion before the window resets.

    ``projected_exhaust_at`` alone is not sufficient evidence. It is set even
    for a window already at 0% (where it lands in the past) and for one being
    consumed slower than sustainably, so trusting it unguarded produced claims
    that contradicted their own numbers — "Pace: `0.00×` normal — projected to
    exhaust before reset". Burning below 1.0× cannot exhaust a window by its
    own reset, so require the ratio to support the claim. The plain report
    guards the same forecast differently (see ``_forecast_fragment``), which is
    why the two outputs used to disagree about the same alert.
    """
    if pace is None:
        return False
    ratio = _finite_float(pace.pace_ratio)
    if ratio is None or ratio < 1.0:
        return False
    projected = _finite_float(pace.projected_used_fraction)
    if projected is not None and projected >= 1.0:
        return True
    return _safe_dt_lt(pace.projected_exhaust_at, resets_at)


def _projection_disagrees_with_ratio(pace: PaceProfile | None) -> bool:
    """Projection says exhaustion, the ratio beside it says otherwise.

    ``projected_used_fraction`` is blended with learned history burn rates
    while ``pace_ratio`` reports the current window, so the two legitimately
    diverge — a window idle right now whose history says it always burns out.
    Reporting the projection *as if the printed ratio implied it* is what
    produced "Pace: `0.00×` normal — projected to exhaust before reset".
    """
    if pace is None:
        return False
    ratio = _finite_float(pace.pace_ratio)
    if ratio is None or ratio >= 1.0:
        return False
    projected = _finite_float(pace.projected_used_fraction)
    return projected is not None and projected >= 1.0


def pace_interpretation(
    pace: PaceProfile | None,
    resets_at: datetime | None,
) -> str | None:
    """Human-readable one-line pace projection, or None if no projection to report."""
    if pace is None or _finite_float(pace.pace_ratio) is None:
        return None

    if _projected_exhaustion_before_reset(pace, resets_at):
        phrase = "Projected to exhaust before reset"
        lead = _finite_float(pace.exhaustion_lead_seconds)
        if lead is not None and abs(lead) >= 1e10:
            lead = None
        if lead is None:
            lead = _safe_exhaustion_lead_seconds(pace.projected_exhaust_at, resets_at)
        if pace.projected_exhaust_at is not None and lead is not None:
            when = _safe_format_clock(pace.projected_exhaust_at, weekday=True)
            if when != "?":
                phrase = f"Projected to exhaust ~{when}{_safe_lead_phrase(lead)}"
        if pace.has_overage:
            phrase += " and overage may create real spending"
        return phrase

    if _projection_disagrees_with_ratio(pace):
        phrase = "History projects exhaustion before reset"
        if pace.has_overage:
            phrase += " and overage may create real spending"
        return phrase

    return None


# ---------------------------------------------------------------------------
# Human-friendly deadline (chat-specific: no ~ prefix for non-estimated)
# ---------------------------------------------------------------------------


def _chat_deadline(days: float | None, *, estimated: bool = False) -> str:
    """Compact reset-time string for chat output."""
    val = _finite_float(days)
    if val is None:
        return "reset time unavailable"
    if val <= 0:
        return "reset imminent"
    if not math.isfinite(val * 24) or not math.isfinite(val + 0.5) or abs(val) >= 1e9:
        return "reset time unavailable"
    try:
        if estimated:
            if val < 1:
                # A carried 5-hour reset is an estimate, but it is hours away, not "~1d".
                return f"~{max(1, round(val * 24))}h"
            whole = max(1, int(val + 0.5))
            return f"~{whole}d" if whole < 3 else f"~{whole} days"
        # Sub-day → hours+minutes.
        total_hours = val * 24
        if total_hours < 24:
            h = int(total_hours)
            m = int((total_hours - h) * 60)
            if m > 0:
                return f"{h}h {m}m"
            return f"{h}h"
        # 1+ days.
        d = int(val)
        remainder_hours = int((val - d) * 24)
        if remainder_hours > 0:
            return f"{d}d {remainder_hours}h"
        return f"{d}d"
    except (OverflowError, ValueError):
        return "reset time unavailable"


def _format_remaining(remaining: float) -> str:
    """Format remaining percentage for chat display."""
    val = _finite_float(remaining)
    if val is None:
        return "?"
    if val <= 0:
        return "0%"
    if val < 1.0:
        return "<1%"
    return f"{val:.0f}%"


# ---------------------------------------------------------------------------
# Window classification
# ---------------------------------------------------------------------------


def _is_monthly_window(window: QuotaWindow) -> bool:
    cadence = classify_window_minutes(window.window_minutes)
    if cadence == "monthly":
        return True
    wm = _finite_float(window.window_minutes)
    if wm is not None and wm >= 28 * 24 * 60:
        return True
    return False


def _cadence_label(window: QuotaWindow) -> str:
    """Short cadence string for the heading line."""
    cadence = classify_window_minutes(window.window_minutes)
    return cadence or "window"


def _duration_sort_key(window: QuotaWindow) -> int:
    cadence = classify_window_minutes(window.window_minutes)
    return _DURATION_ORDER.get(cadence or "", 99)


# ---------------------------------------------------------------------------
# Alert lookup
# ---------------------------------------------------------------------------


def _build_alert_index(
    alerts: list[UseOrLoseAlert],
) -> dict[tuple[str, str | None, str], UseOrLoseAlert]:
    """Index alerts by (provider, account, window_label) for fast lookup."""
    idx: dict[tuple[str, str | None, str], UseOrLoseAlert] = {}
    for a in alerts:
        key = (a.provider, a.account, a.window_label)
        # Keep highest-score alert if duplicates exist.
        if key not in idx or _safe_score(a.score) > _safe_score(idx[key].score):
            idx[key] = a
    return idx


def _find_alert(
    idx: dict[tuple[str, str | None, str], UseOrLoseAlert],
    provider: str,
    account: str | None,
    window_label: str,
) -> UseOrLoseAlert | None:
    return idx.get((provider, account, window_label))


# ---------------------------------------------------------------------------
# Row model: one entry in the rendered report
# ---------------------------------------------------------------------------


class _WindowRow:
    """Intermediate presentation model for one account+window."""

    __slots__ = (
        "provider",
        "account",
        "window",
        "alert",
        "remaining",
        "emoji",
        "cadence",
        "is_monthly",
        "governing_warning",
        "pace_line",
        "now",
        "pace_percent",
        "pace_early",
        "grant",
    )

    def __init__(
        self,
        provider: str,
        account: str | None,
        window: QuotaWindow,
        alert: UseOrLoseAlert | None,
        now: datetime | None = None,
        grant: str | None = None,
    ) -> None:
        self.provider = provider
        self.account = account
        self.window = window
        self.alert = alert
        raw_remaining = window.remaining()
        if raw_remaining is None:
            self.remaining = 0.0
        else:
            parsed_remaining = _finite_float(raw_remaining)
            self.remaining = parsed_remaining if parsed_remaining is not None else float("nan")
        self.cadence = _cadence_label(window)
        self.is_monthly = _is_monthly_window(window)
        self.governing_warning: str | None = None
        self.now = now
        # Dollar fragment of an expiring grant (omp); its reset is an expiry.
        self.grant = grant

        # Pace data.
        pace = alert.pace if alert else None
        pace_ratio = _finite_float(pace.pace_ratio) if pace else None

        self.emoji = status_emoji(self.remaining, pace_ratio)
        self.pace_line = pace_interpretation(pace, window.resets_at)
        paced: tuple[int | None, bool] = (
            _safe_window_pace(window, now) if now is not None and math.isfinite(self.remaining) else (None, False)
        )
        self.pace_percent, self.pace_early = paced

    @property
    def heading(self) -> str:
        """Bold heading line: **Provider · account · cadence**."""
        return _chat_heading(self.provider, self.account, human_window_label(self.window.label))

    @property
    def status_line(self) -> str:
        """First continuation: remaining + reset."""
        rem = _format_remaining(self.remaining)
        estimated = not self.window.reset_time_is_precise()
        deadline = _chat_deadline(
            _safe_days_until_reset(self.window, self.now),
            estimated=estimated,
        )
        verb = "expires" if self.grant else "resets"
        reset_part = deadline if deadline.startswith("reset") else f"{verb} in {deadline}"
        grant = _sanitize_text(self.grant) if self.grant else ""
        parts = [f"{rem} left", *([grant] if grant else []), reset_part]
        if self.pace_percent is not None:
            parts.append(f"pace {format_pace(self.pace_percent, self.pace_early)}")
        return f"`{' · '.join(parts)}`"

    def severity_key(self) -> int:
        """Numeric severity for sorting (higher = worse)."""
        return _SEVERITY.get(self.emoji, 0)

    def sort_key(self) -> tuple[Any, ...]:
        """Full sort tuple for ordering within a section."""
        urgency_rank = 0
        if self.alert:
            urgency_rank = {
                "CRITICAL": 5,
                "HIGH": 4,
                "MEDIUM": 3,
                "LOW": 2,
                "INFO": 1,
                "NONE": 0,
            }.get(self.alert.urgency.name, 0)

        # Nulls and invalid/extreme dates sort last.
        resets_at_key = _safe_timestamp(self.window.resets_at)

        return (
            -self.severity_key(),  # worst first
            -urgency_rank,
            resets_at_key,  # soonest first
            _sanitize_text(provider_display_name(self.provider)).casefold(),
            _sanitize_text(self.account or "").casefold(),
            _duration_sort_key(self.window),
            _sanitize_text(self.window.label).casefold(),
        )


# ---------------------------------------------------------------------------
# Pool grouping: one entry per account, or per independent pool within it
# ---------------------------------------------------------------------------


class _PoolEntry:
    """The windows of one account that share a single allotment pool.

    This is the unit the report renders, and it is deliberately the same unit
    the usage table renders as one row: an account, or one hard-separated pool
    within it (Antigravity Gemini vs Claude/GPT, Cursor total with auto /
    third-party breakdown). Rendering one entry per *window* instead made chat disagree with
    the table about how many things there even are — four agy entries against
    two table rows.
    """

    __slots__ = ("provider", "account", "pool_id", "rows")

    def __init__(
        self,
        provider: str,
        account: str | None,
        pool_id: str,
        rows: list[_WindowRow],
    ) -> None:
        self.provider = provider
        self.account = account
        self.pool_id = pool_id
        self.rows = rows

    @property
    def scope(self) -> str | None:
        """Pool name, or None for the residual (single-pool) group."""
        return pool_scope_label(self.pool_id)

    @property
    def emoji(self) -> str:
        """Worst status among the pool's windows.

        A pool whose weekly budget is exhausted reads as exhausted even while
        its 5-hour window shows headroom — the shorter window is carved out of
        the longer one, so the bad news governs.
        """
        shared = [r for r in self.rows if claude_model_scope(r.window.label) is None]
        if not shared:
            return EMOJI_INFO
        worst = shared[0].emoji
        for row in shared[1:]:
            worst = _worst_emoji(worst, row.emoji)
        return worst

    @property
    def heading(self) -> str:
        """Bold heading line: **provider · account · pool**."""
        return _chat_heading(self.provider, self.account, self.scope)

    def sort_key(self) -> tuple[Any, ...]:
        """Order by the entry's most severe window, so the worst float up."""
        shared = [r for r in self.rows if claude_model_scope(r.window.label) is None]
        return min(row.sort_key() for row in shared or self.rows)


def display_pool_key(window: QuotaWindow, *, provider: str | None = None) -> str:
    """Group breakdown rows under their ceiling pool for chat rendering."""
    slug = pool_key_for_window(window, provider=provider)
    if slug in ("cursor_auto", "cursor_third_party"):
        return "cursor_total"
    return slug


def _group_rows_into_pools(rows: list[_WindowRow]) -> list[_PoolEntry]:
    """Collapse per-window rows into one entry per account/pool."""
    entries: dict[tuple[str, str | None, str], _PoolEntry] = {}
    order: list[tuple[str, str | None, str]] = []
    for row in rows:
        key = (row.provider, row.account, display_pool_key(row.window, provider=row.provider))
        entry = entries.get(key)
        if entry is None:
            entry = _PoolEntry(row.provider, row.account, key[2], [])
            entries[key] = entry
            order.append(key)
        entry.rows.append(row)

    result = [entries[key] for key in order]
    for entry in result:
        # Shortest clock first, matching the table's 5H → WEEK → MONTH columns.
        entry.rows.sort(key=lambda r: (_duration_sort_key(r.window), _sanitize_text(r.window.label).casefold()))
    return result


# ---------------------------------------------------------------------------
# Governing-window detection
# ---------------------------------------------------------------------------


def _apply_governing_warnings(rows: list[_WindowRow]) -> None:
    """Annotate exhausted governing windows whose siblings still show capacity.

    Within each account/pool, finds the longest-duration window and adds the
    governing-budget warning if it is exhausted while shorter siblings still
    report capacity.
    """
    for entry in _group_rows_into_pools(rows):
        pool_rows = [r for r in entry.rows if claude_model_scope(r.window.label) is None]
        if len(pool_rows) < 2:
            continue
        # Find the longest-duration window (governing candidate).
        governing = max(pool_rows, key=lambda r: _finite_float(r.window.window_minutes) or 0.0)
        gov_remaining = _finite_float(governing.remaining)
        if gov_remaining is None or gov_remaining > 0:
            continue  # Governing is not exhausted or unknown; no warning needed.
        siblings_with_capacity = [
            r for r in pool_rows if r is not governing and (rem := _finite_float(r.remaining)) is not None and rem > 0
        ]
        if siblings_with_capacity:
            sibs_str = _format_english_list([f"'{_sanitize_text(r.window.label)}'" for r in siblings_with_capacity])
            gov_label = _sanitize_text(governing.window.label)
            governing.governing_warning = f"The shorter {sibs_str} windows may still show open capacity, but they draw from this same exhausted '{gov_label}' budget."


# ---------------------------------------------------------------------------
# Long-cycle / monthly highlight selection
# ---------------------------------------------------------------------------


def _select_long_cycle_highlights(
    rows: list[_WindowRow],
    alerts: list[UseOrLoseAlert],
) -> list[_WindowRow]:
    """Select rows for the MONTHLY / LONG-CYCLE OUTLOOK section.

    This section *repeats* selected windows from the main list (it does not
    remove them).  Criteria:
    1. True monthly windows.
    2. Governing parent windows (longest duration in their pool).
    3. Weekly windows with important pacing alerts (projected exhaust / conserve).
    4. Weekly windows likely to waste significant capacity.
    """
    selected: list[_WindowRow] = []
    seen: set[int] = set()

    for row in rows:
        if id(row) in seen:
            continue
        # 1. Monthly windows.
        if row.is_monthly:
            selected.append(row)
            seen.add(id(row))
            continue
        # 2. Has a governing warning → it's a governing parent.
        if row.governing_warning:
            selected.append(row)
            seen.add(id(row))
            continue

    # 3: All weekly windows.
    for row in rows:
        if id(row) in seen:
            continue
        cadence = classify_window_minutes(row.window.window_minutes)
        if cadence == "weekly":
            selected.append(row)
            seen.add(id(row))

    return selected


# ---------------------------------------------------------------------------
# Monthly pacing note
# ---------------------------------------------------------------------------


def _monthly_pacing_note(
    sub_rows: list[_WindowRow],
    long_cycle_rows: list[_WindowRow],
) -> str | None:
    """Emit note when important providers lack true monthly windows.

    Only emitted when:
    1. The report has a long-cycle section.
    2. At least one important subscription provider has no true monthly window.
    3. The provider appears in the report's action-relevant rows.
    """
    if not long_cycle_rows:
        return None

    # Providers that DO have a monthly window.
    monthly_providers: set[str] = set()
    all_providers: set[str] = set()

    for row in sub_rows:
        all_providers.add(row.provider)
        if row.is_monthly:
            monthly_providers.add(row.provider)

    # Providers that appear in the long-cycle section (i.e. are "important").
    important_providers = {row.provider for row in long_cycle_rows}

    # Important providers without monthly data.
    missing = important_providers - monthly_providers
    if not missing:
        return None

    has_monthly = monthly_providers & important_providers
    missing_names = sorted(_sanitize_text(provider_display_name(p)) for p in missing)
    has_names = sorted(_sanitize_text(provider_display_name(p)) for p in has_monthly)

    missing_str = _format_english_list(missing_names)
    verb = "are" if len(missing_names) > 1 else "is"

    if has_names:
        has_str = _format_english_list(has_names)
        return f"aiuse reports a true monthly window for {has_str}. Note: {missing_str} {verb} reported on a weekly cadence. Pacing is shown against these weekly windows instead of inventing monthly data."

    return f"Note: {missing_str} {verb} reported on a weekly cadence. Pacing is shown against these weekly windows instead of inventing monthly data."


# ---------------------------------------------------------------------------
# Action section
# ---------------------------------------------------------------------------


def _alert_pace(
    alert: UseOrLoseAlert,
    sub_rows: list[_WindowRow] | None,
    now: datetime | None,
) -> tuple[int | None, bool]:
    """Signed pace percent and early flag for an alert, resolving the QuotaWindow when possible."""
    if sub_rows and now:
        for r in sub_rows:
            if (r.provider, r.account, r.window.label) == (alert.provider, alert.account, alert.window_label):
                return r.pace_percent, r.pace_early
    if alert.pace is not None:
        ratio = _finite_float(alert.pace.pace_ratio)
        if ratio is not None:
            scaled = (ratio - 1) * 100
            if not math.isfinite(scaled):
                return None, False
            try:
                pct = round(scaled)
            except (OverflowError, ValueError):
                return None, False
            elapsed = _finite_float(alert.pace.elapsed_fraction)
            early = elapsed is not None and elapsed < 0.10
            return pct, early
    return None, False


def _alert_pace_percent(
    alert: UseOrLoseAlert,
    sub_rows: list[_WindowRow] | None,
    now: datetime | None,
) -> int | None:
    """Signed pace percent for an alert, resolving the QuotaWindow when possible."""
    pct, _ = _alert_pace(alert, sub_rows, now)
    return pct


def _build_action_items(
    alerts: list[UseOrLoseAlert],
    routing_context: RoutingContext | None = None,
    sub_rows: list[_WindowRow] | None = None,
    now: datetime | None = None,
) -> list[str]:
    """Build deterministic action items from alerts.

    Priority:
    1. Exhausted governing windows.
    2. High-urgency conserve alerts.
    3. High-urgency burn alerts.
    4. Medium-urgency conserve alerts.
    5. Medium-urgency burn candidates.
    """
    items: list[str] = []
    # Keyed by independent pool, not merely by account: agy's Gemini and
    # Claude/GPT budgets are separate things to act on, and the usage table
    # already treats them as separate rows.
    seen_pools: set[tuple[str, str | None, str]] = set()

    if routing_context is not None and sub_rows is not None:
        primary_prov = routing_context.primary_provider
        primary_model_cf = (routing_context.primary_model or "").casefold()
        primary_rows = [
            r
            for r in sub_rows
            if r.provider == primary_prov
            and ((scope := claude_model_scope(r.window.label)) is None or scope.casefold() in primary_model_cf)
        ]
        if primary_rows:
            finite_primary = [rem_val for r in primary_rows if (rem_val := _finite_float(r.remaining)) is not None]
            if finite_primary:
                min_remaining = min(finite_primary)
                name = _sanitize_text(provider_display_name(primary_prov))
                rem = _format_remaining(min_remaining)
                if min_remaining >= 25:
                    items.append(
                        f"Keep {name} as primary: it has `{rem}` remaining, above the `25%` stability threshold"
                    )
                else:
                    if routing_context.fallback_provider:
                        fallback_name = _sanitize_text(provider_display_name(routing_context.fallback_provider))
                        items.append(
                            f"Switch primary to {fallback_name}: {name} is below the `25%` stability threshold (`{rem}` remaining)"
                        )
                    else:
                        items.append(
                            f"Primary {name} is below the `25%` stability threshold (`{rem}` remaining), but no fallback is configured"
                        )

        if routing_context.fallback_provider:
            name = _sanitize_text(provider_display_name(routing_context.fallback_provider))
            items.append(f"Use {name} as the free fallback")

    # Sort alerts into priority buckets.
    buckets: list[list[UseOrLoseAlert]] = [[] for _ in range(5)]

    for a in alerts:
        if a.kind == "prepaid":
            continue
        urgency_high = a.urgency.name in ("CRITICAL", "HIGH")
        urgency_med = a.urgency.name == "MEDIUM"

        # Bucket 0: exhausted governing (remaining ~0 and it's a long window).
        cadence = classify_window_minutes(a.window_minutes)
        rem_pct = _finite_float(a.remaining_percent)
        if rem_pct is not None and rem_pct < 1 and cadence == "monthly":
            buckets[0].append(a)
        elif urgency_high and a.kind == "conserve":
            buckets[1].append(a)
        elif urgency_high and a.kind == "burn":
            buckets[2].append(a)
        elif urgency_med and a.kind == "conserve":
            buckets[3].append(a)
        elif urgency_med and a.kind == "burn":
            buckets[4].append(a)

    for bucket in buckets:
        for a in bucket:
            if len(items) >= MAX_ACTION_ITEMS:
                break
            pool_id = independent_pool_key(a.window_label, provider=a.provider) or ""
            pool_key = (a.provider, a.account, pool_id)
            # Deduplicate per pool (keep the most urgent alert in each).
            if pool_key in seen_pools:
                continue
            seen_pools.add(pool_key)

            name = _sanitize_text(provider_display_name(a.provider))
            scope = _sanitize_text(pool_scope_label(pool_id))
            acct_text = _sanitize_text(a.account) if a.account else ""
            acct = f" · {acct_text}" if acct_text else ""
            if scope:
                acct += f" · {scope}"
            rem_pct = _finite_float(a.remaining_percent)
            rem = _format_remaining(a.remaining_percent)
            pace_pct, pace_early = _alert_pace(a, sub_rows, now)
            gate = f" — {OPERATOR_APPROVAL_NOTICE}" if a.requires_operator_approval else ""

            if a.kind == "conserve":
                # Nothing left to conserve — the plain report tags these `empty`
                # rather than advising pace, and this must say the same thing.
                if rem_pct is not None and rem_pct < 1:
                    items.append(f"{name}{acct} is exhausted{gate}")
                    continue
                pace_s = f" and pace `{format_pace(pace_pct, pace_early)}`" if pace_pct is not None else ""
                items.append(f"Conserve {name}{acct}: `{rem}` remains{pace_s}{gate}")
            elif a.kind == "burn":
                pace_s = f" pacing at `{format_pace(pace_pct, pace_early)}`" if pace_pct is not None else ""
                if rem_pct is not None and rem_pct < 1:
                    items.append(f"{name}{acct} is exhausted{gate}")
                else:
                    items.append(f"{name}{acct} has `{rem}` remaining{pace_s}; capacity may be wasted{gate}")

    return items


# ---------------------------------------------------------------------------
# Prepaid row rendering
# ---------------------------------------------------------------------------


def _safe_usd_refill_total(account: AccountUsage) -> float | None:
    for window in account.windows:
        if window.refill_capacity_unit == "usd" and window.refill_capacity:
            cap = _finite_float(window.refill_capacity)
            if cap is not None and cap != 0.0:
                return cap
    return None


def _render_prepaid_row(account: AccountUsage, *, include_account: bool = True) -> list[str]:
    """Render a single prepaid/API balance row."""
    lines: list[str] = []
    name = _sanitize_text(provider_display_name(account.provider))
    acct_text = _sanitize_text(account.account) if include_account and account.account else ""
    acct_part = f" · {acct_text}" if acct_text else ""

    from aiuse.report import _api_inventory_note, dollar_meter

    bal = _finite_float(account.balance_usd)
    credits = _finite_float(account.credits_remaining)
    uc = account.usage_credits
    uc_used = _finite_float(uc.used) if uc is not None else None
    uc_limit = _finite_float(uc.limit) if uc is not None else None
    spent = _finite_float(account.spent_usd)

    if canonical_provider(account.provider) == "bedrock":
        # Pay-as-you-go spend. A missing or zero total is UNKNOWN, not $0.
        bedrock_unsafe = (
            (account.balance_usd is not None and bal is None)
            or (account.spent_usd is not None and spent is None)
            or (uc is not None and uc.used is not None and uc_used is None)
            or (uc is not None and uc.limit is not None and uc_limit is None)
        )
        if bedrock_unsafe:
            note = "UNKNOWN"
        else:
            try:
                note = _sanitize_text(_api_inventory_note(account))
            except (OverflowError, TypeError, ValueError):
                note = "UNKNOWN"
        lines.append(f"{EMOJI_INFO} **{name}{acct_part}**: `{note}`")
        return lines

    spend_up = (
        account.billing_kind == BillingKind.PAYG_API
        and uc is not None
        and uc.used is not None
        and account.balance_usd is None
    )
    if spend_up:
        if uc_used is not None:
            lines.append(f"{EMOJI_PREPAID} **{name}{acct_part}**: `{dollar_meter('up', 'PAYG', uc_used, uc_limit)}`")
        else:
            lines.append(f"{EMOJI_PREPAID} **{name}{acct_part}**: API")
    elif bal is not None or credits is not None:
        if bal is not None and bal < 0:
            lines.append(
                f"{EMOJI_PREPAID} **{name}{acct_part}**: `{dollar_meter('down', 'prepaid', bal)}` (negative reported)"
            )
        elif bal == 0 or (bal is None and credits == 0):
            lines.append(f"{EMOJI_PREPAID} **{name}{acct_part}**: `empty`")
        elif credits is not None and credits < 0 and bal is None:
            lines.append(f"{EMOJI_PREPAID} **{name}{acct_part}**: `↓ {credits:g} credits` (negative reported)")
        elif bal is not None:
            if spent is not None:
                left = dollar_meter("down", "plan", bal, _safe_usd_refill_total(account))
                lines.append(f"{EMOJI_PREPAID} **{name}{acct_part}**: `↑ ${spent:.2f} spent · {left}`")
            elif account.spent_usd is not None:
                lines.append(f"{EMOJI_PREPAID} **{name}{acct_part}**: `{dollar_meter('down', 'prepaid', bal)}`")
            else:
                try:
                    note = _sanitize_text(_api_inventory_note(account))
                except (OverflowError, TypeError, ValueError):
                    note = dollar_meter("down", "prepaid", bal)
                lines.append(f"{EMOJI_PREPAID} **{name}{acct_part}**: `{note}`")
        else:
            lines.append(f"{EMOJI_PREPAID} **{name}{acct_part}**: `↓ {credits:g} credits`")
    else:
        lines.append(f"{EMOJI_PREPAID} **{name}{acct_part}**: API")

    if account.requires_operator_approval:
        lines.append(f"   ↳ {OPERATOR_APPROVAL_NOTICE}")
    return lines


def _row_notes(row: _WindowRow, *, provider: str, windows: list[QuotaWindow]) -> list[str]:
    """Continuation lines attached to a single window."""
    notes: list[str] = []
    from aiuse.analysis.ceilings import ceiling_binding_note

    bind = ceiling_binding_note(row.window, provider, windows)
    if bind:
        notes.append(_sanitize_text(bind))
    model = claude_model_scope(row.window.label)
    if model is not None and model.casefold() != "fable":
        notes.append(f"{_sanitize_text(model)} draws from the shared weekly; not a separate quota")
    if row.pace_line:
        notes.append(_sanitize_text(row.pace_line))
    row_rem = _finite_float(row.remaining)
    if row_rem is not None and row_rem <= 0 and not row.pace_line and not row.governing_warning:
        notes.append("Exhausted")
    if row.governing_warning:
        notes.append(_sanitize_text(row.governing_warning))
    return notes


def _window_line_label(row: _WindowRow, scope: str | None) -> str:
    """Window label with a redundant pool prefix removed.

    Inside a ``gemini`` entry the label "Gemini 5-hour" only needs to say
    "5-hour" — the heading already carries the pool.
    """
    label = _sanitize_text(row.window.label)
    clean_scope = _sanitize_text(scope) if scope else ""
    shown = label
    if clean_scope and label.casefold().startswith(clean_scope.casefold()):
        trimmed = label[len(clean_scope) :].strip(" ·-—")
        if trimmed:
            shown = trimmed
    return _sanitize_text(human_window_label(shown))


def _chat_heading(provider: str, account: str | None, *extra: str | None, include_account: bool = True) -> str:
    parts = [_sanitize_text(provider_display_name(provider))]
    if include_account and account:
        clean_account = _sanitize_text(account)
        if clean_account:
            parts.append(clean_account)
    for part in extra:
        if part:
            clean_part = _sanitize_text(part)
            if clean_part:
                parts.append(clean_part)
    return f"**{' · '.join(parts)}**"


def _is_fable_row(row: _WindowRow) -> bool:
    model = claude_model_scope(row.window.label)
    return model is not None and model.casefold() == "fable"


def _chat_includes_account(accounts: list[AccountUsage]) -> bool:
    """A repeated account name does not help a person choose a pool."""
    names = {(account.account or "").strip() for account in accounts}
    names.discard("")
    if "default" in {name.casefold() for name in names}:
        names = {name for name in names if name.casefold() != "default"}
    return len(names) > 1


def _render_fable_block(row: _WindowRow) -> list[str]:
    """Fable as its own human block: allowance, reset, Fable-cap pace, no score."""
    rem = _format_remaining(row.remaining)
    estimated = not row.window.reset_time_is_precise()
    deadline = _chat_deadline(_safe_days_until_reset(row.window, row.now), estimated=estimated)
    reset_part = deadline if deadline.startswith("reset") else f"resets in {deadline}"
    parts = [f"{rem} of Fable cap left", reset_part]
    if row.pace_percent is not None:
        parts.append(f"Fable-cap pace {format_pace(row.pace_percent, row.pace_early)}")
    lines = [
        f"{EMOJI_INFO} **Claude · Fable allowance · weekly**",
        f"   ↳ `{' · '.join(parts)}`",
        (
            "   ↳ Fable can use up to half of the plan's shared weekly allowance. "
            "It consumes that allowance faster than other Claude models. "
            "This is not extra quota, and other Claude usage can leave less available."
        ),
        "   ↳ Also limited by Claude's shared weekly allowance.",
    ]
    row_rem = _finite_float(row.remaining)
    if row_rem is not None and row_rem <= 0:
        lines.append(
            "   ↳ Fable's included allowance is used up. "
            "Switch to another Claude model if shared allowance remains, "
            "or continue Fable with usage credits."
        )
    return lines


def _render_pool_entry(
    entry: _PoolEntry,
    now: datetime | None = None,
    *,
    account_windows: list[QuotaWindow] | None = None,
    include_account: bool = True,
    operator_gate: bool = False,
    rate_gate: Mapping[str, Any] | None = None,
) -> list[str]:
    """Render one account/pool. Single-window pools stay in the compact form.

    ``operator_gate`` adds the operator-approval notice right under the status
    line (under the heading for a multi-window entry); ``rate_gate`` adds the
    shared-Claude-window omp gate the same way.
    """
    gate_lines = [f"   ↳ {OPERATOR_APPROVAL_NOTICE}"] if operator_gate else []
    if isinstance(rate_gate, Mapping):
        raw_reset = rate_gate.get("resets_at")
        reset = parse_dt(raw_reset) if isinstance(raw_reset, str) else None
        until = _safe_format_clock(reset, date=True) if reset is not None else (_sanitize_text(raw_reset) or "?")
        gate_label = _sanitize_text(rate_gate.get("window_label")) or "window"
        gate_lines.append(
            f"   ↳ 🚫 Rate-gated: shared Claude {gate_label} exhausted until {until} — "
            "credits cannot be spent before it resets"
        )
    headline_windows = [r.window for r in entry.rows if not cursor_breakdown_window(r.window, provider=entry.provider)]
    overall, overall_early = (
        _safe_overall_pace(headline_windows, now) if now is not None and headline_windows else (None, False)
    )
    pace_suffix = f" · pace {format_pace(overall, overall_early)}" if overall is not None else ""

    if len(entry.rows) == 1:
        row = entry.rows[0]
        label = _sanitize_text(human_window_label(row.window.label))
        lines = [
            f"{row.emoji} {_chat_heading(row.provider, row.account, label, include_account=include_account)}{pace_suffix}",
            f"   ↳ {row.status_line}",
            *gate_lines,
        ]
        scope = account_windows or [r.window for r in entry.rows]
        lines.extend(f"   ↳ {note}" for note in _row_notes(row, provider=row.provider, windows=scope))
        return lines

    lines = [
        f"{entry.emoji} {_chat_heading(entry.provider, entry.account, entry.scope, include_account=include_account)}{pace_suffix}",
        *gate_lines,
    ]
    scope = account_windows or [r.window for r in entry.rows]
    for row in entry.rows:
        lines.append(f"   ↳ {_window_line_label(row, entry.scope)} — {row.status_line}")
        # Deeper indent so a pace line is unambiguously about the window above
        # it rather than the entry as a whole.
        lines.extend(f"     · {note}" for note in _row_notes(row, provider=row.provider, windows=scope))
    return lines


def _grant_fragment(account: AccountUsage, window: QuotaWindow) -> str | None:
    """``↑ $0.73 spent · ↓ $249.27 left of $250.00 plan`` for an expiring grant.

    Only accounts that report ``spent_usd`` (omp's Claude API credits) carry
    one; every other window keeps its plain status line. The spent figure
    counts up through the grant. The left figure counts down and is part of
    the monthly plan, not pay-as-you-go.
    """
    spent = _finite_float(account.spent_usd)
    if spent is None:
        return None
    from aiuse.report import dollar_meter

    parts = [f"↑ ${spent:.2f} spent"]
    bal = _finite_float(account.balance_usd)
    if bal is not None:
        cap = _finite_float(window.refill_capacity) if window.refill_capacity_unit == "usd" else None
        total = cap if cap is not None and cap != 0.0 else None
        parts.append(dollar_meter("down", "plan", bal, total))
    return " · ".join(parts)


def _prepaid_sort_key(account: AccountUsage) -> tuple[Any, ...]:
    """Sort prepaid rows: negative/zero first, then lowest positive, then highest."""
    bal = _finite_float(account.balance_usd)
    if bal is None:
        return (1, float("inf"))  # Unknown or non-finite balances sort last.
    if bal <= 0:
        return (0, bal)  # Negative/zero first.
    return (1, bal)  # Positive, ascending.


# ---------------------------------------------------------------------------
# Main renderer
# ---------------------------------------------------------------------------


def _has_reportable_usage(account: AccountUsage) -> bool:
    """Whether an account carries anything this report can render.

    Mirrors ``report._account_has_usage`` so the two formats agree on which
    accounts count as having data at all.
    """
    return (
        bool(account.windows)
        or account.balance_usd is not None
        or account.credits_remaining is not None
        or account.usage_credits is not None
    )


def _render_routing(routing: RoutingContext) -> str:
    lines = ["🎯 **ROUTING**", ""]
    primary_prov = _sanitize_text(provider_display_name(routing.primary_provider))
    primary_model = _sanitize_text(routing.primary_model)
    primary = f"`{primary_model}` via `{primary_prov}`"
    lines.append(f"Primary: {primary}")
    if routing.fallback_model and routing.fallback_provider:
        fallback_prov = _sanitize_text(provider_display_name(routing.fallback_provider))
        fallback_model = _sanitize_text(routing.fallback_model)
        fallback = f"`{fallback_model}` via `{fallback_prov}`"
        lines.append(f"Fallback: {fallback}")
    return "\n".join(lines)


def render_chat_report(
    snapshot: Snapshot,
    alerts: list[UseOrLoseAlert],
    routing_context: RoutingContext | None = None,
    *,
    config: Mapping[str, Any] | None = None,
) -> str:
    """Deterministic rich chat-format renderer.

    Produces structured output with emoji status markers, pacing language,
    governing-window warnings, and action recommendations.  No ANSI codes,
    no hard wraps, no LLM tokens.
    """
    sections: list[str] = []

    # --- Header ---
    ts = _safe_format_clock(snapshot.collected_at, date=True)
    version = _sanitize_text(snapshot.aiuse_version) or "?"
    sections.append(f"🤖 **AI USAGE · {ts} · aiuse {version}**\n━━━━━━━━━━━━━━━━━━━━")

    disabled_services = getattr(snapshot, "disabled_services", None)
    if isinstance(disabled_services, Mapping):
        for provider, reason in sorted(disabled_services.items(), key=lambda item: str(item[0])):
            prov_name = _sanitize_text(provider_display_name(_sanitize_text(provider)))
            sections.append(f"🚫 **Disabled by operator:** {prov_name} — {_sanitize_text(reason)}")

    hidden_pools = getattr(snapshot, "hidden_pools", None)
    if isinstance(hidden_pools, Mapping):
        for key, reason in sorted(hidden_pools.items(), key=lambda item: str(item[0])):
            sections.append(f"🙈 **Hidden by operator:** {_sanitize_text(key)} — {_sanitize_text(reason)}")

    cfg: dict[str, Any] | None = dict(config) if isinstance(config, Mapping) else None
    raw_analysis = cfg.get("analysis") if cfg is not None else None
    analysis_cfg = raw_analysis if isinstance(raw_analysis, Mapping) else {}
    show_total_rows = bool(analysis_cfg.get("show_total_rows", False))

    if routing_context is not None:
        sections.append(_render_routing(routing_context))

    # --- Build alert index ---
    alert_idx = _build_alert_index(alerts)

    # --- Partition accounts ---
    sub_accounts: list[AccountUsage] = []
    prepaid_accounts: list[AccountUsage] = []
    error_accounts: list[AccountUsage] = []
    no_data_accounts: list[AccountUsage] = []

    from aiuse.report import _bedrock_stored_unknown

    for account in snapshot.accounts:
        if _bedrock_stored_unknown(account):
            prepaid_accounts.append(account)
        elif account.error:
            error_accounts.append(account)
        elif account.billing_kind in (BillingKind.PREPAID_BALANCE, BillingKind.PAYG_API):
            prepaid_accounts.append(account)
        elif _has_reportable_usage(account):
            sub_accounts.append(account)
        else:
            # Collected cleanly but produced nothing — no windows, no balance.
            # These used to fall into ``sub_accounts``, contribute no rows, and
            # disappear from the report entirely, so chat silently disagreed
            # with the usage table about which services exist.
            no_data_accounts.append(account)

    # --- Build subscription window rows ---
    sub_rows: list[_WindowRow] = []
    now = snapshot.collected_at
    from aiuse.report import _hide_ceiling_window

    for account in sub_accounts:
        for window in account.windows:
            if not show_total_rows and _hide_ceiling_window(account, window, cfg):
                continue
            if is_cursor_on_demand_window(window, provider=account.provider):
                continue
            alert = _find_alert(alert_idx, account.provider, account.account, window.label)
            row = _WindowRow(
                account.provider, account.account, window, alert, now=now, grant=_grant_fragment(account, window)
            )
            sub_rows.append(row)

    # Apply governing-window warnings.
    _apply_governing_warnings(sub_rows)

    # Sort subscription rows.
    sub_rows.sort(key=lambda r: r.sort_key())

    # --- Render subscription windows, one entry per account/pool ---
    pool_entries = _group_rows_into_pools(sub_rows)
    pool_entries.sort(key=lambda e: e.sort_key())
    windows_by_account = {(a.provider, a.account): a.windows for a in sub_accounts}
    gated_accounts = {(a.provider, a.account) for a in sub_accounts if a.requires_operator_approval}
    rate_gates = {
        (a.provider, a.account): a.rate_gated_by for a in sub_accounts if isinstance(a.rate_gated_by, Mapping)
    }
    include_account = _chat_includes_account(snapshot.accounts)
    if pool_entries:
        lines = ["📊 **SUBSCRIPTION WINDOWS**"]
        for entry in pool_entries:
            fable_rows = [row for row in entry.rows if _is_fable_row(row)]
            entry.rows = [row for row in entry.rows if not _is_fable_row(row)]
            acct_windows = windows_by_account.get((entry.provider, entry.account), [])
            if entry.rows:
                lines.extend(
                    _render_pool_entry(
                        entry,
                        now=now,
                        account_windows=acct_windows,
                        include_account=include_account,
                        operator_gate=(entry.provider, entry.account) in gated_accounts,
                        rate_gate=rate_gates.get((entry.provider, entry.account)),
                    )
                )
                if entry.provider == "cursor" and entry.scope == "auto":
                    host = next(
                        (
                            account
                            for account in sub_accounts
                            if account.provider == "cursor" and account.account == entry.account
                        ),
                        None,
                    )
                    if host is not None:
                        from aiuse.report import _extra_usage_wallet_fragment

                        try:
                            wallet = _sanitize_text(_extra_usage_wallet_fragment(host)).strip(" ·")
                        except (OverflowError, TypeError, ValueError):
                            wallet = ""
                        if wallet:
                            lines.append(f"   ↳ {wallet}")
            for row in fable_rows:
                lines.extend(_render_fable_block(row))
        sections.append("\n".join(lines))

    # --- Render prepaid/API balances ---
    if prepaid_accounts:
        prepaid_accounts.sort(key=_prepaid_sort_key)
        lines = [f"{EMOJI_PREPAID} **PREPAID / API BALANCES**"]
        for account in prepaid_accounts:
            lines.extend(_render_prepaid_row(account, include_account=include_account))
        sections.append("\n".join(lines))

    # --- Action section ---
    action_items = _build_action_items(
        alerts,
        routing_context=routing_context,
        sub_rows=sub_rows,
        now=now,
    )
    if action_items:
        lines = ["📌 **ACTION**"]
        for item in action_items:
            lines.append(f"   ↳ {item}")
        sections.append("\n".join(lines))

    # --- Errors ---
    if error_accounts or no_data_accounts or snapshot.collector_errors:
        lines = ["⚠️ **ERRORS**"]
        for err in snapshot.collector_errors:
            lines.append(f"   ↳ {_sanitize_text(err)}")
        for acc in error_accounts:
            name = _sanitize_text(provider_display_name(acc.provider))
            who = _sanitize_text(acc.account) or "default"
            lines.append(f"   ↳ {name} ({who}): {_sanitize_text(acc.error)}")
        for acc in no_data_accounts:
            name = _sanitize_text(provider_display_name(acc.provider))
            who = _sanitize_text(acc.account) or "default"
            lines.append(f"   ↳ {name} ({who}): no usage data")
        sections.append("\n".join(lines))

    if pool_entries:
        sections.append("+ ahead / - behind · ~ = early · ↑$ PAYG counts up · ↓$ plan or prepaid counts down")

    if not sections[1:]:  # Only header, no data.
        sections.append("No usage data collected.")

    return "\n\n".join(sections)
