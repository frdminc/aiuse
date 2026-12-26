"""Passive ACP-log scan that turns a fresh vendor 429 into an agent note.

Google's Antigravity quota endpoint can serve a frozen used% for an hour or
more while real spend continues (2026-10-18: Claude/GPT weekly stuck at
~59% until a 429, then CodexBar flipped to 100%). When an agent hits
``Individual quota reached`` / ``QUOTA_EXHAUSTED`` with a multi-day reset,
that refusal is stronger evidence than the cached percent — but only if
something records it. ``acp-dispatch`` calls ``aiuse note-exhausted`` on a
classified quota failure; bare ``acp-run`` (and some exit-0 end_turn paths)
do not. This module reads recent acp-run JSONL/stderr and persists the same
note shape so ``enrich_snapshot`` fails closed for ``--available``.
"""

from __future__ import annotations

import os
import re
import stat
from collections.abc import Callable, Iterable
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from aiuse.agent_notes import load_active_notes
from aiuse.analysis.pace import GEMINI_FRONTIER_MODEL_PREFIXES, collapse_gemini_family
from aiuse.collectors.acp_usage import ACP_AGENT_PROVIDERS, default_acp_log_dir
from aiuse.models import parse_dt, utcnow

DEFAULT_LOOKBACK_HOURS = 6.0
_MAX_FILES = 80
_MAX_LOG_BYTES = 2 * 1024 * 1024
_MAX_RETRY_AFTER_SECONDS = 365 * 86400

# Google / cloudcode-pa: Individual quota + quotaResetTimeStamp (weekly).
_RESET_STAMP = re.compile(
    r"quotaResetTimeStamp:(?P<reset>\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?Z)",
    re.IGNORECASE,
)
_ISO_TIMESTAMP = re.compile(
    r"\b(?P<stamp>\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?Z)\b",
    re.IGNORECASE,
)
_RETRY_AFTER = re.compile(
    r"retry-after[:=]\s*(?P<seconds>\d+)",
    re.IGNORECASE,
)
_MODEL = re.compile(
    r"model:(?P<model>claude-[A-Za-z0-9._+-]+|gpt-[A-Za-z0-9._+-]+|gemini-[A-Za-z0-9._+-]+)",
    re.IGNORECASE,
)
_QUOTA_MARKERS = (
    "individual quota reached",
    "reason:quota_exhausted",
    "QUOTA_EXHAUSTED",
    "user_weekly_rate_limited",
    "weekly_rate_limited",
    "user_session_rate_limited",
    "session_rate_limited",
)
_COPILOT_QUOTA_MARKERS = (
    "user_weekly_rate_limited",
    "weekly_rate_limited",
    "user_session_rate_limited",
    "session_rate_limited",
)
_SPEND_LIMIT_MARKERS = (
    "enforced spend limit",
    "organization has reached its configured enforced spend limit",
)
_TRANSPORT_BURST_MARKERS = ("resource_exhausted",)
_LOG_NAME = re.compile(r"^(\d{8})-(\d{6})-(.+)-(\d+)\.(jsonl|stderr)$")
# Multi-day reset: shorter resets are often the 5h / burst window, which the
# existing agy CLI client_limits path already surfaces without flipping the pool.
_MIN_RESET_HORIZON = timedelta(hours=20)


def _as_str(value: object) -> str | None:
    return value if isinstance(value, str) else None


def _as_utc(value: object) -> datetime | None:
    if not isinstance(value, datetime):
        return None
    try:
        if value.tzinfo is None or value.utcoffset() is None:
            value = value.replace(tzinfo=timezone.utc)
        return value.astimezone(timezone.utc)
    except (OverflowError, OSError, ValueError):
        return None


def _as_lookback(value: object) -> timedelta | None:
    if not isinstance(value, timedelta):
        return None
    try:
        if value.total_seconds() <= 0:
            return None
    except (OverflowError, ValueError):
        return None
    return value


def _clean_text(value: object) -> str:
    if value is None:
        return ""
    text = value if isinstance(value, str) else str(value)
    cleaned = "".join(" " if ord(ch) < 32 or ord(ch) == 127 else ch for ch in text)
    return " ".join(cleaned.split())


