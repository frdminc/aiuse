"""Detect quota percentages that froze while the pool was actively used.

On 2026-10-18 Google's Antigravity Claude/GPT weekly reading stayed at the
identical CodexBar float ``59.054479002952576`` (OpenUsage ``59.0``) from
12:01Z through 13:45Z while agy Claude/Opus turns kept spending, then a 429
at 13:55Z and CodexBar ``100%`` at 14:00Z. A ``fresh`` cache of that frozen
41% left routed work into an already-draining pool.

aiuse cannot fix Google's endpoint. Fail closed only when **both** hold:

1. The same ``used_percent`` for a provider pool window spans at least
   ``min_frozen_seconds`` of recent snapshot history, and
2. An acp-run log under ``~/.local/state/acp-run/`` shows a turn for that
   provider whose applied model belongs to that pool family **during** the
   flat span (claude-*/gpt-* → ``claude_gpt``, gemini-4-argon* → ``gemini_argon`` when the
   account reports an Argon-own window, else the shared ``gemini``; other
   gemini-* → ``gemini``).

Idle flat pools (overnight Gemini, unused grok/copilot reserves, quiet
weekly windows) stay routable — those are exactly what ``--available``
should burn. No usage evidence → no flag, whatever the span.
"""

from __future__ import annotations

import json
import math
import numbers
import os
import re
import stat
from collections.abc import Iterable, Mapping
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from aiuse.analysis.pace import collapse_gemini_family, independent_pool_key
from aiuse.collectors.acp_usage import ACP_AGENT_PROVIDERS, default_acp_log_dir
from aiuse.models import parse_dt, utcnow
from aiuse.quota_refusals import nominal_pool_family_for_acp_model

DEFAULT_MIN_FROZEN_SECONDS = 2700.0  # 45 minutes
DEFAULT_HISTORY_HOURS = 6.0
DEFAULT_HISTORY_MAX = 24
_MAX_ACP_FILES = 120
_MAX_LOG_BYTES = 2 * 1024 * 1024
_MAX_HISTORY_HOURS = 24.0 * 365.0
_MAX_HISTORY_MAX = 1000
_O_CLOEXEC = getattr(os, "O_CLOEXEC", 0)
_O_NOFOLLOW = getattr(os, "O_NOFOLLOW", 0)
_O_NONBLOCK = getattr(os, "O_NONBLOCK", 0)
_NON_ITERABLE_TYPES = (str, bytes, bytearray, memoryview, Mapping)

_LOG_NAME = re.compile(r"^(\d{8})-(\d{6})-(.+)-(\d+)\.(jsonl|stderr)$")
_APPLIED_MODEL = re.compile(r"applied:\s*model=([A-Za-z0-9._+-]+)", re.IGNORECASE)
_SET_MODEL = re.compile(
    r'"id"\s*:\s*"model"[^}]*"value"\s*:\s*"([^"]+)"|'
    r'"value"\s*:\s*"([^"]+)"[^}]*"id"\s*:\s*"model"',
)


def _finite_float(value: object) -> float | None:
    if isinstance(value, bool) or not isinstance(value, numbers.Real):
        return None
    try:
        number = float(value)
    except (OverflowError, TypeError, ValueError):
        return None
    if not math.isfinite(number):
        return None
    return 0.0 if number == 0.0 else number


def _as_utc(value: object) -> datetime | None:
    if not isinstance(value, datetime):
        return None
    try:
        if value.tzinfo is None or value.utcoffset() is None:
            return value.replace(tzinfo=timezone.utc)
        return value.astimezone(timezone.utc)
    except (OverflowError, ValueError):
        return None


def _safe_iterable(value: object) -> Iterable[object]:
    if isinstance(value, Iterable) and not isinstance(value, _NON_ITERABLE_TYPES):
        return value
    return ()


def _expand_dir_path(path_str: str) -> Path | None:
    if not path_str or "\x00" in path_str:
        return None
    stripped = path_str.lstrip()
    if stripped.startswith("~") and path_str != stripped:
        return None
    if path_str == "~" or path_str.startswith("~/"):
        if not os.environ.get("HOME", "").strip():
            return None
    try:
        expanded = Path(path_str).expanduser()
    except (RuntimeError, ValueError, OSError):
        return None
    expanded_str = str(expanded)
    if expanded_str.startswith("~"):
        return None
    return expanded


