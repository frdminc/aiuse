"""Snapshot persistence and consumption-rate learning (Phase 4 — experimental)."""

from __future__ import annotations

import copy
import json
import math
import os
from collections.abc import Iterator, Mapping
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from aiuse.analysis.pace import independent_pool_key
from aiuse.models import (
    COPILOT_COMPLETIONS_WINDOW_ID,
    COPILOT_FREE_CHAT_WINDOW_ID,
    QuotaWindow,
    Snapshot,
    canonical_provider,
    claude_model_scope,
    coerce_float,
    effective_window_minutes,
    parse_dt,
    utcnow,
)
from aiuse.provider_select import SELECTION_KEY, blocked_reason
from aiuse.timefmt import format_clock


def provider_in_scope(snapshot: Snapshot | None, provider: str) -> bool:
    """Whether the run behind ``snapshot`` collects ``provider``.

    History rows of a provider the run leaves out (``[disabled_services]``,
    ``--exclude``, absent from ``--include``) must not resurface as chronic-underuse,
    late-cycle or learned-burn entries beside live rows that are not there.
    """
    if snapshot is None:
        return True
    key = canonical_provider(provider)
    if key in snapshot.disabled_services:
        return False
    return blocked_reason({SELECTION_KEY: snapshot.provider_selection}, key) is None


_DEFAULT_SNAPSHOT_DIR = "~/.cache/aiuse/snapshots"
_DEFAULT_RETENTION_DAYS = 90
_DEFAULT_MIN_SNAPSHOTS = 2
_DEFAULT_LOOKBACK_DAYS = 7


def snapshot_dir() -> Path:
    return Path(os.path.expanduser(_DEFAULT_SNAPSHOT_DIR))


def partial_sample_dir() -> Path:
    """Where burst-tier samples go: the hot providers only, not a full collection.

    A sibling of the snapshot directory rather than a flag inside it, because
    everything that reads history assumes each file is a complete collection —
    the newest one is served as the cached snapshot, and the chronic-waste pass
    reads absence as absence. Only ``aiuse attribute`` reads this directory.
    """
    return snapshot_dir().parent / "samples"


_SNAPSHOT_TS_FORMAT = "%Y-%m-%dT%H%M%S.%fZ"
# The colon-separated spelling older versions wrote. Still ours, so still prunable.
_LEGACY_SNAPSHOT_TS_FORMATS = ("%Y-%m-%dT%H:%M:%S.%fZ", "%Y-%m-%dT%H:%M:%SZ")


def _snapshot_file_time(name: str) -> datetime | None:
    """The collection time encoded in a snapshot filename, or None if unreadable.

    Reading the name rather than the file is the point: pruning must not cost a
    parse of every JSON in the directory, which is the very expense it exists to
    bound. Names that do not match the format this module writes return None and
    are never deleted — an unrecognized file in the cache is not ours to remove.
    """
    stem = name[:-5] if name.endswith(".json") else name
    # Same-second collisions get a `-1`, `-2`, ... suffix; strip it before parsing.
    base, _, suffix = stem.rpartition("-")
    if base and suffix.isdigit():
        stem = base
    for fmt in (_SNAPSHOT_TS_FORMAT, *_LEGACY_SNAPSHOT_TS_FORMATS):
        try:
            return datetime.strptime(stem, fmt).replace(tzinfo=timezone.utc)
        except ValueError:
            continue
    return None


def prune_snapshots(
    retention_days: int = _DEFAULT_RETENTION_DAYS, *, keep: Path | None = None, directory: Path | None = None
) -> int:
    """Delete snapshots older than ``retention_days``. Returns the count removed.

    Retention was enforced only on the read side: ``load_recent_snapshots``
    skipped old files but nothing ever removed them, so the directory grew
    without bound (observed: ~380 files/day, and every one of them re-read and
    JSON-parsed by the ``max_count=10_000`` callers on each ``--full`` run).

    Deliberately conservative — this deletes the operator's only copy of their
    usage history:

    * ``retention_days <= 0`` disables pruning rather than deleting everything,
      so a mistyped config cannot wipe the corpus.
    * ``latest.json``, the file just written, and any name this module did not
      produce are never candidates.
    * Failures are swallowed by the caller; losing a prune is harmless, losing
      the snapshot it was pruning for is not.
    """
    if retention_days <= 0:
        return 0
    directory = directory or snapshot_dir()
    if not directory.is_dir():
        return 0
    cutoff = utcnow() - timedelta(days=retention_days)
    removed = 0
    for entry in directory.iterdir():
        if not entry.is_file() or entry.suffix.lower() != ".json" or entry.name == "latest.json":
            continue
        if keep is not None and entry == keep:
            continue
        collected = _snapshot_file_time(entry.name)
        if collected is None or collected >= cutoff:
            continue
        try:
            entry.unlink()
        except OSError:
            continue
        removed += 1
    return removed