def _resolve_dir(raw: object, default_fn: Callable[[], Path]) -> Path | None:
    if raw is None or (isinstance(raw, str) and not raw.strip()):
        try:
            candidate = default_fn()
            fspath = os.fspath(candidate)
        except (OSError, RuntimeError, TypeError, ValueError):
            return None
        if not isinstance(fspath, str) or not fspath.strip() or "\x00" in fspath:
            return None
        return Path(fspath)
    if not isinstance(raw, (str, os.PathLike)):
        return None
    try:
        fspath = os.fspath(raw)
    except (OSError, RuntimeError, TypeError, ValueError):
        return None
    if not isinstance(fspath, str) or not fspath.strip() or "\x00" in fspath:
        return None
    try:
        expanded = os.path.expanduser(fspath)
    except (OSError, RuntimeError, ValueError):
        return None
    if expanded == "~" or expanded.startswith("~/") or expanded.startswith("~" + os.sep):
        return None
    if "\x00" in expanded:
        return None
    return Path(expanded)


def _read_bounded_text(path: Path, max_bytes: int | None = None) -> str | None:
    limit = _MAX_LOG_BYTES if max_bytes is None else max_bytes
    if limit <= 0:
        return None
    try:
        fspath = os.fspath(path)
    except (OSError, TypeError, ValueError):
        return None
    if not isinstance(fspath, str) or "\x00" in fspath:
        return None
    flags = os.O_RDONLY | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_CLOEXEC", 0)
    fd = -1
    try:
        fd = os.open(fspath, flags)
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            return None
        if st.st_size > limit:
            os.lseek(fd, st.st_size - limit, os.SEEK_SET)
        chunks: list[bytes] = []
        remaining = limit
        while remaining > 0:
            chunk = os.read(fd, min(65536, remaining))
            if not chunk:
                break
            chunks.append(chunk)
            remaining -= len(chunk)
        return b"".join(chunks).decode("utf-8", errors="replace")
    except OSError:
        return None
    finally:
        if fd >= 0:
            try:
                os.close(fd)
            except OSError:
                pass


def _scandir_regular_files(root: Path, *, recursive: bool = False) -> list[tuple[float, Path]]:
    files: list[tuple[float, Path]] = []
    stack: list[Path] = [root]
    while stack:
        current = stack.pop()
        try:
            with os.scandir(current) as it:
                for entry in it:
                    try:
                        if recursive and entry.is_dir(follow_symlinks=False):
                            stack.append(Path(entry.path))
                            continue
                        if not entry.is_file():
                            continue
                        st = entry.stat()
                        if not stat.S_ISREG(st.st_mode):
                            continue
                    except OSError:
                        continue
                    files.append((st.st_mtime, Path(entry.path)))
        except OSError:
            continue
    return files


def _agent_of(name: object) -> str | None:
    if not isinstance(name, str):
        return None
    match = _LOG_NAME.match(name)
    return match.group(3) if match else None


def pool_family_for_acp_model(
    provider: str, model: str | None, reported_families: Iterable[str] | None = None
) -> str | None:
    """Map an ACP agent model id to an aiuse pool_family for split vendors.

    Antigravity: ``claude-*`` / ``gpt-*`` → ``claude_gpt``; every ``gemini-*`` →
    ``gemini``, except that a Gemini frontier model (``gemini-4-argon*``) maps to
    its own ``gemini_<name>`` family only when ``reported_families`` (the pool
    families of the account's windows) holds it, because only some plans report a
    per-model window (Pro did for Argon; Ultra shares one Gemini pool across
    Carbon, Neon, Hydrogen and Argon). The default ``None`` means "no account read
    yet" and returns the model's NOMINAL family (``gemini_argon``), never the shared
    ``gemini``: folding needs positive evidence about the account (a window
    missing from one reading is not that evidence; see
    ``aiuse.analysis.argon_evidence``), so only a caller that holds an account's
    reported families passes them here.
    Other providers return ``None`` (one residual pool).
    """
    return collapse_gemini_family(nominal_pool_family_for_acp_model(provider, model), reported_families)


