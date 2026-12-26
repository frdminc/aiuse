"""Queue ordering: which alert the board puts last, and which one ``suggest`` names.

One ordering answers every "what do I use next?" question.  The board
(``report.py``) sorts its rows by :func:`_alert_queue_priority`, and
``suggest.pick_suggestion`` picks its winner by :func:`alert_sort_key`, which is
that same priority behind the same band, so the board's top row and the
suggestion cannot disagree.  This module owns the formula; ``report.py`` owns how
a priority is displayed (the 0-99 ``##`` score).
"""

from __future__ import annotations

import math
import numbers
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from typing import Any

from aiuse.analysis.pace import compute_pace, independent_pool_key, reset_pressure
from aiuse.analysis.use_or_lose import (
    _DEFAULT_WAKING_HOURS,
    _compute_value_at_risk,
    _plan_meta,
    window_value_multiplier,
)
from aiuse.config import DEFAULT_CONFIG, plan_monthly_price
from aiuse.models import (
    PaceProfile,
    QuotaWindow,
    Urgency,
    UseOrLoseAlert,
    effective_window_minutes,
    utcnow,
)

# Ladder display tags.  The numeric order is the visual order; each band has
# its own queue semantics so comparisons never pretend that an error, prepaid
# wallet, conserve warning, and burn recommendation share one numeric scale.
_BAND_ERROR = 0  # could not fetch usage
_BAND_EMPTY = 1  # totally depleted
_BAND_NA = 2  # non-expiring prepaid / payg — no use-or-lose urgency
_BAND_CONSERVE = 3  # pace yourself
_BAND_MID = 4  # on pace / advisory / low urgency
_BAND_USE = 5  # important to use soon


# Which band wins when several alerts describe one pool: attention-grabbing
# states outrank quiet ones, so a pool with an exhausted weekly and a healthy
# 5h still reads as exhausted.  Shared with ``report._build_matrix_rows``,
# which collapses a pool's alerts onto this one band, and with ``suggest``,
# which must not offer a burn a stronger sibling hides on the board.
_BAND_ATTENTION = {
    _BAND_ERROR: 5,
    _BAND_EMPTY: 4,
    _BAND_CONSERVE: 3,
    _BAND_USE: 2,
    _BAND_MID: 1,
    _BAND_NA: 0,
}

_NON_ITERABLE_TYPES = (str, bytes, bytearray, memoryview, Mapping)
_MASK_REQUIRED_ATTRS = (
    "urgency",
    "provider",
    "account",
    "window_label",
    "kind",
    "remaining_percent",
    "days_until_reset",
)


def _finite_float(value: object) -> float | None:
    if isinstance(value, bool) or not isinstance(value, numbers.Real):
        return None
    try:
        result = float(value)
    except (OverflowError, ValueError, TypeError):
        return None
    if not math.isfinite(result):
        return None
    return 0.0 if result == 0.0 else result


def _non_negative_finite(value: object) -> float:
    parsed = _finite_float(value)
    return parsed if parsed is not None and parsed > 0.0 else 0.0


def _as_utc(value: object) -> datetime | None:
    if not isinstance(value, datetime):
        return None
    try:
        if value.tzinfo is None or value.utcoffset() is None:
            return value.replace(tzinfo=timezone.utc)
        return value.astimezone(timezone.utc)
    except (OverflowError, ValueError):
        return None


def _safe_str(value: object) -> str:
    return value if isinstance(value, str) else ""


def _valid_window_minutes(value: object) -> int | None:
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        return None
    if _finite_float(value) is None:
        return None
    return value


def _is_alert_iterable(value: object) -> bool:
    return isinstance(value, Iterable) and not isinstance(value, _NON_ITERABLE_TYPES)


def _has_mask_attrs(value: object) -> bool:
    return all(hasattr(value, attr) for attr in _MASK_REQUIRED_ATTRS)


def _as_mapping(value: object) -> Mapping[str, Any] | None:
    return value if isinstance(value, Mapping) else None


_MAX_COPY_DEPTH = 32


