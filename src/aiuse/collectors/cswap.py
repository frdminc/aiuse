"""Collect multi-account Claude Code quota status from cswap.

Primary path: ``cswap list --json`` (schema v1).

Reliability path: when JSON marks a slot ``usageStatus: unavailable`` with no
``usage`` payload, prefer cswap 0.24's additive display-grade
``lastGoodUsage`` fields, then hydrate from cswap's on-disk usage cache
(``cache/usage.json`` under the claude-swap data dir). That cache still holds
``lastGood`` measurements the human ``cswap list`` view shows with an age note,
but which the JSON contract deliberately omits once the measurement ages past
decision-grade trust (``STALE_OK_S`` / ``TRUST_MAX_AGE_S``). Exhausted accounts
are especially affected: cswap postpones the next poll until reset, so the JSON
view can report ``unavailable`` for hours while the last-known 100% figure is
still correct for reporting.
"""

from __future__ import annotations

import json
import math
import os
import time
from datetime import datetime, timezone
from fractions import Fraction
from pathlib import Path
from typing import Any

from aiuse.models import (
    AccountUsage,
    BillingKind,
    QuotaWindow,
    UsageCredits,
    classify_window_minutes,
    parse_dt,
)
from aiuse.timefmt import format_clock

from .base import CollectorError, CollectorNotInstalled, run_json, which


def _finite_float(value: Any) -> float | None:
    """Parse ``value`` as a finite float, rejecting booleans and normalizing ``-0.0``."""
    if value is None or isinstance(value, bool):
        return None
    try:
        parsed = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    if not math.isfinite(parsed):
        return None
    return 0.0 if parsed == 0.0 else parsed


def _finite_int(value: Any) -> int | None:
    """Parse ``value`` as an int, preserving exact ints and rejecting booleans/non-finite values."""
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    parsed = _finite_float(value)
    return int(parsed) if parsed is not None else None


def _safe_fromtimestamp(ts: float) -> datetime | None:
    """Convert a finite POSIX timestamp to a UTC ``datetime``, or ``None`` if out of range."""
    if not math.isfinite(ts):
        return None
    try:
        return datetime.fromtimestamp(ts, tz=timezone.utc)
    except (OverflowError, OSError, ValueError):
        return None


def _ratio_percent(raw_used: Any, raw_limit: Any) -> float | None:
    """Compute ``(raw_used / raw_limit) * 100`` as a finite float, or ``None``."""
    if raw_used is None or raw_limit is None or isinstance(raw_used, bool) or isinstance(raw_limit, bool):
        return None
    if isinstance(raw_used, int) and isinstance(raw_limit, int):
        if raw_limit <= 0:
            return None
        try:
            ratio = float(Fraction(raw_used, raw_limit) * 100)
        except OverflowError:
            return None
    else:
        used_num = _finite_float(raw_used)
        limit_num = _finite_float(raw_limit)
        if used_num is None or limit_num is None or limit_num <= 0:
            return None
        try:
            ratio = (used_num / limit_num) * 100.0
        except OverflowError:
            return None
    if not math.isfinite(ratio):
        return None
    return 0.0 if ratio == 0.0 else ratio


def collect_cswap(*, timeout: float = 90.0) -> list[AccountUsage]:
    if not which("cswap"):
        raise CollectorNotInstalled("cswap not found on PATH")

    data = run_json(["cswap", "list", "--json"], timeout=timeout)
    if not isinstance(data, dict):
        raise CollectorError("unexpected cswap list JSON shape")
    if isinstance(data.get("error"), dict):
        raise CollectorError(str(data["error"].get("message") or data["error"]))
    if data.get("schemaVersion") not in (None, 1):
        raise CollectorError(f"unsupported cswap JSON schema version: {data.get('schemaVersion')}")

    cache = _load_usage_cache()
    accounts: list[AccountUsage] = []
    for item in data.get("accounts") or []:
        if isinstance(item, dict):
            accounts.append(_account_from_item(item, data.get("activeAccountNumber"), cache=cache))
    if not accounts:
        accounts.append(
            AccountUsage(
                source="cswap",
                provider="claude",
                error="cswap has no registered Claude Code accounts",
                billing_kind=BillingKind.SUBSCRIPTION_WINDOW,
            )
        )
    return accounts