def _resolve_dir(raw: object) -> Path | None:
    if raw is None:
        raw_override = os.environ.get("AIUSE_ACP_LOG_DIR", "")
        if raw_override.strip():
            if _expand_dir_path(raw_override) is None:
                return None
        elif not os.environ.get("HOME", "").strip():
            return None
        try:
            candidate: object = default_acp_log_dir()
        except (RuntimeError, OSError, ValueError):
            return None
    else:
        candidate = raw
    if isinstance(candidate, bytes) or not isinstance(candidate, (str, os.PathLike)):
        return None
    try:
        path_str = os.fspath(candidate)
    except (TypeError, ValueError):
        return None
    if not isinstance(path_str, str):
        return None
    return _expand_dir_path(path_str)


def _read_bounded_text(path: Path, max_bytes: int = _MAX_LOG_BYTES) -> str | None:
    flags = os.O_RDONLY | _O_NONBLOCK | _O_CLOEXEC | _O_NOFOLLOW
    try:
        fd = os.open(path, flags)
    except (OSError, ValueError):
        return None
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            return None
        limit = max(0, max_bytes)
        if limit == 0:
            return ""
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
    except OSError:
        return None
    finally:
        try:
            os.close(fd)
        except OSError:
            pass
    return b"".join(chunks).decode("utf-8", errors="replace")


def _window_fingerprint(provider: object, window: object) -> tuple[Any, ...] | None:
    if not isinstance(provider, str) or not isinstance(window, Mapping):
        return None
    used = _finite_float(window.get("used_percent"))
    if used is None:
        return None
    raw_label = window.get("label")
    label = raw_label if isinstance(raw_label, str) else ""
    raw_wid = window.get("window_id")
    wid = raw_wid.strip().casefold() or None if isinstance(raw_wid, str) else None
    family = independent_pool_key(label, window_id=wid, provider=provider)
    raw_minutes = window.get("window_minutes")
    if isinstance(raw_minutes, bool):
        minutes: int | float | None = None
    elif isinstance(raw_minutes, int):
        minutes = raw_minutes
    elif isinstance(raw_minutes, float):
        minutes = _finite_float(raw_minutes)
    else:
        minutes = None
    raw_resets = window.get("resets_at")
    resets = raw_resets if isinstance(raw_resets, str) else ""
    # Whole percents so OpenUsage's 59.0 matches CodexBar's 59.054… float.
    return (provider, family, minutes, round(used), resets)


def _iter_account_windows(snap: object, *, skip_carried: bool = False) -> list[tuple[str, Mapping[str, Any]]]:
    if not isinstance(snap, Mapping):
        return []
    rows: list[tuple[str, Mapping[str, Any]]] = []
    for account in _safe_iterable(snap.get("accounts")):
        if not isinstance(account, Mapping):
            continue
        if skip_carried and account.get("carried_forward"):
            # A copy of an earlier reading kept through a sampler cadence skip:
            # not a new measurement, so it must not stretch a "frozen" span.
            continue
        provider = account.get("provider")
        if not isinstance(provider, str) or not provider:
            continue
        for window in _safe_iterable(account.get("windows")):
            if isinstance(window, Mapping):
                rows.append((provider, window))
    return rows


def _history_rows(
    history: list[Mapping[str, Any]] | None,
    *,
    now: datetime,
    history_hours: float,
    history_max: int,
) -> list[tuple[datetime, Mapping[str, Any]]]:
    now_utc = _as_utc(now)
    if now_utc is None:
        return []
    hours = _finite_float(history_hours)
    if hours is None or hours <= 0:
        return []
    hours = min(hours, _MAX_HISTORY_HOURS)
    max_rows = (
        min(history_max, _MAX_HISTORY_MAX)
        if isinstance(history_max, int) and not isinstance(history_max, bool) and history_max > 0
        else 0
    )
    if max_rows == 0:
        return []
    if history is None:
        from aiuse.analysis.history import load_recent_snapshots

        history = load_recent_snapshots(
            retention_days=max(1, int(hours / 24) + 1),
            max_count=max_rows,
        )
    try:
        cutoff = now_utc - timedelta(hours=hours)
    except OverflowError:
        cutoff = datetime.min.replace(tzinfo=timezone.utc)
    rows: list[tuple[datetime, Mapping[str, Any]]] = []
    for snap in _safe_iterable(history):
        if not isinstance(snap, Mapping):
            continue
        try:
            raw_collected = parse_dt(snap.get("collected_at"))
        except (OverflowError, TypeError, ValueError):
            continue
        collected = _as_utc(raw_collected)
        if collected is None or collected < cutoff:
            continue
        rows.append((collected, snap))
    rows.sort(key=lambda item: item[0], reverse=True)
    return rows[:max_rows]