def _copy_mapping(
    value: Mapping[str, Any],
    *,
    _seen: set[int] | None = None,
    _depth: int = 0,
) -> dict[str, Any]:
    if _depth >= _MAX_COPY_DEPTH:
        return {}
    obj_id = id(value)
    seen = set() if _seen is None else _seen
    if obj_id in seen:
        return {}
    seen.add(obj_id)
    try:
        copied: dict[str, Any] = {}
        for key, item in value.items():
            if isinstance(item, Mapping):
                copied[key] = _copy_mapping(item, _seen=seen, _depth=_depth + 1)
            else:
                copied[key] = item
        return copied
    finally:
        seen.remove(obj_id)


def _sanitize_plan_entry(
    entry: Mapping[str, Any],
    *,
    _seen: set[int] | None = None,
    _depth: int = 0,
) -> dict[str, Any]:
    if _depth >= _MAX_COPY_DEPTH:
        return {}
    obj_id = id(entry)
    seen = set() if _seen is None else _seen
    if obj_id in seen:
        return {}
    seen.add(obj_id)
    try:
        sanitized: dict[str, Any] = {}
        for key, value in entry.items():
            if key == "monthly_price":
                if not isinstance(value, bool) and isinstance(value, (int, float)):
                    parsed = _finite_float(value)
                    if parsed is not None:
                        sanitized[key] = parsed
            elif key == "value_multiplier":
                if isinstance(value, Mapping):
                    clean_mults: dict[Any, float] = {}
                    for bucket, raw_mult in value.items():
                        parsed_mult = _finite_float(raw_mult)
                        if parsed_mult is not None:
                            clean_mults[bucket] = parsed_mult
                    sanitized[key] = clean_mults
            elif key == "phases":
                if isinstance(value, list):
                    sanitized[key] = [
                        _sanitize_plan_entry(phase, _seen=seen, _depth=_depth + 1)
                        if isinstance(phase, Mapping)
                        else phase
                        for phase in value
                    ]
            elif isinstance(value, Mapping):
                sanitized[key] = _sanitize_plan_entry(value, _seen=seen, _depth=_depth + 1)
            else:
                sanitized[key] = value
        return sanitized
    finally:
        seen.remove(obj_id)


def _sanitize_plans(plans: object) -> dict[str, Any]:
    plans_map = _as_mapping(plans)
    if plans_map is None:
        return {}
    seen = {id(plans_map)}
    return {
        key: _sanitize_plan_entry(value, _seen=seen, _depth=1)
        for key, value in plans_map.items()
        if isinstance(value, Mapping)
    }


def _ladder_coverage_key(provider: str, account: str | None, pool_id: str = "") -> tuple[str, str, str]:
    """Provider + account + independent pool (Gemini vs Claude/GPT, etc.)."""
    return (_safe_str(provider).casefold(), _safe_str(account).casefold(), _safe_str(pool_id))


def _pool_id_for_label(label: str | None, provider: str | None = None) -> str:
    return independent_pool_key(_safe_str(label) or None, provider=_safe_str(provider) or None) or ""


def pool_masked(alert: UseOrLoseAlert, alerts: Iterable[UseOrLoseAlert]) -> bool:
    """Whether a stronger alert in ``alert``'s own pool hides it on the board.

    The board collapses each pool onto its most attention-grabbing alert (see
    :data:`_BAND_ATTENTION`); a burn sitting behind a conserve or empty sibling
    is not the board's advice, so ``pick_suggestion`` must not name it
    (aiuse-57n).  An account-level window state the board also weighs (its
    unalerted band) is not visible here, so this covers alert-versus-alert
    masking only.
    """
    if not _is_alert_iterable(alerts) or not _has_mask_attrs(alert):
        return False
    if alert.urgency == Urgency.NONE:
        return False
    key = _ladder_coverage_key(alert.provider, alert.account, _pool_id_for_label(alert.window_label, alert.provider))
    mine = _BAND_ATTENTION.get(alert_priority_band(alert), 0)
    for other in alerts:
        if other is alert or not _has_mask_attrs(other) or other.urgency == Urgency.NONE:
            continue
        other_key = _ladder_coverage_key(
            other.provider, other.account, _pool_id_for_label(other.window_label, other.provider)
        )
        if other_key == key and _BAND_ATTENTION.get(alert_priority_band(other), 0) > mine:
            return True
    return False


