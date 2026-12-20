"""Adaptive sampling: the scheduled entry point (``aiuse sample``).

A scheduler fires this every few minutes. Most firings return at once; how
often it actually collects depends on what the quota meters did last time:

* **idle** — nothing moved: collect once per ``idle_interval`` (hourly).
* **active** — some window moved: collect every ``active_interval`` (15 min).
* **burst** — a window is burning fast: sample every ``burst_interval``
  (3 min), and only the providers that are burning, so a sprint on one
  subscription does not mean polling every vendor's API twenty times an hour.
  A full collection still happens every ``active_interval``.

Hourly samples were enough to see *that* a month of quota went in an
afternoon, and too coarse to say what did it. Dense samples during exactly
those hours are what lets ``aiuse attribute`` line the meter up against the
token ledgers.
"""

from __future__ import annotations

import copy
import json
import os
import sys
from concurrent.futures import Future, ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Collection, Mapping

from aiuse import ledger
from aiuse.analysis import history
from aiuse.config import (
    DEFAULT_CONFIG,
    KNOWN_COLLECTOR_KEYS,
    SAMPLE_SCOPE_KEY,
    canonical_disabled_services,
    collection_policy_fingerprint,
    requested_providers,
    timeout_for,
)
from aiuse.models import PROVIDER_ID_ALIASES, Snapshot, canonical_provider, effective_window_minutes, utcnow

TIERS = ("idle", "active", "burst")
# A firing that lands a few seconds early (launchd jitter) still counts as due.
_SLACK_SECONDS = 15.0
# Two samples closer than this say nothing reliable about a rate.
_MIN_RATE_SECONDS = 60.0
# A burst is judged against a reading at least this fraction of
# ``active_interval`` old. Meters report whole points, so one tick between two
# samples four minutes apart reads as 15 points an hour; over nine minutes or
# more a single tick stays under the threshold and a real sprint does not.
_BURST_BASELINE_FRACTION = 0.6
# Readings kept per window for that baseline.
_HISTORY_SECONDS = 7200.0
# A window this short that opened since the last reading (it gained a
# resets_at, or a new cycle began after the old one ran out) means use just
# started on it. That alone puts the provider on the burst tier: ClinePass t-e
# went from 0% at its 13:57Z reading, 5 minutes into a fresh 5-hour window, to
# its cap by about 14:16Z, all between two idle-cadence samples (2026-12-19).
_OPENED_WINDOW_MAX_MINUTES = 300
# Reason ``config_excluding_providers`` records for a cadence skip. Not an
# operator decision: such providers keep their last rows in latest.json.
CADENCE_SKIP_REASON = "sampler cadence/backoff"


def state_path() -> Path:
    return history.snapshot_dir().parent / "sampler-state.json"


def sampling_settings(config: dict[str, Any] | None) -> dict[str, Any]:
    merged: dict[str, Any] = copy.deepcopy(DEFAULT_CONFIG["sampling"])
    section = (config or {}).get("sampling")
    if isinstance(section, dict):
        for key, value in section.items():
            if key == "provider_intervals":
                if isinstance(value, dict):
                    merged[key] = dict(value)
                continue
            try:
                merged[key] = float(value)
            except (TypeError, ValueError):
                continue
    out: dict[str, Any] = {}
    for k, v in merged.items():
        if k == "provider_intervals":
            intervals: dict[str, float] = {}
            if isinstance(v, dict):
                for prov, raw_val in v.items():
                    try:
                        num = float(raw_val)
                    except (TypeError, ValueError):
                        continue
                    if num > 0:
                        intervals[canonical_provider(str(prov))] = num
            out[k] = intervals
        else:
            out[k] = float(v)
    return out


