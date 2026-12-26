"""Pace math for use-or-lose scoring — the default `mode == "pace"` path in
analyze_use_or_lose (see use_or_lose.py)."""

from __future__ import annotations

import math
import re
from collections.abc import Iterable
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from typing import SupportsFloat, SupportsIndex

from aiuse.models import (
    PaceProfile,
    QuotaWindow,
    canonical_provider,
    classify_window_minutes,
    claude_model_scope,
    nominal_window_minutes,
)
from aiuse.timefmt import exhaustion_lead_seconds

_MAX_LABEL_SCAN_CHARS = 4096


def _zero_norm(value: float) -> float:
    return 0.0 if value == 0.0 else value


def _finite_float(value: object) -> float | None:
    if isinstance(value, bool) or not isinstance(
        value, (int, float, str, bytes, bytearray, SupportsFloat, SupportsIndex)
    ):
        return None
    try:
        f = float(value)
    except (OverflowError, ValueError, TypeError):
        return None
    if not math.isfinite(f):
        return None
    return _zero_norm(f)


def _positive_int(value: object) -> int | None:
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        return None
    return value


def _try_as_utc(dt: object) -> datetime | None:
    if not isinstance(dt, datetime):
        return None
    try:
        if dt.tzinfo is None:
            return dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc)
    except (OverflowError, ValueError, OSError):
        return None


def _str_or_empty(value: object, *, max_len: int = _MAX_LABEL_SCAN_CHARS) -> str:
    return value[:max_len] if isinstance(value, str) else ""


def compute_pace(
    window: QuotaWindow,
    *,
    now: datetime,
    learned_rate_per_day: float | None = None,  # fraction/day, e.g. 0.30 == 30%/day
    learned_sample_count: int = 0,
    e_min: float = 0.05,
) -> PaceProfile | None:
    remaining = _finite_float(window.remaining())
    if remaining is None:
        return None
    used_fraction = _zero_norm(max(0.0, (100.0 - remaining) / 100.0))

    win_mins = _positive_int(window.window_minutes)
    kind = classify_window_minutes(win_mins)
    duration_minutes = win_mins or nominal_window_minutes(kind)
    confidence = "measured" if win_mins else ("inferred" if duration_minutes else "low")

    def _unclocked() -> PaceProfile:
        return PaceProfile(
            elapsed_fraction=None,
            used_fraction=used_fraction,
            pace_ratio=None,
            projected_used_fraction=None,
            projected_waste_fraction=None,
            projected_waste_usd=None,
            projected_exhaust_at=None,
            confidence="low",
        )

    resets_utc = _try_as_utc(window.resets_at)
    now_utc = _try_as_utc(now)
    if not window.resets_at or not duration_minutes or resets_utc is None or now_utc is None:
        return _unclocked()

    try:
        d_days = duration_minutes / 1440.0
    except OverflowError:
        d_days = float("inf")
    if not math.isfinite(d_days) or d_days <= 0.0:
        return _unclocked()

    t_left_days = max(0.0, (resets_utc - now_utc).total_seconds() / 86400.0)
    elapsed = _zero_norm(min(1.0, max(0.0, 1.0 - t_left_days / d_days)))

    eff_e_min = _finite_float(e_min)
    if eff_e_min is None or eff_e_min <= 0.0:
        eff_e_min = 0.05

    elapsed_floor = max(elapsed, eff_e_min)
    denom = elapsed_floor * d_days
    if elapsed_floor <= 0.0 or not math.isfinite(elapsed_floor) or denom <= 0.0 or not math.isfinite(denom):
        return _unclocked()
    r_now = used_fraction / denom  # fraction/day
    pace_ratio = _zero_norm(used_fraction / elapsed_floor)
    if not math.isfinite(r_now) or not math.isfinite(pace_ratio):
        return _unclocked()
    learned_rate = _finite_float(learned_rate_per_day)
    sample_count = _positive_int(learned_sample_count)
    prior_cap = max(6.0, 2.0 * d_days) if duration_minutes >= 1440 else 6.0
    if learned_rate is not None and learned_rate >= 0.0 and sample_count is not None and math.isfinite(prior_cap):
        elapsed_units = elapsed * d_days if duration_minutes >= 1440 else elapsed
        current_weight = max(2.0, elapsed_units)
        prior_weight = prior_cap if sample_count >= prior_cap else float(sample_count)
        lam = prior_weight / (prior_weight + current_weight)
        r_hat = (1 - lam) * r_now + lam * learned_rate
        blended_n = sample_count
    else:
        r_hat = r_now
        blended_n = 0

    projected_used_raw = used_fraction + r_hat * t_left_days
    if not math.isfinite(r_hat) or not math.isfinite(projected_used_raw):
        return _unclocked()
    projected_used = _zero_norm(min(1.0, projected_used_raw))
    waste = _zero_norm(1.0 - projected_used)
    if not math.isfinite(projected_used) or not math.isfinite(waste):
        return _unclocked()
    exhaust_at: datetime | None = None
    if math.isfinite(r_hat) and r_hat > 1e-9 and used_fraction > 0.0:
        days_to_exhaust = (1.0 - used_fraction) / r_hat
        if math.isfinite(days_to_exhaust):
            try:
                exhaust_at = now_utc + timedelta(days=days_to_exhaust)
            except OverflowError:
                exhaust_at = None

    return PaceProfile(
        elapsed_fraction=elapsed,
        used_fraction=used_fraction,
        pace_ratio=pace_ratio,
        projected_used_fraction=projected_used,
        projected_waste_fraction=waste,
        projected_waste_usd=None,  # filled in by the caller once it knows the plan price
        projected_exhaust_at=exhaust_at,
        confidence=confidence,
        learned_sample_count=blended_n,
        exhaustion_lead_seconds=exhaustion_lead_seconds(exhaust_at, resets_utc),
    )