def alert_priority_band(alert: UseOrLoseAlert) -> int:
    """Return the display band used as the primary queue key."""
    # Prepaid API balances never expire — inventory only, never empty/use tags.
    if alert.kind == "prepaid":
        return _BAND_NA
    parsed_rem = _finite_float(alert.remaining_percent)
    rem = 0.0 if parsed_rem is None else parsed_rem
    # No capacity is always empty, regardless of an analysis urgency that may
    # be absent or stale. Prepaid was handled above because it is inventory.
    if rem <= 0.0:
        return _BAND_EMPTY
    if alert.urgency == Urgency.NONE:
        return _BAND_MID
    if alert.kind == "conserve" and rem <= 1.0:
        return _BAND_EMPTY
    if alert.kind == "conserve":
        return _BAND_CONSERVE
    if alert.urgency == Urgency.INFO:
        return _BAND_MID
    if alert.kind == "burn":
        if alert.urgency == Urgency.LOW:
            return _BAND_MID
        days = _finite_float(alert.days_until_reset)
        if alert.days_until_reset is not None and days is None:
            return _BAND_MID
        if days is not None and days > 7.0:
            return _BAND_MID
        return _BAND_USE
    return _BAND_MID


def alert_use_urgency(alert: UseOrLoseAlert) -> float:
    """Primary within-band priority; higher appears lower in the queue.

    For slow rows it is capacity dollars; mid/use use unused dollars per day at
    the built-in plan prices (the formula is in :class:`_Pricing`).  Kept as a
    scalar public helper for callers/tests.  Rendering uses the full
    :func:`_alert_queue_priority` tuple, so ties preserve the analyzer's
    recommendation order.
    """
    return _alert_queue_priority(alert)[0]


def _known_reset_priority(days_until_reset: float | None) -> tuple[float, float]:
    """Known refills sort below unknown ones; sooner refills sort lowest."""
    val = _finite_float(days_until_reset)
    if val is None:
        return (0.0, 0.0)
    neg = -val
    return (1.0, 0.0 if neg == 0.0 else neg)


def _conserve_use_readiness(alert: UseOrLoseAlert) -> float:
    """Higher means closer to safe use; severe early-lockout rows stay high.

    A conserve row is the one active band where the analysis score points in
    the opposite direction from "use next".  Prefer the actual gap between
    projected exhaustion and reset; fall back to the inverse alert score.
    """
    pace = alert.pace
    exhaust_at = _as_utc(pace.projected_exhaust_at) if pace is not None else None
    days = _finite_float(alert.days_until_reset)
    if exhaust_at is not None and days is not None:
        try:
            days_to_exhaust = (exhaust_at - utcnow()).total_seconds() / 86400.0
        except (OverflowError, ValueError):
            days_to_exhaust = math.nan
        if math.isfinite(days_to_exhaust):
            lockout_lead = max(0.0, days - days_to_exhaust)
            return _non_negative_finite(100.0 - lockout_lead * (100.0 / 7.0))
    score = _finite_float(alert.score)
    return _non_negative_finite(100.0 - (0.0 if score is None else score))


# Last-resort price for a provider with no configured monthly_price and no
# priced plan anywhere in the config.
_FALLBACK_PRICE_USD = 10.0
# A window under this share elapsed is too early to project: `classify_pace`
# refuses to call it burn or conserve (`analysis.pace.min_elapsed_fraction`),
# and ranking must not lean on a projection the analysis layer declines to act
# on.  Default mirrors that config key; `_Pricing.from_config` reads it live.
_DEFAULT_MIN_ELAPSED_FRACTION = 0.15
# A queue priority: the band's ordering key first, tie-breakers after it.
_Priority = tuple[float, ...]


def _plans_or_default(config_plans: Any) -> dict[str, Any]:
    if isinstance(config_plans, Mapping):
        return _copy_mapping(config_plans)
    default = DEFAULT_CONFIG.get("plans")
    return _copy_mapping(default) if isinstance(default, Mapping) else {}


def _lowest_plan_price(plans: Mapping[str, Any]) -> float:
    """Cheapest provider-level price configured; the unpriced-provider fallback."""
    plans_map = _as_mapping(plans)
    if plans_map is None:
        return _FALLBACK_PRICE_USD
    prices: list[float] = []
    for meta in plans_map.values():
        meta_map = _as_mapping(meta)
        price = _finite_float(meta_map.get("monthly_price")) if meta_map is not None else None
        if price is not None and price > 0.0:
            prices.append(price)
    return min(prices) if prices else _FALLBACK_PRICE_USD


