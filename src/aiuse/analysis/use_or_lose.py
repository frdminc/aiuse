"""Detect quota windows worth flagging for use-or-lose waste or pace risk.

Default path is pace/burn/conserve scoring (see analysis/pace.py); `legacy`
and `multi_dim` are back-compat scoring modes selectable via
`analysis.scoring_mode`."""

from __future__ import annotations

import math
from collections.abc import Mapping, Sequence
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from typing import Any, SupportsFloat, SupportsIndex

from aiuse.analysis.history import (
    account_key,
    chronic_waste_summary,
    compute_learned_burn_rates,
    compute_learned_flexibility,
    live_window_index,
    merge_learned_flexibility,
    resolve_live_window,
    should_learn_from_history,
    window_series_key,
)
from aiuse.analysis.pace import (
    classify_pace,
    compute_pace,
    cursor_breakdown_window,
    governing_partition,
    is_cursor_on_demand_window,
    partition_independent_pools,
    reset_pressure,
)
from aiuse.config import plan_monthly_price
from aiuse.models import (
    COPILOT_COMPLETIONS_WINDOW_ID,
    OPERATOR_APPROVAL_NOTICE,
    WINDOW_5H_MAX_MINUTES,
    AccountUsage,
    BillingKind,
    FlexibilityClass,
    FlexibilityProfile,
    QuotaWindow,
    Snapshot,
    Urgency,
    UseOrLoseAlert,
    canonical_provider,
    classify_window_minutes,
    claude_model_scope,
    provider_config_key,
    provider_display_name,
    utcnow,
)
from aiuse.timefmt import format_lead

# Windows shorter than this are rate-limits, not "monthly plan waste"
SHORT_WINDOW_LABELS = {"5-hour", "5h", "session", "hourly"}

DAYS_PER_MONTH = 30.44
# At or below this remaining share a window counts as spent (the "depleted" wording).
_EXHAUSTED_REMAINING_PERCENT = 1.0
MINUTES_PER_MONTH = DAYS_PER_MONTH * 24 * 60

# Default burn-rate assumptions
_DEFAULT_MAX_TOKENS_PER_MINUTE = 200000
_DEFAULT_MAX_REQUESTS_PER_MINUTE = 0.5
_DEFAULT_MAX_USD_PER_MINUTE = 0.05
_DEFAULT_WAKING_HOURS = 16


def _zero_norm(v: float) -> float:
    return 0.0 if v == 0.0 else v


def _finite_float(value: object) -> float | None:
    if isinstance(value, bool) or value is None:
        return None
    if not isinstance(value, (str, bytes, bytearray, SupportsFloat, SupportsIndex)):
        return None
    try:
        f = float(value)
    except (OverflowError, ValueError, TypeError):
        return None
    if not math.isfinite(f):
        return None
    return _zero_norm(f)


def _positive_int(value: object) -> int | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, int) and value > 0:
        return value
    return None


def _try_as_utc(dt: object) -> datetime | None:
    if not isinstance(dt, datetime):
        return None
    try:
        if dt.tzinfo is None or dt.utcoffset() is None:
            return dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc)
    except (OverflowError, ValueError, OSError):
        return None


def _safe_days_until(resets_at: object, now: datetime) -> float | None:
    reset_utc = _try_as_utc(resets_at)
    now_utc = _try_as_utc(now)
    if reset_utc is None or now_utc is None:
        return None
    try:
        return _finite_float((reset_utc - now_utc).total_seconds() / 86400.0)
    except (OverflowError, ValueError, OSError):
        return None


def _config_float(cfg: Mapping[str, Any], key: str, default: float) -> float:
    parsed = _finite_float(cfg.get(key))
    return default if parsed is None else parsed


def _config_positive_int(cfg: Mapping[str, Any], key: str, default: int) -> int:
    raw = cfg.get(key)
    val = _positive_int(raw)
    if val is None and isinstance(raw, str):
        try:
            parsed = int(raw.strip())
        except (ValueError, OverflowError):
            return default
        val = parsed if parsed > 0 else None
    elif val is None and isinstance(raw, float):
        parsed_f = _finite_float(raw)
        if parsed_f is not None and parsed_f > 0.0:
            try:
                parsed = int(parsed_f)
            except (ValueError, OverflowError):
                return default
            val = parsed if parsed > 0 else None
    if val is None or _finite_float(val) is None:
        return default
    return val


def _safe_str(value: object, default: str = "") -> str:
    return value if isinstance(value, str) else default


def _normalize_window(window: QuotaWindow) -> QuotaWindow:
    safe_label = _safe_str(window.label)
    safe_wid = window.window_id if isinstance(window.window_id, str) else None
    reset_utc = _try_as_utc(window.resets_at)
    raw_mins = window.window_minutes
    if isinstance(raw_mins, bool) or not isinstance(raw_mins, int) or _finite_float(raw_mins) is None:
        win_mins: int | None = None
    else:
        win_mins = raw_mins
    resets_unchanged = (window.resets_at is None and reset_utc is None) or (
        reset_utc is not None
        and isinstance(window.resets_at, datetime)
        and window.resets_at.tzinfo == timezone.utc
        and reset_utc == window.resets_at
    )
    if (
        safe_label == window.label
        and safe_wid == window.window_id
        and resets_unchanged
        and win_mins == window.window_minutes
    ):
        return window
    return replace(window, label=safe_label, window_id=safe_wid, resets_at=reset_utc, window_minutes=win_mins)


def _compute_value_at_risk(
    *,
    remaining: float,
    window_minutes: int,
    monthly_price: float,
    waking_hours_per_day: float,
    value_multiplier: float = 1.0,
) -> float:
    rem = _finite_float(remaining)
    win_mins = _positive_int(window_minutes)
    price = _finite_float(monthly_price)
    waking = _finite_float(waking_hours_per_day)
    mult = _finite_float(value_multiplier)
    if (
        rem is None
        or win_mins is None
        or price is None
        or waking is None
        or mult is None
        or rem <= 0.0
        or price <= 0.0
        or waking <= 0.0
        or mult < 0.0
    ):
        return 0.0
    try:
        active_minutes_per_month = _finite_float(waking * DAYS_PER_MONTH * 60)
        if active_minutes_per_month is None or active_minutes_per_month <= 0.0:
            return 0.0
        active_cycles = _finite_float(active_minutes_per_month / win_mins)
        if active_cycles is None:
            return 0.0
        # Monthly-or-longer windows can yield active_cycles < 1, which would make
        # value_per_refill exceed the whole plan price. A single refill cannot be
        # worth more than the plan itself.
        value_per_refill = _finite_float(price / max(active_cycles, 1.0))
        if value_per_refill is None:
            return 0.0
        result = _finite_float(value_per_refill * (rem / 100.0) * mult)
    except (OverflowError, ZeroDivisionError, ValueError, TypeError):
        return 0.0
    return 0.0 if result is None else _zero_norm(result)