def _account_from_item(
    item: dict[str, Any],
    active_number: Any,
    *,
    cache: dict[str, Any] | None = None,
    now: datetime | None = None,
) -> AccountUsage:
    email = item.get("email")
    number = item.get("number")
    active = bool(item.get("active")) or (number is not None and active_number is not None and number == active_number)
    usage_status = str(item.get("usageStatus") or "unavailable")
    usage = item.get("usage") if isinstance(item.get("usage"), dict) else None

    windows: list[QuotaWindow] = []
    notes: list[str] = [f"cswap slot {number}" + ("; active" if active else "")]
    error: str | None = None
    billing_kind = BillingKind.SUBSCRIPTION_WINDOW
    usage_credits: UsageCredits | None = None
    collected_at: datetime | None = parse_dt(item.get("usageFetchedAt"))
    usage_age = _finite_float(item.get("usageAgeSeconds"))
    if collected_at is None and usage_age is not None and usage_age >= 0:
        collected_at = _safe_fromtimestamp((now or datetime.now(timezone.utc)).timestamp() - usage_age)

    if item.get("alias"):
        notes.append(f"cswap alias: {item['alias']}")
    if item.get("disabled"):
        notes.append("This Claude Code account is disabled in cswap rotation.")
    if item.get("organizationName"):
        notes.append(f"Claude organization: {item['organizationName']}")
    if item.get("usageFetchedAt"):
        freshness = f"Quota fetched at {item['usageFetchedAt']}"
        if usage_age is not None and usage_age >= 0:
            freshness += f" ({usage_age:.0f}s old)"
        notes.append(freshness + ".")

    if usage_status != "ok":
        if usage_status == "api_key":
            billing_kind = BillingKind.PAYG_API
            notes.append("API-key account: cswap reports no Claude subscription quota.")
        else:
            detail = {
                "keychain_unavailable": "the macOS Keychain could not be read",
                "no_credentials": "this cswap slot has no readable credentials",
                "token_expired": "the active Claude token is expired",
                "relogin_required": "Claude login is required again",
                "unavailable": "live Claude quota could not be fetched",
            }.get(usage_status, f"cswap returned status {usage_status}")
            error = f"Canonical Claude usage unavailable: {detail}."

    if usage:
        windows.extend(_windows_from_usage(usage))
        usage_credits = _usage_credits_from_spend(usage)
        _append_spend_note(notes, usage_credits)

    # Display-grade recovery: cswap >=0.24 sends the same lastGood row that its
    # human view shows. Older cswap versions omit it, so retain the cache path.
    if not windows and usage_status not in ("ok", "api_key"):
        hydrated = _hydrate_from_item(item)
        recovery_source = "cswap's display-grade JSON"
        availability_note = "decision-grade `usage` is unavailable."
        if hydrated is None or not _has_display_usage(hydrated[0]):
            hydrated = _hydrate_from_cache(cache, number=number, email=email)
            recovery_source = "local cache"
            availability_note = "`cswap list --json` omitted it as decision-stale."
        if hydrated is not None:
            recovered_usage, age_s, fetched_at = hydrated
            now_dt = now or datetime.now(timezone.utc)
            candidates = _windows_from_usage(recovered_usage)
            valid_windows = [
                w
                for w in candidates
                if (w.resets_at is None or w.resets_at > now_dt)
                and not (
                    w.resets_at is None
                    and age_s is not None
                    and w.window_minutes is not None
                    and age_s >= w.window_minutes * 60
                )
            ]
            # Past cswap's 30m trust window, only hydrate when a window is 100%
            # exhausted (cswap postpones polling until reset on exhausted slots);
            # a dead-token slot that still had headroom must not report hours-old
            # percentages as current usage.
            trust_expired_unexhausted = (
                age_s is not None and age_s > 1800 and not any((w.used_percent or 0.0) >= 100.0 for w in valid_windows)
            )
            if not trust_expired_unexhausted:
                windows.extend(valid_windows)
                if usage_credits is None:
                    usage_credits = _usage_credits_from_spend(recovered_usage)
                    _append_spend_note(notes, usage_credits)
            if windows or usage_credits is not None:
                error = None  # usable for reporting; age is called out in notes
                if collected_at is None:
                    collected_at = parse_dt(fetched_at)
                    if collected_at is None and age_s is not None and age_s >= 0:
                        collected_at = _safe_fromtimestamp(now_dt.timestamp() - age_s)
                if age_s is not None:
                    notes.append(
                        f"Using cswap's last-known quota from {recovery_source} "
                        f"(≈{age_s:.0f}s old"
                        + (f", fetched {fetched_at}" if fetched_at else "")
                        + f"); {availability_note}"
                    )
                else:
                    notes.append(f"Using cswap's last-known quota from {recovery_source}; " + availability_note)

    account_name = str(email) if email else f"cswap-slot-{number}"
    # Mirror remaining credit headroom onto balance_usd for generic prepaid UI.
    balance_usd = usage_credits.remaining if usage_credits is not None else None
    return AccountUsage(
        source="cswap",
        provider="claude",
        account=account_name,
        plan=_plan_label(item.get("plan")),
        billing_kind=billing_kind,
        windows=windows,
        balance_usd=balance_usd,
        usage_credits=usage_credits,
        error=error,
        notes=notes,
        raw=item,
        collected_at=collected_at,
    )