def _gated_waste_fraction(pace: PaceProfile | None, min_elapsed_fraction: float) -> float | None:
    """A pace's projected waste share, or ``None`` when the window is too early to trust.

    ``classify_pace`` refuses to call a window under ``min_elapsed_fraction``
    elapsed burn or conserve (``analysis.pace.min_elapsed_fraction``); a row
    that carries no approving alert must not rank on the very projection the
    analyzer declined, so it falls back to capacity instead of a waste share.
    """
    if pace is None:
        return None
    min_elapsed = _finite_float(min_elapsed_fraction)
    threshold = _DEFAULT_MIN_ELAPSED_FRACTION if min_elapsed is None else min_elapsed
    elapsed = _finite_float(pace.elapsed_fraction)
    if pace.elapsed_fraction is not None and (elapsed is None or elapsed < threshold):
        return None
    return _finite_float(pace.projected_waste_fraction)


@dataclass(frozen=True)
class _Pricing:
    """What turns a window into dollars at risk: plan prices and waking hours.

    Built once per render.  ``plans`` falls back to the built-in defaults so the
    board still ranks by real prices when no config was passed.

    Every active band orders its rows by dollars.  Three figures, one window:

    * **capacity** -- what is still unspent in the window now:
      ``price / max(refills per waking month, 1) x remaining% x value_multiplier``
      (``analysis.use_or_lose._compute_value_at_risk``).  A 5-hour window is worth
      far less than a weekly one, and a percent of a $200 plan ten of a $20 plan's.
    * **cycle value** -- the same figure at 100% remaining: one full refill.
    * **waste** -- ``projected_waste_fraction x cycle value``: what the window's
      pace says will still be unspent when it resets.  A window too early to
      project (under ``min_elapsed_fraction`` elapsed, the analyzer's own gate)
      has no such figure and ranks by capacity, like a row with no pace at all.

    ``slow`` rows rank by capacity: they are on course to run dry, so what counts
    is how much they hold. ``mid`` and ``use`` rows rank by waste per day until
    reset, with a quadratic boost inside 18 hours, so an imminent reset with
    real waste outranks a big window with days left; a row whose pace
    cannot project a waste share (unclocked window, an alert that carries no pace)
    ranks by its capacity, the most it could lose.
    """

    plans: dict[str, Any]
    waking_hours: float
    fallback_price: float
    min_elapsed_fraction: float = _DEFAULT_MIN_ELAPSED_FRACTION

    @classmethod
    def from_config(cls, config: Mapping[str, Any] | None) -> _Pricing:
        cfg_map = _as_mapping(config)
        cfg: Mapping[str, Any] = cfg_map if cfg_map is not None else {}
        plans = _plans_or_default(cfg.get("plans"))
        analysis_map = _as_mapping(cfg.get("analysis"))
        analysis: Mapping[str, Any] = analysis_map if analysis_map is not None else {}
        raw_waking = _finite_float(analysis.get("waking_hours_per_day", _DEFAULT_WAKING_HOURS))
        waking = raw_waking if raw_waking is not None and 0.0 < raw_waking <= 24.0 else float(_DEFAULT_WAKING_HOURS)
        pace_map = _as_mapping(analysis.get("pace"))
        pace: Mapping[str, Any] = pace_map if pace_map is not None else {}
        raw_min_elapsed = _finite_float(pace.get("min_elapsed_fraction", _DEFAULT_MIN_ELAPSED_FRACTION))
        min_elapsed = (
            raw_min_elapsed
            if raw_min_elapsed is not None and 0.0 <= raw_min_elapsed <= 1.0
            else _DEFAULT_MIN_ELAPSED_FRACTION
        )
        return cls(
            plans=plans,
            waking_hours=waking,
            fallback_price=_lowest_plan_price(plans),
            min_elapsed_fraction=min_elapsed,
        )

    def capacity_usd(
        self,
        provider: str,
        account: str | None,
        remaining: float,
        window_minutes: int | None,
        label: str | None = None,
        *,
        reported_plan: str | None = None,
    ) -> float:
        """Dollars at risk in the unspent part of one window.

        The analyzer's own ``_compute_value_at_risk``, priced per account: the
        account's ``[plans.<provider>."<account>"]`` price, else the provider's,
        else the cheapest configured plan (conservative: an unpriced provider
        never outranks a priced one).  A window whose length neither the source
        nor its label states has no refill to price and is worth 0.0, the floor
        of its band, where the band's own tie-break orders it.
        """
        rem = _finite_float(remaining)
        if rem is None:
            return 0.0
        minutes = effective_window_minutes(_safe_str(label) or None, _valid_window_minutes(window_minutes))
        if not minutes or minutes <= 0:
            return 0.0
        safe_provider = _safe_str(provider)
        safe_plans = _sanitize_plans(self.plans)
        price = _finite_float(
            plan_monthly_price(safe_plans, safe_provider, _safe_str(account) or None, reported_plan=reported_plan)
        )
        if price is None:
            fallback = _finite_float(self.fallback_price)
            price = fallback if fallback is not None else _FALLBACK_PRICE_USD
        if price <= 0.0:
            return 0.0
        waking = _finite_float(self.waking_hours)
        waking_hours = waking if waking is not None and 0.0 < waking <= 24.0 else float(_DEFAULT_WAKING_HOURS)
        multiplier = _finite_float(window_value_multiplier(_plan_meta(safe_provider, safe_plans), minutes))
        if multiplier is None:
            multiplier = 1.0
        elif multiplier <= 0.0:
            return 0.0
        result = _compute_value_at_risk(
            remaining=max(0.0, min(100.0, rem)),
            window_minutes=minutes,
            monthly_price=price,
            waking_hours_per_day=waking_hours,
            value_multiplier=multiplier,
        )
        return _non_negative_finite(result)

    def at_risk_usd(
        self,
        provider: str,
        account: str | None,
        remaining: float,
        window_minutes: int | None,
        label: str | None,
        waste_fraction: float | None,
        days_until_reset: float | None = 1.0,
        *,
        reported_plan: str | None = None,
    ) -> float:
        """Projected unused dollars per day for a ``mid`` or ``use`` row.

        Divide by days to reset, floored at one day to bound urgency near
        expiry, and apply a bounded quadratic boost inside the last 18 hours.
        Unknown or expired deadlines use a conservative 30-day horizon.

        ``waste_fraction`` is the pace's ``projected_waste_fraction``: the share of
        the window that will still be unspent at its reset.  With one, the row is
        worth that share of a full refill (:meth:`capacity_usd` at 100%), priced
        like capacity: the account's price, the plan's multiplier, the cheapest-plan
        fallback.  Without one there is nothing to project, so the row keeps the
        dollars it holds now (capacity), the most it could lose.
        """
        waste = _finite_float(waste_fraction)
        if waste_fraction is None or waste is None:
            value = self.capacity_usd(provider, account, remaining, window_minutes, label, reported_plan=reported_plan)
        else:
            cycle = self.capacity_usd(provider, account, 100.0, window_minutes, label, reported_plan=reported_plan)
            value = max(0.0, min(1.0, waste)) * cycle
        days = _finite_float(days_until_reset)
        # Rank the amount that needs rescuing per day. A one-day floor keeps
        # minute-scale reset jitter from overwhelming valuable monthly pools.
        # An unknown deadline provides no evidence of imminent expiry.
        horizon = 30.0 if days is None or days < 0.0 else max(1.0, days)
        pressure = _finite_float(reset_pressure(days))
        if pressure is None or pressure < 0.0:
            pressure = 0.0
        return _non_negative_finite(value * (1.0 + 0.75 * pressure) / horizon)

    def window_at_risk_usd(
        self,
        provider: str,
        account: str | None,
        window: QuotaWindow,
        now: datetime | None = None,
        *,
        reported_plan: str | None = None,
    ) -> float:
        """:meth:`at_risk_usd` for a live window with no alert, paced as the analyzer would.

        0.0 when the window reports no remaining.  ``now`` defaults to the wall
        clock; the board passes its snapshot's collection time.  A window under
        ``min_elapsed_fraction`` elapsed keeps its capacity: the analyzer would
        not trust its projection (``classify_pace``), so neither does the board.
        An early window the analyzer *did* approve -- a short or prioritized
        burn -- arrives as an alert, and ``_alert_queue_priority`` ranks it by
        the pace that alert carries.
        """
        remaining = _finite_float(window.remaining())
        if remaining is None:
            return 0.0
        now_utc = _as_utc(now) if now is not None else utcnow()
        if now_utc is None:
            now_utc = utcnow()
        pace_window = window
        if window.resets_at is not None:
            resets_utc = _as_utc(window.resets_at)
            if resets_utc is None or resets_utc != window.resets_at:
                pace_window = replace(window, resets_at=resets_utc)
        pace = compute_pace(pace_window, now=now_utc)
        waste = _gated_waste_fraction(pace, self.min_elapsed_fraction)
        return self.at_risk_usd(
            provider,
            account,
            remaining,
            window.window_minutes,
            window.label,
            waste,
            pace_window.days_until_reset(now_utc),
            reported_plan=reported_plan,
        )