def window_value_multiplier(plan_meta: Mapping[str, Any] | None, window_minutes: int | None) -> float:
    """``plans.<provider>.value_multiplier`` for a window's duration bucket (default 1.0).

    The one lookup shared by the analyzer, the matrix dollar figure and the
    board's capacity ordering, so a configured multiplier (Claude 5h = 1.4)
    weighs a window identically everywhere.
    """
    multipliers = plan_meta.get("value_multiplier") if isinstance(plan_meta, Mapping) else None
    win_mins = _positive_int(window_minutes)
    duration_kind = classify_window_minutes(win_mins)
    if isinstance(multipliers, Mapping) and duration_kind:
        parsed = _finite_float(multipliers.get(duration_kind, 1.0))
        if parsed is None or parsed < 0.0:
            return 1.0
        return _zero_norm(parsed)
    return 1.0


def _classify_flexibility(
    *,
    window_minutes: int | None,
    provider: str,
    config: Mapping[str, Any] | None,
) -> tuple[FlexibilityClass, float]:
    win_mins = _positive_int(window_minutes)
    duration_kind = classify_window_minutes(win_mins)
    cfg: Mapping[str, Any] = config if isinstance(config, Mapping) else {}
    defaults_cfg = cfg.get("consumption_flexibility_defaults")
    defaults: Mapping[str, Any] = defaults_cfg if isinstance(defaults_cfg, Mapping) else {}
    overrides_cfg = cfg.get("provider_overrides")
    overrides: Mapping[str, Any] = overrides_cfg if isinstance(overrides_cfg, Mapping) else {}

    flex: float | None = None
    provider_key = provider_config_key(_safe_str(provider))

    if provider_key in overrides and duration_kind:
        prov_overrides = overrides[provider_key]
        if isinstance(prov_overrides, Mapping) and duration_kind in prov_overrides:
            per_window = prov_overrides[duration_kind]
            if isinstance(per_window, Mapping) and "flexibility" in per_window:
                flex = _finite_float(per_window["flexibility"])
    if flex is None and duration_kind:
        flex = _finite_float(defaults.get(duration_kind))
    if flex is None:
        flex = 0.5

    flex = _zero_norm(max(0.0, min(1.0, flex)))
    if flex >= 0.9:
        return FlexibilityClass.BURSTABLE, flex
    if flex >= 0.4:
        return FlexibilityClass.SEMI_THROTTLED, flex
    return FlexibilityClass.THROTTLED, flex


def _compute_flexibility_profile(
    *,
    window: QuotaWindow,
    provider: str,
    config: Mapping[str, Any] | None,
    monthly_price: float | None,
    value_multiplier: float = 1.0,
    now: Any | None = None,
    learned: Mapping[str, float] | None = None,
) -> FlexibilityProfile | None:
    remaining = _finite_float(window.remaining())
    if remaining is None:
        return None

    cfg: Mapping[str, Any] = config if isinstance(config, Mapping) else {}
    waking = _config_float(cfg, "waking_hours_per_day", _DEFAULT_WAKING_HOURS)
    win_mins = _positive_int(window.window_minutes)
    safe_provider = _safe_str(provider)
    safe_label = _safe_str(window.label)
    flex_class, flex_score = _classify_flexibility(window_minutes=win_mins, provider=safe_provider, config=cfg)

    duration_kind = classify_window_minutes(win_mins)
    if isinstance(learned, Mapping) and learned:
        series_key = window_series_key(
            safe_provider,
            safe_label,
            win_mins,
            window.window_id if isinstance(window.window_id, str) else None,
        )
        learned_val = _finite_float(learned.get(series_key))
        if learned_val is not None:
            merged = _finite_float(merge_learned_flexibility(flex_score, series_key, {series_key: learned_val}))
            if merged is not None:
                flex_score = _zero_norm(max(0.0, min(1.0, merged)))
        if flex_score >= 0.9:
            flex_class = FlexibilityClass.BURSTABLE
        elif flex_score >= 0.4:
            flex_class = FlexibilityClass.SEMI_THROTTLED
        else:
            flex_class = FlexibilityClass.THROTTLED

    value_usd: float | None = None
    price = _finite_float(monthly_price)
    if price is not None and win_mins is not None:
        value_usd = _zero_norm(
            round(
                _compute_value_at_risk(
                    remaining=remaining,
                    window_minutes=win_mins,
                    monthly_price=price,
                    waking_hours_per_day=waking,
                    value_multiplier=value_multiplier,
                ),
                2,
            )
        )

    cycles_needed: int | None = None
    earliest: datetime | None = None
    burn_minutes: float | None = None

    capacity = _finite_float(window.refill_capacity)
    capacity_unit = window.refill_capacity_unit

    if capacity is None and duration_kind:
        overrides_cfg = cfg.get("provider_overrides")
        overrides: Mapping[str, Any] = overrides_cfg if isinstance(overrides_cfg, Mapping) else {}
        provider_key = provider_config_key(safe_provider)
        prov_overrides = overrides.get(provider_key)
        if isinstance(prov_overrides, Mapping):
            window_overrides = prov_overrides.get(duration_kind)
            if isinstance(window_overrides, Mapping):
                capacity = _finite_float(window_overrides.get("refill_capacity"))
                if capacity_unit is None:
                    capacity_unit = window_overrides.get("refill_capacity_unit")

    if capacity is not None and capacity > 0 and win_mins is not None:
        if capacity_unit == "tokens":
            rate = _config_float(cfg, "max_sustained_tokens_per_minute", _DEFAULT_MAX_TOKENS_PER_MINUTE)
        elif capacity_unit == "requests":
            rate = _config_float(cfg, "max_requests_per_minute", _DEFAULT_MAX_REQUESTS_PER_MINUTE)
        elif capacity_unit == "usd":
            rate = _config_float(cfg, "max_usd_per_minute", _DEFAULT_MAX_USD_PER_MINUTE)
        else:
            rate = 1.0
        # Full-window burn time at configured rate; remaining fraction scales it.
        # (Previously cycles_needed canceled capacity/capacity → always ~1.)
        try:
            raw_burn = _finite_float(capacity / max(rate, 0.001))
        except (OverflowError, ZeroDivisionError, ValueError):
            raw_burn = None
        if raw_burn is not None:
            burn_rounded = round(raw_burn, 1)
            burn_for_remaining = _finite_float(burn_rounded * (remaining / 100.0))
            if burn_for_remaining is not None:
                burn_minutes_for_remaining = _zero_norm(round(burn_for_remaining, 1))
                try:
                    cycles_needed = max(1, math.ceil(burn_minutes_for_remaining / win_mins))
                except (OverflowError, ValueError, ZeroDivisionError):
                    cycles_needed = None
                reset_utc = _try_as_utc(window.resets_at)
                if reset_utc is not None:
                    try:
                        earliest = _try_as_utc(reset_utc - timedelta(minutes=burn_minutes_for_remaining))
                    except (OverflowError, ValueError, OSError):
                        earliest = None
                burn_minutes = burn_minutes_for_remaining

    burn_text = _burn_estimate_text(
        burn_minutes=burn_minutes,
        capacity_unit=capacity_unit,
        cycles_needed=cycles_needed,
    )

    return FlexibilityProfile(
        flexibility_class=flex_class,
        consumption_flexibility=flex_score,
        value_at_risk_usd=value_usd,
        cycles_needed=cycles_needed,
        earliest_start_calendar=earliest,
        effective_burn_minutes=burn_minutes,
        burn_estimate=burn_text,
    )