def save_snapshot(
    snapshot: Snapshot,
    alerts: list[Any],
    *,
    retention_days: int = _DEFAULT_RETENTION_DAYS,
    partial_providers: list[str] | None = None,
    config: Any | None = None,
    carry_providers: list[str] | None = None,
    carry_max_age_seconds: float = 14400.0,
) -> Path:
    """Persist one collection. ``partial_providers`` marks a burst-tier sample
    of only those providers, which is filed under :func:`partial_sample_dir`
    and never becomes ``latest.json``.

    ``carry_providers`` (a full sample that skipped them for cadence) copies
    those providers' newest rows from ``latest.json`` or later burst samples,
    each keeping its own ``collected_at`` and marked ``carried_forward``,
    unless that reading is older than ``carry_max_age_seconds``."""
    partial = partial_providers is not None
    path = partial_sample_dir() if partial else snapshot_dir()
    path.mkdir(parents=True, exist_ok=True)
    path.chmod(0o700)
    # Microseconds keep same-second runs unique and still sort lexicographically.
    ts = snapshot.collected_at.strftime("%Y-%m-%dT%H%M%S.%fZ")
    filepath = path / f"{ts}.json"
    n = 1
    while filepath.exists():
        filepath = path / f"{ts}-{n}.json"
        n += 1
    from aiuse.agent_notes import load_active_notes
    from aiuse.analysis.selfdescribe import (
        SCHEMA_VERSION,
        apply_hidden_pools_dict,
        enrich_snapshot,
        pool_entries,
        summary_lines,
    )

    # Self-describing at rest: windows carry state/pool_family and accounts
    # carry usable_now/binding_window/available_at, so even a naive reader of
    # the cache file cannot misread a consumed share as free headroom.
    # Fold in the admin-api omp reading. CodexBar can omit that row without a
    # collector error, and this file is what a cache reader sees (2026-10-22).
    # A partial sample that did not ask for omp stays without that row.
    from aiuse.client_limits import load_client_limits
    from aiuse.config import load_config
    from aiuse.credits_override import load_overrides
    from aiuse.rate_gates import ingest_omp_log_evidence

    if config is None:
        config = load_config()

    # Anthropic 429s omp already hit (retry-after in omp's own logs) are the
    # strongest rate-gate evidence; refresh the durable latch every collection
    # so no snapshot input can go stale between samples (2026-10-22).
    ingest_omp_log_evidence()

    credit_overrides = None
    if not partial or "omp" in (partial_providers or []):
        credit_overrides = load_overrides(config)

    raw_snapshot = snapshot.to_dict()
    carried_hidden: dict[str, str] = {}
    if carry_providers and not partial:
        carried_rows, carried_hidden = _carried_accounts_with_hidden(
            set(carry_providers),
            now=snapshot.collected_at,
            max_age=carry_max_age_seconds,
            config=config,
        )
        raw_snapshot["accounts"].extend(carried_rows)
    prior_hidden = dict(raw_snapshot.get("hidden_pools") or {})
    newly_hidden = apply_hidden_pools_dict(raw_snapshot, dict(config))
    if prior_hidden or carried_hidden or newly_hidden:
        raw_snapshot["hidden_pools"] = {**prior_hidden, **carried_hidden, **newly_hidden}
    enrich_now = utcnow()
    snap_dict = enrich_snapshot(
        raw_snapshot,
        now=enrich_now,
        notes=load_active_notes(),
        client_limits=load_client_limits(config),
        check_frozen=True,
        credit_overrides=credit_overrides,
        config=config,
        record_argon_evidence=True,
    )
    payload = {
        "schema_version": SCHEMA_VERSION,
        # The build that collected this sample (null: unknown). Lets history be
        # corrected retroactively when a version is later found buggy.
        "aiuse_version": snap_dict.get("aiuse_version"),
        "collection_id": f"{ts}-{os.getpid()}",
        "complete": not partial,
        "started_at": snapshot.collected_at.isoformat(),
        "completed_at": enrich_now.isoformat(),
        "collected_at": snapshot.collected_at.isoformat(),
        "collector_success_count": len({a.source for a in snapshot.accounts}),
        "collector_failure_count": len(snapshot.collector_errors),
        "account_count": len(snap_dict["accounts"]),
        "accounts": snap_dict["accounts"],
        "alerts": [a.to_dict() for a in alerts],
        "collector_errors": snapshot.collector_errors,
        "disabled_services": snap_dict.get("disabled_services", {}),
        "hidden_pools": snap_dict.get("hidden_pools", {}),
        "config_fingerprint": snap_dict.get("config_fingerprint"),
        "summary_lines": snap_dict["summary_lines"],
        "semantics": snap_dict["semantics"],
        # Mirror of the live --json envelope's snapshot object, so consumers
        # can use `.snapshot.accounts[]` on BOTH the cache file and `aiuse
        # --json` without two code paths (flat `.accounts[]` still works).
        "snapshot": {
            "aiuse_version": snap_dict.get("aiuse_version"),
            "collected_at": snap_dict.get("collected_at"),
            "accounts": snap_dict["accounts"],
            "cross_checks": snap_dict.get("cross_checks", []),
            "collector_errors": snap_dict.get("collector_errors", []),
            "disabled_services": snap_dict.get("disabled_services", {}),
            "hidden_pools": snap_dict.get("hidden_pools", {}),
            "config_fingerprint": snap_dict.get("config_fingerprint"),
        },
    }
    if "agent_notes" in snap_dict:
        payload["agent_notes"] = snap_dict["agent_notes"]
    if partial:
        payload["partial_providers"] = sorted(partial_providers or [])
    text = json.dumps(payload, indent=2, default=str) + "\n"
    history_text = text
    if any(isinstance(a, dict) and a.get("carried_forward") for a in snap_dict["accounts"]):
        # Carried rows go to latest.json only. Every history reader (waste,
        # late-cycle, frozen meters, burn rates, attribution) dates a row by
        # its file's collected_at, so a copy in a timestamped file would be a
        # new reading at a time nothing was measured.
        measured = [a for a in snap_dict["accounts"] if not (isinstance(a, dict) and a.get("carried_forward"))]
        measured_snap = {**payload["snapshot"], "accounts": measured}
        history_payload = {
            **payload,
            "account_count": len(measured),
            "accounts": measured,
            "summary_lines": summary_lines(pool_entries(measured_snap, now=enrich_now)),
            "snapshot": measured_snap,
        }
        history_text = json.dumps(history_payload, indent=2, default=str) + "\n"

    tmp_filepath = filepath.with_suffix(".tmp")
    fd = os.open(tmp_filepath, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(history_text)
            handle.flush()
            os.fsync(handle.fileno())
        os.rename(tmp_filepath, filepath)

        if not partial:
            # Atomically update latest.json pointer
            latest_path = path / "latest.json"
            latest_tmp = path / "latest.tmp"
            fd_latest = os.open(latest_tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            with os.fdopen(fd_latest, "w", encoding="utf-8") as handle:
                handle.write(text)
                handle.flush()
                os.fsync(handle.fileno())
            os.rename(latest_tmp, latest_path)
    except Exception:
        if tmp_filepath.exists():
            tmp_filepath.unlink()
        raise

    # After the write, never before it: a prune that fails must not cost the
    # caller the snapshot it just collected.
    try:
        prune_snapshots(retention_days, keep=filepath, directory=path)
    except OSError:
        pass

    return filepath


# AccountUsage.source values that differ from their [collectors.<key>] config key.
# Every other collector emits AccountUsage(source=<collector_key>).
_SOURCE_TO_COLLECTOR: dict[str, str] = {
    "omp_models_yml": "omp_agent_db",
    "openrouter_api": "openrouter",
    "admin-api": "openai_cost",
}


def collector_for_source(source: str) -> str:
    """Canonical ``[collectors.<key>]`` name for an emitted ``AccountUsage.source``."""
    return _SOURCE_TO_COLLECTOR.get(source, source)


def source_collector_enabled(
    config: Mapping[str, Any] | None,
    source: str | None,
    *,
    provider: str | None = None,
) -> bool:
    """Whether the collector that emitted ``source`` is enabled in ``config``."""
    if not source or not isinstance(config, Mapping):
        return True
    # Out-of-band `aiuse refresh-credits claude-api` writes source="admin-api" for
    # omp via credit-readings.json, independent of `[collectors.openai_cost]`.
    if provider is not None and canonical_provider(provider) == "omp" and source == "admin-api":
        return True
    from aiuse.config import KNOWN_COLLECTOR_KEYS

    collector = _SOURCE_TO_COLLECTOR.get(source, source)
    if collector not in KNOWN_COLLECTOR_KEYS:
        return True
    default_enabled = collector != "openai_cost"
    collectors_cfg = config.get("collectors")
    if not isinstance(collectors_cfg, Mapping):
        return default_enabled
    section = collectors_cfg.get(collector)
    if section is None:
        return default_enabled
    if isinstance(section, bool):
        return section
    if isinstance(section, Mapping):
        if collector == "openai_cost":
            return section.get("enabled") is True
        return bool(section.get("enabled", True))
    return default_enabled


def source_allowed_for_provider(
    config: Mapping[str, Any] | None,
    provider: str | None,
    source: str | None,
) -> bool:
    """Whether ``source`` is both collector-enabled and compatible with ``[usage_sources]`` for ``provider``."""
    if not source_collector_enabled(config, source, provider=provider):
        return False
    if not provider or not source or not isinstance(config, Mapping):
        return True
    from aiuse.usage_sources import pinned_usage_source

    raw_pins = config.get("usage_sources")
    pins = dict(raw_pins) if isinstance(raw_pins, Mapping) else None
    pin = pinned_usage_source(pins, provider)
    if pin is None:
        return True
    return source == pin or _SOURCE_TO_COLLECTOR.get(source, source) == _SOURCE_TO_COLLECTOR.get(pin, pin)


def disabled_providers_for_config(config: Mapping[str, Any] | None) -> set[str]:
    """Canonical providers switched off in ``config`` (``[disabled_services]``, selection, or disabled collectors)."""
    if not isinstance(config, Mapping):
        return set()
    from aiuse.collectors.runner import PROVIDER_SOURCE_PRIORITY
    from aiuse.config import (
        KNOWN_COLLECTOR_KEYS,
        SINGLE_PROVIDER_COLLECTORS,
        canonical_disabled_services,
        requested_providers,
    )
    from aiuse.provider_select import blocked_providers, known_providers
    from aiuse.usage_sources import ACP_SOURCE, QUOTA_COVERAGE, pinned_usage_source

    cfg_dict = dict(config)
    disabled = set(canonical_disabled_services(cfg_dict))
    disabled.update(blocked_providers(cfg_dict))
    requested = requested_providers(cfg_dict)
    if requested is not None:
        disabled.update(p for p in known_providers(cfg_dict) if p not in requested)

    coverage: dict[str, tuple[str, ...]] = {
        **QUOTA_COVERAGE,
        "googledeveloper": ("google_developer", "codexbar"),
        "pi": ("codexbar", "openai_cost"),
        "bedrock": ("codexbar",),
    }
    for prov, prio_sources in PROVIDER_SOURCE_PRIORITY.items():
        canon = canonical_provider(prov)
        merged = list(coverage.get(canon, ()))
        for src in prio_sources:
            if src != ACP_SOURCE and src not in merged:
                merged.append(src)
        if merged:
            coverage[canon] = tuple(merged)
    for collector, prov in SINGLE_PROVIDER_COLLECTORS.items():
        canon = canonical_provider(prov)
        if canon not in coverage:
            coverage[canon] = (collector,)

    raw_pins = cfg_dict.get("usage_sources")
    pins = dict(raw_pins) if isinstance(raw_pins, Mapping) else None
    for prov, sources in coverage.items():
        if requested is not None and prov not in requested:
            disabled.add(prov)
            continue
        pin = pinned_usage_source(pins, prov)
        if pin is not None:
            pin_collector = _SOURCE_TO_COLLECTOR.get(pin, pin)
            if pin_collector in KNOWN_COLLECTOR_KEYS and not source_collector_enabled(cfg_dict, pin, provider=prov):
                disabled.add(prov)
            continue
        if sources and not any(source_collector_enabled(cfg_dict, src, provider=prov) for src in sources):
            disabled.add(prov)
    return disabled


def _carried_accounts_with_hidden(
    providers: set[str],
    *,
    now: datetime,
    max_age: float,
    config: Mapping[str, Any] | None = None,
) -> tuple[list[dict[str, Any]], dict[str, str]]:
    """Return ``(carried_rows, hidden_pools)`` for a full sample that skipped ``providers``."""
    previous = _read_snapshot_file(snapshot_dir() / "latest.json")
    if not previous:
        return [], {}
    from aiuse.analysis.selfdescribe import apply_hidden_pools_dict
    from aiuse.config import requested_providers

    disabled = disabled_providers_for_config(config)
    requested = requested_providers(dict(config)) if isinstance(config, Mapping) else None
    wanted = {
        canon
        for p in providers
        if (canon := canonical_provider(p)) not in disabled
        and (requested is None or canon in requested)
        and blocked_reason(config, canon) is None
    }
    if not wanted:
        return [], {}
    newest: dict[tuple[str, str], tuple[datetime, dict[str, Any]]] = {}

    def consider(account: Any, fallback: Any, *, burst: bool) -> None:
        if not isinstance(account, dict):
            return
        provider = canonical_provider(str(account.get("provider") or ""))
        if provider not in wanted or (burst and (account.get("error") or not account.get("windows"))):
            return
        if not source_allowed_for_provider(config, provider, str(account.get("source") or "")):
            return
        read_at = parse_dt(account.get("collected_at") or fallback)
        if read_at is None or read_at > now:
            return
        # The star on a Go account is a display marker for the active key.
        key = (provider, account_key(str(account.get("account") or "")).removeprefix("*").lstrip())
        if key in newest and newest[key][0] >= read_at:
            return
        newest[key] = (read_at, account)

    raw_prev_accounts = previous.get("accounts")
    for account in raw_prev_accounts if isinstance(raw_prev_accounts, list) else []:
        consider(account, previous.get("collected_at"), burst=False)
    from aiuse.ledger import load_json_range  # ledger imports this module

    cutoff = now - timedelta(seconds=max_age)
    times = [read_at for read_at, _ in newest.values()]
    if (prev_collected := parse_dt(previous.get("collected_at"))) and prev_collected <= now:
        times.append(prev_collected)
    since = max(cutoff, min(times)) if times else cutoff
    try:
        partials = load_json_range(partial_sample_dir(), since, now)
    except OSError:
        partials = []
    for sample in partials:
        raw_sample_accounts = sample.get("accounts")
        for account in raw_sample_accounts if isinstance(raw_sample_accounts, list) else []:
            consider(account, sample.get("collected_at"), burst=True)

    out: list[dict[str, Any]] = []
    for read_at, account in newest.values():
        if (now - read_at).total_seconds() > max_age:
            continue
        row = copy.deepcopy(account)
        row["collected_at"] = read_at.isoformat()
        row["carried_forward"] = True
        out.append(row)
    hidden: dict[str, str] = {}
    if out and isinstance(config, Mapping):
        filtered = {"accounts": out}
        hidden = apply_hidden_pools_dict(filtered, dict(config))
        out = filtered["accounts"]
    return out, hidden


def _carried_accounts(
    providers: set[str],
    *,
    now: datetime,
    max_age: float,
    config: Mapping[str, Any] | None = None,
) -> list[dict[str, Any]]:
    """Newest rows of ``providers``, for a full sample that skipped them.

    Starts from the current latest.json and takes any newer burst-tier reading
    of the same account from the partial samples since then: a 12:12 burst
    reading of exhaustion must not be replaced by the 12:00 full reading.
    """
    rows, _hidden = _carried_accounts_with_hidden(providers, now=now, max_age=max_age, config=config)
    return rows


def load_latest_snapshot() -> dict[str, Any] | None:
    """Return ``latest.json`` when present, readable, and a structurally valid complete snapshot."""
    data = _read_snapshot_file(snapshot_dir() / "latest.json")
    if (
        data is None
        or data.get("complete", True) is not True
        or "partial_providers" in data
        or not isinstance(data.get("accounts"), list)
        or parse_dt(data.get("collected_at")) is None
    ):
        return None
    return data


def load_recent_snapshots(
    *, retention_days: int = _DEFAULT_RETENTION_DAYS, max_count: int = 30
) -> list[dict[str, Any]]:
    directory = snapshot_dir()
    if not directory.is_dir():
        return []
    cutoff = utcnow() - timedelta(days=retention_days)
    snapshots: list[dict[str, Any]] = []
    for entry in sorted(directory.iterdir(), reverse=True):
        if not entry.is_file() or not entry.suffix.lower() == ".json":
            continue
        if entry.name == "latest.json":
            continue
        try:
            data = json.loads(entry.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, OSError):
            continue
        ts_str = data.get("collected_at")
        if ts_str:
            try:
                collected = datetime.fromisoformat(ts_str)
                if collected.tzinfo is None:
                    collected = collected.replace(tzinfo=timezone.utc)
                if collected < cutoff:
                    continue
            except ValueError:
                continue
        snapshots.append(data)
        if len(snapshots) >= max_count:
            break
    return snapshots


def window_series_key(
    provider: str,
    label: str | None,
    window_minutes: Any,
    window_id: str | None = None,
) -> str:
    """Source-independent identity for one recurring quota window.

    Collectors label the same window differently — CodexBar reports Antigravity's
    short Gemini pool as ``Gemini 5-hour`` while OpenUsage reports it as
    ``Antigravity Gemini 5-hour`` — so keying history on the raw label forks one
    subscription into two series that never match each other or the live
    snapshot. What actually identifies the allotment is the provider, the
    independent pool within it (Gemini vs Claude/GPT), and the window duration.
    Cursor's own slot ids and the Grok Bot extra-window id select a Cursor
    pool; other vendors' CodexBar ``primary``/``secondary``/``tertiary`` slots
    do not, or one subscription's clocks fork into ``cursor_total`` / ``cursor_auto``.
    """
    pool = independent_pool_key(label, window_id=window_id, provider=provider) or "-"
    model = claude_model_scope(label) if canonical_provider(provider) == "claude" else None
    if model is not None:
        pool = f"model_{model.casefold().replace(' ', '_')}"
    if window_id in (COPILOT_FREE_CHAT_WINDOW_ID, COPILOT_COMPLETIONS_WINDOW_ID):
        pool = window_id
    duration = _duration_key(window_minutes) or "?"
    return f"{canonical_provider(provider)}:{pool}:{duration}"


def account_key(account: str | None) -> str:
    """Normalized account identity; empty string means "not reported"."""
    return (account or "").strip().lower()


def live_window_index(snapshot: Snapshot) -> dict[str, list[dict[str, Any]]]:
    """Series key → the live windows matching it, one entry per account.

    History records carry whatever account/label the source that wrote them
    used. When the same series is live now, the live row is the better identity
    to report: it names the account the user actually holds and the label the
    rest of the report shows.

    A list rather than one entry because a provider can hold several accounts
    (two Claude subscriptions), and those must never be merged.
    """
    index: dict[str, list[dict[str, Any]]] = {}
    for account in snapshot.accounts:
        for window in account.windows:
            key = window_series_key(
                account.provider,
                window.label,
                effective_window_minutes(window.label, window.window_minutes),
                window.window_id,
            )
            entries = index.setdefault(key, [])
            existing = next((e for e in entries if account_key(e["account"]) == account_key(account.account)), None)
            if existing is None:
                entries.append(
                    {
                        "provider": canonical_provider(account.provider),
                        "account": account.account,
                        "label": window.label,
                        "resets_at": window.resets_at,
                        "remaining_percent": window.remaining(),
                    }
                )
                continue
            if existing.get("resets_at") is None and window.resets_at is not None:
                existing["resets_at"] = window.resets_at
            if existing.get("remaining_percent") is None and window.remaining() is not None:
                existing["remaining_percent"] = window.remaining()
    return index


def resolve_live_window(
    index: dict[str, list[dict[str, Any]]],
    series_key: str,
    account: str | None,
) -> dict[str, Any] | None:
    """Find the live window for one history record, if it is still live.

    A record that names an account matches only that account — except when the
    sole live entry for the series is anonymous (the collector stopped
    reporting an account name: Codex flipped from its email to none), which is
    the same subscription drifting rather than a sibling. A record with no
    account — OpenUsage's envelope is provider-scoped, not per-account — adopts
    the live identity only when there is exactly one candidate, so a
    multi-account provider never silently borrows a sibling's row. A named
    record never falls back to a differently *named* live account: that is an
    account switch, not drift.
    """
    entries = index.get(series_key) or []
    wanted = account_key(account)
    if wanted:
        exact = next((e for e in entries if account_key(e["account"]) == wanted), None)
        if exact is None and len(entries) == 1 and not account_key(entries[0]["account"]):
            return entries[0]
        return exact
    if len(entries) == 1:
        return entries[0]
    return None


# How far a window's used_percent may read *lower* than an earlier reading of the
# same window and still be the same cycle. OpenUsage reports whole points, so one
# window handed from it to CodexBar's decimals (or back) can differ by nearly a
# point without any reset. A real reset drops by far more.
RESET_CARRY_USED_TOLERANCE = 1.0


@dataclass(frozen=True)
class CarriedReset:
    """A reset time an earlier reading measured, for a window that has since lost it."""

    resets_at: datetime
    # The collector that measured it, and when that reading was collected.
    source: str
    collected_at: datetime


@dataclass
class _CarryTarget:
    """A live window that needs its reset time back, and what the search learned so far."""

    window: QuotaWindow
    series_key: str
    account: str
    # Lowest used_percent met so far, walking back from the live reading.
    floor: float
    # A reading older than this belongs to an earlier cycle of the window.
    oldest: datetime
    found: CarriedReset | None = None
    done: bool = False


def find_carried_resets(snapshot: Snapshot) -> list[tuple[QuotaWindow, CarriedReset]]:
    """The reset time each reset-less, in-use window of ``snapshot`` last had.

    Sources disagree on what a window reports: OpenUsage sends the reset of an
    Antigravity 5-hour window and CodexBar does not. Selection keeps one
    source's rows, so whenever the other wins, an in-use window loses its
    countdown. The last reset an earlier reading measured for that window —
    matched by ``window_series_key`` and account, whichever source reported it
    — is still the best answer, provided it still holds.

    A window qualifies when it has no ``resets_at``, is in use (``used_percent``
    above 0) and has a known duration. Recorded readings are walked newest
    first; the newest one that knew a reset decides, and its reset is carried
    only when

    - it is still in the future at ``snapshot.collected_at``;
    - that reading was in use too: an unused window's reset is only "now plus
      the window length" and slides with every query, so it says nothing;
    - ``used_percent`` never fell since (in that reading or any between, within
      ``RESET_CARRY_USED_TOLERANCE``): a drop means the window reset, and the
      old reset time belongs to the previous cycle.

    Accounts match as in ``resolve_live_window``: a reading never lends its
    reset to a differently named account. A reading older than the window's own
    length is an earlier cycle, so the walk stops there, and it stops at the
    first decision: one bounded pass over the newest files serves every window.
    """
    targets = _carry_targets(snapshot)
    if not targets:
        return []
    index = live_window_index(snapshot)
    by_series: dict[str, dict[str, list[_CarryTarget]]] = {}
    for target in targets:
        by_series.setdefault(target.series_key, {}).setdefault(target.account, []).append(target)
    for collected, data in _prior_readings(min(target.oldest for target in targets), snapshot.collected_at):
        for target in targets:
            if collected < target.oldest:
                target.done = True
        records = data.get("accounts")
        for record in records if isinstance(records, list) else ():
            if isinstance(record, dict):
                _offer_record(record, collected, snapshot.collected_at, index, by_series)
        # Checked here, not at the top: the generator opens the next file to
        # produce the next iteration, so a decision must end the walk first.
        if all(target.done for target in targets):
            break
    return [(target.window, target.found) for target in targets if target.found is not None]


def _carry_targets(snapshot: Snapshot) -> list[_CarryTarget]:
    targets: list[_CarryTarget] = []
    for account in snapshot.accounts:
        for window in account.windows:
            if window.resets_at is not None:
                continue
            used = _used_percent(window.used_percent, window.remaining_percent)
            if used is None or used <= 0:
                continue
            minutes = effective_window_minutes(window.label, window.window_minutes)
            # An unknown duration is no series: its key would pool unrelated windows.
            if minutes is None or minutes <= 0 or _duration_key(minutes) is None:
                continue
            key = window_series_key(account.provider, window.label, minutes, window.window_id)
            oldest = snapshot.collected_at - timedelta(minutes=minutes)
            targets.append(_CarryTarget(window, key, account_key(account.account), used, oldest))
    return targets


def _offer_record(
    record: dict[str, Any],
    collected: datetime,
    now: datetime,
    index: dict[str, list[dict[str, Any]]],
    by_series: dict[str, dict[str, list[_CarryTarget]]],
) -> None:
    """Offer one recorded account row to every target whose series and account it matches."""
    provider = record.get("provider")
    windows = record.get("windows")
    if not isinstance(provider, str) or not isinstance(windows, list):
        return
    recorded_account = record.get("account")
    for window in windows:
        if not isinstance(window, dict):
            continue
        label = window.get("label")
        label = label if isinstance(label, str) else None
        window_id = window.get("window_id")
        window_id = window_id if isinstance(window_id, str) else None
        key = window_series_key(
            provider,
            label,
            effective_window_minutes(label, window.get("window_minutes")),
            window_id,
        )
        series = by_series.get(key)
        if series is None:
            continue
        live = resolve_live_window(index, key, recorded_account if isinstance(recorded_account, str) else None)
        if live is None:
            continue
        for target in series.get(account_key(live["account"]), ()):
            if not target.done:
                _offer_window(target, window, record, collected, now)


def _offer_window(
    target: _CarryTarget,
    window: dict[str, Any],
    record: dict[str, Any],
    collected: datetime,
    now: datetime,
) -> None:
    used = _used_percent(window.get("used_percent"), window.get("remaining_percent"))
    if used is not None:
        if used > target.floor + RESET_CARRY_USED_TOLERANCE:
            target.done = True  # more used then than later: the window reset in between
            return
        target.floor = min(target.floor, used)
    raw_reset = window.get("resets_at")
    resets_at = parse_dt(raw_reset) if isinstance(raw_reset, str) else None
    if resets_at is None:
        return  # this reading never knew the reset; keep walking back
    target.done = True  # the newest reading that knew a reset decides
    if used is None or used <= 0 or resets_at <= now:
        return
    source, measured = _reset_origin(window, record, collected)
    target.found = CarriedReset(resets_at, source, measured)


def _reset_origin(window: dict[str, Any], record: dict[str, Any], collected: datetime) -> tuple[str, datetime]:
    """Who measured a recorded reset, and when.

    A reset that was itself carried forward names the reading that really
    measured it; a collector that only passed it along is not the source.
    """
    carried = window.get("resets_at_carried_from")
    if isinstance(carried, dict):
        source = carried.get("source")
        measured_at = carried.get("collected_at")
        measured = parse_dt(measured_at) if isinstance(measured_at, str) else None
        if isinstance(source, str) and source and measured is not None:
            return source, measured
    source = record.get("source")
    return (source if isinstance(source, str) and source else "unknown"), collected


def _used_percent(used: Any, remaining: Any) -> float | None:
    """A window's consumed share: ``used_percent``, else whatever ``remaining_percent`` leaves."""
    value = coerce_float(used)
    if value is not None:
        return value
    left = coerce_float(remaining)
    return None if left is None else max(0.0, 100.0 - left)


def _prior_readings(oldest: datetime, before: datetime) -> Iterator[tuple[datetime, dict[str, Any]]]:
    """Recorded collections made in ``[oldest, before)``, newest first, each opened only when reached.

    ``load_recent_snapshots`` parses every retained file, which is the cost this
    avoids with thousands on disk. A timestamped name says when it was
    collected, so nothing older than ``oldest`` is ever opened. Any other
    ``*.json`` (``latest.json``, a copied file) is opened to learn its own
    ``collected_at``; a file whose time repeats one already listed is a
    duplicate (``latest.json`` mirrors the newest collection) and is skipped.
    """
    directory = snapshot_dir()
    try:
        names = os.listdir(directory)
    except OSError:
        return
    found: list[tuple[datetime, Path, dict[str, Any] | None]] = []
    # Dropping the colons of the legacy spelling makes name order chronological.
    for name in sorted(names, key=lambda n: n.replace(":", ""), reverse=True):
        if not name.lower().endswith(".json"):
            continue
        path = directory / name
        data: dict[str, Any] | None = None
        stamp = _snapshot_file_time(name)
        if stamp is None:
            data = _read_snapshot_file(path)
            collected = _collected_at(data) if data is not None else None
            if collected is None:
                continue
            stamp = collected.astimezone(timezone.utc)
        elif stamp < oldest:
            break
        found.append((stamp, path, data))
    # At equal times the copy already opened sorts first, so a duplicate is dropped for it.
    found.sort(key=lambda item: (item[0], item[2] is not None), reverse=True)
    previous: datetime | None = None
    for stamp, path, data in found:
        if stamp == previous or not oldest <= stamp < before:
            continue
        if data is None:
            data = _read_snapshot_file(path)
        if data is not None:
            previous = stamp
            yield stamp, data


def _read_snapshot_file(path: Path) -> dict[str, Any] | None:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def _load_strided_snapshots(
    *,
    now: datetime,
    retention_days: int = _DEFAULT_RETENTION_DAYS,
) -> list[dict[str, Any]]:
    """Load retained snapshots across the full window without parsing every file.

    Timestamped filenames encode their collection time, so dense 10-minute
    sampling does not starve multi-day history behind a small ``max_count`` cap:
    keep at most 1 snapshot/hour for the last 2 days (for 5-hour pools),
    1 snapshot/6h for days 2–14, and 1 snapshot/24h beyond that. Unparsed
    filenames (such as test fixtures) are read directly up to a safety cap.
    """
    directory = snapshot_dir()
    if not directory.is_dir():
        return []
    cutoff = now - timedelta(days=retention_days)
    recent_cutoff = now - timedelta(days=2)
    mid_cutoff = now - timedelta(days=14)

    timestamped: list[tuple[datetime, Path]] = []
    unparsed: list[Path] = []
    for entry in directory.iterdir():
        if not entry.is_file() or entry.suffix.lower() != ".json":
            continue
        if entry.name == "latest.json":
            continue
        stamp = _snapshot_file_time(entry.name)
        if stamp is not None:
            timestamped.append((stamp, entry))
        else:
            unparsed.append(entry)

    timestamped.sort(key=lambda item: item[0], reverse=True)
    selected: list[Path] = []
    last_kept: datetime | None = None
    for stamp, path in timestamped:
        if stamp < cutoff:
            break
        if stamp >= recent_cutoff:
            min_gap_s = 3600.0
        elif stamp >= mid_cutoff:
            min_gap_s = 6.0 * 3600.0
        else:
            min_gap_s = 24.0 * 3600.0
        if last_kept is not None and (last_kept - stamp).total_seconds() < min_gap_s:
            continue
        last_kept = stamp
        selected.append(path)

    snapshots: list[dict[str, Any]] = []
    for path in selected + sorted(unparsed, reverse=True)[:200]:
        data = _read_snapshot_file(path)
        if data is None:
            continue
        ts_str = data.get("collected_at")
        if ts_str:
            collected = parse_dt(str(ts_str))
            if collected is None or collected < cutoff:
                continue
        snapshots.append(data)
    return snapshots


def _same_cycle_interval(
    prev_resets: datetime | None,
    curr_resets: datetime | None,
    prev_remaining: float,
    curr_remaining: float,
) -> bool:
    """Whether two consecutive readings belong to the same quota cycle."""
    if curr_remaining > prev_remaining + 1.0:
        return False
    if prev_resets is not None and curr_resets is not None:
        return abs((curr_resets - prev_resets).total_seconds()) <= 1800
    return True


def compute_learned_burn_rates(
    *,
    current: Snapshot,
    retention_days: int = _DEFAULT_RETENTION_DAYS,
    min_snapshots: int = _DEFAULT_MIN_SNAPSHOTS,
) -> dict[str, tuple[float, int]]:
    """Return ``{'provider:pool:duration_kind': (avg_fraction_per_day, sample_count)}``.

    ``avg_fraction_per_day`` is remaining-percent consumed per day / 100
    (e.g. 0.30 means ~30% of the window per day).

    Measures consumption over chronological, non-overlapping same-cycle
    intervals across time-strided history so dense sampling cannot amplify a
    short burst into dozens of correlated samples, genuine idle intervals
    (remaining > 0 and unchanged) dilute active bursts, right-censored empty
    intervals (0% -> 0%) are skipped, and reset boundaries never invent phantom
    end-of-cycle burn.
    """
    now = current.collected_at
    if now.tzinfo is None:
        now = now.replace(tzinfo=timezone.utc)

    history = _load_strided_snapshots(now=now, retention_days=retention_days)
    if len(history) < min_snapshots:
        return {}

    live_index = live_window_index(current)
    if not live_index:
        return {}

    # Per (series_key, live_account_key): chronological (ts, remaining_pct, resets_at).
    series_points: dict[tuple[str, str], dict[datetime, tuple[float, datetime | None]]] = {}
    series_window_minutes: dict[str, int] = {}

    for prev_data in history:
        prev_time = parse_dt(str(prev_data.get("collected_at") or ""))
        if prev_time is None or prev_time >= now:
            continue
        if (now - prev_time).total_seconds() / 86400.0 > retention_days:
            continue
        for prev_account in prev_data.get("accounts") or []:
            provider = canonical_provider(str(prev_account.get("provider") or ""))
            if not provider_in_scope(current, provider):
                continue
            raw_account = prev_account.get("account")
            prev_acc_str = raw_account if isinstance(raw_account, str) else None
            for prev_window in prev_account.get("windows") or []:
                prev_remaining = prev_window.get("remaining_percent")
                if prev_remaining is None:
                    prev_remaining = _remaining_from_used(prev_window.get("used_percent"))
                if prev_remaining is None:
                    continue
                try:
                    prev_remaining_f = float(prev_remaining)
                except (TypeError, ValueError):
                    continue
                window_minutes = effective_window_minutes(prev_window.get("label"), prev_window.get("window_minutes"))
                if not window_minutes or not _duration_key(window_minutes):
                    continue
                pk = window_series_key(
                    provider,
                    str(prev_window.get("label") or ""),
                    window_minutes,
                    prev_window.get("window_id"),
                )
                live = resolve_live_window(live_index, pk, prev_acc_str)
                if live is None:
                    continue
                live_akey = account_key(live["account"])
                series_window_minutes.setdefault(pk, window_minutes)
                resets_raw = prev_window.get("resets_at")
                resets_at = parse_dt(str(resets_raw)) if resets_raw else None
                series_points.setdefault((pk, live_akey), {})[prev_time] = (prev_remaining_f, resets_at)

    # Append current snapshot readings at ``now`` (takes precedence at ``now``).
    for acc in current.accounts:
        provider = canonical_provider(acc.provider)
        if not provider_in_scope(current, provider):
            continue
        akey = account_key(acc.account)
        for window in acc.windows:
            rem = window.remaining()
            if rem is None:
                continue
            window_minutes = effective_window_minutes(window.label, window.window_minutes)
            if not window_minutes or not _duration_key(window_minutes):
                continue
            pk = window_series_key(provider, window.label, window_minutes, window.window_id)
            series_window_minutes[pk] = window_minutes
            resets_at = window.resets_at
            if resets_at is not None and resets_at.tzinfo is None:
                resets_at = resets_at.replace(tzinfo=timezone.utc)
            series_points.setdefault((pk, akey), {})[now] = (float(rem), resets_at)

    # Aggregate consecutive same-cycle intervals per series_key across accounts.
    # Each entry holds (weighted_consumed_pct, weighted_days, raw_days).
    aggregated: dict[str, list[float]] = {}
    for (pk, _akey), by_ts in series_points.items():
        if len(by_ts) < 2:
            continue
        wm = series_window_minutes[pk]
        win_days = wm / 1440.0
        max_gap_days = min(max(win_days, 1.0), 7.0)
        half_life_days = 30.0 if wm >= 28 * 1440 else 14.0

        ordered = sorted(by_ts.items(), key=lambda item: item[0])
        w_consumed = 0.0
        w_days = 0.0
        raw_days = 0.0
        for (t_a, (r_a, ra_a)), (t_b, (r_b, ra_b)) in zip(ordered, ordered[1:], strict=False):
            dt_days = (t_b - t_a).total_seconds() / 86400.0
            if dt_days <= 0.0 or dt_days > max_gap_days:
                continue
            if not _same_cycle_interval(ra_a, ra_b, r_a, r_b):
                continue
            # Already exhausted throughout the interval: right-censored, cannot burn.
            if r_a <= 0.0 and r_b <= 0.0:
                continue
            consumed = max(0.0, r_a - r_b)
            age_days = max(0.0, (now - t_b).total_seconds() / 86400.0 + dt_days / 2.0)
            decay = math.pow(0.5, age_days / half_life_days)
            w_consumed += consumed * decay
            w_days += dt_days * decay
            raw_days += dt_days
        if raw_days > 0.0 and w_days > 0.0:
            acc_totals = aggregated.setdefault(pk, [0.0, 0.0, 0.0])
            acc_totals[0] += w_consumed
            acc_totals[1] += w_days
            acc_totals[2] += raw_days

    rates: dict[str, tuple[float, int]] = {}
    for pk, (w_consumed, w_days, raw_days) in aggregated.items():
        wm = series_window_minutes[pk]
        win_days = wm / 1440.0
        min_span_days = min(0.5, win_days * 0.5)
        if raw_days < min_span_days or w_days <= 0.0:
            continue
        avg_burn_pct = w_consumed / w_days
        unit_days = 1.0 if wm >= 1440 else max(win_days, 1.0 / 24.0)
        effective_n = max(1, round(raw_days / unit_days))
        rates[pk] = (avg_burn_pct / 100.0, effective_n)
    return rates


def compute_learned_flexibility(
    *,
    current: Snapshot,
    retention_days: int = _DEFAULT_RETENTION_DAYS,
    min_snapshots: int = _DEFAULT_MIN_SNAPSHOTS,
) -> dict[str, float]:
    rates = compute_learned_burn_rates(
        current=current,
        retention_days=retention_days,
        min_snapshots=min_snapshots,
    )
    return {k: _burn_rate_to_flexibility(rate * 100.0) for k, (rate, _n) in rates.items()}


def _burn_rate_to_flexibility(burn_rate_pct_per_day: float) -> float:
    if burn_rate_pct_per_day >= 80:
        return 1.0
    if burn_rate_pct_per_day >= 40:
        return 0.7 + 0.3 * (burn_rate_pct_per_day - 40) / 40
    if burn_rate_pct_per_day >= 10:
        return 0.25 + 0.45 * (burn_rate_pct_per_day - 10) / 30
    if burn_rate_pct_per_day >= 2:
        return 0.05 + 0.20 * (burn_rate_pct_per_day - 2) / 8
    return 0.0


def merge_learned_flexibility(
    base_flex: float,
    series_key: str,
    learned: dict[str, float],
) -> float:
    if not series_key or not learned:
        return base_flex
    learned_flex = learned.get(series_key)
    # Exact provider match only — never blend another provider's rate for the
    # same duration bucket (Grok weekly ≠ Codex weekly).
    if learned_flex is None:
        return base_flex
    return 0.3 * learned_flex + 0.7 * base_flex


def chronic_waste_summary(
    *,
    current: Snapshot,
    retention_days: int = _DEFAULT_RETENTION_DAYS,
) -> list[dict[str, Any]]:
    history = load_recent_snapshots(retention_days=retention_days)
    if len(history) < _DEFAULT_MIN_SNAPSHOTS:
        return []

    live = live_window_index(current)

    # samples: list of (resets_at_key, remaining) — at most one per cycle.
    # Keyed by (series, account): one provider can hold several subscriptions
    # and their windows must not average together.
    wasted: dict[tuple[str, str], dict[str, Any]] = {}

    for prev_data in _within_lookback(history, _DEFAULT_LOOKBACK_DAYS):
        ts_str = prev_data.get("collected_at", "")
        try:
            prev_time = datetime.fromisoformat(ts_str)
            if prev_time.tzinfo is None:
                prev_time = prev_time.replace(tzinfo=timezone.utc)
        except ValueError:
            continue

        for prev_account in prev_data.get("accounts") or []:
            provider = canonical_provider(str(prev_account.get("provider") or ""))
            if not provider_in_scope(current, provider):
                continue
            for prev_window in prev_account.get("windows") or []:
                label = str(prev_window.get("label") or "")
                window_minutes = effective_window_minutes(label, prev_window.get("window_minutes"))
                if not window_minutes or window_minutes > 360:
                    continue
                prev_remaining = prev_window.get("remaining_percent")
                if prev_remaining is None:
                    prev_remaining = _remaining_from_used(prev_window.get("used_percent"))
                if prev_remaining is None:
                    continue

                prev_window_id = prev_window.get("window_id")
                prev_window_id = prev_window_id if isinstance(prev_window_id, str) else None
                key = window_series_key(provider, label, window_minutes, prev_window_id)
                # An anonymous row adopts the live account when that is
                # unambiguous, so one subscription seen by two collectors stays
                # one series instead of forking on the missing account.
                live_entry = resolve_live_window(live, key, prev_account.get("account"))
                account = prev_account.get("account") or (live_entry or {}).get("account")
                resets_key = str(prev_window.get("resets_at") or "") or f"unknown:{ts_str}"
                bucket = wasted.setdefault(
                    (key, account_key(account)),
                    {
                        "provider": provider,
                        "account": account,
                        "label": label,
                        "window_minutes": int(window_minutes),
                        # resets_at -> (remaining, collected_at); most recent wins
                        "by_reset": {},
                    },
                )
                # history is newest-first; keep first sample per resets_at
                if resets_key not in bucket["by_reset"]:
                    bucket["by_reset"][resets_key] = (float(prev_remaining), prev_time)

    result: list[dict[str, Any]] = []
    for (key, _acct_key), data in wasted.items():
        by_reset: dict[str, tuple[float, datetime | None]] = data["by_reset"]
        cycles = _group_into_reset_cycles(by_reset, data["window_minutes"])
        if len(cycles) < 2:
            continue
        # One figure per cycle, so a window sampled 50 times in one cycle does
        # not outvote a cycle we happened to observe once.
        samples = [sum(values) / len(values) for values in cycles]
        avg = sum(samples) / len(samples)
        # Report the live row's identity when this series still exists, so a
        # history line names the same account and label as the live lines above it.
        live_entry = resolve_live_window(live, key, data["account"]) or {}
        result.append(
            {
                "provider": live_entry.get("provider") or data["provider"],
                "account": live_entry.get("account") or data["account"],
                "label": live_entry.get("label") or data["label"],
                "window_key": key,
                "avg_remaining_pct": round(avg, 1),
                "sample_count": len(samples),
            }
        )
    result.sort(key=lambda x: (-x["avg_remaining_pct"], x["window_key"], account_key(x["account"])))
    return result


def _within_lookback(history: list[dict[str, Any]], days: int) -> list[dict[str, Any]]:
    """Snapshots collected within ``days`` of the newest one.

    Replaces a fixed ``history[:7]`` slice, which was a count of *files* and so
    meant "the last 9 minutes" at a 90-second collection cadence and "the last
    week" at a daily one. Anchored to the newest snapshot rather than to now so
    a stale history directory still yields a usable window.
    """
    if not history:
        return []
    # Scan for the newest rather than trusting position: load_recent_snapshots
    # sorts by *filename*, which is newest-first only because real snapshots are
    # named by ISO timestamp.
    stamps = [stamp for stamp in (_collected_at(data) for data in history) if stamp is not None]
    if not stamps:
        return history
    cutoff = max(stamps) - timedelta(days=days)
    kept: list[dict[str, Any]] = []
    for data in history:
        stamp = _collected_at(data)
        if stamp is None or stamp >= cutoff:
            kept.append(data)
    return kept


def _collected_at(data: dict[str, Any]) -> datetime | None:
    try:
        stamp = datetime.fromisoformat(str(data.get("collected_at") or ""))
    except ValueError:
        return None
    return stamp.replace(tzinfo=timezone.utc) if stamp.tzinfo is None else stamp


def _group_into_reset_cycles(
    by_reset: dict[str, tuple[float, datetime | None]],
    window_minutes: int,
) -> list[list[float]]:
    """Cluster observations into distinct reset cycles.

    Keying on the raw ``resets_at`` string counted *collections*, not cycles:
    most providers report a sliding reset recomputed on every poll, so seven
    snapshots ten minutes apart produced seven distinct timestamps and the
    report claimed "over 7 cycles" for a 5-hour window.

    Each observation is anchored to its reset time, or to when it was collected
    when the provider reports no reset at all. Two observations belong to the
    same cycle when their anchors sit closer together than half a window:
    within one cycle a sliding reset drifts only by the gap between polls, while
    genuine consecutive cycles are a full window apart. Half a window separates
    those cleanly at any realistic polling cadence.
    """
    anchored: list[tuple[datetime, float]] = []
    unanchored: list[float] = []
    for raw, (remaining, collected) in by_reset.items():
        stamp: datetime | None = None
        if not raw.startswith("unknown:"):
            try:
                parsed = datetime.fromisoformat(raw)
            except ValueError:
                parsed = None
            if parsed is not None:
                stamp = parsed.replace(tzinfo=timezone.utc) if parsed.tzinfo is None else parsed
        if stamp is None:
            stamp = collected
        if stamp is None:
            unanchored.append(remaining)
            continue
        anchored.append((stamp, remaining))

    cycles: list[list[float]] = []
    threshold = timedelta(minutes=max(1, window_minutes) / 2.0)
    previous: datetime | None = None
    for stamp, remaining in sorted(anchored, key=lambda item: item[0]):
        if previous is None or stamp - previous > threshold:
            cycles.append([])
        cycles[-1].append(remaining)
        previous = stamp
    # No timestamp of any kind: these cannot be told apart, so at most one cycle.
    if unanchored:
        cycles.append(unanchored)
    return cycles


def _normalize_label_for_match(label: str) -> str:
    return label.strip().casefold().replace("-", " ").replace("_", " ")


def _remaining_from_used(used: Any) -> float | None:
    if used is None:
        return None
    try:
        return max(0.0, 100.0 - float(used))
    except (TypeError, ValueError):
        return None


def _find_current_remaining(
    snapshot: Snapshot,
    prev_account: dict[str, Any],
    prev_window: dict[str, Any],
    *,
    match_resets: bool = True,
) -> float | None:
    prev_provider = canonical_provider(str(prev_account.get("provider") or ""))
    # Anonymous rows store an explicit null, so `.get("account", "")` would
    # stringify to "none" and never match a live account of None.
    prev_account_id = str(prev_account.get("account") or "").strip().lower()
    prev_label = _normalize_label_for_match(str(prev_window.get("label") or ""))
    prev_resets = prev_window.get("resets_at") or ""

    exact: list[float] = []
    anonymous: list[float] = []
    for acc in snapshot.accounts:
        if canonical_provider(acc.provider) != prev_provider:
            continue
        acc_id = (acc.account or "").strip().lower()
        for w in acc.windows:
            if _normalize_label_for_match(w.label) != prev_label:
                continue
            if match_resets and prev_resets:
                w_resets = w.resets_at.isoformat() if w.resets_at else ""
                if w_resets != prev_resets:
                    continue
            val = w.remaining()
            if val is None:
                val = _remaining_from_used(w.used_percent)
            if val is None:
                continue
            if acc_id == prev_account_id:
                exact.append(val)
            elif not prev_account_id or not acc_id:
                # One side never reported an account (OpenUsage's envelope is
                # provider-scoped). Usable, but only when unambiguous — a
                # multi-account provider must not silently borrow a sibling's row.
                anonymous.append(val)
    if exact:
        return exact[0]
    if len(anonymous) == 1:
        return anonymous[0]
    return None


def _duration_key(window_minutes: Any) -> str | None:
    if window_minutes is None:
        return None
    try:
        m = int(window_minutes)
    except (TypeError, ValueError):
        return None
    if m <= 360:
        return "5h"
    if m <= 10080:
        return "weekly"
    if m <= 44640:
        return "monthly"
    return None


def _untimestamped_snapshot_counts(path: Path, cutoff: datetime) -> bool:
    """Whether a ``*.json`` with no time in its name is a retained snapshot.

    Same rule as ``load_recent_snapshots``: a missing ``collected_at`` still
    counts, an unreadable one does not, and an older one does not.
    """
    data = _read_snapshot_file(path)
    if data is None:
        return False
    raw = data.get("collected_at")
    if not raw:
        return True
    try:
        collected = datetime.fromisoformat(str(raw))
    except ValueError:
        return False
    if collected.tzinfo is None:
        collected = collected.replace(tzinfo=timezone.utc)
    return collected >= cutoff


def count_snapshots(*, retention_days: int = _DEFAULT_RETENTION_DAYS, max_count: int = 10_000) -> int:
    """How many retained snapshot files are on disk.

    Timestamped names are counted from the filename, not by parsing JSON.
    ``latest.json`` is a copy of the newest sample, not another sample. A
    ``*.json`` whose name has no timestamp is opened and judged by
    ``collected_at``.
    """
    if max_count <= 0:
        return 0
    directory = snapshot_dir()
    try:
        names = os.listdir(directory)
    except OSError:
        return 0
    cutoff = utcnow() - timedelta(days=retention_days)
    counted = 0
    for name in names:
        if not name.lower().endswith(".json") or name == "latest.json":
            continue
        stamp = _snapshot_file_time(name)
        if stamp is None:
            if not _untimestamped_snapshot_counts(directory / name, cutoff):
                continue
        elif stamp < cutoff:
            continue
        counted += 1
        if counted >= max_count:
            return counted
    return counted


def should_persist_snapshots(analysis_cfg: dict[str, Any] | None = None) -> bool:
    """Whether this run should write a snapshot file.

    Explicit ``persist_snapshots: true`` always saves. ``learn_from_history``
    ``true`` or ``auto`` also saves (so auto can accumulate until learning
    activates). Explicit ``learn_from_history: false`` does not force persist.
    """
    cfg = analysis_cfg or {}
    if cfg.get("persist_snapshots"):
        return True
    raw = cfg.get("learn_from_history", "auto")
    if raw is False:
        return False
    if isinstance(raw, str) and raw.strip().lower() in {"false", "no", "off", "0"}:
        return False
    # true / auto / unrecognized → persist so history can become useful
    return True


def should_learn_from_history(analysis_cfg: dict[str, Any] | None = None) -> bool:
    """Whether history should influence scoring/alerts this run.

    ``learn_from_history`` values:
    - ``true`` / ``"true"`` — always attempt learning
    - ``false`` / ``"false"`` — never
    - ``"auto"`` (default) — learn once retained snapshot count >= min (2)
    """
    cfg = analysis_cfg or {}
    raw = cfg.get("learn_from_history", "auto")
    if isinstance(raw, bool):
        return raw
    if isinstance(raw, str):
        key = raw.strip().lower()
        if key in {"true", "yes", "on", "1"}:
            return True
        if key in {"false", "no", "off", "0"}:
            return False
        # "auto" and any other unrecognized string → auto
    try:
        retention = int(cfg.get("snapshot_retention_days") or _DEFAULT_RETENTION_DAYS)
    except (TypeError, ValueError):
        retention = _DEFAULT_RETENTION_DAYS
    return count_snapshots(retention_days=retention, max_count=_DEFAULT_MIN_SNAPSHOTS) >= _DEFAULT_MIN_SNAPSHOTS


def history_status_line(*, analysis_cfg: dict[str, Any] | None = None) -> str:
    """One-line status for --full / docs: snapshot count and learning flag."""
    cfg = analysis_cfg or {}
    try:
        retention = int(cfg.get("snapshot_retention_days") or _DEFAULT_RETENTION_DAYS)
    except (TypeError, ValueError):
        retention = _DEFAULT_RETENTION_DAYS
    n = count_snapshots(retention_days=retention)
    raw = cfg.get("learn_from_history", "auto")
    if isinstance(raw, bool):
        mode = "on" if raw else "off"
    elif isinstance(raw, str) and raw.strip().lower() in {"false", "no", "off", "0"}:
        mode = "off"
    elif isinstance(raw, str) and raw.strip().lower() in {"true", "yes", "on", "1"}:
        mode = "on"
    else:
        # auto
        active = n >= _DEFAULT_MIN_SNAPSHOTS
        mode = f"auto/{'on' if active else 'waiting'}"
    noun = "snapshot" if n == 1 else "snapshots"
    return f"History: {n} {noun} in {snapshot_dir()} (learning {mode})"


def late_cycle_remaining_summary(
    *,
    retention_days: int = _DEFAULT_RETENTION_DAYS,
    late_elapsed_min: float = 0.70,
    min_samples: int = 2,
    current: Snapshot | None = None,
) -> list[dict[str, Any]]:
    """Average remaining% when observed late in a cycle (proxy for waste at reset).

    Uses historical windows with known ``resets_at`` + ``window_minutes`` where
    elapsed fraction ≥ ``late_elapsed_min``. Groups by provider + duration kind.
    """
    history = load_recent_snapshots(retention_days=retention_days, max_count=10_000)
    if len(history) < _DEFAULT_MIN_SNAPSHOTS:
        return []

    buckets: dict[str, list[float]] = {}
    meta: dict[str, dict[str, str]] = {}

    for prev_data in history:
        ts_str = prev_data.get("collected_at", "")
        try:
            obs_time = datetime.fromisoformat(str(ts_str))
            if obs_time.tzinfo is None:
                obs_time = obs_time.replace(tzinfo=timezone.utc)
        except ValueError:
            continue

        for prev_account in prev_data.get("accounts") or []:
            provider = canonical_provider(str(prev_account.get("provider") or ""))
            if not provider_in_scope(current, provider):
                continue
            for prev_window in prev_account.get("windows") or []:
                remaining = prev_window.get("remaining_percent")
                if remaining is None:
                    remaining = _remaining_from_used(prev_window.get("used_percent"))
                if remaining is None:
                    continue
                try:
                    rem_f = float(remaining)
                except (TypeError, ValueError):
                    continue
                minutes = effective_window_minutes(prev_window.get("label"), prev_window.get("window_minutes"))
                duration_key = _duration_key(minutes)
                if not duration_key:
                    continue
                resets_raw = prev_window.get("resets_at")
                if not resets_raw or not minutes:
                    continue
                try:
                    resets_at = datetime.fromisoformat(str(resets_raw).replace("Z", "+00:00"))
                    if resets_at.tzinfo is None:
                        resets_at = resets_at.replace(tzinfo=timezone.utc)
                    m = int(minutes)
                except (TypeError, ValueError):
                    continue
                if m <= 0:
                    continue
                t_left_days = (resets_at - obs_time).total_seconds() / 86400.0
                d_days = m / 1440.0
                if d_days <= 0:
                    continue
                # Past reset → treat as cycle end sample if remaining was still high.
                if t_left_days < 0:
                    elapsed = 1.0
                else:
                    elapsed = min(1.0, max(0.0, 1.0 - t_left_days / d_days))
                if elapsed < late_elapsed_min:
                    continue
                pk = f"{provider}:{duration_key}"
                buckets.setdefault(pk, []).append(rem_f)
                meta[pk] = {"provider": provider, "duration_kind": duration_key}

    result: list[dict[str, Any]] = []
    for pk, samples in buckets.items():
        if len(samples) < min_samples:
            continue
        avg = sum(samples) / len(samples)
        result.append(
            {
                "provider": meta[pk]["provider"],
                "duration_kind": meta[pk]["duration_kind"],
                "avg_remaining_pct": round(avg, 1),
                "sample_count": len(samples),
            }
        )
    result.sort(key=lambda x: x["avg_remaining_pct"], reverse=True)
    return result


def history_insights(
    snapshot: Snapshot,
    *,
    analysis_cfg: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Structured history insights for JSON / docs (additive contract).

    Empty-ish when learning is off or history is thin.
    """
    cfg = analysis_cfg or {}
    try:
        retention = int(cfg.get("snapshot_retention_days") or _DEFAULT_RETENTION_DAYS)
    except (TypeError, ValueError):
        retention = _DEFAULT_RETENTION_DAYS

    n = count_snapshots(retention_days=retention)
    learning = should_learn_from_history(cfg)
    out: dict[str, Any] = {
        "snapshot_count": n,
        "learning_active": learning,
        "retention_days": retention,
        "learned_burn_rates": {},
        "chronic_underuse": [],
        "usually_left_late_cycle": [],
        "burn_candidates_from_history": [],
    }
    if not learning:
        return out

    rates = compute_learned_burn_rates(current=snapshot, retention_days=retention)
    out["learned_burn_rates"] = {
        key: {"fraction_per_day": round(rate, 4), "sample_count": n_samples}
        for key, (rate, n_samples) in sorted(rates.items())
    }
    out["chronic_underuse"] = chronic_waste_summary(current=snapshot, retention_days=retention)
    late = late_cycle_remaining_summary(retention_days=retention, current=snapshot)
    out["usually_left_late_cycle"] = late
    # History-taught "burn soon" candidates: high remaining late in prior cycles.
    candidates = [
        item
        for item in late
        if float(item.get("avg_remaining_pct") or 0) >= 40.0 and int(item.get("sample_count") or 0) >= 2
    ]
    out["burn_candidates_from_history"] = candidates[:8]
    return out


def format_learned_burn_rate_label(key: str) -> str:
    """Human label for a learned-burn series key (``provider:pool:duration``)."""
    from aiuse.analysis.pace import pool_scope_label
    from aiuse.models import provider_display_name

    parts = key.split(":")
    if len(parts) < 3:
        return key
    provider_slug = parts[0]
    duration = parts[-1]
    pool_slug = ":".join(parts[1:-1])
    name = provider_display_name(provider_slug)
    scope = pool_scope_label(pool_slug)
    if scope and pool_slug != "-":
        return f"{name} {scope} ({duration})"
    if pool_slug not in ("", "-"):
        return f"{name} {pool_slug.replace('_', ' ')} ({duration})"
    return f"{name} ({duration})"


def history_section_lines(
    snapshot: Snapshot,
    *,
    analysis_cfg: dict[str, Any] | None = None,
) -> list[str]:
    """Plain-text body lines for the ``## History`` block on ``--full``."""
    from aiuse.models import provider_display_name

    cfg = analysis_cfg or {}
    try:
        retention = int(cfg.get("snapshot_retention_days") or _DEFAULT_RETENTION_DAYS)
    except (TypeError, ValueError):
        retention = _DEFAULT_RETENTION_DAYS

    lines: list[str] = [history_status_line(analysis_cfg=cfg)]
    recent = load_recent_snapshots(retention_days=retention, max_count=10_000)
    if recent:
        times: list[datetime] = []
        for item in recent:
            ts = item.get("collected_at")
            if not ts:
                continue
            try:
                dt = datetime.fromisoformat(str(ts))
                if dt.tzinfo is None:
                    dt = dt.replace(tzinfo=timezone.utc)
                times.append(dt)
            except ValueError:
                continue
        if times:
            oldest, newest = min(times), max(times)
            span_h = max(0.0, (newest - oldest).total_seconds() / 3600.0)
            if span_h >= 48:
                span_s = f"{span_h / 24.0:.1f}d"
            else:
                span_s = f"{span_h:.0f}h"
            lines.append(
                f"  span: {format_clock(oldest, date=True)} → "
                f"{format_clock(newest, date=True)} ({span_s}, {len(times)} files)"
            )
            lines.append(f"  retention: {retention}d (config snapshot_retention_days)")

    if not should_learn_from_history(cfg):
        raw = cfg.get("learn_from_history", "auto")
        explicitly_off = raw is False or (isinstance(raw, str) and raw.strip().lower() in {"false", "no", "off", "0"})
        if explicitly_off:
            lines.append("  Learning disabled (learn_from_history: false).")
        else:
            n = len(recent)
            need = max(0, _DEFAULT_MIN_SNAPSHOTS - n)
            lines.append(
                f"  Learning waits for {need} more snapshot{'s' if need != 1 else ''} (need {_DEFAULT_MIN_SNAPSHOTS}+)."
            )
        return lines

    rates = compute_learned_burn_rates(current=snapshot, retention_days=retention)
    if rates:
        lines.append("  Learned burn rates (blended into pace when present):")
        for key, (rate, n) in sorted(rates.items()):
            label = format_learned_burn_rate_label(key)
            lines.append(f"    · {label}: ~{rate * 100:.0f}%/day ({n} sample{'s' if n != 1 else ''})")
    else:
        lines.append("  No learned burn rates yet (need enough same-window samples across time).")

    late = late_cycle_remaining_summary(retention_days=retention, current=snapshot)
    if late:
        lines.append("  Usually left late in cycle (≥70% elapsed; proxy for waste at reset):")
        for item in late[:8]:
            name = provider_display_name(str(item["provider"]))
            lines.append(
                f"    · {name} {item['duration_kind']}: ~{item['avg_remaining_pct']:.0f}% left "
                f"avg ({item['sample_count']} late sample{'s' if item['sample_count'] != 1 else ''})"
            )
        burnish = [i for i in late if float(i["avg_remaining_pct"]) >= 40.0][:5]
        if burnish:
            lines.append("  History suggests burning these (often leftover late in window):")
            for item in burnish:
                name = provider_display_name(str(item["provider"]))
                lines.append(
                    f"    · {name} {item['duration_kind']} — usually ~{item['avg_remaining_pct']:.0f}% left late"
                )

    chronic = chronic_waste_summary(current=snapshot, retention_days=retention)
    if chronic:
        lines.append("  Chronic underuse (short windows, multiple reset cycles):")
        for item in chronic[:8]:
            name = provider_display_name(str(item["provider"]))
            # Two subscriptions on one provider are separate rows; without the
            # account they would read as the same line printed twice.
            who = item.get("account")
            subject = f"{name} · {who}" if who else name
            lines.append(
                f"    · {subject} {item['label']}: {item['avg_remaining_pct']:.0f}% left avg "
                f"over {item['sample_count']} cycles"
            )
    elif rates or late:
        lines.append("  No chronic short-window underuse detected yet.")
    return lines