def format_pace(percent: int, early: bool = False) -> str:
    """Format a pace percentage with an explicit sign and optional '~' marker when early."""
    marker = "~" if early else ""
    return f"{percent:+d}%{marker}"


def window_pace_ratio(window: QuotaWindow, now: datetime) -> float | None:
    """Unblended pace, absent for exhausted or unclocked windows."""
    remaining = _finite_float(window.remaining())
    if remaining is None or remaining <= 0 or not window.resets_at:
        return None
    if _positive_int(window.window_minutes) is None and claude_model_scope(_str_or_empty(window.label)) is not None:
        window = replace(window, window_minutes=7 * 24 * 60)
    pace = compute_pace(window, now=now)
    if pace is None or pace.pace_ratio is None or not math.isfinite(pace.pace_ratio):
        return None
    return pace.pace_ratio


def window_is_early(window: QuotaWindow, now: datetime) -> bool:
    """Whether a clocked, non-exhausted window is under 10% elapsed."""
    remaining = _finite_float(window.remaining())
    if remaining is None or remaining <= 0 or not window.resets_at:
        return False
    if _positive_int(window.window_minutes) is None and claude_model_scope(_str_or_empty(window.label)) is not None:
        window = replace(window, window_minutes=7 * 24 * 60)
    pace = compute_pace(window, now=now)
    if pace is None or pace.elapsed_fraction is None:
        return False
    return pace.elapsed_fraction < 0.10


def window_pace(window: QuotaWindow, now: datetime) -> tuple[int | None, bool]:
    """Unblended pace percent and early flag (False when pace is None)."""
    remaining = _finite_float(window.remaining())
    if remaining is None or remaining <= 0 or not window.resets_at:
        return None, False
    if _positive_int(window.window_minutes) is None and claude_model_scope(_str_or_empty(window.label)) is not None:
        window = replace(window, window_minutes=7 * 24 * 60)
    pace = compute_pace(window, now=now)
    if pace is None or pace.pace_ratio is None or not math.isfinite(pace.pace_ratio):
        return None, False
    try:
        percent = round((pace.pace_ratio - 1) * 100)
    except (OverflowError, ValueError):
        return None, False
    early = pace.elapsed_fraction is not None and pace.elapsed_fraction < 0.10
    return percent, early