def _burn_estimate_text(
    *,
    burn_minutes: float | None,
    capacity_unit: str | None,
    cycles_needed: int | None,
) -> str | None:
    bm = _finite_float(burn_minutes)
    if bm is None:
        return None
    if capacity_unit == "requests":
        if bm < 60:
            return f"~{bm:.0f} min of focused use"
        return f"~{bm / 60:.1f}h of focused use"
    if bm < 60:
        return f"~{bm:.0f} min at typical pace"
    if bm < 180:
        return f"~{bm / 60:.1f}h at typical pace"
    cn = _positive_int(cycles_needed)
    sessions = max(1, (cn or 1))
    return f"~{bm / 60:.1f}h across {sessions} session(s)"


def analyze_use_or_lose(
    snapshot: Snapshot,
    config: Mapping[str, Any] | None = None,
) -> list[UseOrLoseAlert]:
    cfg_root: Mapping[str, Any] = config if isinstance(config, Mapping) else {}
    raw_analysis = cfg_root.get("analysis")
    analysis_cfg: Mapping[str, Any] = raw_analysis if isinstance(raw_analysis, Mapping) else {}
    min_remaining = _config_float(analysis_cfg, "min_remaining_percent", 40.0)
    max_days = _config_float(analysis_cfg, "max_days_until_reset", 14.0)
    urgent_remaining = _config_float(analysis_cfg, "urgent_remaining_percent", 70.0)
    urgent_days = _config_float(analysis_cfg, "urgent_days_until_reset", 7.0)
    raw_plans = cfg_root.get("plans")
    plans: Mapping[str, Any] = raw_plans if isinstance(raw_plans, Mapping) else {}

    now = _try_as_utc(utcnow()) or datetime.now(timezone.utc)
    alerts: list[UseOrLoseAlert] = []
    seen: set[tuple[str, str, str]] = set()
    mode = analysis_cfg.get("scoring_mode")
    if mode is None:
        mode = "legacy" if analysis_cfg.get("use_multi_dim_scoring", True) is False else "pace"
    multi_dim = mode == "multi_dim"
    min_value_usd = _config_float(analysis_cfg, "min_value_at_risk_usd", 0.50)
    min_value_fraction = _config_float(analysis_cfg, "min_value_fraction", 0.05)
    waking = _config_float(analysis_cfg, "waking_hours_per_day", _DEFAULT_WAKING_HOURS)
    if waking <= 0.0:
        waking = float(_DEFAULT_WAKING_HOURS)

    retention = _config_positive_int(analysis_cfg, "snapshot_retention_days", 90)
    history_cfg: dict[str, Any] = dict(analysis_cfg)
    history_cfg["snapshot_retention_days"] = retention

    learned_flex: dict[str, float] = {}
    learned_burn_rates: dict[str, tuple[float, int]] = {}
    if should_learn_from_history(history_cfg):
        learned_flex = compute_learned_flexibility(current=snapshot, retention_days=retention)
        if mode == "pace":
            learned_burn_rates = compute_learned_burn_rates(current=snapshot, retention_days=retention)

    raw_priorities = analysis_cfg.get("provider_priority")
    priorities = raw_priorities if isinstance(raw_priorities, (list, tuple)) else []

    for account in snapshot.accounts:
        if account.error and not account.windows:
            continue
        if account.billing_kind == BillingKind.PAYG_API:
            continue
        safe_provider = _safe_str(account.provider)
        account_name = account.account if isinstance(account.account, str) else None
        reported_plan = account.plan if isinstance(account.plan, str) else None
        if account.billing_kind == BillingKind.PREPAID_BALANCE:
            # Purchased API tokens / prepaid credits (Deepseek, OpenRouter, …)
            # do not expire on a subscription cycle — never attach burn urgency.
            # Large idle balances may still appear as inventory INFO (kind=prepaid).
            balance_usd = _finite_float(account.balance_usd)
            if balance_usd is not None and balance_usd >= 10:
                alerts.append(
                    UseOrLoseAlert(
                        urgency=Urgency.INFO,
                        provider=safe_provider,
                        account=account_name,
                        window_label=f"↓ ${balance_usd:.2f}",
                        remaining_percent=0.0,
                        days_until_reset=None,
                        plan=reported_plan,
                        message=(
                            f"{safe_provider}: ↓ ${balance_usd:.2f} prepaid "
                            "balance (usually does not expire — spend when useful, "
                            "not urgent like subscription windows)."
                        ),
                        source=account.source,
                        score=0.0,
                        kind="prepaid",
                    )
                )
            continue

        plan_meta = _plan_meta(safe_provider, plans, account_name, reported_plan=reported_plan)
        monthly_price = _finite_float(plan_meta.get("monthly_price"))
        provider_key = provider_config_key(safe_provider)

        try:
            priority_weight = len(priorities) - priorities.index(provider_key)
        except ValueError:
            priority_weight = 0

        # Shared-allotment (pace mode): score only the longest-duration window per
        # *independent* pool; shorter siblings (e.g. Claude 5h under weekly) are
        # suppressed children. Hard-separated families (Antigravity Gemini vs
        # Claude/GPT) are different pools and each get their own governing window.
        shared_allotment = mode == "pace" and _shared_allotment_enabled(provider_key, analysis_cfg)
        # Windows that may produce an alert under shared allotment (governings).
        scorable_ids: set[int] = set()
        # Governing window id → suppressed children of that same pool.
        children_by_gov_id: dict[int, list[QuotaWindow]] = {}
        scoring_windows = [
            _normalize_window(window)
            for window in account.windows
            if window.window_id != COPILOT_COMPLETIONS_WINDOW_ID and _finite_float(window.remaining()) is not None
        ]
        if shared_allotment:
            any_governing = False
            for pool in partition_independent_pools(scoring_windows, provider=safe_provider):
                governing_window, child_windows = governing_partition(pool)
                if governing_window is None:
                    # No usable remaining() in this pool — score its windows
                    # independently if we later fall through (leave them scorable).
                    for window in pool:
                        scorable_ids.add(id(window))
                        children_by_gov_id[id(window)] = []
                    continue
                any_governing = True
                scorable_ids.add(id(governing_window))
                children_by_gov_id[id(governing_window)] = child_windows
            if not any_governing and not scorable_ids:
                shared_allotment = False

        for window in scoring_windows:
            if claude_model_scope(window.label) is not None:
                continue  # model caps cannot be burned as additional account quota
            if cursor_breakdown_window(window, provider=safe_provider):
                continue  # Cursor Auto / 3rd-party are breakdown rows, not scored pools
            if is_cursor_on_demand_window(window, provider=safe_provider):
                continue  # dollar overage wallet, not a percent-left pool
            if mode == "legacy" and _is_short_window(window):
                continue

            remaining = _finite_float(window.remaining())
            if remaining is None:
                continue
            days = _safe_days_until(window.resets_at, now)

            # Deadlines in the past are not actionable
            if days is not None and days <= 0:
                continue

            key = (
                safe_provider.lower(),
                (account_name or "").lower(),
                f"{window.label.lower()}|{window.resets_at.isoformat() if window.resets_at else ''}",
            )
            if key in seen:
                continue
            seen.add(key)

            window_value_mult = window_value_multiplier(plan_meta, window.window_minutes)

            flex_profile = _compute_flexibility_profile(
                window=window,
                provider=safe_provider,
                config=analysis_cfg,
                monthly_price=monthly_price,
                value_multiplier=window_value_mult,
                now=now,
                learned=learned_flex if learned_flex else None,
            )

            if mode == "pace":
                if shared_allotment and id(window) not in scorable_ids:
                    continue  # child of a shared allotment — never its own alert

                raw_pace_cfg = analysis_cfg.get("pace")
                pace_cfg: Mapping[str, Any] = raw_pace_cfg if isinstance(raw_pace_cfg, Mapping) else {}
                learned_rate: float | None = None
                learned_n = 0
                if learned_burn_rates:
                    rate_key = window_series_key(
                        safe_provider,
                        window.label,
                        window.window_minutes,
                        window.window_id,
                    )
                    if rate_key in learned_burn_rates:
                        entry = learned_burn_rates[rate_key]
                        if isinstance(entry, (tuple, list)) and len(entry) == 2:
                            learned_rate = _finite_float(entry[0])
                            learned_n = _positive_int(entry[1]) or 0
                            if learned_rate is None:
                                learned_n = 0
                try:
                    pace = compute_pace(
                        window,
                        now=now,
                        learned_rate_per_day=learned_rate,
                        learned_sample_count=learned_n,
                    )
                except (OverflowError, ValueError, OSError, TypeError):
                    pace = None
                if pace is None:
                    # Governing window unusable: promote this pool's children so
                    # later iterations can score them independently.
                    if shared_allotment and id(window) in scorable_ids:
                        for child in children_by_gov_id.get(id(window), []):
                            scorable_ids.add(id(child))
                            children_by_gov_id[id(child)] = []
                        scorable_ids.discard(id(window))
                    continue
                if shared_allotment and id(window) in children_by_gov_id:
                    pace.governing = True
                pace.has_overage = _account_has_overage(account, provider_key, analysis_cfg)
                waste_alert_fraction = _config_float(pace_cfg, "waste_alert_fraction", 0.30)
                if waste_alert_fraction < 0.0:
                    waste_alert_fraction = 0.30
                min_elapsed_fraction = _config_float(pace_cfg, "min_elapsed_fraction", 0.15)
                if min_elapsed_fraction < 0.0:
                    min_elapsed_fraction = 0.15
                conserve_min_lead_hours = _config_float(pace_cfg, "conserve_min_lead_hours", 4.0)
                if conserve_min_lead_hours < 0.0:
                    conserve_min_lead_hours = 4.0
                pressure = _finite_float(reset_pressure(days)) or 0.0
                refill_usd = 0.0
                win_mins = _positive_int(window.window_minutes)
                if monthly_price is not None and monthly_price > 0.0 and win_mins is not None:
                    refill_usd = _compute_value_at_risk(
                        remaining=100.0,
                        window_minutes=win_mins,
                        monthly_price=monthly_price,
                        waking_hours_per_day=waking,
                        value_multiplier=window_value_mult,
                    )
                waste_frac = _finite_float(pace.projected_waste_fraction)
                if waste_frac is not None:
                    waste_usd = _finite_float(waste_frac * refill_usd)
                    pace.projected_waste_usd = _zero_norm(round(waste_usd, 2)) if waste_usd is not None else 0.0
                burn_threshold = waste_alert_fraction
                waste_usd_val = _finite_float(pace.projected_waste_usd)
                if (
                    pressure > 0.0
                    and remaining >= 5.0
                    and waste_usd_val is not None
                    and waste_usd_val > 0.0
                    and waste_usd_val >= min_value_usd
                ):
                    # A material unused balance can merit a burn recommendation
                    # late in the cycle even below the usual 30% waste threshold.
                    denom = _finite_float(1.0 + 12.0 * pressure)
                    adjusted = _finite_float(burn_threshold / denom) if denom is not None and denom > 0.0 else None
                    if adjusted is not None:
                        burn_threshold = adjusted
                try:
                    verdict = classify_pace(
                        pace,
                        resets_at=window.resets_at,
                        waste_alert_fraction=burn_threshold,
                        min_elapsed_fraction=min_elapsed_fraction,
                        conserve_min_lead_hours=conserve_min_lead_hours,
                        has_learned_rate=learned_n > 0,
                    )
                except (OverflowError, ValueError, OSError, TypeError):
                    verdict = "unknown"
                is_short = days is not None and days <= 1.0
                is_prioritized = priority_weight > 0
                if (
                    verdict == "on_pace"
                    and (is_short or is_prioritized)
                    and waste_frac is not None
                    and waste_frac >= waste_alert_fraction
                ):
                    verdict = "burn"

                if verdict in ("on_pace", "unknown"):
                    continue
                if days is not None and days > max_days and verdict != "conserve":
                    continue

                if verdict == "burn":
                    is_short = days is not None and days <= 1.0
                    is_prioritized = priority_weight > 0
                    if not (is_short or is_prioritized) and waste_usd_val is not None and waste_usd_val < min_value_usd:
                        plan_price = monthly_price if monthly_price is not None else 0.0
                        if plan_price <= 0.0:
                            continue
                        waste_ratio = _finite_float(waste_usd_val / plan_price)
                        if waste_ratio is None or waste_ratio < min_value_fraction:
                            continue

                    base_score = 30.0 + 70.0 * (waste_frac or 0.0)

                    time_bonus = 0.0
                    if days is not None:
                        if days <= 0.25:  # <= 6 hours
                            time_bonus = 40.0
                        elif days <= 1.0:
                            time_bonus = 25.0
                        elif days <= 3.0:
                            time_bonus = 10.0
                        elif days <= 7.0:
                            time_bonus = 0.0

                    flex_bonus = 0.0
                    if flex_profile is not None:
                        prof_flex = _finite_float(flex_profile.consumption_flexibility)
                        if prof_flex is not None:
                            flex_bonus = 15.0 * (1.0 - max(0.0, min(1.0, prof_flex)))

                    raw_score = _finite_float(min(100.0, base_score + flex_bonus) + time_bonus + priority_weight * 5.0)
                    score = _zero_norm(raw_score) if raw_score is not None else 0.0

                    if score >= 90:
                        urgency = Urgency.CRITICAL
                    elif score >= 75:
                        urgency = Urgency.HIGH
                    elif score >= 50:
                        urgency = Urgency.MEDIUM
                    else:
                        urgency = Urgency.LOW
                    kind = "burn"
                else:  # conserve
                    t_left = days if days is not None else 0.0
                    exhaust_utc = _try_as_utc(pace.projected_exhaust_at)
                    t_ex = t_left
                    if exhaust_utc is not None:
                        ex_days = _safe_days_until(exhaust_utc, now)
                        if ex_days is not None:
                            t_ex = ex_days
                    if t_left > 0.0:
                        lead_ratio = _finite_float((t_left - t_ex) / t_left)
                        clamped_ratio = 0.0 if lead_ratio is None else max(0.0, min(1.0, lead_ratio))
                        score = _zero_norm(60.0 + 40.0 * clamped_ratio)
                    else:
                        score = 60.0
                    urgency = Urgency.HIGH if (t_left - t_ex) >= 1.0 else Urgency.MEDIUM
                    kind = "conserve"

                suppressed = (
                    children_by_gov_id.get(id(window))
                    if shared_allotment and id(window) in children_by_gov_id
                    else None
                )
                if suppressed is not None and not suppressed:
                    suppressed = None
                message = _pace_message(
                    account=account,
                    window=window,
                    verdict=verdict,
                    pace=pace,
                    days=days,
                    deadline_is_estimated=not window.reset_time_is_precise(),
                    suppressed_children=suppressed,
                )
                alerts.append(
                    UseOrLoseAlert(
                        urgency=urgency,
                        provider=safe_provider,
                        account=account_name,
                        window_label=window.label,
                        remaining_percent=remaining,
                        days_until_reset=days,
                        plan=reported_plan or plan_meta.get("name"),
                        message=message,
                        source=account.source,
                        score=score,
                        flexibility_profile=flex_profile,
                        window_minutes=window.window_minutes,
                        kind=kind,
                        pace=pace,
                        deadline_is_estimated=not window.reset_time_is_precise(),
                        priority_weight=priority_weight,
                    )
                )
                continue

            if multi_dim:
                if flex_profile is None:
                    continue

                if days is not None and days > max_days:
                    continue
                # min_remaining is intentionally NOT applied on the multi_dim path —
                # it's a frozen back-compat mode (see module docstring); pace/conserve
                # logic for low-remaining windows lives in the separate "pace" mode,
                # not here. Legacy branch below still gates on min_remaining.

                urgency, score = _score_multi_dimension(
                    profile=flex_profile,
                    remaining=remaining,
                    days=days,
                    config=cfg_root,
                    monthly_price=monthly_price,
                )
                if urgency != Urgency.NONE:
                    # Give short-window bonus to legacy/v1 modes too
                    time_bonus = 0.0
                    if days is not None:
                        if days <= 0.25:
                            time_bonus = 40.0
                        elif days <= 1.0:
                            time_bonus = 25.0
                        elif days <= 3.0:
                            time_bonus = 10.0
                    raw_score = _finite_float(score + time_bonus + priority_weight * 5.0)
                    score = _zero_norm(raw_score) if raw_score is not None else 0.0

                value_usd = _finite_float(flex_profile.value_at_risk_usd)
                plan_price = monthly_price if monthly_price is not None else 0.0

                if urgency in (Urgency.NONE,):
                    continue
                if value_usd is not None:
                    if value_usd < min_value_usd:
                        if plan_price > 0.0:
                            frac = _finite_float(value_usd / plan_price)
                            if frac is None or frac < min_value_fraction:
                                continue
                        else:
                            continue
                    elif plan_price > 0.0:
                        frac = _finite_float(value_usd / plan_price)
                        if (frac is None or frac < min_value_fraction) and urgency in (Urgency.INFO, Urgency.LOW):
                            continue
                if urgency == Urgency.INFO and value_usd is not None and value_usd < min_value_usd:
                    continue
            else:
                if days is None:
                    continue
                if remaining < min_remaining:
                    continue
                if days > max_days:
                    continue

                urgency, score = _score(
                    remaining=remaining,
                    days=days,
                    urgent_remaining=urgent_remaining,
                    urgent_days=urgent_days,
                    min_remaining=min_remaining,
                    label=window.label,
                    max_days=max_days,
                )
                if urgency != Urgency.NONE:
                    # Give short-window bonus to legacy/v1 modes too
                    time_bonus = 0.0
                    if days is not None:
                        if days <= 0.25:
                            time_bonus = 40.0
                        elif days <= 1.0:
                            time_bonus = 25.0
                        elif days <= 3.0:
                            time_bonus = 10.0
                    raw_score = _finite_float(score + time_bonus + priority_weight * 5.0)
                    score = _zero_norm(raw_score) if raw_score is not None else 0.0
                if urgency == Urgency.NONE:
                    continue

            message = _message(
                account=account,
                window_label=window.label,
                remaining=remaining,
                days=days,
                deadline_is_estimated=not window.reset_time_is_precise(),
                plan_notes=plan_meta.get("notes"),
            )

            alerts.append(
                UseOrLoseAlert(
                    urgency=urgency,
                    provider=safe_provider,
                    account=account_name,
                    window_label=window.label,
                    remaining_percent=remaining,
                    days_until_reset=days,
                    plan=reported_plan or plan_meta.get("name"),
                    message=message,
                    source=account.source,
                    score=score,
                    flexibility_profile=flex_profile,
                    window_minutes=window.window_minutes,
                    deadline_is_estimated=not window.reset_time_is_precise(),
                )
            )
    alerts.sort(
        key=lambda a: (
            -(_finite_float(a.score) or 0.0),
            d if (d := _finite_float(a.days_until_reset)) is not None else 99.0,
            _safe_str(a.provider).casefold(),
            _safe_str(a.window_label).casefold(),
        )
    )

    if should_learn_from_history(history_cfg):
        # History summaries are computed independently from the live pace pass.
        # Apply the same shared-allotment child suppression here so an old
        # "5-hour 100% left" average cannot contradict an exhausted governing
        # weekly/monthly window in the current snapshot.
        shared_child_keys = _shared_allotment_child_keys(snapshot, analysis_cfg)
        # Chronic-waste stats are averaged across past cycles and carry no reset
        # time or account of their own — but the matching *live* window in this
        # snapshot usually has both, so borrow that identity instead of
        # reporting "time unknown" under a second name for the same vendor.
        live_windows = live_window_index(snapshot)
        for wasted in chronic_waste_summary(current=snapshot, retention_days=retention):
            if not isinstance(wasted, Mapping):
                continue
            series_key = _chronic_series_key(wasted)
            raw_account = wasted.get("account")
            acct_name = raw_account if isinstance(raw_account, str) else None
            if (series_key, account_key(acct_name)) in shared_child_keys:
                continue
            provider = canonical_provider(_safe_str(wasted.get("provider")))
            label = _safe_str(wasted.get("label"))
            avg_remaining = _finite_float(wasted.get("avg_remaining_pct"))
            if avg_remaining is None:
                continue
            samples = wasted.get("sample_count")
            live_entry_raw = resolve_live_window(live_windows, series_key, acct_name)
            live_entry: Mapping[str, Any] = live_entry_raw if isinstance(live_entry_raw, Mapping) else {}
            live_rem = _finite_float(live_entry.get("remaining_percent"))
            if live_rem is not None and live_rem <= _EXHAUSTED_REMAINING_PERCENT:
                continue  # Depleted pools natively use the empty tag; history alerts would improperly mask it.
            if not live_entry and _series_exhausted(live_windows.get(series_key)):
                # The account on the history record matched no live row, but
                # every live window of this exact pool and duration is spent:
                # a "consistently underused" line would contradict that.
                continue
            live_resets_at = live_entry.get("resets_at")
            hist_now = _try_as_utc(utcnow()) or now
            days = _safe_days_until(live_resets_at, hist_now)
            alerts.append(
                UseOrLoseAlert(
                    urgency=Urgency.INFO,
                    provider=provider,
                    account=acct_name,
                    window_label=label,
                    remaining_percent=avg_remaining,
                    days_until_reset=days,
                    plan=None,
                    message=(
                        f"{provider_display_name(provider)} {label}: {avg_remaining:.0f}% left on average "
                        f"(over {samples} snapshots). Throttled window — consistently underused."
                    ),
                    source="history",
                    score=4.0,
                )
            )

    _mark_operator_gate(alerts, snapshot)
    return alerts


