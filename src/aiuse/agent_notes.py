"""Agent-reported exhaustion overrides (`aiuse note-exhausted`).

A 429 seen by one agent should be visible to the next agent without waiting
for the next collector pass. `aiuse note-exhausted <provider> --resets-in 4h53m`
drops a small JSON note under the aiuse state dir; snapshot enrichment honours
every unexpired note and labels it ``source: agent-reported``.

Advisory by design: each note dies at its own reset time, and a collector
reading ``ok`` after that expiry wins. Notes never edit numbers — they only
flip ``state`` and the derived account fields, visibly tagged.
"""

from __future__ import annotations

import json
import os
import re
import sys
from collections.abc import Mapping
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

from aiuse.analysis.history import snapshot_dir
from aiuse.models import canonical_provider, parse_dt, utcnow
from aiuse.timefmt import format_clock

_UNIT_SECONDS = {"d": 86400.0, "h": 3600.0, "m": 60.0, "s": 1.0}
_RESPEC = re.compile(r"(\d+(?:\.\d+)?)\s*([dhms])", re.IGNORECASE)


def _note_provider(provider: str) -> str:
    canonical = canonical_provider(provider)
    return canonical if canonical in {"omp", "pi"} else provider


def notes_dir() -> Path:
    return snapshot_dir().parent / "agent-notes"


def parse_resets_in(text: str) -> timedelta:
    """`4h53m` / `90m` / `2h` / `1d2h` -> timedelta. Raises ValueError otherwise."""
    stripped = text.strip()
    total = 0.0
    pos = 0
    for match in _RESPEC.finditer(stripped):
        if match.start() != pos:
            raise ValueError(f"cannot parse duration {text!r} (use e.g. 4h53m, 90m, 2h)")
        pos = match.end()
        total += float(match.group(1)) * _UNIT_SECONDS[match.group(2).lower()]
    if pos != len(stripped):
        raise ValueError(f"cannot parse duration {text!r} (use e.g. 4h53m, 90m, 2h)")
    return timedelta(seconds=total)


def write_note(
    *,
    provider: str,
    pool_family: str | None,
    resets_at: datetime | None,
    reason: str | None,
    evidence: str | None = None,
    state: str | None = None,
    refusal_kind: str | None = None,
    operator_action_required: bool = False,
    usable_now: bool | None = None,
    organization: str | None = None,
    scope: str | None = None,
    workspace: str | None = None,
    evidence_provider: str | None = None,
    evidence_model: str | None = None,
) -> Path:
    provider = _note_provider(provider)
    directory = notes_dir()
    directory.mkdir(parents=True, exist_ok=True)
    directory.chmod(0o700)
    slug = provider if not pool_family else f"{provider}-{pool_family}"
    payload: dict[str, Any] = {
        "schema_version": "1.0",
        "provider": provider,
        "pool_family": pool_family,
        "resets_at": resets_at.astimezone().isoformat() if resets_at is not None else None,
        "reason": reason,
        "created_at": utcnow().isoformat(),
        "source": "agent-reported",
    }
    if evidence:
        payload["evidence"] = evidence
    if state is not None:
        payload["state"] = state
    if refusal_kind is not None:
        payload["refusal_kind"] = refusal_kind
    if operator_action_required:
        payload["operator_action_required"] = True
    if usable_now is not None:
        payload["usable_now"] = usable_now
    if organization:
        payload["organization"] = organization
    if scope:
        payload["scope"] = scope
    if workspace:
        payload["workspace"] = workspace
    if evidence_provider:
        payload["evidence_provider"] = evidence_provider
    if evidence_model:
        payload["evidence_model"] = evidence_model
    path = directory / f"{slug}.json"
    tmp = directory / f".{slug}.tmp"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as handle:
        json.dump(payload, handle, indent=2, default=str)
        handle.write("\n")
    os.rename(tmp, path)
    return path


def _is_non_resettable_block(note: dict[str, Any]) -> bool:
    return (
        note.get("state") == "blocked"
        or note.get("refusal_kind") == "spend_limit"
        or bool(note.get("operator_action_required"))
    )


