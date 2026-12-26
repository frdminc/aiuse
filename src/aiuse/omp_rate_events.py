"""Passive scan of omp (oh-my-pi) logs for Anthropic rate-limit refusals.

omp is the CLI that actually spends the Claude cloud-session credits, and it
logs every HTTP refusal from ``api.anthropic.com`` as a JSON line with the
response's ``retry-after`` header. That header is Anthropic's own statement of
when the shared account window can spend again — it landed exactly on the
Claude weekly reset on every refusal observed 2026-10-21..22 — which makes it
the strongest available evidence for the omp rate gate. This module only
parses; ``aiuse.rate_gates`` records what it returns.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import math
import os
import sqlite3
import stat
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path

# A refusal older than this cannot still block (longest supported gate is a
# monthly window, ~31d). Bound the bootstrap scan, not the evidence lifetime —
# rate_gates validates spans at record time.
_MAX_LOG_AGE_DAYS = 35
_MAX_FILES = 40
_DEFAULT_LOG_DIR = "~/.omp/logs"
_DEFAULT_AGENT_DB = "~/.omp/agent/agent.db"
_REJECTED_MESSAGE = "cowork transport rejected"
_ANTHROPIC_HOST = "api.anthropic.com"


@dataclass(frozen=True)
class OmpRateEvent:
    """One observed Anthropic 429 against the account omp spends through."""

    event_id: str
    observed_at: datetime
    retry_after_seconds: float
    resets_at: datetime
    request_id: str | None
    log_path: str


def resolve_omp_log_dir(log_dir: str | Path | None = None) -> Path:
    if log_dir is not None:
        return Path(log_dir)
    override = os.environ.get("AIUSE_OMP_LOG_DIR")
    if override:
        return Path(override)
    return Path(os.path.expanduser(_DEFAULT_LOG_DIR))


def resolve_omp_agent_db(db_path: str | Path | None = None) -> Path:
    if db_path is not None:
        return Path(db_path)
    override = os.environ.get("AIUSE_OMP_AGENT_DB")
    if override:
        return Path(override)
    return Path(os.path.expanduser(_DEFAULT_AGENT_DB))


def _clean_id(value: object) -> str | None:
    if not isinstance(value, str):
        return None
    cleaned = "".join(ch for ch in value if ord(ch) >= 32 and ord(ch) != 127).strip()
    return cleaned or None


def _is_valid_number(value: object) -> bool:
    return not isinstance(value, bool) and isinstance(value, (int, float))


def omp_has_active_api_key(
    *,
    db_path: str | Path | None = None,
    now: datetime | None = None,
) -> bool:
    """True when omp has an active, unblocked Anthropic API key credential.

    Claude Code's weekly/monthly subscription windows only rate-limit Claude
    OAuth sessions. An Anthropic Platform API key (``credential_type = 'api_key'``)
    spends console credits under standard API tier limits, unaffected by the
    subscription quota window.
    """
    path = resolve_omp_agent_db(db_path)
    try:
        if not path.is_file():
            return False
        resolved = path.resolve()
    except (OSError, ValueError):
        return False
    moment = now or datetime.now(timezone.utc)
    try:
        ts = moment.timestamp()
        if not math.isfinite(ts):
            return False
        now_ms = int(ts * 1000)
    except (OverflowError, OSError, ValueError):
        return False
    try:
        uri = f"{resolved.as_uri()}?mode=ro"
        with contextlib.closing(sqlite3.connect(uri, uri=True, timeout=5.0)) as conn:
            cur = conn.cursor()
            cur.execute(
                """
                SELECT c.id
                FROM auth_credentials c
                WHERE c.provider = 'anthropic'
                  AND c.credential_type = 'api_key'
                  AND c.disabled_cause IS NULL
                  AND NOT EXISTS (
                    SELECT 1 FROM auth_credential_blocks b
                    WHERE b.credential_id = c.id
                      AND b.blocked_until_ms > ?
                  )
                LIMIT 1
                """,
                (now_ms,),
            )
            return cur.fetchone() is not None
    except (sqlite3.Error, OSError, ValueError):
        return False


def _parse_retry_after(value: object) -> float | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        try:
            seconds = float(value)
        except (ValueError, OverflowError):
            return None
    elif isinstance(value, str):
        try:
            seconds = float(value.strip())
        except (ValueError, OverflowError):
            return None  # an HTTP-date or unrecognized format; not ours to guess
    else:
        return None
    if not math.isfinite(seconds):
        return None
    return 0.0 if seconds == 0 else seconds


def _event_id(record: dict, headers: dict, line: str, log_path: Path) -> str:
    for key in ("request-id", "request_id"):
        value = _clean_id(headers.get(key)) or _clean_id(record.get("request_id")) or _clean_id(record.get("requestId"))
        if value:
            return f"omp-log:{value}"
    ray = _clean_id(headers.get("cf-ray"))
    if ray:
        return f"omp-log:cf-{ray}"
    digest = hashlib.sha256(f"{log_path.name}:{line}".encode("utf-8")).hexdigest()[:16]
    return f"omp-log:hash-{digest}"


def scan_omp_rate_limit_events(
    *,
    log_dir: str | Path | None = None,
    max_age_days: float = _MAX_LOG_AGE_DAYS,
    max_files: int = _MAX_FILES,
    now: datetime | None = None,
) -> list[OmpRateEvent]:
    """Deduplicated 429 events from recent omp logs, newest first.

    Missing directory, unreadable files, and malformed lines are skipped
    quietly: an absent log can never prove anything, and one truncated final
    line must not discard the complete records around it.
    """
    root = resolve_omp_log_dir(log_dir)
    try:
        is_dir = root.is_dir()
    except (OSError, ValueError):
        return []
    if not is_dir:
        return []
    if not _is_valid_number(max_age_days):
        return []
    try:
        age_days = float(max_age_days)
    except OverflowError:
        return []
    if not math.isfinite(age_days) or age_days < 0:
        return []
    if type(max_files) is not int or max_files <= 0:
        return []
    moment = now or datetime.now(timezone.utc)
    try:
        cutoff = moment - timedelta(days=age_days)
    except OverflowError:
        return []
    candidates: list[tuple[float, Path]] = []
    try:
        for p in root.glob("omp.*.log"):
            try:
                st = p.stat()
                if not stat.S_ISREG(st.st_mode):
                    continue
                mtime = datetime.fromtimestamp(st.st_mtime, timezone.utc)
            except (OSError, OverflowError, ValueError):
                continue
            if mtime >= cutoff:
                candidates.append((st.st_mtime, p))
    except OSError:
        return []
    candidates.sort(key=lambda item: item[0], reverse=True)

    by_id: dict[str, OmpRateEvent] = {}
    for _, path in candidates[:max_files]:
        try:
            with path.open("r", encoding="utf-8", errors="replace") as fh:
                for raw_line in fh:
                    line = raw_line.strip()
                    if not line or _ANTHROPIC_HOST not in line:
                        continue
                    try:
                        record = json.loads(line)
                    except (ValueError, RecursionError):
                        continue
                    if not isinstance(record, dict) or record.get("message") != _REJECTED_MESSAGE:
                        continue
                    url = record.get("url")
                    if not isinstance(url, str) or _ANTHROPIC_HOST not in url:
                        continue
                    status = record.get("status")
                    if type(status) is not int or status != 429:
                        continue
                    headers = record.get("headers")
                    headers = headers if isinstance(headers, dict) else {}
                    retry_after = _parse_retry_after(headers.get("retry-after"))
                    if retry_after is None or retry_after <= 0:
                        continue
                    ts_raw = record.get("timestamp")
                    if not isinstance(ts_raw, str):
                        continue
                    try:
                        observed_at = datetime.fromisoformat(ts_raw)
                    except ValueError:
                        continue
                    if observed_at.tzinfo is None:
                        observed_at = observed_at.replace(tzinfo=timezone.utc)
                    try:
                        resets_at = observed_at + timedelta(seconds=retry_after)
                    except OverflowError:
                        continue
                    event = OmpRateEvent(
                        event_id=_event_id(record, headers, line, path),
                        observed_at=observed_at,
                        retry_after_seconds=retry_after,
                        resets_at=resets_at,
                        request_id=_clean_id(headers.get("request-id")),
                        log_path=str(path),
                    )
                    existing = by_id.get(event.event_id)
                    if existing is None or event.observed_at > existing.observed_at:
                        by_id[event.event_id] = event
        except OSError:
            continue
    return sorted(by_id.values(), key=lambda e: e.observed_at, reverse=True)