def _mark_operator_gate(alerts: list[UseOrLoseAlert], snapshot: Snapshot) -> None:
    """Flag alerts on operator-gated accounts and end their message with the notice.

    One pass over the finished list instead of at each construction site, so a
    new alert kind cannot forget it. An alert with no account (history) matches
    any gated account of its provider.
    """
    gated = {
        (
            canonical_provider(_safe_str(account.provider)),
            account_key(account.account if isinstance(account.account, str) else None),
        )
        for account in snapshot.accounts
        if account.requires_operator_approval
    }
    if not gated:
        return
    gated_providers = {provider for provider, _account in gated}
    for alert in alerts:
        provider = canonical_provider(_safe_str(alert.provider))
        alert_account = alert.account if isinstance(alert.account, str) else None
        if (provider, account_key(alert_account)) not in gated and not (
            alert.account is None and provider in gated_providers
        ):
            continue
        alert.requires_operator_approval = True
        msg = _safe_str(alert.message)
        if OPERATOR_APPROVAL_NOTICE not in msg:
            alert.message = f"{msg} — {OPERATOR_APPROVAL_NOTICE}"


def _series_exhausted(entries: Sequence[Any] | None) -> bool:
    """True when the series is live and every account's window is spent."""
    if not entries:
        return False
    for e in entries:
        if not isinstance(e, Mapping):
            return False
        rem = _finite_float(e.get("remaining_percent"))
        if rem is None or rem > _EXHAUSTED_REMAINING_PERCENT:
            return False
    return True