def load_active_notes(
    *,
    now: datetime | None = None,
    prune: bool = True,
    discover_acp: bool = True,
    config: Mapping[str, Any] | None = None,
) -> list[dict[str, Any]]:
    """All unexpired notes; expired note files are removed (advisory expiry).

    When ``discover_acp`` is true (default), recent acp-run logs that show a
    multi-day ``Individual quota`` / ``QUOTA_EXHAUSTED`` refusal are persisted
    as notes before the list is returned — so a bare acp-run 429 still fails
    closed for ``--available`` even when acp-dispatch never called
    ``note-exhausted``. Paseo agent error files are scanned the same way: a
    multi-day refusal the daemon recorded (``Individual quota reached ...
    Resets in XhYmZs``) becomes a note, so the pool fails closed after the
    first refusal (2026-11-12 agy incident). Short vendor rate limits (Pi
    z.ai 429 code 1302) are never notes — they surface as ``client_limits``
    cooldowns instead.
    """
    now = now or utcnow()
    directory = notes_dir()
    notes: list[dict[str, Any]] = []
    from aiuse.paseo_refusals import paseo_note_evidence_gone

    if directory.is_dir():
        for entry in sorted(directory.iterdir()):
            if not entry.is_file() or entry.suffix.lower() != ".json":
                continue
            try:
                note = json.loads(entry.read_text(encoding="utf-8"))
            except (json.JSONDecodeError, OSError):
                continue
            if not isinstance(note, dict):
                continue
            if isinstance(note.get("provider"), str):
                note["provider"] = _note_provider(note["provider"])
            resets = parse_dt(note.get("resets_at"))
            is_blocked = _is_non_resettable_block(note)
            if resets is None and not is_blocked:
                continue
            if resets is not None and resets <= now:
                if prune:
                    try:
                        entry.unlink()
                    except OSError:
                        pass
                continue
            # A refusal note whose evidence file no longer shows the refusal
            # (the agent's next run succeeded — a fresh successful probe) is
            # superseded: drop it even before its reset, so a recovered pool
            # is not held out by yesterday's error (2026-11-12 goal: refusal
            # beats the reading only until reset or probe).
            evidence = note.get("evidence")
            if prune and isinstance(evidence, str) and paseo_note_evidence_gone(evidence, note=note):
                try:
                    entry.unlink()
                except OSError:
                    pass
                continue
            notes.append(note)
    if discover_acp:
        from aiuse.paseo_refusals import scan_paseo_quota_refusals
        from aiuse.quota_refusals import scan_acp_quota_refusals

        known = {(str(n.get("provider") or ""), n.get("pool_family")) for n in notes}
        for refusal in [*scan_acp_quota_refusals(now=now), *scan_paseo_quota_refusals(now=now, config=config)]:
            key = (str(refusal.get("provider") or ""), refusal.get("pool_family"))
            if key in known:
                continue
            resets = parse_dt(refusal.get("resets_at"))
            is_blocked = _is_non_resettable_block(refusal)
            if resets is None and not is_blocked:
                continue
            write_note(
                provider=str(refusal["provider"]),
                pool_family=refusal.get("pool_family"),
                resets_at=resets,
                reason=str(refusal.get("reason") or "agent-reported quota refusal"),
                evidence=refusal.get("evidence"),
                state=refusal.get("state"),
                refusal_kind=refusal.get("refusal_kind"),
                operator_action_required=bool(refusal.get("operator_action_required")),
                usable_now=refusal.get("usable_now"),
                organization=refusal.get("organization"),
                scope=refusal.get("scope"),
                workspace=refusal.get("workspace"),
                evidence_provider=refusal.get("evidence_provider"),
                evidence_model=refusal.get("evidence_model"),
            )
            notes.append(refusal)
            known.add(key)
    return notes


def run_note_exhausted(argv: list[str]) -> int:
    """CLI entry: `aiuse note-exhausted <provider> [--family F] (--resets-in D | --resets-at ISO) [--reason T]`."""
    import argparse

    parser = argparse.ArgumentParser(
        prog="aiuse note-exhausted",
        description="Record an agent-reported exhaustion override (advisory; expires at its reset time).",
    )
    parser.add_argument("provider", help="provider id or API pool alias (e.g. codex, claude-api, openai-api)")
    parser.add_argument(
        "--family", default=None, help="pool family for split vendors (e.g. claude_gpt, gemini, gemini_argon, fable)"
    )
    when = parser.add_mutually_exclusive_group(required=True)
    when.add_argument("--resets-in", metavar="DURATION", help="e.g. 4h53m, 90m, 2h")
    when.add_argument("--resets-at", metavar="ISO", help="ISO timestamp of the reset")
    parser.add_argument("--reason", default=None, help="free text, e.g. the 429 message you saw")
    args = parser.parse_args(argv)

    if args.resets_in:
        try:
            delta = parse_resets_in(args.resets_in)
        except ValueError as exc:
            print(f"error: {exc}", file=sys.stderr)
            return 1
        resets_at = utcnow() + delta
    else:
        resets_at = parse_dt(args.resets_at)
        if resets_at is None:
            print(f"error: cannot parse --resets-at {args.resets_at!r} as ISO datetime", file=sys.stderr)
            return 1

    path = write_note(
        provider=args.provider,
        pool_family=args.family,
        resets_at=resets_at,
        reason=args.reason,
    )
    print(
        f"noted: {args.provider}{'/' + args.family if args.family else ''} exhausted until "
        f"{format_clock(resets_at, date=True)} ({path})",
    )
    return 0