def nominal_pool_family_for_acp_model(provider: str, model: str | None) -> str | None:
    """The family a model draws when its account reports an own window for it.

    Discovery sites (refusal logs, ACP activity) have no account in hand; they
    record this nominal family and the consumer folds it with
    ``aiuse.analysis.pace.collapse_gemini_family`` against the windows the
    account actually reports.
    """
    prov = _as_str(provider)
    mod = _as_str(model)
    if prov != "antigravity" or not mod:
        return None
    low = mod.casefold()
    if low.startswith(("claude-", "gpt-")):
        return "claude_gpt"
    if low.startswith("gemini-"):
        for prefix, name in GEMINI_FRONTIER_MODEL_PREFIXES.items():
            if low.startswith(prefix):
                return f"gemini_{name}"
        return "gemini"
    return None


def _family_for(provider: object, model: object) -> str | None:
    prov = _as_str(provider)
    if prov is None:
        return None
    return nominal_pool_family_for_acp_model(prov, _as_str(model))


def _extract_refusal(text: str, *, now: datetime, provider: str | None = None) -> dict[str, Any] | None:
    raw_text = _as_str(text)
    now_utc = _as_utc(now)
    if raw_text is None or now_utc is None:
        return None
    prov = _as_str(provider)
    low = raw_text.casefold()
    if any(marker in low for marker in _SPEND_LIMIT_MARKERS):
        return {
            "resets_at": None,
            "model": None,
            "reason": _clean_text("OpenAI organization enforced spend limit reached (operator action required)"),
            "snippet": _clean_text(raw_text[:240]),
            "refusal_kind": "spend_limit",
            "state": "blocked",
            "operator_action_required": True,
            "usable_now": False,
        }
    if not any(marker.casefold() in low for marker in _QUOTA_MARKERS):
        return None

    if prov == "copilot" or any(m in low for m in _COPILOT_QUOTA_MARKERS):
        is_weekly = "weekly" in low or "user_weekly" in low
        reset_match = _RESET_STAMP.search(raw_text) or _ISO_TIMESTAMP.search(raw_text)
        retry_match = _RETRY_AFTER.search(raw_text)
        resets_at: datetime | None = None
        if reset_match:
            resets_at = _as_utc(parse_dt(reset_match.group(1)))
        elif retry_match:
            try:
                secs = int(retry_match.group("seconds"))
            except ValueError:
                secs = -1
            if 0 < secs <= _MAX_RETRY_AFTER_SECONDS:
                try:
                    resets_at = now_utc + timedelta(seconds=secs)
                except (OverflowError, ValueError):
                    resets_at = None
        if resets_at is None or resets_at <= now_utc:
            try:
                resets_at = now_utc + timedelta(days=7 if is_weekly else 1)
            except (OverflowError, ValueError):
                return None
        reason_label = "weekly rate limit (7-day)" if is_weekly else "session rate limit"
        return {
            "resets_at": resets_at,
            "model": None,
            "reason": _clean_text(f"Copilot {reason_label} exceeded"),
            "snippet": _clean_text(raw_text[:240]),
        }

    reset_match = _RESET_STAMP.search(raw_text)
    if reset_match is None:
        return None
    resets_at = _as_utc(parse_dt(reset_match.group("reset")))
    if resets_at is None or resets_at <= now_utc:
        return None
    if resets_at - now_utc < _MIN_RESET_HORIZON:
        return None
    model_match = _MODEL.search(raw_text)
    model = model_match.group("model") if model_match else None
    return {"resets_at": resets_at, "model": model, "reason": None, "snippet": _clean_text(raw_text[:240])}


