"""Passive Paseo-agent-error scan: a provider refusal marks its pool exhausted.

Paseo agents are often the FIRST thing to hit a drained pool: their vendor
stream refuses while aiuse still reports the cached percentages (2026-11-12:
agents saw ``Individual quota reached. ... Resets in 141h24m34s.`` for the
antigravity pools while the quota endpoint still served yesterday's numbers).
The daemon keeps one state file per agent under
``~/.paseo/agents/<cwd-slug>/<uuid>.json`` carrying ``lastStatus``,
``lastError``, ``provider`` and ``runtimeInfo.model``; this module reads those
files only (no paseo call, no probe) and turns multi-day quota refusals into
the same exhaustion notes the acp-log scan (:mod:`aiuse.quota_refusals`)
produces, so ``--available`` fails closed after the first refusal. The reset
is parsed from the refusal text (``Resets in XhYmZs``) and anchored to the
file's ``updatedAt`` — the moment the daemon recorded the error — never to the
scan time.

A short vendor rate limit is NOT an exhaustion: the Pi z.ai 429
``{"code":"1302","message":"Rate limit reached for requests"}`` clears in
minutes. It is surfaced as a ``client_limits`` entry with a short cooldown
(state ``limited``; quota numbers and ``usable_now`` stay untouched — the
pi/z.ai route may already work again) and is never turned into an exhausted
pool note.
"""

from __future__ import annotations

import errno
import json
import os
import re
import stat
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from aiuse.models import parse_dt, utcnow
from aiuse.quota_refusals import nominal_pool_family_for_acp_model

# How far back an error still counts as evidence for its pool. The note itself
# expires at its own reset time, so the lookback only bounds scan cost and
# staleness of the *evidence*, not the flip.
DEFAULT_LOOKBACK_HOURS = 24.0
_MAX_FILES = 200
_MAX_AGENT_FILE_BYTES = 4 * 1024 * 1024
_MAX_TEXT_SCAN_CHARS = 65_536
_MAX_HORIZON_SECONDS = 365 * 86400
_MAX_WALK_DEPTH = 6
_MAX_SCANNED_FILES = 2000
_O_NOFOLLOW: int = getattr(os, "O_NOFOLLOW", 0)
_O_NONBLOCK: int = getattr(os, "O_NONBLOCK", 0)
_O_CLOEXEC: int = getattr(os, "O_CLOEXEC", 0)
# Multi-day reset threshold, same rationale as quota_refusals._MIN_RESET_HORIZON:
# shorter resets are burst/5h windows that client_limits surfaces without
# flipping the pool. The observed refusals are 141h (Gemini Argon weekly) and
# 42h (Claude/GPT weekly), both far above it.
_MIN_RESET_HORIZON = timedelta(hours=20)
# A vendor 429 without a multi-day reset is a short rate limit: bounded
# cooldown, never an exhausted pool.
THROTTLE_COOLDOWN_MINUTES = 10.0
_THROTTLE_COOLDOWN = timedelta(minutes=THROTTLE_COOLDOWN_MINUTES)
# How long an unknown-reset exhaustion (the OpenAI enforced spend limit) keeps
# the pool flipped: notes are advisory and expire, so the block re-opens after
# a day even if the operator never touches the limit — a fresh refusal (or the
# operator's own note-exhausted) re-closes it.
_UNKNOWN_RESET_FALLBACK = timedelta(hours=24)
# z.ai stamps its reset in its own local time with no offset ("Your limit will
# reset at 2026-11-13 06:14:11"): China Standard Time, UTC+8. The same reset
# aiuse reads from CodexBar as 22:14Z (2026-11-12 evidence).
ZAI_RESET_OFFSET = timedelta(hours=8)
_ZAI_USAGE_LIMIT = re.compile(
    r"usage limit reached for (?P<span>5 hour|5-hour|weekly).{0,500}?"
    r"reset at (?P<stamp>\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2})",
    re.IGNORECASE | re.DOTALL,
)