def _plan_label(plan: Any) -> str | None:
    """Plan name cswap reports for the slot (e.g. ``Pro``, ``Ultra``), if any."""
    if not isinstance(plan, dict):
        return None
    for key in ("label", "planDisplayName"):
        value = plan.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
    return None


def _windows_from_usage(usage: dict[str, Any]) -> list[QuotaWindow]:
    windows: list[QuotaWindow] = []
    windows.extend(_named_window(usage, ("fiveHour", "five_hour"), "Claude Code 5-hour"))
    windows.extend(_named_window(usage, ("sevenDay", "seven_day", "weekly"), "Claude Code weekly"))
    windows.extend(_named_window(usage, ("monthly",), "Claude Code monthly"))

    for index, key in enumerate(("primary", "secondary", "tertiary"), start=1):
        block = usage.get(key)
        if not isinstance(block, dict):
            continue
        label = _generic_label(block, index)
        window = _window_from_block(label, block)
        if window and not _same_window_present(windows, window):
            windows.append(window)

    scoped = usage.get("scoped")
    if isinstance(scoped, list):
        for block in scoped:
            if not isinstance(block, dict):
                continue
            model_name = str(block.get("name") or "unnamed model")
            window = _window_from_block(f"Claude Code weekly — {model_name}", block)
            if window and not any(w.label == window.label and w.same_measurement(window) for w in windows):
                windows.append(window)

    return windows


def _usage_credits_from_spend(usage: dict[str, Any]) -> UsageCredits | None:
    """Parse cswap ``usage.spend`` (extra-usage wallet) into structured credits.

    cswap normalizes Anthropic ``extra_usage`` to currency units (cents/100):
    ``used``, ``limit``, ``pct``, optional ``resetsAt`` / ``currency``.
    """
    spend = usage.get("spend")
    if not isinstance(spend, dict):
        return None
    used = _finite_float(spend.get("used"))
    limit = _finite_float(spend.get("limit"))
    pct = _finite_float(spend.get("pct") if spend.get("pct") is not None else spend.get("usedPercent"))
    currency = str(spend.get("currency") or "USD")
    resets = parse_dt(spend.get("resetsAt") or spend.get("resets_at") or spend.get("resetAt") or spend.get("reset_at"))
    if used is None and limit is None and pct is None and resets is None:
        return None
    remaining: float | None = None
    if used is not None and limit is not None:
        raw_remaining = limit - used
        if math.isfinite(raw_remaining):
            remaining = max(0.0, raw_remaining)
    elif pct is not None and limit is not None:
        raw_remaining = limit * (1.0 - pct / 100.0)
        if math.isfinite(raw_remaining):
            remaining = max(0.0, raw_remaining)
    return UsageCredits(
        used=used,
        limit=limit,
        remaining=remaining,
        currency=currency,
        used_percent=pct,
        resets_at=resets,
    )