def _chronic_series_key(wasted: Mapping[str, Any] | None) -> str:
    """Series key for one chronic-waste record.

    Falls back to deriving the key from provider + label when the record does
    not carry one: chronic_waste_summary only tracks short windows, so the
    duration bucket is known even without the field. Suppression must not
    quietly no-op just because a record came from an older shape.
    """
    if not isinstance(wasted, Mapping):
        return window_series_key("", "", WINDOW_5H_MAX_MINUTES)
    raw_key = wasted.get("window_key")
    key = raw_key if isinstance(raw_key, str) else ""
    if key:
        return key
    return window_series_key(
        _safe_str(wasted.get("provider")),
        _safe_str(wasted.get("label")),
        WINDOW_5H_MAX_MINUTES,
    )


def _shared_allotment_child_keys(
    snapshot: Snapshot,
    analysis_cfg: Mapping[str, Any] | None,
) -> set[tuple[str, str]]:
    """Return current shared-pool children as ``(series key, account)`` pairs.

    Keyed by series rather than by label: history records are written by
    whichever collector was primary at the time, and two collectors label the
    same window differently, so a label comparison silently fails to suppress.
    """
    single_account_providers = {
        provider
        for provider in {canonical_provider(_safe_str(a.provider)) for a in snapshot.accounts}
        if len(
            {
                account_key(a.account if isinstance(a.account, str) else None)
                for a in snapshot.accounts
                if canonical_provider(_safe_str(a.provider)) == provider
            }
        )
        == 1
    }
    keys: set[tuple[str, str]] = set()
    for account in snapshot.accounts:
        safe_provider = _safe_str(account.provider)
        provider_key = provider_config_key(safe_provider)
        if not _shared_allotment_enabled(provider_key, analysis_cfg):
            continue
        acct_name = account.account if isinstance(account.account, str) else None
        norm_windows = [_normalize_window(w) for w in account.windows]
        for pool in partition_independent_pools(norm_windows, provider=safe_provider):
            governing, children = governing_partition(pool)
            if governing is None:
                continue
            for child in children:
                series = window_series_key(
                    safe_provider,
                    child.label,
                    child.window_minutes,
                    child.window_id,
                )
                keys.add((series, account_key(acct_name)))
                # A history record whose account could not be resolved still
                # belongs to this pool when the provider holds only one account.
                if canonical_provider(safe_provider) in single_account_providers:
                    keys.add((series, ""))
    return keys