_EXHAUSTED_MARKERS = (
    "individual quota reached",
    "quota_exhausted",
    "resource_exhausted",
)
# Pi on the metered OpenAI API platform: "[System Error] Your organization has
# reached its configured enforced spend limit. Update your limit at
# https://platform.openai.com/settings/organization/limits." — an exhaustion
# with NO reset time: the block stands until the operator raises the limit, so
# the note carries a bounded fallback reset (see _UNKNOWN_RESET_FALLBACK).
_SPEND_LIMIT_MARKER = "enforced spend limit"
# Pi z.ai: `429: {"code":"1302","message":"Rate limit reached for requests"}`.
_THROTTLE_MARKERS = (
    "rate limit reached for requests",
    "1302",
)
_RESETS_IN = re.compile(r"resets in\s+((?:\d+\s*[dhms])+)", re.IGNORECASE)
_UNIT = re.compile(r"(\d+)\s*([dhms])", re.IGNORECASE)
_UNIT_SECONDS = {"d": 86400, "h": 3600, "m": 60, "s": 1}


def _has_control_chars(text: str) -> bool:
    return any(ord(c) < 32 or 0x7F <= ord(c) <= 0x9F for c in text)


def _sanitize_text(text: str, max_len: int = 500) -> str:
    cleaned: list[str] = []
    for ch in text:
        if ch in "\r\n\t":
            cleaned.append(" ")
        elif ord(ch) < 32 or 0x7F <= ord(ch) <= 0x9F:
            continue
        else:
            cleaned.append(ch)
        if len(cleaned) >= max_len:
            break
    return "".join(cleaned)[:max_len]


def _as_utc(dt: datetime | None) -> datetime:
    if dt is None:
        return utcnow()
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _safe_add_delta(dt: datetime, delta: timedelta) -> datetime | None:
    try:
        return dt + delta
    except OverflowError:
        return None


def _safe_sub_delta(dt: datetime, delta: timedelta) -> datetime | None:
    try:
        return dt - delta
    except OverflowError:
        return None


def _safe_local_hm(dt: datetime) -> str:
    try:
        return dt.astimezone().strftime("%H:%M")
    except (OverflowError, OSError, ValueError):
        return dt.strftime("%H:%M UTC")


def _safe_local_iso(dt: datetime) -> str:
    try:
        return dt.astimezone().isoformat()
    except (OverflowError, OSError, ValueError):
        return _as_utc(dt).isoformat()


def _coerce_path_str(raw: str) -> Path | None:
    if not raw.strip() or _has_control_chars(raw):
        return None
    stripped_left = raw.lstrip()
    if stripped_left.startswith("~") and raw != stripped_left:
        return None
    if raw == "~" or raw.startswith(("~/", "~\\")):
        if not os.environ.get("HOME", "").strip():
            return None
    try:
        path = Path(raw).expanduser()
    except (RuntimeError, ValueError, OSError):
        return None
    expanded = str(path)
    if expanded.startswith("~") or _has_control_chars(expanded):
        return None
    return path


def _resolve_agents_dir(agents_dir: Any) -> Path | None:
    if agents_dir is None:
        try:
            raw_root = paseo_agents_dir()
        except (RuntimeError, ValueError, OSError):
            return None
        try:
            raw_str: Any = os.fspath(raw_root)
        except (TypeError, ValueError):
            return None
        if not isinstance(raw_str, str):
            return None
        return _coerce_path_str(raw_str)
    if isinstance(agents_dir, (bool, bytes, bytearray)):
        return None
    try:
        raw: Any = os.fspath(agents_dir)
    except (TypeError, ValueError):
        return None
    if not isinstance(raw, str):
        return None
    return _coerce_path_str(raw)