def window_pace_percent(window: QuotaWindow, now: datetime) -> int | None:
    percent, _ = window_pace(window, now)
    return percent


def overall_pace(windows: list[QuotaWindow], now: datetime) -> tuple[int | None, bool]:
    """Pace of the longest clocked, non-exhausted window and its early flag.

    Exhausted sub-windows (e.g. an anti-burst 5-hour cap) do not blank out the
    macro subscription pace; immediate lockout is already shown by the band
    column. Ties on duration pick the higher pace, preferring non-early.
    """
    candidates: list[tuple[int, int, bool]] = []
    for window in windows:
        pct, early = window_pace(window, now)
        if pct is not None:
            win_mins = _positive_int(window.window_minutes)
            minutes = win_mins or (7 * 24 * 60 if claude_model_scope(_str_or_empty(window.label)) is not None else 0)
            candidates.append((minutes, pct, early))
    if not candidates:
        return None, False
    _minutes, best_pct, best_early = max(candidates, key=lambda item: (item[0], item[1], not item[2]))
    return best_pct, best_early


def overall_pace_percent(windows: list[QuotaWindow], now: datetime) -> int | None:
    """Pace of the governing (longest) non-exhausted window.

    None only when no window has pace (e.g. all windows are exhausted or unclocked).
    """
    percent, _ = overall_pace(windows, now)
    return percent


def overall_pace_early(windows: list[QuotaWindow], now: datetime) -> bool:
    _, early = overall_pace(windows, now)
    return early


def reset_pressure(days_until_reset: float | None) -> float:
    """Quadratic urgency over the last 18 hours of a live quota window."""
    days = _finite_float(days_until_reset)
    if days is None or not 0.0 < days < 0.75:
        return 0.0
    return _zero_norm((1.0 - days / 0.75) ** 2)


def classify_pace(
    pace: PaceProfile,
    *,
    resets_at: datetime | None,
    waste_alert_fraction: float,
    min_elapsed_fraction: float,
    conserve_min_lead_hours: float,
    has_learned_rate: bool,
) -> str:
    """Returns 'conserve' | 'burn' | 'on_pace' | 'unknown'."""
    waste_threshold = _finite_float(waste_alert_fraction)
    min_elapsed = _finite_float(min_elapsed_fraction)
    lead_hours = _finite_float(conserve_min_lead_hours)
    elapsed = _finite_float(pace.elapsed_fraction)
    waste = _finite_float(pace.projected_waste_fraction)
    exhaust_utc = _try_as_utc(pace.projected_exhaust_at)
    resets_utc = _try_as_utc(resets_at)

    if (pace.projected_exhaust_at is not None and exhaust_utc is None) or (
        resets_at is not None and resets_utc is None
    ):
        return "unknown"
    if waste is None and exhaust_utc is None:
        return "unknown"
    # Too early in the window (no learned rate) → do not trust burn/conserve yet.
    if elapsed is not None and not has_learned_rate:
        if min_elapsed is None:
            return "unknown"
        if elapsed < min_elapsed:
            return "on_pace"
    if exhaust_utc is not None and resets_utc is not None:
        if lead_hours is None:
            return "unknown"
        try:
            cutoff = resets_utc - timedelta(hours=lead_hours)
        except OverflowError:
            cutoff = None
        if cutoff is not None and exhaust_utc < cutoff:
            return "conserve"
    if waste is None or waste_threshold is None:
        return "unknown"
    if waste >= waste_threshold:
        return "burn"
    return "on_pace"