def scan_acp_quota_refusals(
    *,
    log_dir: str | Path | None = None,
    lookback: timedelta = timedelta(hours=DEFAULT_LOOKBACK_HOURS),
    now: datetime | None = None,
) -> list[dict[str, Any]]:
    """Recent multi-day quota refusals from acp-run logs, newest first per pool."""
    moment = _as_utc(utcnow() if now is None else now)
    window = _as_lookback(lookback)
    root = _resolve_dir(log_dir, default_acp_log_dir)
    if moment is None or window is None or root is None:
        return []
    try:
        if not root.is_dir():
            return []
        since_ts = (moment - window).timestamp()
    except (OSError, OverflowError, ValueError):
        return []
    recent: list[tuple[float, Path]] = []
    for mtime, path in _scandir_regular_files(root):
        if not path.name.endswith((".jsonl", ".stderr")):
            continue
        if mtime >= since_ts:
            recent.append((mtime, path))
    recent.sort(reverse=True)

    found: dict[tuple[str, str | None], dict[str, Any]] = {}
    for _mtime, path in recent[:_MAX_FILES]:
        agent = _agent_of(path.name)
        if agent is None:
            continue
        provider = ACP_AGENT_PROVIDERS.get(agent)
        if provider is None and agent in ("pi", "openai"):
            provider = "pi"
        if provider is None:
            continue
        text = _read_bounded_text(path)
        if text is None:
            continue
        # JSONL can be large; only scan when a marker appears.
        low = text.casefold()
        has_quota_marker = any(marker in text for marker in _QUOTA_MARKERS if marker.isupper()) or any(
            marker.casefold() in low for marker in _QUOTA_MARKERS
        )
        has_spend_marker = any(marker in low for marker in _SPEND_LIMIT_MARKERS)
        if not has_quota_marker and not has_spend_marker:
            continue
        refusal = _extract_refusal(text, now=moment, provider=provider)
        if refusal is None:
            continue
        if refusal.get("refusal_kind") == "spend_limit":
            # OpenAI org enforced spend limit belongs to the metered API pool (pi/openai_api), never codex.
            provider = "pi"
            family: str | None = "openai_api"
        else:
            family = _family_for(provider, refusal.get("model"))
        key = (provider, family)
        if key in found:
            continue
        safe_name = _clean_text(path.name)
        reason_text = _clean_text(refusal["reason"]) if refusal.get("reason") else ""
        model_text = _clean_text(refusal.get("model")) if refusal.get("model") else ""
        reason = (
            f"acp-run log {safe_name}: {reason_text}"
            if reason_text
            else f"acp-run log {safe_name}: Individual/QUOTA_EXHAUSTED (model={model_text or '?'})"
        )
        resets_dt = _as_utc(refusal.get("resets_at"))
        record: dict[str, Any] = {
            "schema_version": "1.0",
            "provider": provider,
            "pool_family": family,
            "resets_at": resets_dt.isoformat() if resets_dt is not None else None,
            "reason": reason,
            "created_at": moment.isoformat(),
            "source": "agent-reported",
            "evidence": str(path),
        }
        for extra in ("refusal_kind", "state", "operator_action_required", "usable_now"):
            if extra in refusal:
                record[extra] = refusal[extra]
        found[key] = record
    return list(found.values())


def scan_transport_burst_lockouts(
    *,
    agy_log_dir: str | Path | None = None,
    lookback: timedelta | None = None,
    now: datetime | None = None,
) -> dict[str, list[dict[str, Any]]]:
    """Per-transport burst lockouts (e.g. agy CLI 429 RESOURCE_EXHAUSTED).

    Unlike ``scan_acp_quota_refusals``, a CLI burst lockout is recorded only for
    its transport (``cli``) and never marks the underlying subscription pool
    exhausted so working transports (e.g. ``acp``) remain routable.
    """
    from aiuse.client_limits import DEFAULT_LOOKBACK_MINUTES, agy_cli_log_dir, scan_agy_cli_lockout

    moment = _as_utc(utcnow() if now is None else now)
    if moment is None:
        return {}
    window_raw: object = timedelta(minutes=DEFAULT_LOOKBACK_MINUTES) if lookback is None else lookback
    window = _as_lookback(window_raw)
    if window is None:
        return {}
    try:
        _ = moment - window
    except (OverflowError, ValueError):
        return {}
    raw_dir_str = _as_str(agy_log_dir)
    if agy_log_dir is None or (raw_dir_str is not None and not raw_dir_str.strip()):
        log_path: Path | None = None
    else:
        log_path = _resolve_dir(agy_log_dir, agy_cli_log_dir)
        if log_path is None:
            return {}
    agy = scan_agy_cli_lockout(lookback=window, now=moment, log_dir=log_path)
    if agy is None:
        return {}
    entry = dict(agy)
    entry.setdefault("provider", "antigravity")
    entry.setdefault("transport", _clean_text(entry.get("client")) or "cli")
    entry.setdefault("usable", False)
    entry.setdefault("pool_exhausted", False)
    return {"antigravity": [entry]}