def refusal_target(provider: str, model: str | None) -> tuple[str, str | None]:
    """The aiuse (provider, pool_family) a Paseo agent's refusal flips.

    Pi is a transport across several billing pools (same idea as
    route_agent.map_agent_to_provider): its model namespace decides.
    ``openai/*`` is the metered OpenAI API platform -> ``(pi, openai_api)``
    (never codex — the lead's ruling of 2026-11-12). ``zai/*``, ``cursor/*``,
    ``antigravity/*`` and ``xai-oauth/*`` flip that vendor's own pool, not
    pi's. A Claude Fable model is its own sublimit family, so a Fable refusal
    never marks the shared Claude pool exhausted (review finding F1).
    """
    if provider == "pi" and model and "/" in model:
        namespace, _, rest = model.partition("/")
        namespace = namespace.casefold()
        if namespace == "openai":
            return "pi", "openai_api"
        if namespace in ("zai", "cursor", "antigravity", "xai-oauth"):
            return namespace, nominal_pool_family_for_acp_model(namespace, rest or None)
    if provider == "claude" and model and "fable" in model.casefold():
        return provider, "fable"
    return provider, nominal_pool_family_for_acp_model(provider, model)


def paseo_agents_dir() -> Path:
    """The Paseo daemon's per-agent state files (read-only for this module)."""
    if "HOME" in os.environ and not os.environ["HOME"].strip():
        raise RuntimeError("Could not determine home directory")
    return Path.home() / ".paseo" / "agents"


def parse_resets_in_horizon(text: str) -> timedelta | None:
    """``Resets in 141h25m15s.`` -> the duration; None when the text has none."""
    if not isinstance(text, str) or not text:
        return None
    match = _RESETS_IN.search(text[:_MAX_TEXT_SCAN_CHARS])
    if match is None:
        return None
    total = 0
    for unit in _UNIT.finditer(match.group(1)):
        digits = unit.group(1).lstrip("0") or "0"
        if len(digits) > 12:
            return None
        total += int(digits) * _UNIT_SECONDS[unit.group(2).lower()]
        if total > _MAX_HORIZON_SECONDS:
            return None
    if total <= 0 or total > _MAX_HORIZON_SECONDS:
        return None
    return timedelta(seconds=total)


def parse_zai_usage_limit(text: str) -> tuple[str, datetime] | None:
    """z.ai 429 code 1308: quota exhaustion with an absolute local reset time.

    ``Usage limit reached for 5 hour. Your limit will reset at YYYY-MM-DD
    HH:MM:SS`` (the span can also be weekly) -> ``(pool_family, reset)``. The
    stamp carries no timezone and is z.ai local time (UTC+8); unlike code 1302
    this is QUOTA, not a rate limit.
    """
    if not isinstance(text, str) or not text:
        return None
    match = _ZAI_USAGE_LIMIT.search(text[:_MAX_TEXT_SCAN_CHARS])
    if match is None:
        return None
    try:
        naive = datetime.strptime(match.group("stamp"), "%Y-%m-%d %H:%M:%S")
        reset = naive.replace(tzinfo=timezone.utc) - ZAI_RESET_OFFSET
    except (ValueError, OverflowError):
        return None
    span = match.group("span").casefold()
    family = "weekly" if "week" in span else "5h"
    return family, reset


def _unique_json_pairs(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    obj: dict[str, Any] = {}
    for key, value in pairs:
        if key in obj:
            raise ValueError("duplicate JSON key")
        obj[key] = value
    return obj


def _reject_nonfinite(token: str) -> Any:
    raise ValueError(f"non-finite JSON constant: {token}")


def _read_json_regular(path: Path) -> tuple[str, dict[str, Any] | None]:
    """Read a bounded regular JSON object file without following symlinks."""
    flags = os.O_RDONLY | _O_NOFOLLOW | _O_NONBLOCK | _O_CLOEXEC
    try:
        fd = os.open(path, flags)
    except FileNotFoundError:
        return "missing", None
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            return "symlink", None
        return "error", None
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode) or st.st_size > _MAX_AGENT_FILE_BYTES:
            return "error", None
        chunks: list[bytes] = []
        total = 0
        while True:
            remaining = _MAX_AGENT_FILE_BYTES + 1 - total
            chunk = os.read(fd, min(65_536, remaining))
            if not chunk:
                break
            total += len(chunk)
            if total > _MAX_AGENT_FILE_BYTES:
                return "error", None
            chunks.append(chunk)
    except OSError:
        return "error", None
    finally:
        try:
            os.close(fd)
        except OSError:
            pass
    try:
        doc = json.loads(
            b"".join(chunks).decode("utf-8"),
            object_pairs_hook=_unique_json_pairs,
            parse_constant=_reject_nonfinite,
        )
    except (UnicodeDecodeError, ValueError, TypeError, RecursionError):
        return "error", None
    if not isinstance(doc, dict):
        return "error", None
    return "ok", doc