def _append_spend_note(notes: list[str], credits: UsageCredits | None) -> None:
    if credits is None:
        return
    cur = credits.currency
    if credits.used is not None and credits.limit is not None:
        notes.append(
            f"Usage credits: {credits.used:g} of {credits.limit:g} {cur} spent"
            + (f" ({credits.used_percent:g}% of limit)" if credits.used_percent is not None else "")
            + (f"; {credits.remaining:g} {cur} headroom" if credits.remaining is not None else "")
            + "."
        )
    elif credits.used is not None:
        notes.append(f"Usage credits spent: {credits.used:g} {cur}.")
    if credits.resets_at is not None:
        notes.append(f"Usage credits reset at {format_clock(credits.resets_at, date=True)}.")


_NOMINAL_MINUTES = {
    "Claude Code 5-hour": 300,
    "Claude Code weekly": 10080,
    "Claude Code monthly": 43800,
}


def _named_window(usage: dict[str, Any], keys: tuple[str, ...], label: str) -> list[QuotaWindow]:
    for key in keys:
        block = usage.get(key)
        if isinstance(block, dict):
            window = _window_from_block(label, block)
            if window and window.window_minutes is None:
                window.window_minutes = _NOMINAL_MINUTES.get(label)
            return [window] if window else []
        pct = _finite_float(block)
        if pct is not None:
            return [
                QuotaWindow(
                    label=label,
                    used_percent=pct,
                    window_minutes=_NOMINAL_MINUTES.get(label),
                )
            ]
    return []


def _window_from_block(
    label: str,
    block: dict[str, Any],
    *,
    now: datetime | None = None,
) -> QuotaWindow | None:
    # cswap schema v1 uses `pct`; the other spellings keep compatibility with
    # older/future adapters without weakening cswap's authority. Cache lastGood
    # uses the internal snake_case shape (`pct` + `resets_at`).
    used = _finite_float(
        block.get("pct")
        if block.get("pct") is not None
        else block.get("usedPercent")
        if block.get("usedPercent") is not None
        else block.get("utilization")
    )
    if used is None and "used" in block and "limit" in block:
        used = _ratio_percent(block.get("used"), block.get("limit"))

    remaining = _finite_float(block.get("remainingPercent"))
    if remaining is None and used is not None:
        raw_remaining = 100.0 - used
        if math.isfinite(raw_remaining):
            remaining = max(0.0, raw_remaining)

    resets = parse_dt(block.get("resetsAt") or block.get("resets_at") or block.get("resetAt") or block.get("reset_at"))
    # Prefer a live countdown from resets_at. Cached lastGood freezes countdown
    # at fetch time (e.g. "17h 8m" still present two hours later); human cswap
    # list recomputes at render — match that for reporting.
    description: str | None
    if resets is not None:
        description = _countdown_from_reset(resets, now=now)
    else:
        raw_desc = block.get("countdown") or block.get("resetDescription") or block.get("reset_description")
        description = str(raw_desc) if raw_desc else None
    if used is None and remaining is None and resets is None and not description:
        return None
    return QuotaWindow(
        label=label,
        used_percent=used,
        remaining_percent=remaining,
        resets_at=resets,
        window_minutes=_finite_int(block.get("windowMinutes") or block.get("window_minutes")),
        reset_description=description,
        raw=block,
    )


def _countdown_from_reset(resets_at: datetime, *, now: datetime | None = None) -> str:
    """Human-style remaining time, same shape as cswap's format_reset countdown."""
    now = now or datetime.now(timezone.utc)
    if resets_at.tzinfo is None:
        resets_at = resets_at.replace(tzinfo=timezone.utc)
    total_seconds = max(0, int((resets_at - now).total_seconds()))
    days, remainder = divmod(total_seconds, 86400)
    hours, remainder = divmod(remainder, 3600)
    minutes = remainder // 60
    if days > 0:
        return f"{days}d {hours}h"
    if hours > 0:
        return f"{hours}h {minutes}m"
    return f"{minutes}m"


def _generic_label(block: dict[str, Any], index: int) -> str:
    minutes = _finite_int(block.get("windowMinutes") or block.get("window_minutes"))
    kind = classify_window_minutes(minutes)
    if kind == "5h":
        return "Claude Code 5-hour"
    if kind == "weekly":
        return "Claude Code weekly"
    if kind == "monthly":
        return "Claude Code monthly"
    return f"Claude Code quota {index} (unnamed by cswap)"