def load_state() -> dict[str, Any]:
    try:
        data = json.loads(state_path().read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    return data if isinstance(data, dict) else {}


def save_state(state: dict[str, Any]) -> None:
    path = state_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as handle:
        handle.write(json.dumps(state, indent=2, default=str) + "\n")
    os.rename(tmp, path)


def _parse(value: Any) -> datetime | None:
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(str(value))
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


@dataclass
class Decision:
    action: str  # skip | full | partial
    reason: str
    wait_seconds: float = 0.0
    hot: list[dict[str, str]] = field(default_factory=list)
    skip_providers: list[str] = field(default_factory=list)


def provider_sample_interval(
    provider: str,
    tier_interval: float,
    state: Mapping[str, Any],
    settings: Mapping[str, Any],
) -> float:
    """Effective sample interval for ``provider``, applying per-provider floor and empty-probe backoff."""
    canon = canonical_provider(provider)
    raw_intervals = settings.get("provider_intervals")
    intervals = raw_intervals if isinstance(raw_intervals, Mapping) else {}
    base = max(float(tier_interval), float(intervals.get(canon, 0.0)))
    raw_pstate = state.get("provider_state")
    pstate = raw_pstate.get(canon) if isinstance(raw_pstate, Mapping) else None
    empty_probes = int(pstate.get("empty_probes") or 0) if isinstance(pstate, Mapping) else 0
    if empty_probes <= 0:
        return base
    factor = max(1.0, float(settings.get("empty_probe_backoff_factor", 2.0)))
    cap = float(settings.get("max_empty_probe_interval", 7200.0))
    return max(base, min(cap, base * (factor**empty_probes)))


def provider_due(
    provider: str,
    tier_interval: float,
    state: Mapping[str, Any],
    settings: Mapping[str, Any],
    now: datetime,
) -> tuple[bool, float]:
    """``(is_due, wait_seconds)`` for one provider under its cadence and backoff."""
    canon = canonical_provider(provider)
    raw_pstate = state.get("provider_state")
    pstate = raw_pstate.get(canon) if isinstance(raw_pstate, Mapping) else None
    last = _parse(pstate.get("last_sample_at")) if isinstance(pstate, Mapping) else None
    if last is None:
        return True, 0.0
    interval = provider_sample_interval(canon, tier_interval, state, settings)
    waited = (now - last).total_seconds()
    if waited < interval - _SLACK_SECONDS:
        return False, interval - waited
    return True, 0.0


def decide(
    state: dict[str, Any],
    settings: Mapping[str, Any],
    now: datetime,
    *,
    force: bool = False,
    config: Mapping[str, Any] | None = None,
) -> Decision:
    tier = state.get("tier") if state.get("tier") in TIERS else "idle"
    last_sample = _parse(state.get("last_sample_at"))
    last_full = _parse(state.get("last_full_at"))
    if force or last_sample is None or last_full is None:
        return Decision("full", "forced" if force else "first sample")
    interval = float(settings[f"{tier}_interval"])
    waited = (now - last_sample).total_seconds()
    if waited < interval - _SLACK_SECONDS:
        return Decision("skip", f"{tier} tier", wait_seconds=interval - waited)

    disabled = history.disabled_providers_for_config(config)
    requested = requested_providers(dict(config)) if isinstance(config, Mapping) else None

    def is_disabled(provider: str) -> bool:
        canon = canonical_provider(provider)
        return canon in disabled or (requested is not None and canon not in requested)

    hot = [
        h
        for h in state.get("hot") or []
        if isinstance(h, dict)
        and h.get("provider")
        and not is_disabled(str(h["provider"]))
        and history.source_allowed_for_provider(config, str(h["provider"]), h.get("source"))
    ]
    full_due = (now - last_full).total_seconds() >= float(settings["active_interval"]) - _SLACK_SECONDS
    if tier == "burst" and hot and not full_due:
        due_hot: list[dict[str, str]] = []
        waits: list[float] = []
        for h in hot:
            due, wait = provider_due(h["provider"], interval, state, settings, now)
            if due:
                due_hot.append(h)
            else:
                waits.append(wait)
        if not due_hot:
            return Decision(
                "skip",
                "burst tier (provider cadence)",
                wait_seconds=min(waits) if waits else interval,
            )
        return Decision("partial", "burst tier", hot=due_hot)

    last_sources_by_prov: dict[str, set[str]] = {}
    raw_last_values = state.get("last_values")
    if isinstance(raw_last_values, Mapping):
        for entry in raw_last_values.values():
            if isinstance(entry, Mapping) and entry.get("provider") and entry.get("source"):
                last_sources_by_prov.setdefault(canonical_provider(str(entry["provider"])), set()).add(
                    str(entry["source"])
                )
    raw_last_sources = state.get("last_sources")
    if isinstance(raw_last_sources, Mapping):
        for prov_key, srcs in raw_last_sources.items():
            if isinstance(srcs, (list, tuple, set, frozenset)):
                canon = canonical_provider(str(prov_key))
                for src in srcs:
                    if isinstance(src, str) and src:
                        last_sources_by_prov.setdefault(canon, set()).add(src)

    skip_providers: list[str] = []
    tracked: set[str] = set()
    raw_pstate = state.get("provider_state")
    if isinstance(raw_pstate, Mapping):
        for prov_key, pentry in raw_pstate.items():
            canon = canonical_provider(str(prov_key))
            tracked.add(canon)
            if isinstance(pentry, Mapping):
                psrcs = pentry.get("last_sources")
                if isinstance(psrcs, (list, tuple, set, frozenset)):
                    for src in psrcs:
                        if isinstance(src, str) and src:
                            last_sources_by_prov.setdefault(canon, set()).add(src)
    raw_intervals = settings.get("provider_intervals")
    if isinstance(raw_intervals, Mapping):
        tracked.update(canonical_provider(str(k)) for k in raw_intervals)
    for prov in sorted(tracked):
        if is_disabled(prov):
            continue
        prev_sources = last_sources_by_prov.get(prov)
        if prev_sources and not all(history.source_allowed_for_provider(config, prov, src) for src in prev_sources):
            continue
        due, _wait = provider_due(prov, interval, state, settings, now)
        if not due:
            skip_providers.append(prov)
    return Decision("full", f"{tier} tier", skip_providers=skip_providers)


def schedule(state: dict[str, Any], settings: Mapping[str, Any]) -> tuple[datetime, datetime, str] | None:
    """``(previous sample, next sample due, tier)``, or None before the first sample."""
    last = _parse(state.get("last_sample_at"))
    if last is None:
        return None
    tier = state.get("tier") if state.get("tier") in TIERS else "idle"
    return last, last + timedelta(seconds=float(settings[f"{tier}_interval"])), str(tier)


def _series(snapshot: Snapshot) -> dict[str, dict[str, Any]]:
    out: dict[str, dict[str, Any]] = {}
    for account in snapshot.accounts:
        for window in account.windows:
            if window.used_percent is None:
                continue
            provider = canonical_provider(account.provider)
            out[f"{provider}|{account.account or ''}|{window.label}"] = {
                "used": float(window.used_percent),
                "at": snapshot.collected_at.isoformat(),
                "provider": provider,
                "source": account.source,
                "label": window.label,
                "window_minutes": effective_window_minutes(window.label, window.window_minutes),
                "resets": window.resets_at.isoformat() if window.resets_at else None,
            }
    return out


def _window_opened(prev: Mapping[str, Any], cur: Mapping[str, Any], prev_at: datetime) -> bool:
    """True when a short window began a new cycle after the previous reading.

    The window's start (``resets_at`` minus its length) must fall after that
    reading, and the previous reading must have had no ``resets_at`` or one
    the new window's start has passed. The second test keeps a meter that
    shows an idle rolling window as "resets 5 hours from now" from counting
    as opened on every sample.
    """
    minutes = cur.get("window_minutes")
    resets = _parse(cur.get("resets"))
    if "resets" not in prev or resets is None or not isinstance(minutes, (int, float)):
        return False  # state written before resets were tracked, or nothing to judge
    if not 0 < float(minutes) <= _OPENED_WINDOW_MAX_MINUTES:
        return False
    start = resets - timedelta(minutes=float(minutes))
    if start <= prev_at:
        return False
    prev_resets = _parse(prev.get("resets"))
    return prev_resets is None or prev_resets <= start + timedelta(seconds=_SLACK_SECONDS)


def advance_state(
    state: dict[str, Any],
    snapshot: Snapshot,
    settings: Mapping[str, Any],
    *,
    partial: bool,
    sampled_providers: list[str] | None = None,
    skip_providers: list[str] | None = None,
    disabled_providers: Collection[str] | None = None,
) -> dict[str, Any]:
    """Fold one sample into the tier state. Returns the new state.

    A window counts as *moved* when it rose by ``min_move_percent``, and as a
    *burst* when it is rising at ``burst_percent_per_hour`` **and** at
    ``burst_pace_ratio`` times the pace that would exactly exhaust it — the
    second test keeps a 5-hour window's ordinary 20 points/hour from reading
    as an emergency while still catching a weekly window at 8.
    The burst rate is measured from a reading at least 0.6 × ``active_interval``
    old, never from the sample just before: see ``_BURST_BASELINE_FRACTION``.
    Rising is fast (one sample); falling takes ``cooldown_samples`` quiet ones.
    A window of 5 hours or less that opened since the previous reading is hot
    at once, before it has moved: see ``_window_opened``.
    """
    raw_previous = state.get("last_values")
    previous: dict[str, Any] = raw_previous if isinstance(raw_previous, dict) else {}
    current = _series(snapshot)
    raw_trail = state.get("history")
    trail: dict[str, list[list[Any]]] = (
        {k: list(v) for k, v in raw_trail.items() if isinstance(v, list)} if isinstance(raw_trail, dict) else {}
    )
    baseline_age = _BURST_BASELINE_FRACTION * settings["active_interval"]
    moved: list[str] = []
    hot: dict[str, dict[str, str]] = {}
    for key, cur in current.items():
        readings = trail.setdefault(key, [])
        prev = previous.get(key)
        prev_at = _parse(prev.get("at")) if isinstance(prev, dict) else None
        if isinstance(prev, dict) and cur["used"] < float(prev.get("used") or 0.0):
            readings.clear()  # the window reset: older readings are another cycle
        # Newest reading old enough to judge a rate against.
        old_enough = [
            (at, float(used))
            for at, used in ((_parse(r[0]), r[1]) for r in readings if isinstance(r, list) and len(r) == 2)
            if at is not None and (snapshot.collected_at - at).total_seconds() >= baseline_age
        ]
        readings.append([snapshot.collected_at.isoformat(), cur["used"]])
        readings[:] = [
            r
            for r in readings
            if (at := _parse(r[0])) is not None and (snapshot.collected_at - at).total_seconds() <= _HISTORY_SECONDS
        ]
        if prev_at is None or not isinstance(prev, dict):
            continue
        if _window_opened(prev, cur, prev_at):
            moved.append(f"{cur['provider']} {cur['label']} opened")
            hot[cur["provider"]] = {"provider": cur["provider"], "source": cur["source"]}
        seconds = (snapshot.collected_at - prev_at).total_seconds()
        delta = cur["used"] - float(prev.get("used") or 0.0)
        if seconds >= _MIN_RATE_SECONDS and delta >= settings["min_move_percent"]:
            moved.append(f"{cur['provider']} {cur['label']} +{delta:.1f} in {seconds / 60.0:.0f}m")
        if not old_enough:
            continue
        base_at, base_used = old_enough[-1]
        span = (snapshot.collected_at - base_at).total_seconds()
        rise = cur["used"] - base_used
        if rise < settings["min_move_percent"]:
            continue
        per_hour = rise / (span / 3600.0)
        minutes = cur.get("window_minutes")
        pace = (rise / 100.0) / ((span / 60.0) / float(minutes)) if minutes else float("inf")
        if per_hour >= settings["burst_percent_per_hour"] and pace >= settings["burst_pace_ratio"]:
            hot[cur["provider"]] = {"provider": cur["provider"], "source": cur["source"]}

    tier = state.get("tier") if state.get("tier") in TIERS else "idle"
    target = "burst" if hot else "active" if moved else "idle"
    quiet = int(state.get("quiet_samples") or 0)
    if TIERS.index(target) >= TIERS.index(tier):
        tier, quiet = target, 0
    else:
        quiet += 1
        if quiet >= int(settings["cooldown_samples"]):
            tier, quiet = TIERS[TIERS.index(tier) - 1], 0

    now_iso = snapshot.collected_at.isoformat()
    raw_pstate = state.get("provider_state")
    provider_state: dict[str, dict[str, Any]] = (
        {canonical_provider(str(k)): dict(v) for k, v in raw_pstate.items() if isinstance(v, dict)}
        if isinstance(raw_pstate, dict)
        else {}
    )

    def _has_data(account: Any) -> bool:
        if any(w.used_percent is not None or w.remaining_percent is not None for w in account.windows):
            return True
        if account.error:
            return False
        if account.balance_usd is not None or account.credits_remaining is not None:
            return True
        uc = account.usage_credits
        return uc is not None and (uc.used is not None or uc.remaining is not None)

    providers_with_data = {canonical_provider(account.provider) for account in snapshot.accounts if _has_data(account)}
    skipped = {canonical_provider(p) for p in (skip_providers or [])}
    disabled = {canonical_provider(p) for p in snapshot.disabled_services}
    if disabled_providers:
        disabled.update(canonical_provider(p) for p in disabled_providers)
    excluded = skipped | disabled
    if sampled_providers is not None:
        sampled = {canonical_provider(p) for p in sampled_providers} - excluded
    elif partial:
        hot_provs = {
            canonical_provider(h["provider"])
            for h in (state.get("hot") or [])
            if isinstance(h, dict) and h.get("provider")
        }
        sampled = (hot_provs | providers_with_data) - excluded
    else:
        sampled = (set(provider_state.keys()) | providers_with_data) - excluded
    for prov in sampled:
        entry = dict(provider_state.get(prov) or {})
        entry["last_sample_at"] = now_iso
        if prov in providers_with_data:
            entry["empty_probes"] = 0
        else:
            entry["empty_probes"] = int(entry.get("empty_probes") or 0) + 1
        provider_state[prov] = entry

    sources_by_provider: dict[str, set[str]] = {}
    for account in snapshot.accounts:
        if account.provider and account.source:
            sources_by_provider.setdefault(canonical_provider(account.provider), set()).add(str(account.source))
    raw_prev_sources = state.get("last_sources")
    prev_sources_map: dict[str, list[str]] = (
        {
            canonical_provider(str(k)): [str(s) for s in v if isinstance(s, str) and s]
            for k, v in raw_prev_sources.items()
            if isinstance(v, (list, tuple, set, frozenset))
        }
        if isinstance(raw_prev_sources, Mapping)
        else {}
    )
    if partial:
        next_last_sources = dict(prev_sources_map)
        for prov in sampled:
            if prov in sources_by_provider:
                next_last_sources[prov] = sorted(sources_by_provider[prov])
            else:
                next_last_sources.pop(prov, None)
        for prov, srcs in sources_by_provider.items():
            next_last_sources[prov] = sorted(srcs)
        merged_last_values = {**previous, **current}
        merged_history = trail
    else:
        next_last_sources = {prov: srcs for prov, srcs in prev_sources_map.items() if prov in skipped and srcs}
        for prov, srcs in sources_by_provider.items():
            next_last_sources[prov] = sorted(srcs)
        skipped_last_values = {
            k: v
            for k, v in previous.items()
            if isinstance(v, Mapping) and canonical_provider(str(v.get("provider") or "")) in skipped
        }
        merged_last_values = {**skipped_last_values, **current}
        merged_history = {k: v for k, v in trail.items() if k in merged_last_values}

    new_state = dict(state)
    new_state.update(
        {
            "tier": tier,
            "quiet_samples": quiet,
            "last_sample_at": now_iso,
            # Stay on the providers that were burning until the tier steps down.
            "hot": list(hot.values()) or (state.get("hot") or [] if tier == "burst" else []),
            "moved": moved,
            # A partial sample only refreshes the windows it collected; a full sample
            # preserves cadence-skipped providers so collector/pin changes un-skip them.
            "last_values": merged_last_values,
            "last_sources": next_last_sources,
            "history": merged_history,
            "provider_state": provider_state,
        }
    )
    if not partial:
        new_state["last_full_at"] = now_iso
    return new_state


def config_excluding_providers(config: dict[str, Any], providers: list[str]) -> dict[str, Any]:
    """A copy of ``config`` that marks ``providers`` disabled for this sample pass."""
    cfg = copy.deepcopy(config)
    if not providers:
        return cfg
    already_disabled = set(canonical_disabled_services(cfg))
    disabled = cfg.get("disabled_services")
    disabled_map = dict(disabled) if isinstance(disabled, dict) else {}
    for provider in providers:
        canon = canonical_provider(provider)
        if canon not in already_disabled:
            disabled_map.setdefault(canon, CADENCE_SKIP_REASON)
    cfg["disabled_services"] = disabled_map
    return cfg


def partial_config(
    config: dict[str, Any],
    hot: list[dict[str, str]],
    *,
    codexbar_enabled: Callable[[], list[str | None] | None] | None = None,
) -> dict[str, Any]:
    """A copy of ``config`` that collects only the sources behind ``hot`` providers."""
    sources = {history.collector_for_source(h["source"]) for h in hot if h.get("source")}
    providers = {canonical_provider(h["provider"]) for h in hot}
    cfg = copy.deepcopy(config)
    collectors = cfg.setdefault("collectors", {})
    for name in KNOWN_COLLECTOR_KEYS:
        entry = collectors.get(name)
        entry = dict(entry) if isinstance(entry, dict) else {}
        entry["enabled"] = name in sources and history.source_collector_enabled(config, name)
        collectors[name] = entry
    if collectors.get("codexbar", {}).get("enabled"):
        # CodexBar spells some providers its own way (opencodego); ask it which
        # of its enabled providers are the hot ones rather than guessing.
        if codexbar_enabled is None:
            from aiuse.collectors.codexbar import _discover_enabled_providers

            codexbar_enabled = _discover_enabled_providers
        spellings = providers | {raw for raw, canon in PROVIDER_ID_ALIASES.items() if canon in providers}
        enabled = codexbar_enabled() or []
        wanted = sorted(str(p) for p in enabled if p and (p in spellings or canonical_provider(str(p)) in providers))
        if wanted:
            collectors["codexbar"]["providers"] = ",".join(wanted)
        else:
            collectors["codexbar"]["providers"] = ",".join(sorted(providers))
    # The CodexBar list above names only CodexBar's providers; the run-wide
    # filter must still keep the hot providers other collectors serve.
    cfg[SAMPLE_SCOPE_KEY] = sorted(providers)
    return cfg


def collect_with_ledger(
    config: dict[str, Any],
    collect: Callable[[dict[str, Any]], Snapshot],
    *,
    capture: Callable[..., dict[str, Any]] | None = None,
) -> tuple[Snapshot, dict[str, Any] | None, str | None]:
    """Run a collection and, beside it, one tokscale ledger reading.

    Returns ``(snapshot, ledger_sample, ledger_error)``. The ledger is taken
    concurrently so it adds no wall time, and its failure never costs the
    snapshot.
    """
    pending: Future[dict[str, Any]] | None = None
    pool: ThreadPoolExecutor | None = None
    if ledger.ledger_enabled(config):
        pool = ThreadPoolExecutor(max_workers=1)
        tokscale_cfg = (config.get("collectors") or {}).get("tokscale")
        max_cache_age = (
            float((tokscale_cfg or {}).get("max_cache_age_seconds", 300.0)) if isinstance(tokscale_cfg, dict) else 300.0
        )
        if capture is not None:
            pending = pool.submit(
                capture,
                previous=ledger.load_latest_ledger(),
                timeout=timeout_for(config, "tokscale"),
            )
        else:
            pending = pool.submit(
                ledger.capture_tokscale_ledger,
                previous=ledger.load_latest_ledger(),
                timeout=timeout_for(config, "tokscale"),
                max_cache_age=max_cache_age,
            )
    interrupted = False
    try:
        snapshot = collect(config)
        sample: dict[str, Any] | None = None
        error: str | None = None
        if pending is not None:
            try:
                sample = pending.result()
            except Exception as exc:  # noqa: BLE001 — the ledger is best-effort
                error = str(exc)
    except KeyboardInterrupt:
        interrupted = True
        raise
    finally:
        if pool is not None:
            pool.shutdown(wait=not interrupted, cancel_futures=interrupted)
    return snapshot, sample, error


def _backfill_last_sources_from_latest(state: dict[str, Any]) -> dict[str, Any]:
    """Populate missing ``last_sources`` from ``latest.json`` for pre-upgrade state files."""
    latest = history.load_latest_snapshot()
    if not latest:
        return state
    known: set[str] = set()
    raw_ls = state.get("last_sources")
    if isinstance(raw_ls, Mapping):
        known.update(canonical_provider(str(k)) for k, v in raw_ls.items() if v)
    raw_lv = state.get("last_values")
    if isinstance(raw_lv, Mapping):
        for entry in raw_lv.values():
            if isinstance(entry, Mapping) and entry.get("provider") and entry.get("source"):
                known.add(canonical_provider(str(entry["provider"])))
    disk_sources: dict[str, set[str]] = {}
    for account in latest.get("accounts") or []:
        if not isinstance(account, Mapping):
            continue
        prov = canonical_provider(str(account.get("provider") or ""))
        src = str(account.get("source") or "")
        if prov and src and prov not in known:
            disk_sources.setdefault(prov, set()).add(src)
    if not disk_sources:
        return state
    merged_ls = dict(raw_ls) if isinstance(raw_ls, Mapping) else {}
    for prov, srcs in disk_sources.items():
        merged_ls[prov] = sorted(srcs)
    return {**state, "last_sources": merged_ls}


def run_sample(
    config: dict[str, Any],
    *,
    force: bool = False,
    quiet: bool = False,
    now: datetime | None = None,
    collect: Callable[[dict[str, Any]], Snapshot] | None = None,
    stdout: Any = None,
) -> int:
    """One scheduler firing. Prints a single status line; exit 0 unless collection failed outright."""
    from aiuse.analysis.use_or_lose import analyze_use_or_lose
    from aiuse.collectors.runner import run_collectors

    out = stdout or sys.stdout
    collect = collect or run_collectors
    settings = sampling_settings(config)
    state = _backfill_last_sources_from_latest(load_state())
    decision = decide(state, settings, now or utcnow(), force=force, config=config)
    if decision.action == "skip":
        # Said only to a person: a scheduler firing every few minutes would
        # otherwise fill its log with hundreds of skip lines a day.
        isatty = getattr(out, "isatty", None)
        if not quiet and (isatty is None or isatty()):
            print(f"skip: {decision.reason}, next sample in {decision.wait_seconds:.0f}s", file=out)
        return 0

    partial = decision.action == "partial"
    if partial:
        run_config = partial_config(config, decision.hot)
    elif decision.skip_providers:
        run_config = config_excluding_providers(config, decision.skip_providers)
    else:
        run_config = config
    snapshot, sample, ledger_error = collect_with_ledger(run_config, collect)
    if not snapshot.accounts and snapshot.collector_errors and not partial:
        print(f"sample failed: {'; '.join(snapshot.collector_errors)[:300]}", file=sys.stderr)
        return 1
    config_disabled = history.disabled_providers_for_config(config)
    carried: list[str] = []
    if not partial and decision.skip_providers:
        # A cadence skip is not an operator decision: drop it from the stored
        # disabled_services (readers would treat the provider as switched off)
        # and keep its last rows, which carry their own collected_at, so the
        # pool stays visible and ages as stale instead of vanishing
        # (2026-12-19 vps-hub: opencode-go missing from --available for an hour).
        skipped = {canonical_provider(p) for p in decision.skip_providers}
        snapshot.disabled_services = {
            prov: reason
            for prov, reason in snapshot.disabled_services.items()
            if not (canonical_provider(prov) in skipped and reason == CADENCE_SKIP_REASON)
        }
        snapshot.config_fingerprint = collection_policy_fingerprint(config)
        operator_disabled = config_disabled | {canonical_provider(p) for p in snapshot.disabled_services}
        carried = sorted(skipped - {canonical_provider(a.provider) for a in snapshot.accounts} - operator_disabled)

    analysis_cfg = config.get("analysis") if isinstance(config.get("analysis"), dict) else {}
    retention = int((analysis_cfg or {}).get("snapshot_retention_days") or 90)
    hot_providers = sorted({h["provider"] for h in decision.hot})
    alerts = [] if partial else analyze_use_or_lose(snapshot, config)
    history.save_snapshot(
        snapshot,
        alerts,
        retention_days=retention,
        partial_providers=hot_providers if partial else None,
        config=config,
        carry_providers=carried or None,
        carry_max_age_seconds=2 * float(settings.get("max_empty_probe_interval", 7200.0)),
    )
    if sample is not None:
        ledger.save_ledger(sample, collected_at=snapshot.collected_at, retention_days=retention)

    sampled_providers = [h["provider"] for h in decision.hot] if partial else None
    new_state = advance_state(
        state,
        snapshot,
        settings,
        partial=partial,
        sampled_providers=sampled_providers,
        skip_providers=decision.skip_providers if not partial else None,
        disabled_providers=config_disabled if not partial else None,
    )
    save_state(new_state)
    if not quiet:
        tier = new_state["tier"]
        parts = [
            snapshot.collected_at.strftime("%Y-%m-%dT%H:%M:%SZ"),
            f"partial({','.join(hot_providers)})" if partial else "full",
            f"tier={tier}",
            f"next={settings[f'{tier}_interval']:.0f}s",
        ]
        if new_state.get("moved"):
            parts.append("moved: " + "; ".join(new_state["moved"][:4]))
        if partial:
            # A hot provider that came back with no rows is otherwise invisible:
            # the partial file just lacks it (2026-12-19 opencode-go).
            got = {canonical_provider(a.provider) for a in snapshot.accounts}
            empty = sorted({canonical_provider(p) for p in hot_providers} - got)
            if empty:
                parts.append(f"empty: {','.join(empty)}")
        if ledger_error:
            parts.append(f"ledger error: {ledger_error[:120]}")
        print(" ".join(parts), file=out)
    return 0