def _recent_files(root: Path, since: datetime, limit: int = _MAX_FILES) -> list[Path]:
    if isinstance(limit, bool) or not isinstance(limit, int) or limit <= 0:
        return []
    try:
        cutoff = _as_utc(since).timestamp()
    except (OverflowError, OSError, ValueError):
        return []
    # The daemon nests state files one level deep: agents/<cwd-slug>/<uuid>.json.
    recent: list[tuple[float, Path]] = []
    scanned = 0
    stack: list[tuple[Path, int]] = [(root, 0)]
    while stack and scanned < _MAX_SCANNED_FILES:
        current, depth = stack.pop()
        try:
            with os.scandir(current) as it:
                for entry in it:
                    scanned += 1
                    if scanned > _MAX_SCANNED_FILES:
                        break
                    try:
                        if entry.is_symlink():
                            continue
                        if entry.is_dir(follow_symlinks=False):
                            if depth < _MAX_WALK_DEPTH:
                                stack.append((Path(entry.path), depth + 1))
                            continue
                        if not entry.name.lower().endswith(".json"):
                            continue
                        if not entry.is_file(follow_symlinks=False):
                            continue
                        mtime = entry.stat(follow_symlinks=False).st_mtime
                    except OSError:
                        continue
                    if mtime >= cutoff:
                        recent.append((mtime, Path(entry.path)))
        except OSError:
            continue
    recent.sort(reverse=True)
    return [path for _mtime, path in recent[:limit]]


def _iter_error_docs(
    agents_dir: Path,
    *,
    lookback: timedelta,
    now: datetime,
    limit: int = _MAX_FILES,
    any_status: bool = False,
) -> list[tuple[Path, dict[str, Any]]]:
    """``(path, doc)`` per recent Paseo agent state file whose last run errored.

    ``any_status`` also takes a file whose ``lastError`` is set but whose
    ``lastStatus`` has moved on (a Pi agent that hit the Antigravity capacity
    error reads ``closed``, never ``error``: 2026-11-19 and 2026-11-21 files).
    """
    if not isinstance(lookback, timedelta) or lookback <= timedelta(0):
        return []
    try:
        now_utc = _as_utc(now)
    except (OverflowError, OSError, ValueError):
        return []
    since = _safe_sub_delta(now_utc, lookback)
    if since is None:
        return []
    docs: list[tuple[Path, dict[str, Any]]] = []
    for path in _recent_files(agents_dir, since, limit):
        status, doc = _read_json_regular(path)
        if status != "ok" or doc is None:
            continue
        if not any_status and str(doc.get("lastStatus") or "") != "error":
            continue
        error = doc.get("lastError")
        if not isinstance(error, str) or not error.strip():
            continue
        docs.append((path, doc))
    return docs


def _provider_of(doc: dict[str, Any]) -> str:
    raw_runtime = doc.get("runtimeInfo")
    runtime = raw_runtime if isinstance(raw_runtime, dict) else {}
    return str(doc.get("provider") or runtime.get("provider") or "").strip().lower()