def _is_short_window(window: QuotaWindow) -> bool:
    raw_mins = window.window_minutes
    if not isinstance(raw_mins, bool) and isinstance(raw_mins, (int, float)):
        mins = _finite_float(raw_mins)
        if mins is not None and mins <= WINDOW_5H_MAX_MINUTES:
            return True
    low = _safe_str(window.label).lower().strip()
    if low in SHORT_WINDOW_LABELS:
        return True
    if "5-hour" in low or "5 hour" in low or "5h" in low or "daily" in low:
        return True
    return False


def _looks_monthly(label: str) -> bool:
    low = _safe_str(label).lower()
    return "month" in low or "billing" in low


def _to_plain_dict(mapping: Mapping[str, Any], *, depth: int = 2) -> dict[str, Any]:
    if depth <= 0:
        return dict(mapping)
    return {k: _to_plain_dict(v, depth=depth - 1) if isinstance(v, Mapping) else v for k, v in mapping.items()}


def _plan_meta(
    provider: str,
    plans: Mapping[str, Any] | None,
    account: str | None = None,
    *,
    reported_plan: str | None = None,
) -> dict[str, Any]:
    """Plan metadata for a provider, with ``monthly_price`` resolved for one account.

    ``plan_monthly_price`` owns the resolution order: a per-account
    ``[plans.<provider>."<account>"]`` price beats the provider-level one.  When
    it resolves nothing positive the provider meta passes through untouched, so
    an unpriced provider stays unpriced (no dollar figure) and a configured 0
    keeps meaning "free plan, $0 at risk".
    """
    if not isinstance(plans, Mapping):
        return {}
    safe_provider = _safe_str(provider)
    # Canonical collector key → plans / config key (e.g. antigravity → gemini).
    lookup = provider_config_key(safe_provider)
    meta = plans.get(lookup) or plans.get(safe_provider) or {}
    if not isinstance(meta, Mapping):
        return {}
    plans_for_price: dict[str, Any]
    if (
        isinstance(plans, dict)
        and isinstance(meta, dict)
        and not any(isinstance(v, Mapping) and not isinstance(v, dict) for v in meta.values())
    ):
        plans_for_price = plans
    else:
        plans_for_price = _to_plain_dict(plans, depth=3)
    acct_arg = account if isinstance(account, str) else None
    reported_arg = reported_plan if isinstance(reported_plan, str) else None
    try:
        price = _finite_float(plan_monthly_price(plans_for_price, safe_provider, acct_arg, reported_plan=reported_arg))
    except (OverflowError, ValueError, TypeError):
        price = None
    return dict(meta) if price is None else {**meta, "monthly_price": price}