def _filename_start(name: object) -> datetime | None:
    if not isinstance(name, str):
        return None
    match = _LOG_NAME.match(name)
    if match is None:
        return None
    try:
        naive = datetime.strptime(f"{match.group(1)}{match.group(2)}", "%Y%m%d%H%M%S")
        # acp-run names files in local wall time.
        return naive.astimezone().astimezone(timezone.utc)
    except (ValueError, OverflowError, OSError):
        return None


def _models_from_text(text: object) -> list[str]:
    if not isinstance(text, str):
        return []
    found: list[str] = []
    for match in _APPLIED_MODEL.finditer(text):
        found.append(match.group(1))
    for match in _SET_MODEL.finditer(text):
        value = match.group(1) or match.group(2)
        if value:
            found.append(value)
    # set_config JSON lines: {"kind":"set_config","data":{"id":"model","value":"…"}}
    for line in text.splitlines():
        if '"id"' not in line or "model" not in line:
            continue
        try:
            event = json.loads(line)
        except (ValueError, RecursionError):
            continue
        if not isinstance(event, dict) or event.get("kind") != "set_config":
            continue
        data = event.get("data")
        if isinstance(data, dict) and data.get("id") == "model":
            value = data.get("value")
            if isinstance(value, str) and value:
                found.append(value)
    return found


def _event_times(text: object) -> list[datetime]:
    if not isinstance(text, str):
        return []
    times: list[datetime] = []
    for line in text.splitlines():
        if '"t"' not in line[:40] and not line.lstrip().startswith('{"t"'):
            continue
        try:
            event = json.loads(line)
        except (ValueError, RecursionError):
            continue
        raw = event.get("t") if isinstance(event, dict) else None
        ts = _finite_float(raw)
        if ts is None:
            continue
        try:
            times.append(datetime.fromtimestamp(ts, tz=timezone.utc))
        except (ValueError, OverflowError, OSError):
            continue
    return times


def scan_acp_pool_activity(
    *,
    since: datetime,
    until: datetime,
    log_dir: str | Path | None = None,
) -> set[tuple[str, str | None]]:
    """``{(provider, pool_family)}`` with an acp-run turn overlapping ``[since, until]``.

    ``pool_family`` is ``None`` when the provider has no split (or the model
    could not be mapped); that still counts as activity for every window of
    that provider whose fingerprint family is also ``None``.
    """
    since_utc = _as_utc(since)
    until_utc = _as_utc(until)
    if since_utc is None or until_utc is None or until_utc < since_utc:
        return set()
    root = _resolve_dir(log_dir)
    if root is None:
        return set()
    try:
        if not root.is_dir():
            return set()
    except OSError:
        return set()
    # Widen the mtime window slightly so a long turn that started just before
    # ``since`` is still opened.
    try:
        mtime_floor = (since_utc - timedelta(hours=2)).timestamp()
    except (OverflowError, OSError, ValueError):
        mtime_floor = float("-inf")
    recent: list[tuple[float, Path]] = []
    try:
        with os.scandir(root) as it:
            for entry in it:
                try:
                    if entry.is_symlink() or not entry.is_file(follow_symlinks=False):
                        continue
                    if not entry.name.endswith((".jsonl", ".stderr")):
                        continue
                    if _LOG_NAME.match(entry.name) is None:
                        continue
                    mtime = entry.stat(follow_symlinks=False).st_mtime
                except OSError:
                    continue
                if not math.isfinite(mtime) or mtime < mtime_floor:
                    continue
                recent.append((mtime, Path(entry.path)))
    except OSError:
        return set()
    recent.sort(reverse=True)

    active: set[tuple[str, str | None]] = set()
    for _mtime, path in recent[:_MAX_ACP_FILES]:
        match = _LOG_NAME.match(path.name)
        if match is None:
            continue
        agent = match.group(3)
        provider = ACP_AGENT_PROVIDERS.get(agent)
        if provider is None:
            continue
        start = _filename_start(path.name)
        text = _read_bounded_text(path)
        if text is None:
            continue
        times = _event_times(text)
        if start is not None:
            times.append(start)
        if not times:
            try:
                times.append(datetime.fromtimestamp(path.stat().st_mtime, tz=timezone.utc))
            except (OSError, ValueError, OverflowError):
                continue
        if not any(since_utc <= moment <= until_utc for moment in times):
            continue
        models = _models_from_text(text)
        if not models:
            # A turn for this provider with no model id still counts for
            # unsplit providers (family None).
            active.add((provider, None))
            continue
        for model in models:
            family = nominal_pool_family_for_acp_model(provider, model)
            active.add((provider, family))
    return active