def _model_of(doc: dict[str, Any]) -> str | None:
    raw_runtime = doc.get("runtimeInfo")
    runtime = raw_runtime if isinstance(raw_runtime, dict) else {}
    raw_config = doc.get("config")
    config = raw_config if isinstance(raw_config, dict) else {}
    model = runtime.get("model") or config.get("model")
    return str(model).strip() if isinstance(model, str) and model.strip() else None


def _event_time(doc: dict[str, Any]) -> datetime | None:
    try:
        raw = parse_dt(doc.get("updatedAt") or doc.get("lastActivityAt"))
    except (OverflowError, OSError, ValueError):
        return None
    if raw is None:
        return None
    try:
        return _as_utc(raw)
    except (OverflowError, OSError, ValueError):
        return None


def scan_paseo_quota_refusals(
    *,
    agents_dir: str | Path | None = None,
    lookback: timedelta = timedelta(hours=DEFAULT_LOOKBACK_HOURS),
    now: datetime | None = None,
) -> list[dict[str, Any]]:
    """Multi-day quota refusals seen by Paseo agents, newest first per pool.

    Shaped like :func:`aiuse.quota_refusals.scan_acp_quota_refusals` so
    ``load_active_notes`` can persist both into the same exhaustion-note store.
    """
    try:
        now_utc = _as_utc(now)
    except (OverflowError, OSError, ValueError):
        return []
    root = _resolve_agents_dir(agents_dir)
    if root is None or not isinstance(lookback, timedelta) or lookback <= timedelta(0):
        return []
    try:
        if not root.is_dir():
            return []
    except OSError:
        return []
    found: dict[tuple[str, str | None], tuple[datetime, dict[str, Any]]] = {}
    for path, doc in _iter_error_docs(root, lookback=lookback, now=now_utc):
        text = str(doc.get("lastError") or "")[:_MAX_TEXT_SCAN_CHARS]
        low = text.casefold()
        safe_name = _sanitize_text(path.name, max_len=128)
        safe_evidence = _sanitize_text(str(path), max_len=4096)
        if not any(marker in low for marker in _EXHAUSTED_MARKERS) and _SPEND_LIMIT_MARKER not in low:
            zai_limit = parse_zai_usage_limit(text)
            if zai_limit is None:
                continue
            span_family, resets_at = zai_limit
            if resets_at <= now_utc:
                continue  # already reset; a fresh collector reading wins
            # Pi is a transport: pi + zai/glm-* must exhaust zai's 5h window,
            # not a residual pi pool (review F1, 2026-11-12).
            provider, _mapped = refusal_target(_provider_of(doc) or "zai", _model_of(doc))
            provider = _sanitize_text(provider, max_len=64)
            if not provider:
                continue
            family = span_family
            event = _event_time(doc) or now_utc
            key = (provider, family)
            if key in found and found[key][0] >= event:
                continue
            found[key] = (
                event,
                {
                    "schema_version": "1.0",
                    "provider": provider,
                    "pool_family": family,
                    "resets_at": resets_at.isoformat(),
                    "reason": _sanitize_text(
                        f"paseo agent error ({safe_name}): z.ai usage limit reached "
                        f"({family} pool, code 1308); resets {resets_at.isoformat()}"
                    ),
                    "created_at": now_utc.isoformat(),
                    "source": "agent-reported",
                    "evidence": safe_evidence,
                },
            )
            continue
        if any(marker in low for marker in _THROTTLE_MARKERS):
            continue  # a short rate limit is never an exhausted pool
        provider = _provider_of(doc)
        if not provider:
            continue
        mapped_provider, mapped_family = refusal_target(provider, _model_of(doc))
        mapped_provider = _sanitize_text(mapped_provider, max_len=64)
        if not mapped_provider:
            continue
        if mapped_family is not None:
            mapped_family = _sanitize_text(mapped_family, max_len=64) or None
        if _SPEND_LIMIT_MARKER in low:
            # OpenAI platform enforced spend limit: no reset in the text — the
            # block stands until the operator raises the limit. Flip the
            # openai_api pool (never codex) with a bounded fallback reset.
            event = _event_time(doc) or now_utc
            resets_at_maybe = _safe_add_delta(now_utc, _UNKNOWN_RESET_FALLBACK)
            if resets_at_maybe is None:
                continue
            resets_at = resets_at_maybe
            reason = _sanitize_text(
                f"paseo agent error ({safe_name}): enforced spend limit reached "
                "(metered OpenAI API platform; reset unknown until the operator raises the limit; "
                "note expires after 24h)"
            )
        else:
            delta = parse_resets_in_horizon(text)
            if delta is None or delta < _MIN_RESET_HORIZON:
                continue
            event_maybe = _event_time(doc)
            if event_maybe is None:
                continue
            event = event_maybe
            resets_at_maybe = _safe_add_delta(event, delta)
            if resets_at_maybe is None or resets_at_maybe <= now_utc:
                continue  # already reset; a fresh collector reading wins anyway
            resets_at = resets_at_maybe
            reason = _sanitize_text(f"paseo agent error ({safe_name}): {_sanitize_text(text, max_len=160)}")
        mapped_key = (mapped_provider, mapped_family)
        if mapped_key in found and found[mapped_key][0] >= event:
            continue
        found[mapped_key] = (
            event,
            {
                "schema_version": "1.0",
                "provider": mapped_provider,
                "pool_family": mapped_family,
                "resets_at": _safe_local_iso(resets_at),
                "reason": reason,
                "created_at": now_utc.isoformat(),
                "source": "agent-reported",
                "evidence": safe_evidence,
            },
        )
    ordered = sorted(found.values(), key=lambda pair: pair[0], reverse=True)
    return [refusal for _event, refusal in ordered]