def governing_partition(windows: list[QuotaWindow]) -> tuple[QuotaWindow | None, list[QuotaWindow]]:
    """Longest-duration window with usable remaining() governs; the rest are children.

    If any window is completely exhausted (0% remaining), it becomes the governing
    window because it temporarily blocks the entire pool, overriding longer durations.
    When durations tie, prefer a window whose label is ``total``, then list order.
    CodexBar's ``primary`` slot id is not a total ceiling: every vendor uses it.
    Claude model caps are children, never whole-pool governing windows.
    """
    usable_pairs: list[tuple[QuotaWindow, float]] = []
    for w in windows:
        rem = _finite_float(w.remaining())
        if rem is not None and claude_model_scope(_str_or_empty(w.label)) is None:
            usable_pairs.append((w, rem))
    if not usable_pairs:
        return None, list(windows)

    def _duration_key(w: QuotaWindow) -> int:
        win_mins = _positive_int(w.window_minutes)
        return win_mins or nominal_window_minutes(classify_window_minutes(win_mins)) or 0

    exhausted = [w for w, rem in usable_pairs if rem <= 0.0]
    if exhausted:
        # Shortest duration first (the immediate block)
        exhausted.sort(
            key=lambda w: (
                _duration_key(w),
                0 if _is_total_ceiling_window(w) else 1,
            )
        )
        governing = exhausted[0]
        children = [w for w in windows if w is not governing]
        return governing, children

    scored = [
        (
            _duration_key(w),
            0 if _is_total_ceiling_window(w) else 1,
            w,
        )
        for w, _rem in usable_pairs
    ]
    # Longest minutes first; among ties, total ceiling (rank 0) before others.
    scored.sort(key=lambda pair: (-pair[0], pair[1]))
    governing = scored[0][2]
    children = [w for w in windows if w is not governing]
    return governing, children


# Stable CodexBar extra-window id for Cursor's Grok Bot weekly allowance.
# Match on this id only — never on the display title (Cursor may rename it).
CURSOR_GROK_BOT_WINDOW_ID = "cursor-grok-bot"


def _is_total_ceiling_window(window: QuotaWindow) -> bool:
    # Label only. CodexBar assigns window id ``primary`` to every vendor's first
    # rate slot; treating that as a Cursor ceiling splits those windows off the
    # row they share with weekly/monthly.
    return _str_or_empty(window.label).strip().casefold() == "total"


def _provider_is_cursor(provider: str | None) -> bool:
    prov = _str_or_empty(provider)
    return bool(prov) and canonical_provider(prov) == "cursor"


def cursor_pool_family(
    label: str | None,
    *,
    window_id: str | None = None,
    provider: str | None = None,
) -> str | None:
    """Canonical Cursor pool_family slug (snake_case), or None.

    ``primary`` / ``secondary`` / ``tertiary`` are CodexBar's generic rate-slot
    ids. They name Cursor pools only when ``provider`` is cursor. The Grok Bot
    extra-window id is unique and matches on its own. Passing a non-cursor
    provider skips Cursor label heuristics too, so a foreign window is never
    filed as ``total`` or ``auto``.
    """
    if provider is not None and not _provider_is_cursor(provider):
        return None
    wid = _str_or_empty(window_id).strip().casefold()
    if wid == CURSOR_GROK_BOT_WINDOW_ID:
        return "grok_bot"
    # Slot ids are ambiguous unless we know the window belongs to Cursor.
    if _provider_is_cursor(provider):
        if wid == "primary":
            return "total"
        if wid == "secondary":
            return "auto"
        if wid == "tertiary":
            return "third_party"
        if wid == "on-demand":
            return "on_demand"
    text = _str_or_empty(label).casefold()
    if not text:
        return None
    if "grok bot" in text or text == "grok-bot":
        return "grok_bot"
    if text == "on-demand" or "on demand" in text or "on-demand" in text:
        return "on_demand"
    if text == "total":
        return "total"
    if text == "auto" or text == "cursor auto":
        return "auto"
    if "third party" in text or "third-party" in text:
        return "third_party"
    if "cursor other models" in text or "cursor api" in text:
        return "third_party"
    if "included" in text or "cursor included" in text:
        return "total"
    return None