def _collapse_activity(
    active: set[tuple[str, str | None]], reported: Mapping[str, set[str]]
) -> set[tuple[str, str | None]]:
    """Fold a nominal Gemini frontier family into ``gemini`` where the account has no own window.

    The ACP scan records the family a model draws when its plan carves out its
    own window (``gemini_argon``); on a plan with one shared Gemini pool that
    activity spent ``gemini``.
    """
    return {
        (prov, collapse_gemini_family(fam, reported.get(prov, set())) if prov == "antigravity" else fam)
        for prov, fam in active
    }


def _reported_by_fingerprint(snap: object) -> dict[tuple[Any, ...], list[set[str]]]:
    """Fingerprint -> the pool families each account holding that window may have.

    Per account, never per provider: one account's Argon window must not decide
    how another account's Argon activity folds. An antigravity account counts
    ``gemini_argon`` as a family it may have unless ``enrich_snapshot`` proved it has
    no Argon window (``_argon_proven_absent``: hidden, unreadable or missing
    windows are not proof).
    """
    if not isinstance(snap, Mapping):
        return {}
    out: dict[tuple[Any, ...], list[set[str]]] = {}
    for account in _safe_iterable(snap.get("accounts")):
        if not isinstance(account, Mapping):
            continue
        provider = account.get("provider")
        if not isinstance(provider, str) or not provider:
            continue
        held: dict[tuple[Any, ...], None] = {}
        families: set[str] = set()
        for window in _safe_iterable(account.get("windows")):
            if not isinstance(window, Mapping):
                continue
            fp = _window_fingerprint(provider, window)
            if fp is None:
                continue
            held[fp] = None
            if isinstance(fp[1], str):
                families.add(fp[1])
        if provider == "antigravity" and not account.get("_argon_proven_absent"):
            families.add("gemini_argon")
        for fp in held:
            out.setdefault(fp, []).append(families)
    return out


def _usage_covers(
    active: set[tuple[str, str | None]],
    *,
    provider: str,
    family: str | None,
) -> bool:
    if (provider, family) in active:
        return True
    # Unmapped-model activity on a split vendor does not cover a specific family.
    if family is None and any(prov == provider for prov, _fam in active):
        return True
    return False