def _score(
    *,
    remaining: float,
    days: float | None,
    urgent_remaining: float,
    urgent_days: float,
    min_remaining: float,
    label: str,
    max_days: float,
) -> tuple[Urgency, float]:
    rem = _finite_float(remaining)
    if rem is None:
        return Urgency.NONE, 0.0
    d = _finite_float(days)
    urg_rem = _finite_float(urgent_remaining)
    urg_days = _finite_float(urgent_days)
    min_rem = _finite_float(min_remaining)
    max_d = _finite_float(max_days)
    safe_label = _safe_str(label)

    # Base score from remaining fraction that would be wasted
    score = rem

    # Time pressure
    if d is not None:
        if d <= 1:
            score += 40
        elif d <= 3:
            score += 30
        elif d <= 7:
            score += 20
        elif d <= 14:
            score += 10
        else:
            score += 2
    else:
        score += 5  # unknown reset — still interesting if high remaining

    # Longer-lived quotas are generally more important than short refill windows.
    low_label = safe_label.lower()
    if _looks_monthly(safe_label):
        score += 15
    elif "week" in low_label or "7" in low_label:
        score += 8

    if urg_rem is not None and urg_days is not None and rem >= urg_rem and d is not None and d <= urg_days:
        urgency = Urgency.CRITICAL if d <= 3 or rem >= 90 else Urgency.HIGH
    elif min_rem is not None and max_d is not None and rem >= min_rem and d is not None and d <= max_d:
        urgency = Urgency.MEDIUM if rem >= 50 else Urgency.LOW
    else:
        urgency = Urgency.NONE

    fin_score = _finite_float(score)
    if fin_score is None:
        return Urgency.NONE, 0.0
    return urgency, _zero_norm(fin_score)


def _redistribute_weights(flexibility: float) -> tuple[float, float, float]:
    base_value = 0.35
    base_flex = 0.30
    base_deadline = 0.35

    raw_flex = _finite_float(flexibility)
    flex = 0.5 if raw_flex is None else max(0.0, min(1.0, raw_flex))

    redistributed = base_flex * flex
    w_flex = _zero_norm(base_flex - redistributed)
    w_value = _zero_norm(base_value + redistributed * 0.50)
    w_deadline = _zero_norm(base_deadline + redistributed * 0.50)

    return (w_value, w_flex, w_deadline)


def _score_multi_dimension(
    *,
    profile: FlexibilityProfile,
    remaining: float,
    days: float | None,
    config: Mapping[str, Any] | None = None,
    monthly_price: float | None = None,
) -> tuple[Urgency, float]:
    rem = _finite_float(remaining)
    if rem is None or rem < 1.0:
        return Urgency.NONE, 0.0

    d = _finite_float(days)

    # Normalize value urgency against this window's own plan price — never the
    # most expensive plan in the whole config (that diluted cheaper plans).
    price = _finite_float(monthly_price)
    plan_price_for_norm = price if (price is not None and price != 0.0) else 20.0

    raw_flex = _finite_float(profile.consumption_flexibility)
    flex = 0.5 if raw_flex is None else max(0.0, min(1.0, raw_flex))

    # --- value_urgency (0-100) ---
    value_urgency = 0.0
    val_at_risk = _finite_float(profile.value_at_risk_usd)
    if val_at_risk is not None and plan_price_for_norm > 0.0:
        raw_value_urg = _finite_float((val_at_risk / plan_price_for_norm) * 100.0)
        if raw_value_urg is not None:
            value_urgency = _zero_norm(max(0.0, min(100.0, raw_value_urg)))

    # --- flexibility_urgency (0-100) ---
    flexibility_urgency = 0.0
    if flex >= 0.9:
        flexibility_urgency = 0.0
    elif flex >= 0.4:
        flexibility_urgency = _zero_norm(30.0 * (1.0 - flex) + 10.0)
    else:
        earliest_utc = _try_as_utc(profile.earliest_start_calendar)
        if earliest_utc is not None:
            now_utc = _try_as_utc(utcnow())
            remaining_sec: float | None = None
            if now_utc is not None:
                try:
                    remaining_sec = _finite_float((earliest_utc - now_utc).total_seconds())
                except (OverflowError, ValueError, OSError):
                    remaining_sec = None
            total_sec = 3600.0
            if d is not None and d > 0.0:
                cand_total = _finite_float(d * 86400.0)
                if cand_total is not None and cand_total > 0.0:
                    total_sec = cand_total
            if remaining_sec is None:
                flexibility_urgency = 30.0 if flex < 0.1 else 15.0
            elif remaining_sec <= 0.0:
                flexibility_urgency = 100.0
            else:
                raw_ratio = _finite_float(remaining_sec / total_sec)
                ratio = 0.0 if raw_ratio is None else max(0.0, min(1.0, raw_ratio))
                flexibility_urgency = _zero_norm(60.0 + 40.0 * (1.0 - ratio))
        elif flex < 0.1:
            flexibility_urgency = 30.0
        else:
            flexibility_urgency = 15.0

    # --- deadline_urgency (0-100) ---
    deadline_urgency = 0.0
    if d is not None:
        if d <= 0.5:
            raw = 100.0
        elif d <= 1:
            raw = 80.0
        elif d <= 3:
            raw = 60.0
        elif d <= 7:
            raw = 40.0
        elif d <= 14:
            raw = 20.0
        else:
            raw = 5.0
        deadline_urgency = _zero_norm(max(0.0, min(100.0, raw * (0.5 + flex * 0.5))))

    # --- composite ---
    w_value, w_flex, w_deadline = _redistribute_weights(flex)
    raw_score = _finite_float(
        (w_value * value_urgency + w_flex * flexibility_urgency + w_deadline * deadline_urgency) * 1.5
    )
    if raw_score is None:
        return Urgency.NONE, 0.0
    score = _zero_norm(raw_score)

    if score >= 100:
        urgency = Urgency.CRITICAL
    elif score >= 75:
        urgency = Urgency.HIGH
    elif score >= 60:
        urgency = Urgency.MEDIUM
    elif score >= 30:
        urgency = Urgency.LOW
    elif score >= 10:
        urgency = Urgency.INFO
    else:
        urgency = Urgency.NONE

    return urgency, score