def _alert_queue_priority(
    alert: UseOrLoseAlert,
    band: int | None = None,
    pricing: _Pricing | None = None,
) -> _Priority:
    """Category-specific queue priority; larger tuples appear lower.

    Slow, mid and use rows lead with dollars (see :class:`_Pricing`): a slow row's
    capacity, a mid or use row's projected unused dollars per day; each band's own signal breaks
    ties.
    """
    band = alert_priority_band(alert) if band is None else band
    rem = _non_negative_finite(alert.remaining_percent)
    days = _finite_float(alert.days_until_reset)
    parsed_score = _finite_float(alert.score)
    score = parsed_score if parsed_score is not None else 0.0

    if band == _BAND_ERROR:
        return (0.0, 0.0, 0.0)
    if band == _BAND_EMPTY:
        known, sooner = _known_reset_priority(days)
        return (known, sooner, 0.0)
    if band == _BAND_NA:
        raw_value = alert.flexibility_profile.value_at_risk_usd if alert.flexibility_profile is not None else None
        value = _finite_float(raw_value)
        return (1.0 if value is not None else 0.0, value if value is not None else 0.0, rem)

    pricing = pricing or _Pricing.from_config(None)
    if band == _BAND_CONSERVE:
        # Least capacity first, most capacity last; equal capacity falls back to
        # recovery speed: most dangerous lockout first, closest-to-safe last.
        capacity = _non_negative_finite(
            pricing.capacity_usd(
                alert.provider, alert.account, rem, alert.window_minutes, alert.window_label, reported_plan=alert.plan
            )
        )
        readiness = _non_negative_finite(_conserve_use_readiness(alert))
        neg_score = -score
        return (capacity, readiness, 0.0 if neg_score == 0.0 else neg_score)

    # Burn alerts, including low-urgency ``mid`` ones, lead with the dollars their
    # pace projects to expire unspent per day and break ties by analyzer score, then
    # remaining capacity, then sooner reset.
    raw_waste = alert.pace.projected_waste_fraction if alert.pace is not None else None
    waste = _finite_float(raw_waste)
    at_risk = _non_negative_finite(
        pricing.at_risk_usd(
            alert.provider,
            alert.account,
            rem,
            alert.window_minutes,
            alert.window_label,
            waste,
            days,
            reported_plan=alert.plan,
        )
    )
    reset_tie = -(days if days is not None else 99.0)
    return (at_risk, score, rem, 0.0 if reset_tie == 0.0 else reset_tie)


def _ladder_sort_key(
    band: int,
    priority: _Priority,
    provider: str,
    account: str | None,
) -> tuple:
    """Band first, then its own queue priority; stable by identity."""
    return (band, *priority, _safe_str(provider).casefold(), _safe_str(account).casefold())


def alert_sort_key(alert: UseOrLoseAlert, pricing: _Pricing | None = None) -> tuple:
    """Where the board sorts ``alert``'s own row: the greater key sits lower, more actionable.

    ``max`` over alerts is therefore the one the board ranks highest; this is how
    ``pick_suggestion`` follows the board.
    """
    band = alert_priority_band(alert)
    return _ladder_sort_key(band, _alert_queue_priority(alert, band, pricing), alert.provider, alert.account)