# Antigravity names each Gemini frontier model's budget after the model
# ("Gemini 4 Argon weekly", window id ``...-gemini-argon-wtu-weekly``). Those
# budgets are not the Flash ``gemini`` pool: a real Argon call moved only the
# Argon window (2026-10-31). The model name is the pool's identity, so an
# unknown frontier name (a future "Gemini 4 Carbon") becomes its own
# ``gemini_<name>`` family rather than folding into ``gemini`` or into Argon.
_GEMINI_SPAN = r"(?:weekly|5-?hour|5h|daily|monthly)"
_GEMINI_ID_FRONTIER = re.compile(
    rf"(?:^|-)gemini-(?:(?P<version>\d+(?:\.\d+)*)-)?(?P<name>[a-z][a-z0-9]*)(?:-wtu)?-(?P<span>{_GEMINI_SPAN})$"
)
_GEMINI_LABEL_FRONTIER = re.compile(rf"\bgemini\s+(?:v?\d+(?:\.\d+)*\s+)?(?P<name>[a-z][a-z0-9]*)\s+{_GEMINI_SPAN}\b")
# Words that are not a model name: Flash is the original ``gemini`` pool, ``wtu``
# is a CodexBar id infix, the rest are window spans.
_GEMINI_NON_MODEL_NAMES = frozenset({"flash", "wtu", "weekly", "daily", "monthly", "hourly", "hour", "week"})
# ACP / agy model-id prefix -> frontier name, for the model -> family mapping.
GEMINI_FRONTIER_MODEL_PREFIXES: dict[str, str] = {"gemini-4-argon": "argon"}
# Version CodexBar's id does not carry, per known frontier name (label canonicalisation).
_GEMINI_FRONTIER_VERSIONS: dict[str, str] = {"argon": "4"}
_GEMINI_SPAN_LABELS = {"weekly": "weekly", "5h": "5-hour", "5-hour": "5-hour", "daily": "daily", "monthly": "monthly"}


def gemini_frontier_name(label: str | None, window_id: str | None = None) -> str | None:
    """Frontier model name of an Antigravity Gemini window ("argon"), else None.

    The window id wins (CodexBar has titled the Argon window plain "Gemini
    weekly" as well as "Gemini 4 Argon weekly"); the label is the fallback.
    Any other word is taken as a model name and gets its own family (fails
    separate, never folded into Flash); ``flash``, ``wtu`` and span words are not.
    """
    for pattern, text in (
        (_GEMINI_ID_FRONTIER, _str_or_empty(window_id).strip().casefold()),
        (_GEMINI_LABEL_FRONTIER, _str_or_empty(label).strip().casefold()),
    ):
        match = pattern.search(text)
        if match and match.group("name") not in _GEMINI_NON_MODEL_NAMES:
            return match.group("name")
    return None


def canonical_gemini_label(label: str, window_id: str | None) -> str:
    """Name the frontier model in a label whose window id names it but it does not.

    "Gemini weekly" + argon id -> "Gemini 4 Argon weekly". Surfaces keyed on the
    label alone (alert dedupe, suggestion masking, attribution series) then split
    Argon from Flash. A label that already names a frontier model, or an id that
    does not, is returned unchanged.
    """
    safe_label = _str_or_empty(label)
    wid = _str_or_empty(window_id).strip().casefold()
    match = _GEMINI_ID_FRONTIER.search(wid)
    if not match or match.group("name") in _GEMINI_NON_MODEL_NAMES:
        return safe_label if not safe_label else label
    if _GEMINI_LABEL_FRONTIER.search(safe_label.casefold()):
        return label
    name = match.group("name")
    version = match.group("version") or _GEMINI_FRONTIER_VERSIONS.get(name)
    span = _GEMINI_SPAN_LABELS.get(match.group("span"), match.group("span"))
    return " ".join(part for part in ("Gemini", version, name.capitalize(), span) if part)


