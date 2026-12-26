"""Durable rate-gate evidence: the omp shared-Claude-window latch.

Five display-layer patches (8373bd5, db4a6e9, c65e51a, 180a79f, 018bcfc) each
re-derived the omp gate from whatever Claude quota data happened to be present
at that moment, and every input blink — the omp row vanishing from a snapshot,
cswap going stale, one headroom reading — silently ungated omp while Anthropic
was still answering 429 (2026-10-21..22). This module makes an observed gate
durable: evidence is recorded when seen and keeps omp gated until its own
reset passes, whatever later readings say (fail closed). Two evidence sources,
strongest first:

1. ``omp-429-anthropic`` — an actual 429 from ``api.anthropic.com`` in omp's
   own logs, with Anthropic's ``retry-after`` (via ``omp_rate_events``).
   Nothing downstream may clear it; only its deadline (or ``gate clear``).
2. ``claude-shared-window`` — every observed Claude account's shared
   weekly/monthly window exhausted with a future reset (the schema-1.4 rule).

A scraper headroom reading can no longer clear recorded evidence; missing
Claude data can no longer prevent a recorded gate from applying. Semantics
reviewed by codex gpt-6-astra 2026-10-22 (see docs/handoffs for the chain):
evidence records stay individually invalidable, deadlines are computed from
event time, and a manual clear writes a tombstone so replaying old logs cannot
recreate the cleared gate.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

GATE_GRACE_SECONDS = 120.0
# Longest block any source may claim (monthly windows are ~31d; a weekly
# reset is 7d). Longer spans are rejected outright, never clamped — a clamped
# deadline invents a block that replay would keep extending.
_MAX_BLOCK_SPAN = timedelta(days=32)
_MAX_EVIDENCE_RECORDS = 50
_PRUNE_AFTER = timedelta(days=1)
_DEFAULT_STORE = "~/.local/state/aiuse/rate-gates.json"

GATED_PROVIDERS = ("omp",)


def store_path() -> Path:
    override = os.environ.get("AIUSE_RATE_GATE_STORE")
    if override:
        return Path(override)
    return Path(os.path.expanduser(_DEFAULT_STORE))


def _empty_store() -> dict[str, Any]:
    return {"schema_version": 1, "gates": {}}


def load_store(path: str | Path | None = None) -> dict[str, Any]:
    """The evidence store; a missing or corrupt file reads as empty.

    Corrupt state must not fabricate a gate, and must not wedge the gate
    either: the next recorded evidence replaces the file.
    """
    target = Path(path) if path is not None else store_path()
    try:
        data = json.loads(target.read_text("utf-8"))
    except (OSError, ValueError, RecursionError):
        return _empty_store()
    gates = data.get("gates") if isinstance(data, dict) else None
    if not isinstance(gates, dict):
        return _empty_store()
    return {"schema_version": 1, "gates": gates}


def _write_store(store: dict[str, Any], path: str | Path | None) -> bool:
    target = Path(path) if path is not None else store_path()
    try:
        target.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        fd, tmp_name = tempfile.mkstemp(dir=target.parent, prefix=f".{target.name}.", suffix=".tmp")
        tmp = Path(tmp_name)
        fd_owned = True
        try:
            os.fchmod(fd, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                fd_owned = False
                json.dump(store, handle, indent=1, sort_keys=True, ensure_ascii=True)
                handle.write("\n")
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(tmp, target)
        except BaseException:
            if fd_owned:
                try:
                    os.close(fd)
                except OSError:
                    pass
            try:
                tmp.unlink(missing_ok=True)
            except OSError:
                pass
            raise
    except OSError:
        return False  # the in-process decision still applies; only durability is lost
    return True


def _normalize_utc(dt: datetime) -> datetime:
    return dt.replace(tzinfo=timezone.utc) if dt.tzinfo is None else dt


def _parse(value: object) -> datetime | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed


def record_evidence(
    provider: str,
    *,
    resets_at: datetime,
    observed_at: datetime,
    source: str,
    event_id: str,
    note: str = "",
    now: datetime | None = None,
    path: str | Path | None = None,
) -> bool:
    """Merge one evidence record; True when the store changed.

    Idempotent by ``event_id`` — steady-state re-reads of an unchanged gate
    do not rewrite the file. Rejects already-expired and implausibly long
    blocks rather than clamping them.
    """
    moment = _normalize_utc(now) if now is not None else datetime.now(timezone.utc)
    resets_at = _normalize_utc(resets_at)
    observed_at = _normalize_utc(observed_at)
    try:
        reset_deadline = resets_at + timedelta(seconds=GATE_GRACE_SECONDS)
        keep_after = moment - _PRUNE_AFTER
    except OverflowError:
        return False
    if reset_deadline <= moment:
        return False
    if resets_at - observed_at > _MAX_BLOCK_SPAN:
        return False
    if observed_at - moment > timedelta(minutes=5):
        return False
    if provider == "omp" and source == "claude-shared-window":
        from aiuse.omp_rate_events import omp_has_active_api_key

        if omp_has_active_api_key(now=moment):
            return False
    store = load_store(path)
    gate = store["gates"].get(provider)
    if not isinstance(gate, dict):
        gate = {"cleared_through": None, "evidence": []}
        store["gates"][provider] = gate
    evidence = gate.setdefault("evidence", [])
    if not isinstance(evidence, list):
        evidence = []
        gate["evidence"] = evidence
    if any(str(e.get("event_id") or "") == event_id for e in evidence if isinstance(e, dict)):
        return False
    evidence.append(
        {
            "event_id": event_id,
            "source": source,
            "observed_at": observed_at.isoformat(),
            "resets_at": resets_at.isoformat(),
            "note": note,
        }
    )
    kept = [e for e in evidence if isinstance(e, dict) and (_parse(e.get("resets_at")) or moment) >= keep_after]
    kept.sort(key=lambda e: str(e.get("observed_at") or ""))
    gate["evidence"] = kept[-_MAX_EVIDENCE_RECORDS:]
    return _write_store(store, path)


def active_gate(
    provider: str,
    *,
    now: datetime | None = None,
    path: str | Path | None = None,
) -> dict[str, Any] | None:
    """The strongest unexpired evidence record for ``provider``, or None.

    A tombstoned clear (``cleared_through``) suppresses evidence observed at
    or before it, so replaying an old log after ``gate clear`` stays cleared
    while a genuinely new refusal re-gates.
    """
    moment = _normalize_utc(now) if now is not None else datetime.now(timezone.utc)
    gate = load_store(path)["gates"].get(provider)
    if not isinstance(gate, dict):
        return None
    evidence = gate.get("evidence")
    if not isinstance(evidence, list):
        return None
    cleared_through = _parse(gate.get("cleared_through"))
    best: dict[str, Any] | None = None
    best_reset: datetime | None = None
    for entry in evidence:
        if not isinstance(entry, dict):
            continue
        resets_at = _parse(entry.get("resets_at"))
        observed_at = _parse(entry.get("observed_at"))
        if resets_at is None or observed_at is None:
            continue
        try:
            reset_deadline = resets_at + timedelta(seconds=GATE_GRACE_SECONDS)
        except OverflowError:
            continue
        if reset_deadline <= moment:
            continue
        if cleared_through is not None and observed_at <= cleared_through:
            continue
        if provider == "omp" and entry.get("source") == "claude-shared-window":
            from aiuse.omp_rate_events import omp_has_active_api_key

            if omp_has_active_api_key(now=moment):
                continue
        if best_reset is None or resets_at > best_reset:
            best = dict(entry)
            best_reset = resets_at
    if best is not None:
        best["grace_seconds"] = GATE_GRACE_SECONDS
    return best


def clear_gate(
    provider: str,
    *,
    now: datetime | None = None,
    path: str | Path | None = None,
) -> bool:
    """Tombstone the gate: evidence observed so far stays suppressed."""
    moment = _normalize_utc(now) if now is not None else datetime.now(timezone.utc)
    store = load_store(path)
    gate = store["gates"].get(provider)
    if not isinstance(gate, dict):
        return False
    cleared_through = _parse(gate.get("cleared_through"))
    if cleared_through is not None and cleared_through >= moment:
        return False
    gate["cleared_through"] = moment.isoformat()
    return _write_store(store, path)


def ingest_omp_log_evidence(
    *,
    log_dir: str | Path | None = None,
    now: datetime | None = None,
    path: str | Path | None = None,
) -> int:
    """Record every omp-log Anthropic 429 as gate evidence; count new records."""
    from aiuse.omp_rate_events import scan_omp_rate_limit_events

    recorded = 0
    for event in scan_omp_rate_limit_events(log_dir=log_dir, now=now):
        changed = record_evidence(
            "omp",
            resets_at=event.resets_at,
            observed_at=event.observed_at,
            source="omp-429-anthropic",
            event_id=event.event_id,
            note=f"Anthropic 429 retry-after {event.retry_after_seconds:g}s (omp log {Path(event.log_path).name})",
            now=now,
            path=path,
        )
        recorded += 1 if changed else 0
    return recorded


def gate_status(
    *,
    now: datetime | None = None,
    path: str | Path | None = None,
) -> dict[str, Any]:
    """Machine-readable latch state for every provider with a store entry."""
    moment = _normalize_utc(now) if now is not None else datetime.now(timezone.utc)
    store = load_store(path)
    providers: dict[str, Any] = {}
    for provider in sorted(k for k in store["gates"] if isinstance(k, str)):
        active = active_gate(provider, now=moment, path=path)
        entry: dict[str, Any] = {
            "provider": provider,
            "gated": active is not None,
            "resets_at": (active or {}).get("resets_at"),
        }
        if active is not None:
            entry["source"] = active.get("source")
            entry["observed_at"] = active.get("observed_at")
            entry["event_id"] = active.get("event_id")
            entry["note"] = active.get("note")
            entry["grace_seconds"] = active.get("grace_seconds")
        providers[provider] = entry
    from aiuse import __version__

    return {
        "schema_version": 1,
        # The build that evaluated these gates (a live read, not a stored collection).
        "aiuse_version": __version__,
        "evaluated_at": moment.isoformat(),
        "store_path": str(Path(path) if path is not None else store_path()),
        "gates": providers,
    }


def run_gate_command(argv: list[str] | None = None) -> int:
    """``aiuse gate status|clear`` — the machine surface for spend-path tools.

    Exit codes (``status``): 0 nothing gated under current evidence, 1 at
    least one active gate, 2 usage/error. ``0`` is "no known block", not a
    promise that a request will succeed.
    """
    try:
        parser = argparse.ArgumentParser(
            prog="aiuse gate",
            description="Inspect or clear the durable omp rate-gate latch.",
        )
        sub = parser.add_subparsers(dest="cmd", required=True)
        status = sub.add_parser("status", help="show active rate gates (exit 1 while gated)")
        status.add_argument("--json", action="store_true", help="machine-readable payload")
        status.add_argument("--provider", choices=GATED_PROVIDERS, help="restrict to one provider")
        clear = sub.add_parser("clear", help="tombstone a gate so old evidence stays suppressed")
        clear.add_argument("provider", choices=GATED_PROVIDERS)
        args = parser.parse_args(argv)

        if args.cmd == "clear":
            changed = clear_gate(args.provider)
            verb = "cleared (evidence tombstoned)" if changed else "already clear"
            print(f"aiuse gate: {args.provider} {verb}; a new refusal or exhausted window re-gates")
            return 0

        ingest_omp_log_evidence()
        payload = gate_status()
        entries = list(payload["gates"].values())
        if args.provider:
            entries = [e for e in entries if e["provider"] == args.provider]
        if args.json:
            print(json.dumps(payload, indent=1, sort_keys=True))
        elif not entries:
            print("aiuse gate: no recorded rate gates (no evidence observed yet)")
        for entry in entries:
            if not args.json:
                if entry["gated"]:
                    print(
                        f"aiuse gate: {entry['provider']} GATED until {entry['resets_at']} "
                        f"({entry['source']}, observed {entry['observed_at']})"
                    )
                else:
                    print(f"aiuse gate: {entry['provider']} not gated (evidence expired or cleared)")
        if not args.json:
            # stderr keeps stdout's line format stable for the spend-path tools that parse it.
            print(f"aiuse {payload['aiuse_version']}", file=sys.stderr)
        return 1 if any(e["gated"] for e in entries) else 0
    except KeyboardInterrupt:
        return 130


if __name__ == "__main__":  # pragma: no cover
    sys.exit(run_gate_command())