def _shared_allotment_enabled(provider_key: str, analysis_cfg: Mapping[str, Any] | None) -> bool:
    if not isinstance(analysis_cfg, Mapping):
        return False
    overrides = analysis_cfg.get("provider_overrides")
    if not isinstance(overrides, Mapping):
        return False
    prov = overrides.get(provider_key)
    if not isinstance(prov, Mapping):
        return False
    return bool(prov.get("shared_allotment"))


def _account_has_overage(account: AccountUsage, provider_key: str, analysis_cfg: Mapping[str, Any] | None) -> bool:
    """True when overage/extra-usage is real (``usage_credits``) or config-confirmed.

    Some providers (e.g. OpenCode Go's Zen-balance fallback) have no
    collectible signal at all — confirmed undetectable programmatically, see
    docs/quota-algorithm-audit-2026-08-01.md Phase 3. For those, a manually
    set ``provider_overrides.<provider>.overage_state: "enabled"`` is the only
    way to know; default/"unknown"/"disabled" never assert overage, to avoid
    understating real lockout risk on a guess.
    """
    if account.usage_credits is not None:
        return True
    if not isinstance(analysis_cfg, Mapping):
        return False
    overrides = analysis_cfg.get("provider_overrides")
    if not isinstance(overrides, Mapping):
        return False
    prov = overrides.get(provider_key)
    if not isinstance(prov, Mapping):
        return False
    return prov.get("overage_state") == "enabled"


def _pace_message(
    *,
    account: AccountUsage,
    window: QuotaWindow,
    verdict: str,
    pace: Any,
    days: float | None,
    deadline_is_estimated: bool,
    suppressed_children: list[QuotaWindow] | None = None,
) -> str:
    who = account.account if isinstance(account.account, str) and account.account else "default"
    safe_provider = _safe_str(account.provider)
    safe_label = _safe_str(window.label)
    when = _human_when(days, estimated=deadline_is_estimated)
    remaining = _finite_float(window.remaining())
    rem_s = f"{remaining:.0f}%" if remaining is not None else "some"
    # Already-spent governing windows (e.g. OpenCode Go monthly at 0%) still
    # suppress shorter siblings that may show 100% open — say so clearly.
    depleted = remaining is not None and remaining <= _EXHAUSTED_REMAINING_PERCENT
    child_note = ""
    model_children = [c for c in suppressed_children or [] if claude_model_scope(_safe_str(c.label)) is not None]
    non_model_children = [c for c in suppressed_children or [] if claude_model_scope(_safe_str(c.label)) is None]
    if non_model_children:
        labels = ", ".join(_safe_str(c.label) for c in non_model_children)
        if verdict == "conserve" and depleted:
            child_note = (
                f" Shorter windows ({labels}) may still show open capacity but draw this same exhausted budget."
            )
        elif verdict == "conserve":
            child_note = (
                f" Avoid burning {labels} sessions — they draw the same budget you're already close to exhausting."
            )
        else:
            child_note = f" (this also covers your {labels} — no need to burn it separately)"
    for child in model_children:
        model = claude_model_scope(_safe_str(child.label))
        if _finite_float(child.remaining()) == 0.0:
            child_note += f" {model} cap exhausted; remaining shared quota is for other models."
    overage_note = (
        " Overage/extra-usage is available on this account — real risk is unplanned $ spend, not lockout."
        if getattr(pace, "has_overage", False)
        else ""
    )
    if verdict == "conserve" and depleted:
        status = "exhausted" if remaining is not None and remaining <= 0.0 else "nearly exhausted"
        return (
            f"{provider_display_name(safe_provider)} · {who} · {safe_label}: "
            f"{status} ({rem_s} left, resets {when})."
            f"{child_note}{overage_note}"
        )
    if verdict == "conserve":
        lead = _finite_float(getattr(pace, "exhaustion_lead_seconds", None))
        run_out = f"~{format_lead(lead)} before reset" if lead is not None and lead > 0.0 else "before reset"
        return (
            f"{provider_display_name(safe_provider)} · {who} · {safe_label}: "
            f"pace yourself — projected to run out {run_out} ({rem_s} left, resets {when})."
            f"{child_note}{overage_note}"
        )
    return (
        f"{provider_display_name(safe_provider)} · {who} · {safe_label}: "
        f"{rem_s} left may go unused if you stay at this pace (resets {when})."
        f"{child_note}"
    )


def _human_when(days: float | None, *, estimated: bool = False) -> str:
    d = _finite_float(days)
    if d is None:
        return "on an unknown schedule"
    if estimated:
        if 0 < d < 1:
            # A carried 5-hour reset is an estimate, but it is hours away, not "~1 day".
            return f"in ~{max(1, round(d * 24))}h"
        try:
            whole_days = max(1, int(d + 0.5))
        except (OverflowError, ValueError):
            return "on an unknown schedule"
        unit = "day" if whole_days == 1 else "days"
        return f"in ~{whole_days} {unit}"
    if d < 1:
        hours = _finite_float(d * 24)
        if hours is None:
            return "on an unknown schedule"
        if abs(hours) < 0.5:
            hours = 0.0
        return f"in {_zero_norm(hours):.0f}h"
    return f"in {d:.1f} days"


def _message(
    *,
    account: AccountUsage,
    window_label: str,
    remaining: float,
    days: float | None,
    deadline_is_estimated: bool,
    plan_notes: Any,
) -> str:
    who = account.account if isinstance(account.account, str) and account.account else "default"
    plan = account.plan if isinstance(account.plan, str) and account.plan else "subscription"
    safe_provider = _safe_str(account.provider)
    safe_label = _safe_str(window_label)
    rem = _finite_float(remaining)
    rem_s = f"{rem:.0f}%" if rem is not None else "some"
    d = _finite_float(days)
    time_part = f"resets {_human_when(d, estimated=deadline_is_estimated)}" if d is not None else "reset time unknown"
    note = f" {plan_notes}" if plan_notes else ""
    return (
        f"Use {provider_display_name(safe_provider)} ({who}, {plan}) soon: "
        f"{rem_s} of the {safe_label} remains and {time_part}."
        f"{note}"
    )