# Antigravity's transient per-model capacity error, seen by Pi agents on
# 2026-11-21 at about 12:06Z while every quota window showed headroom and the
# same models answered 7 minutes later: "Antigravity API error (request-failed,
# endpoint=https://cloudcode-pa.googleapis.com, ...): This model is unavailable
# right now (Resource has been exhausted (e.g. check quota).) ... This is not
# necessarily an account quota wall." It has no reset time and is never a pool
# exhaustion; it is a short cooldown like the z.ai 1302 rate limit.
CAPACITY_COOLDOWN_MINUTES = 10.0
_CAPACITY_COOLDOWN = timedelta(minutes=CAPACITY_COOLDOWN_MINUTES)
_CAPACITY_MARKER = "resource has been exhausted"
_CAPACITY_CONTEXT = ("unavailable right now", "antigravity api error", "not necessarily an account quota wall")
_ERROR_MODEL = re.compile(r"model=(?P<model>[A-Za-z0-9._/+-]+)")


def scan_antigravity_capacity(
    *,
    agents_dir: str | Path | None = None,
    cooldown: timedelta = _CAPACITY_COOLDOWN,
    now: datetime | None = None,
) -> dict[str, Any] | None:
    """A recent Antigravity per-model capacity error as one ``client_limits`` entry.

    ``Resource has been exhausted (e.g. check quota)`` from cloudcode-pa with
    "This model is unavailable right now" is a service-side capacity signal,
    not the account's quota: the windows keep their numbers and ``usable_now``
    stays quota-based, so the entry only warns that a client failed lately and
    ages out after the cooldown. A real quota refusal (``Individual quota
    reached``, ``QUOTA_EXHAUSTED``) is the refusal scan's job and is skipped.
    """
    try:
        now_utc = _as_utc(now)
    except (OverflowError, OSError, ValueError):
        return None
    root = _resolve_agents_dir(agents_dir)
    if root is None or not isinstance(cooldown, timedelta) or cooldown <= timedelta(0):
        return None
    try:
        if not root.is_dir():
            return None
    except OSError:
        return None
    cutoff = _safe_sub_delta(now_utc, cooldown)
    if cutoff is None:
        return None
    best: tuple[datetime, datetime, Path, dict[str, Any]] | None = None
    failed = 0
    models: dict[str, None] = {}
    for path, doc in _iter_error_docs(root, lookback=cooldown, now=now_utc, any_status=True):
        text = str(doc.get("lastError") or "")[:_MAX_TEXT_SCAN_CHARS]
        low = text.casefold()
        if _CAPACITY_MARKER not in low or not any(ctx in low for ctx in _CAPACITY_CONTEXT):
            continue
        if any(marker in low for marker in _EXHAUSTED_MARKERS):
            continue
        event = _event_time(doc)
        if event is None or event < cutoff:
            continue
        cooldown_until = _safe_add_delta(event, cooldown)
        if cooldown_until is None:
            continue
        failed += 1
        named = _ERROR_MODEL.search(text)
        raw_model = named["model"] if named else _model_of(doc)
        if raw_model:
            clean_model = _sanitize_text(raw_model.removeprefix("antigravity/"), max_len=128)
            if clean_model:
                models[clean_model] = None
        if best is None or event > best[0]:
            best = (event, cooldown_until, path, doc)
    if best is None:
        return None
    event, cooldown_until, path, doc = best
    minutes_ago = max(0, int((now_utc - event).total_seconds() // 60))
    model_text = _sanitize_text(", ".join(models), max_len=160) if models else "an antigravity model"
    last_limited_iso = _safe_local_iso(event)
    cooldown_iso = _safe_local_iso(cooldown_until)
    return {
        "client": "paseo-agent",
        "kind": "capacity",
        "state": "limited",
        "source": "paseo-agent-error",
        "provider_hint": "antigravity",
        "last_limited_at": last_limited_iso,
        "cooldown_until": cooldown_iso,
        "cooldown_minutes": round(cooldown.total_seconds() / 60, 1),
        "failed_attempts": failed,
        "models": list(models),
        "error": _sanitize_text(str(doc.get("lastError") or ""), max_len=240),
        "evidence": _sanitize_text(str(path), max_len=4096),
        "message": _sanitize_text(
            f"a paseo agent got Antigravity's 'Resource has been exhausted' capacity error on {model_text} "
            f"{minutes_ago}m ago (limited until {cooldown_iso}); the service said "
            "this is not necessarily an account quota wall: the pool's quota numbers and usable_now are untouched; "
            "retry a different model or wait for the cooldown"
        ),
    }


def paseo_note_evidence_gone(evidence: str) -> bool:
    """True when a note's Paseo evidence file no longer shows the refusal.

    The evidence file is the daemon's per-agent state: when the agent's next
    run succeeds (or the daemon clears the error), ``lastError`` is gone and
    the refusal is superseded by a fresh successful probe — the exhaustion
    note must stop holding the pool out before its reset (2026-11-12 goal).
    Non-Paseo evidence paths (acp logs) are never "gone" here: their notes
    expire by reset only.
    """
    raw_evidence: Any = evidence
    if not isinstance(raw_evidence, str):
        return False
    raw_path = _coerce_path_str(raw_evidence)
    if raw_path is None:
        return False
    try:
        agents_dir = paseo_agents_dir()
        root = agents_dir.resolve(strict=False)
        resolved = raw_path.resolve(strict=False)
    except (RuntimeError, OSError, ValueError):
        return False
    if raw_path == agents_dir or raw_path == root or resolved == root:
        return False
    if not resolved.is_relative_to(root):
        return False
    base: Path | None = None
    rel: Path | None = None
    for candidate in (agents_dir, root):
        if raw_path.is_relative_to(candidate):
            base = candidate
            rel = raw_path.relative_to(candidate)
            break
    if base is None or rel is None or rel == Path(".") or ".." in rel.parts:
        return False
    current = base
    for part in rel.parts:
        current = current / part
        try:
            if current.is_symlink():
                return False
        except OSError:
            return False
    status, doc = _read_json_regular(raw_path)
    if status == "missing":
        return True  # evidence deleted: the refusal no longer stands
    if status != "ok" or doc is None:
        return False  # symlink/corrupt/unreadable/oversized: keep note intact
    if str(doc.get("lastStatus") or "") != "error":
        return True
    text = str(doc.get("lastError") or "")[:_MAX_TEXT_SCAN_CHARS].casefold()
    if not text:
        return True
    # 1308 is quota ("usage limit reached ... reset at"), not the 1302
    # rate limit. A live 1308 must keep its note until the stated reset
    # (review F2); a later 1302 on the same file does not.
    refusal_standing = (
        any(marker in text for marker in _EXHAUSTED_MARKERS)
        or _SPEND_LIMIT_MARKER in text
        or parse_zai_usage_limit(text) is not None
    ) and not any(marker in text for marker in _THROTTLE_MARKERS)
    return not refusal_standing


def scan_paseo_throttle(
    *,
    agents_dir: str | Path | None = None,
    cooldown: timedelta = _THROTTLE_COOLDOWN,
    now: datetime | None = None,
) -> dict[str, Any] | None:
    """A recent short Paseo-agent rate limit as one ``client_limits`` entry.

    The Pi z.ai 429 (``code 1302``, "Rate limit reached for requests") clears
    in minutes, so the entry ages out of the cooldown window exactly like the
    agy CLI lockout ages out of its lookback — and never flips the pool.
    """
    try:
        now_utc = _as_utc(now)
    except (OverflowError, OSError, ValueError):
        return None
    root = _resolve_agents_dir(agents_dir)
    if root is None or not isinstance(cooldown, timedelta) or cooldown <= timedelta(0):
        return None
    try:
        if not root.is_dir():
            return None
    except OSError:
        return None
    cutoff = _safe_sub_delta(now_utc, cooldown)
    if cutoff is None:
        return None
    best: tuple[datetime, datetime, Path, dict[str, Any]] | None = None
    for path, doc in _iter_error_docs(root, lookback=cooldown, now=now_utc):
        text = str(doc.get("lastError") or "")[:_MAX_TEXT_SCAN_CHARS]
        low = text.casefold()
        if not any(marker in low for marker in _THROTTLE_MARKERS):
            continue
        if any(marker in low for marker in _EXHAUSTED_MARKERS):
            continue  # an exhaustion is the refusal scan's job, not a cooldown
        event = _event_time(doc)
        if event is None or event < cutoff:
            continue
        cooldown_until = _safe_add_delta(event, cooldown)
        if cooldown_until is None:
            continue
        if best is None or event > best[0]:
            best = (event, cooldown_until, path, doc)
    if best is None:
        return None
    event, cooldown_until, path, doc = best
    provider = _sanitize_text(_provider_of(doc) or "pi", max_len=64) or "pi"
    raw_model = _model_of(doc)
    model = _sanitize_text(raw_model, max_len=128) if raw_model else None
    label = f"{provider}" + (f"/{model}" if model else "")
    minutes_ago = max(0, int((now_utc - event).total_seconds() // 60))
    last_limited_iso = _safe_local_iso(event)
    cooldown_iso = _safe_local_iso(cooldown_until)
    return {
        "client": "paseo-agent",
        "state": "limited",
        "source": "paseo-agent-error",
        "provider_hint": provider,
        "last_limited_at": last_limited_iso,
        "cooldown_until": cooldown_iso,
        "cooldown_minutes": round(cooldown.total_seconds() / 60, 1),
        "error": _sanitize_text(str(doc.get("lastError") or ""), max_len=240),
        "evidence": _sanitize_text(str(path), max_len=4096),
        "message": _sanitize_text(
            f"a paseo agent on {label} got a 429 rate limit {minutes_ago}m ago "
            f"(limited until {cooldown_iso}); a short rate limit, "
            "not quota exhaustion — the pool's quota numbers and usable_now are untouched; "
            "retry after fresh quota and client-availability checks, or wait for the cooldown"
        ),
    }