def _same_window_present(windows: list[QuotaWindow], candidate: QuotaWindow) -> bool:
    return any(window.same_measurement(candidate) for window in windows)


# ---------------------------------------------------------------------------
# Local usage-cache recovery (display-grade, same data human `cswap list` shows)
# ---------------------------------------------------------------------------


def _hydrate_from_item(item: dict[str, Any]) -> tuple[dict[str, Any], float | None, str | None] | None:
    """Return official cswap >=0.24 display-grade usage, if well-formed.

    These additive fields are deliberately optional so older cswap JSON keeps
    using the cache path below unchanged.
    """
    last_good = item.get("lastGoodUsage")
    if not isinstance(last_good, dict) or not last_good:
        return None

    fetched_at = item.get("lastGoodFetchedAt")
    fetched_iso = str(fetched_at) if fetched_at is not None else None
    age_s = _finite_float(item.get("lastGoodAgeSeconds"))
    if age_s is not None:
        age_s = max(0.0, age_s)
    elif fetched_iso:
        parsed = parse_dt(fetched_iso)
        if parsed is not None:
            age_s = max(0.0, (datetime.now(timezone.utc) - parsed).total_seconds())

    return last_good, age_s, fetched_iso


def _has_display_usage(usage: dict[str, Any]) -> bool:
    """Whether a display-grade usage object yields quota or credit data."""
    return bool(_windows_from_usage(usage)) or _usage_credits_from_spend(usage) is not None


def _cswap_data_dirs() -> list[Path]:
    """Candidate claude-swap data roots (same layout as cswap's paths.py)."""
    dirs: list[Path] = []
    xdg = (os.environ.get("XDG_DATA_HOME") or "").strip()
    if xdg:
        dirs.append(Path(xdg) / "claude-swap")
    # Linux/WSL default under XDG; harmless to probe on macOS.
    dirs.append(Path.home() / ".local" / "share" / "claude-swap")
    # macOS / Windows legacy root (and current default on this machine).
    dirs.append(Path.home() / ".claude-swap-backup")
    # De-dupe while preserving order.
    seen: set[Path] = set()
    out: list[Path] = []
    for path in dirs:
        resolved = path.expanduser()
        if resolved in seen:
            continue
        seen.add(resolved)
        out.append(resolved)
    return out


def _load_usage_cache() -> dict[str, Any] | None:
    """Load ``cache/usage.json`` if present; never raises into the collector."""
    for root in _cswap_data_dirs():
        path = root / "cache" / "usage.json"
        if not path.is_file():
            continue
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, json.JSONDecodeError, RecursionError, ValueError):
            continue
        if isinstance(data, dict):
            return data
    return None


def _hydrate_from_cache(
    cache: dict[str, Any] | None,
    *,
    number: Any,
    email: Any,
) -> tuple[dict[str, Any], float | None, str | None] | None:
    """Return ``(usage_dict, age_seconds, fetched_at_iso)`` from lastGood, if any."""
    if not cache:
        return None
    accounts = cache.get("accounts")
    if not isinstance(accounts, dict):
        return None

    row: dict[str, Any] | None = None
    if number is not None and str(number) in accounts and isinstance(accounts[str(number)], dict):
        row = accounts[str(number)]
    elif email:
        email_l = str(email).lower()
        for candidate in accounts.values():
            if isinstance(candidate, dict) and str(candidate.get("email") or "").lower() == email_l:
                row = candidate
                break
    if row is None:
        return None

    last_good = row.get("lastGood") or row.get("last_good")
    if not isinstance(last_good, dict) or not last_good:
        return None

    fetched_at = row.get("fetchedAt") if row.get("fetchedAt") is not None else row.get("fetched_at")
    age_s: float | None = None
    fetched_iso: str | None = None
    fetched_ts = _finite_float(fetched_at) if isinstance(fetched_at, (int, float)) else None
    if fetched_ts is not None:
        dt = _safe_fromtimestamp(fetched_ts)
        if dt is not None:
            fetched_iso = dt.strftime("%Y-%m-%dT%H:%M:%SZ")
            delta = time.time() - fetched_ts
            if math.isfinite(delta):
                age_s = max(0.0, delta)

    return last_good, age_s, fetched_iso