def apply_frozen_measurements(
    snap: dict[str, Any],
    *,
    now: datetime | None = None,
    history: list[Mapping[str, Any]] | None = None,
    min_frozen_seconds: float = DEFAULT_MIN_FROZEN_SECONDS,
    history_hours: float = DEFAULT_HISTORY_HOURS,
    history_max: int = DEFAULT_HISTORY_MAX,
    log_dir: str | Path | None = None,
    activity: set[tuple[str, str | None]] | None = None,
) -> dict[str, Any]:
    """Mark flat-and-spent windows as frozen; idle flats stay routable.

    Mutates ``snap`` in place. A frozen applicable window forces
    ``usable_now`` false so ``--available`` will not advertise it.

    ``activity`` is an optional precomputed ``scan_acp_pool_activity`` result
    (tests inject it); when omitted the acp-run log dir is scanned.
    """
    snap_obj: object = snap
    if not isinstance(snap_obj, dict):
        return snap
    min_s = _finite_float(min_frozen_seconds)
    if min_s is None or min_s <= 0:
        return snap
    now_utc = _as_utc(now if now is not None else utcnow())
    if now_utc is None:
        return snap

    current_fps: set[tuple[Any, ...]] = set()
    for provider, window in _iter_account_windows(snap):
        fp = _window_fingerprint(provider, window)
        if fp is None:
            continue
        current_fps.add(fp)

    if not current_fps:
        return snap

    rows = _history_rows(history, now=now_utc, history_hours=history_hours, history_max=history_max)
    # fingerprint -> (oldest_seen, newest_seen)
    spans: dict[tuple[Any, ...], tuple[datetime, datetime]] = {}
    for collected, past in rows:
        for provider, window in _iter_account_windows(past, skip_carried=True):
            fp = _window_fingerprint(provider, window)
            if fp is None or fp not in current_fps:
                continue
            oldest, newest = spans.get(fp, (collected, collected))
            if collected < oldest:
                oldest = collected
            if collected > newest:
                newest = collected
            spans[fp] = (oldest, newest)

    candidate_fps = {fp for fp, (oldest, newest) in spans.items() if (newest - oldest).total_seconds() >= min_s}
    if not candidate_fps:
        return snap

    sanitized_activity: set[tuple[str, str | None]] | None = None
    if activity is not None:
        sanitized_activity = set()
        for item in _safe_iterable(activity):
            if (
                isinstance(item, tuple)
                and len(item) == 2
                and isinstance(item[0], str)
                and (item[1] is None or isinstance(item[1], str))
            ):
                sanitized_activity.add((item[0], item[1]))

    reported_by_fp = _reported_by_fingerprint(snap)
    frozen_fps: set[tuple[Any, ...]] = set()
    for fp in candidate_fps:
        provider = str(fp[0])
        family = fp[1] if isinstance(fp[1], str) or fp[1] is None else None
        if sanitized_activity is None:
            # Scan each candidate's own flat span, not the union of every
            # candidate's span. A single union window let a turn in a
            # *different* candidate's span leak onto this one: a codex turn
            # during an earlier 20%→21% span marked codex's later flat 25%
            # window "spent" even though no codex activity fell inside it.
            oldest, newest = spans[fp]
            raw_activity = scan_acp_pool_activity(since=oldest, until=newest, log_dir=log_dir)
        else:
            raw_activity = sanitized_activity
        # Each ACCOUNT holding this window folds the activity by its own families: an
        # Argon turn spent the shared pool only where that plan is proven to have no
        # Argon window, and a Pro account's Argon window must not stop an Ultra
        # account from folding (or the reverse).
        covered = any(
            _usage_covers(_collapse_activity(raw_activity, {provider: held}), provider=provider, family=family)
            for held in reported_by_fp.get(fp, [])
        )
        if covered:
            frozen_fps.add(fp)
    if not frozen_fps:
        return snap

    for account in _safe_iterable(snap.get("accounts")):
        if not isinstance(account, dict):
            continue
        acct_provider = account.get("provider")
        if not isinstance(acct_provider, str) or not acct_provider:
            continue
        touched = False
        for win in _safe_iterable(account.get("windows")):
            if not isinstance(win, dict):
                continue
            fp = _window_fingerprint(acct_provider, win)
            if fp is None or fp not in frozen_fps:
                continue
            oldest, newest = spans[fp]
            span_s = max(0, int((newest - oldest).total_seconds()))
            win["measurement_frozen"] = True
            win["fresh"] = False
            win["stale"] = True
            win["frozen_span_seconds"] = span_s
            win["frozen_note"] = (
                f"used_percent unchanged for {span_s // 60}m while acp-run "
                "spent this pool; upstream quota reading may be lagging — "
                "not trusted for routing"
            )
            touched = True
        if not touched:
            continue
        applicable = [
            w
            for w in _safe_iterable(account.get("windows"))
            if isinstance(w, dict)
            and not (
                isinstance(w.get("quota_scope"), str) and w.get("quota_scope") in {"model_sublimit", "informational"}
            )
            and w.get("pool_family") != "on_demand"
        ]
        if any(w.get("measurement_frozen") for w in applicable):
            account["usable_now"] = False
            account["measurement_frozen"] = True
    return snap