def collapse_gemini_family(family: str | None, reported_families: Iterable[str] | None) -> str | None:
    """Fold a Gemini frontier family the account does not report into the shared ``gemini`` pool.

    Whether a model draws its own pool is a fact about the account, not about
    the model: Google AI Pro reported "Gemini 4 Argon weekly" as its own window
    (family ``gemini_argon``), but on Google AI Ultra Carbon, Neon, Hydrogen and
    Argon all draw the one shared Gemini pool and no per-model window exists
    (2026-11-21). A ``gemini_<name>`` family therefore only stands when
    ``reported_families`` (the pool families of the account's windows) holds it;
    otherwise it is ``gemini``. ``None`` for ``reported_families`` leaves the
    family alone (the caller has not looked at the account yet).
    """
    fam = _str_or_empty(family)
    if not fam.startswith("gemini_") or reported_families is None:
        return family
    reported_obj: object = reported_families
    if isinstance(reported_obj, (str, bytes, bytearray)) or not isinstance(reported_obj, Iterable):
        return "gemini"
    items: Iterable[object] = reported_obj
    reported = {item for item in items if isinstance(item, str)}
    return family if family in reported else "gemini"


def gemini_pool_family(label: str | None, window_id: str | None = None) -> str:
    """``gemini`` (Flash) or ``gemini_<frontier name>`` for an Antigravity Gemini window."""
    name = gemini_frontier_name(label, window_id)
    return f"gemini_{name}" if name else "gemini"


def independent_pool_key(
    label: str | None,
    *,
    window_id: str | None = None,
    provider: str | None = None,
) -> str | None:
    """Hard-separated allotment family from a window label, if any.

    Some providers (notably Google AI / Antigravity) expose **independent**
    budgets that must not be collapsed by shared-allotment logic — e.g. Gemini
    usage vs Claude/GPT usage. Cursor exposes total (monthly umbrella), auto and
    third-party breakdown rows, on-demand spend cap, and grok-bot (weekly) as
    separate families. Returns a stable slug for grouping, or None for the
    residual “same pool” group (Claude 5h⊂weekly, and every non-Cursor vendor's
    nested clocks).

    Cursor slot ids and the Grok Bot extra-window id select a Cursor family
    only for that provider (see :func:`cursor_pool_family`). Other vendors keep
    one residual pool so their 5h/weekly/monthly windows stay columns of one row.
    """
    cursor_family = cursor_pool_family(label, window_id=window_id, provider=provider)
    if cursor_family is not None:
        return f"cursor_{cursor_family}"
    prov_raw = _str_or_empty(provider)
    prov = canonical_provider(prov_raw) if prov_raw else ""
    wid_text = _str_or_empty(window_id)
    text = _str_or_empty(label).casefold()
    # omp OpenAI credits are independent of Claude/Anthropic credits.
    if prov == "omp":
        return "omp_openai" if wid_text == "omp-openai-api-key" or text == "openai api key" else "omp_claude"
    if prov == "pi":
        return "pi_codex_api"
    # The Codex CLI's OpenAI API prepaid credits are independent of the Codex
    # subscription windows (the API-only models gpt-6.1-sol / gpt-6-astra bill
    # this balance, not the ChatGPT subscription).
    if prov == "codex" and (wid_text == "codex-api-credits" or text == "openai api credits"):
        return "codex_openai_api"
    if not text:
        return None
    # More specific markers first so "Claude/GPT" does not also hit a bare gemini rule.
    if (
        "claude/gpt" in text
        or "claude / gpt" in text
        or "non-gemini" in text
        or "nongemini" in text
        or "non gemini" in text
    ):
        return "claude_gpt"
    if "gemini" in text or "-gemini-" in wid_text.casefold():
        return gemini_pool_family(label, window_id)
    return None


def pool_key_for_window(
    window: QuotaWindow | None,
    *,
    label: str | None = None,
    provider: str | None = None,
) -> str:
    """Stable pool slug for grouping; empty string = residual pool."""
    if window is not None:
        key = independent_pool_key(window.label, window_id=window.window_id, provider=provider)
        if key is not None:
            return key
        label = window.label
    return independent_pool_key(label, provider=provider) or ""