def scan_pi_quota_refusals(
    *,
    sessions_dir: str | Path | None = None,
    lookback: timedelta = timedelta(hours=DEFAULT_LOOKBACK_HOURS),
    now: datetime | None = None,
) -> list[dict[str, Any]]:
    """Recent quota/balance refusals from Pi session JSONL logs (``~/.pi/agent/sessions``)."""
    import json

    from aiuse.models import canonical_provider

    moment = _as_utc(utcnow() if now is None else now)
    window = _as_lookback(lookback)
    root = _resolve_dir(sessions_dir, lambda: Path.home() / ".pi" / "agent" / "sessions")
    if moment is None or window is None or root is None:
        return []
    try:
        if not root.is_dir():
            return []
        since_ts = (moment - window).timestamp()
    except (OSError, OverflowError, ValueError):
        return []
    recent: list[tuple[float, Path]] = []
    for mtime, path in _scandir_regular_files(root, recursive=True):
        if not path.name.endswith(".jsonl"):
            continue
        if mtime >= since_ts:
            recent.append((mtime, path))
    recent.sort(reverse=True)

    found: dict[tuple[str, str | None], dict[str, Any]] = {}
    for _mtime, path in recent[:_MAX_FILES]:
        text = _read_bounded_text(path)
        if text is None:
            continue
        lines = text.splitlines()
        for line in reversed(lines):
            if "error" not in line and "429" not in line and "402" not in line:
                continue
            try:
                obj = json.loads(line)
            except ValueError:
                continue
            if not isinstance(obj, dict) or obj.get("type") != "message":
                continue
            msg = obj.get("message")
            if not isinstance(msg, dict) or msg.get("role") != "assistant":
                continue
            err = msg.get("errorMessage")
            if not isinstance(err, str) or not err.strip():
                continue
            raw_prov_obj = msg.get("provider")
            raw_prov = raw_prov_obj.strip() if isinstance(raw_prov_obj, str) else ""
            if not raw_prov or raw_prov == "xai-oauth":
                provider = "grok" if raw_prov == "xai-oauth" else ""
            else:
                provider = canonical_provider(raw_prov)
            if not provider:
                continue
            extracted = _extract_refusal(err, now=moment, provider=provider)
            if extracted is None:
                continue
            raw_model = msg.get("model")
            ext_model = extracted.get("model")
            model: str | None = (
                (_clean_text(raw_model) if isinstance(raw_model, str) else "")
                or (_clean_text(ext_model) if isinstance(ext_model, str) else "")
                or None
            )
            family = _family_for(provider, model)
            key = (provider, family)
            if key not in found:
                ext_reason = extracted.get("reason")
                reason = (
                    _clean_text(ext_reason)
                    if isinstance(ext_reason, str) and ext_reason.strip()
                    else f"pi session refusal ({model or _clean_text(provider)})"
                )
                found[key] = {
                    "provider": provider,
                    "pool_family": family,
                    "resets_at": _as_utc(extracted.get("resets_at")),
                    "reason": reason,
                    "model": model,
                    "source": "pi-session",
                }
    return list(found.values())


def persist_acp_quota_refusals(
    *,
    now: datetime | None = None,
) -> list[dict[str, Any]]:
    """Discover ACP refusals into agent notes; return the active note list."""
    moment = _as_utc(utcnow() if now is None else now)
    if moment is None:
        return []
    return load_active_notes(now=moment, prune=True, discover_acp=True)
