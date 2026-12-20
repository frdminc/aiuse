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
import math
import os
import re
import sys
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from aiuse.analysis.history import snapshot_dir
from aiuse.models import parse_dt, utcnow
from aiuse.timefmt import format_clock

_UNIT_SECONDS = {"d": 86400.0, "h": 3600.0, "m": 60.0, "s": 1.0}
_RESPEC = re.compile(r"(\d+(?:\.\d+)?)\s*([dhms])", re.IGNORECASE)


def _validate_slug_part(value: Any, field: str) -> str:
    """Validate a provider or pool_family used in note filenames."""
    if not isinstance(value, str):
        raise ValueError(f"invalid {field}: expected string")
    if (
        not value
        or not value.strip()
        or value.startswith(".")
        or "/" in value
        or "\\" in value
        or ".." in value
        or any(ord(ch) < 32 or ord(ch) == 127 for ch in value)
    ):
        raise ValueError(f"invalid {field}: {value!r}")
    return value


def notes_dir() -> Path:
    return snapshot_dir().parent / "agent-notes"


def parse_resets_in(text: str) -> timedelta:
    """`4h53m` / `90m` / `2h` / `1d2h` -> timedelta. Raises ValueError otherwise."""
    stripped = text.strip()
    if not stripped:
        raise ValueError(f"cannot parse duration {text!r} (use e.g. 4h53m, 90m, 2h)")
    total = 0.0
    pos = 0
    for match in _RESPEC.finditer(stripped):
        if match.start() != pos:
            raise ValueError(f"cannot parse duration {text!r} (use e.g. 4h53m, 90m, 2h)")
        pos = match.end()
        try:
            amount = float(match.group(1))
        except (ValueError, OverflowError) as exc:
            raise ValueError(f"cannot parse duration {text!r} (use e.g. 4h53m, 90m, 2h)") from exc
        total += amount * _UNIT_SECONDS[match.group(2).lower()]
    if pos != len(stripped):
        raise ValueError(f"cannot parse duration {text!r} (use e.g. 4h53m, 90m, 2h)")
    if not math.isfinite(total) or total <= 0:
        raise ValueError(f"cannot parse duration {text!r} (use e.g. 4h53m, 90m, 2h)")
    try:
        return timedelta(seconds=total)
    except (ValueError, OverflowError) as exc:
        raise ValueError(f"cannot parse duration {text!r} (use e.g. 4h53m, 90m, 2h)") from exc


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
) -> Path:
    provider = _validate_slug_part(provider, "provider")
    if pool_family is not None:
        pool_family = _validate_slug_part(pool_family, "pool_family")
    directory = notes_dir()
    slug = provider if not pool_family else f"{provider}-{pool_family}"
    path = directory / f"{slug}.json"
    if path.resolve(strict=False).parent != directory.resolve(strict=False):
        raise ValueError(f"note path escapes notes directory: {slug!r}")
    directory.mkdir(parents=True, exist_ok=True)
    directory.chmod(0o700)
    resets_at_str: str | None = None
    if resets_at is not None:
        try:
            resets_at_str = resets_at.astimezone().isoformat()
        except (OSError, OverflowError, ValueError):
            resets_at_str = resets_at.isoformat()
    payload: dict[str, Any] = {
        "schema_version": "1.0",
        "provider": provider,
        "pool_family": pool_family,
        "resets_at": resets_at_str,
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
    fd, tmp_name = tempfile.mkstemp(dir=directory, prefix=f".{slug}.", suffix=".tmp")
    tmp = Path(tmp_name)
    fd_owned = True
    try:
        os.fchmod(fd, 0o600)
        handle = os.fdopen(fd, "w", encoding="utf-8")
        fd_owned = False
        with handle:
            json.dump(payload, handle, indent=2, default=str, ensure_ascii=True)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp, path)
    except BaseException:
        if fd_owned:
            try:
                os.close(fd)
            except OSError:
                pass
        tmp.unlink(missing_ok=True)
        raise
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

    try:
        entries = sorted(directory.iterdir()) if directory.is_dir() else []
    except OSError:
        entries = []
    for entry in entries:
        if entry.suffix.lower() != ".json":
            continue
        try:
            if not entry.is_file():
                continue
            note = json.loads(entry.read_text(encoding="utf-8", errors="replace"))
        except (OSError, ValueError, RecursionError):
            continue
        if not isinstance(note, dict):
            continue
        resets = parse_dt(note.get("resets_at"))
        is_blocked = _is_non_resettable_block(note)
        if resets is None and not is_blocked:
            continue
        if resets is not None:
            cmp_resets = resets
            cmp_now = now
            if cmp_resets.tzinfo is None and cmp_now.tzinfo is not None:
                cmp_resets = cmp_resets.replace(tzinfo=timezone.utc)
            elif cmp_resets.tzinfo is not None and cmp_now.tzinfo is None:
                cmp_now = cmp_now.replace(tzinfo=timezone.utc)
            if cmp_resets <= cmp_now:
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
        if prune and isinstance(evidence, str) and paseo_note_evidence_gone(evidence):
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
        for refusal in [*scan_acp_quota_refusals(now=now), *scan_paseo_quota_refusals(now=now)]:
            if not isinstance(refusal, dict):
                continue
            provider = refusal.get("provider")
            if not isinstance(provider, str) or not provider.strip():
                continue
            key = (provider, refusal.get("pool_family"))
            if key in known:
                continue
            resets = parse_dt(refusal.get("resets_at"))
            is_blocked = _is_non_resettable_block(refusal)
            if resets is None and not is_blocked:
                continue
            try:
                write_note(
                    provider=provider,
                    pool_family=refusal.get("pool_family"),
                    resets_at=resets,
                    reason=str(refusal.get("reason") or "agent-reported quota refusal"),
                    evidence=refusal.get("evidence"),
                    state=refusal.get("state"),
                    refusal_kind=refusal.get("refusal_kind"),
                    operator_action_required=bool(refusal.get("operator_action_required")),
                    usable_now=refusal.get("usable_now"),
                )
            except ValueError:
                continue
            except OSError:
                pass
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
    parser.add_argument("provider", help="provider id as it appears in aiuse --json (e.g. codex, antigravity)")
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
            resets_at = utcnow() + delta
        except (ValueError, OverflowError) as exc:
            print(f"error: {exc}", file=sys.stderr)
            return 1
    else:
        resets_at = parse_dt(args.resets_at)
        if resets_at is None:
            print(f"error: cannot parse --resets-at {args.resets_at!r} as ISO datetime", file=sys.stderr)
            return 1

    try:
        path = write_note(
            provider=args.provider,
            pool_family=args.family,
            resets_at=resets_at,
            reason=args.reason,
        )
    except (ValueError, OSError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    print(
        f"noted: {args.provider}{'/' + args.family if args.family else ''} exhausted until "
        f"{format_clock(resets_at, date=True)} ({path})",
    )
    return 0