def cursor_breakdown_window(window: QuotaWindow, *, provider: str | None = None) -> bool:
    """Cursor auto / third-party breakdown rows — visible but not scored.

    A non-cursor provider never has breakdown rows. CodexBar's ``secondary`` /
    ``tertiary`` slot ids are that vendor's weekly/monthly clocks, not Cursor
    auto / third-party.
    """
    if provider is not None and not _provider_is_cursor(provider):
        return False
    if _provider_is_cursor(provider):
        wid = _str_or_empty(window.window_id).strip().casefold()
        if wid in ("secondary", "tertiary"):
            return True
    family = cursor_pool_family(window.label, window_id=window.window_id, provider=provider)
    return family in ("auto", "third_party")


# Short human names for the pool slugs above. Lives here rather than in a
# renderer so the table and the chat format name a pool the same way.
POOL_SCOPE_LABELS = {
    "gemini": "gemini",
    "gemini_argon": "gemini-argon",
    "claude_gpt": "claude/gpt",
    "omp_claude": "—",
    "omp_openai": "openai-api",
    "pi_codex_api": "api-spend",
    "codex_openai_api": "api-balance",
    "cursor_total": "total",
    "cursor_third_party": "3rd-party",
    "cursor_auto": "auto",
    "cursor_grok_bot": "grok-bot",
    "cursor_on_demand": "on-demand",
}


def human_window_label(label: str) -> str:
    """Display label. The stored label and JSON pool_family stay unchanged."""
    safe_label = _str_or_empty(label)
    if safe_label.casefold() in {"third-party", "third party"}:
        return "3rd-party"
    return safe_label if not safe_label else label


def is_cursor_on_demand_window(window: QuotaWindow, *, provider: str | None = None) -> bool:
    """Cursor's dollar overage cap. It is a wallet, not a percent-left pool."""
    return cursor_pool_family(window.label, window_id=window.window_id, provider=provider) == "on_demand"


def pool_scope_label(pool_id: str | None) -> str | None:
    """Display name for an independent pool, or None for the residual pool."""
    pid = _str_or_empty(pool_id)
    if not pid:
        return None
    return POOL_SCOPE_LABELS.get(pid, pid)


def matrix_pool_scope(
    pool_id: str,
    pool: list[QuotaWindow] | None = None,
    *,
    provider: str | None = None,
) -> str:
    """SCOPE column label for a matrix/ladder pool row.

    A residual pool is ``—`` except for an identified API funding service.
    Cursor's ``primary`` slot (or a ``total`` label)
    is the ceiling scope, and only for Cursor — other vendors' first rate slot
    is not a total row.
    """
    pid = _str_or_empty(pool_id)
    prov_raw = _str_or_empty(provider)
    prov = canonical_provider(prov_raw) if prov_raw else ""
    if prov == "pi" and not pid:
        return "api-spend"
    if not pid and prov == "omp":
        return "—"
    if not pid and prov == "codex":
        return "codex"
    if pid:
        return POOL_SCOPE_LABELS.get(pid, pid)
    if _provider_is_cursor(provider) and pool:
        for window in pool:
            wid = _str_or_empty(window.window_id).strip().casefold()
            if wid == "primary":
                return "total"
            label = _str_or_empty(window.label).strip().casefold()
            if label in ("total", "cursor included"):
                return "total"
    return "—"


def partition_independent_pools(
    windows: list[QuotaWindow],
    *,
    provider: str | None = None,
) -> list[list[QuotaWindow]]:
    """Group windows into hard-separated allotment pools.

    Windows that share a non-None :func:`independent_pool_key` form one pool.
    Unlabeled / residual windows form a single additional pool. Within each
    pool, :func:`governing_partition` still applies (5h ⊂ weekly, etc.).

    Order is stable: first named pool in window-list order, then residual.
    """
    if not windows:
        return []
    named: dict[str, list[QuotaWindow]] = {}
    named_order: list[str] = []
    residual: list[QuotaWindow] = []
    for window in windows:
        key = independent_pool_key(window.label, window_id=window.window_id, provider=provider)
        if key is None:
            residual.append(window)
            continue
        if key not in named:
            named[key] = []
            named_order.append(key)
        named[key].append(window)
    pools = [named[key] for key in named_order]
    if residual:
        pools.append(residual)
    return pools if pools else [list(windows)]
