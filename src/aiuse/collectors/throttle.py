"""Cross-process minimum interval between live quota queries for one provider.

Some vendors punish a burst of quota probes with rate limits that also stop the
user's real work: agy (antigravity) answers queries in quick succession with
429s on every model. Every aiuse entry point — the CLI, the ``aiuse sample``
LaunchAgent, ``aiuse watch``, ``aiuse serve`` — collects through the same
collectors, and several can run at once, so the limit is enforced here through
a locked state file per provider rather than inside any one process.

While a provider is throttled, a collector reuses the payload it stored on its
last allowed query (CodexBar rows carry their own ``updatedAt``, so the reused
row reports its true age) or skips the part of its call that would reach the
vendor (OpenUsage's ``--force``).
"""

from __future__ import annotations

import fcntl
import json
import math
import os
import time
from collections.abc import Callable
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Mapping

from aiuse.analysis import history
from aiuse.config import DEFAULT_QUERY_MIN_INTERVAL, MAX_QUERY_MIN_INTERVAL
from aiuse.models import parse_dt, utcnow

from .base import CollectorError

# Issue #34: a gated provider whose live queries keep returning nothing usable
# (a logged-out or dead client) is backed off further. From the
# EMPTY_STREAK_LIMIT-th consecutive empty answer the interval is multiplied by
# EMPTY_BACKOFF_FACTOR per further empty answer, capped at EMPTY_BACKOFF_CAP
# (never below the configured interval). One usable answer resets it. The cap
# also bounds how long a recovered source stays hidden: 6h kept an offline
# antigravity placeholder on the board ~5h after CodexBar started answering
# again (2026-11-10), so the cap is 1h — still 4x the 15m base interval, so a
# dead client is probed at most hourly.
EMPTY_STREAK_LIMIT = 3
EMPTY_BACKOFF_FACTOR = 4.0
EMPTY_BACKOFF_CAP = 3600.0
_MAX_BACKOFF_STEPS = 64


def throttle_dir() -> Path:
    return history.snapshot_dir().parent / "query-throttle"


def min_intervals(config: Mapping[str, Any] | None) -> dict[str, float]:
    """Provider -> minimum seconds between live queries (config over defaults).

    An invalid value (NaN, text, a boolean, a list) leaves that provider on its
    default, and this table is the one the refresh-gate fields also use, so
    ``refreshable_at`` always agrees with what the gate really enforces.
    """
    table = dict(DEFAULT_QUERY_MIN_INTERVAL)
    configured = (config or {}).get("query_min_interval")
    if isinstance(configured, Mapping):
        for provider, value in configured.items():
            if isinstance(value, bool):
                continue  # float(True) is 1.0: a typo would pass as a 1 s gate
            try:
                seconds = float(value)
            except OverflowError:  # an int of 309+ digits: too large for a float, so clamp (or disable if negative)
                seconds = math.inf if value > 0 else 0.0
            except (TypeError, ValueError):
                continue
            if math.isnan(seconds):
                continue
            table[str(provider).strip().lower()] = min(max(0.0, seconds), MAX_QUERY_MIN_INTERVAL)
    return {provider: seconds for provider, seconds in table.items() if seconds > 0}


def _format_duration(seconds: float) -> str:
    if not math.isfinite(seconds):
        return "0s"
    seconds = max(0, int(round(seconds)))
    if seconds < 60:
        return f"{seconds}s"
    minutes, secs = divmod(seconds, 60)
    if minutes < 60:
        return f"{minutes}m{secs:02d}s" if secs else f"{minutes}m"
    hours, minutes = divmod(minutes, 60)
    return f"{hours}h{minutes:02d}m"


def _coerce_count(raw: Any, default: int, *, minimum: int = 0) -> int:
    """Coerce a persisted counter to an int >= ``minimum``, else ``default``."""
    if raw is None or isinstance(raw, bool):
        return default
    if isinstance(raw, int):
        return raw if raw >= minimum else default
    if isinstance(raw, float) and not math.isfinite(raw):
        return default
    try:
        value = int(raw)
    except (TypeError, ValueError, OverflowError):
        return default
    return max(minimum, value)


class QueryGate:
    """Hold one provider's query lock and decide whether a live query may run.

    Usage::

        with QueryGate("antigravity", min_interval=900, wait=60) as gate:
            if gate.allowed:
                outcome = query()
                gate.record("codexbar", outcome)
            else:
                outcome = gate.reuse("codexbar")

    The lock is held for the whole block, so a second process arriving mid-query
    waits (up to ``wait`` seconds) and then sees the fresh ``queried_at`` instead
    of firing its own query. A process that cannot get the lock in time is
    treated as throttled.
    """

    def __init__(
        self,
        provider: str,
        *,
        min_interval: float,
        wait: float,
        directory: Path | None = None,
    ) -> None:
        self.provider = provider
        self.min_interval = float(min_interval)
        self.wait = max(0.0, float(wait))
        self.directory = directory if directory is not None else throttle_dir()
        self.allowed = False
        self.locked = False
        self.state: dict[str, Any] = {}
        self.now: datetime = utcnow()
        self._lock_fd: int | None = None

    @property
    def _state_path(self) -> Path:
        return self.directory / f"{self.provider}.json"

    @property
    def last_queried_at(self) -> datetime | None:
        return parse_dt(self.state.get("queried_at"))

    @property
    def empty_streak(self) -> int:
        raw = self.state.get("empty_streak")
        if isinstance(raw, bool):
            return 0
        try:
            return max(0, int(raw or 0))
        except (TypeError, ValueError, OverflowError):
            return 0

    @property
    def interval(self) -> float:
        """The interval in force: ``min_interval``, stretched after repeated empty answers."""
        streak = self.empty_streak
        if streak < EMPTY_STREAK_LIMIT:
            return self.min_interval
        # Cap the exponent: 4.0 ** 515 overflows a float, and 4 ** 64 already exceeds any cap.
        steps = min(streak - EMPTY_STREAK_LIMIT + 1, _MAX_BACKOFF_STEPS)
        stretched = self.min_interval * EMPTY_BACKOFF_FACTOR**steps
        return max(self.min_interval, min(stretched, EMPTY_BACKOFF_CAP))

    @property
    def next_allowed_at(self) -> datetime | None:
        last = self.last_queried_at
        return None if last is None else last + timedelta(seconds=self.interval)

    def __enter__(self) -> QueryGate:
        self.directory.mkdir(parents=True, exist_ok=True)
        self._lock_fd = os.open(self.directory / f"{self.provider}.lock", os.O_CREAT | os.O_RDWR, 0o600)
        deadline = time.monotonic() + self.wait
        while True:
            try:
                fcntl.flock(self._lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                self.locked = True
                break
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    break
                time.sleep(0.25)
        self.state = self._read_state()
        self.now = utcnow()
        last = self.last_queried_at
        self.allowed = self.locked and (
            last is None or last > self.now or (self.now - last).total_seconds() >= self.interval
        )
        return self

    def __exit__(self, *exc: object) -> None:
        if self._lock_fd is not None:
            if self.locked:
                fcntl.flock(self._lock_fd, fcntl.LOCK_UN)
            os.close(self._lock_fd)
            self._lock_fd = None

    def _read_state(self) -> dict[str, Any]:
        try:
            data = json.loads(self._state_path.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, json.JSONDecodeError, RecursionError, ValueError):
            return {}
        return data if isinstance(data, dict) else {}

    def reserve(self, source: str) -> None:
        """Durably reserve an uncertain attempt BEFORE I/O; storage errors propagate.

        Opt-in API: existing post-query ``record`` callers retain their behavior.
        A reservation survives process death; its normal interval bounds retry.
        """
        if not self.locked or not self.allowed:
            raise OSError("query reservation requires an allowed locked gate")
        state = {**self.state, "queried_at": utcnow().isoformat(), "queried_by": source}
        tmp = self._state_path.with_suffix(f".reserve.{os.getpid()}.tmp")
        try:
            with tmp.open("w", encoding="utf-8") as stream:
                stream.write(json.dumps(state))
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(tmp, self._state_path)
            directory_fd = os.open(self.directory, os.O_RDONLY)
            try:
                os.fsync(directory_fd)
            finally:
                os.close(directory_fd)
            self.state = state
            self.allowed = False
        finally:
            tmp.unlink(missing_ok=True)

    def record(self, source: str, outcome: Any = None, *, store: bool = True, usable: bool | None = None) -> None:
        """Mark a live query by ``source`` as of now (after it ran); optionally keep its outcome.

        ``usable`` (when the caller can tell) feeds the empty-answer streak that
        stretches :attr:`interval`; None leaves the streak alone.
        """
        if not self.locked:
            return
        at = utcnow()
        self.state["queried_at"] = at.isoformat()
        self.state["queried_by"] = source
        if usable is not None:
            self.state["empty_streak"] = 0 if usable else self.empty_streak + 1
        if store:
            entry: dict[str, Any] = {"fetched_at": at.isoformat()}
            if isinstance(outcome, BaseException):
                entry["error"] = str(outcome)
            else:
                entry["payload"] = outcome
            self.state.setdefault("sources", {})[source] = entry
        tmp = self._state_path.with_suffix(f".json.{os.getpid()}.tmp")
        try:
            tmp.write_text(json.dumps(self.state, default=str), encoding="utf-8")
            os.replace(tmp, self._state_path)
        except OSError:
            tmp.unlink(missing_ok=True)

    def describe(self) -> str:
        """Human-readable reason a query was skipped (for notes and errors)."""
        interval = _format_duration(self.min_interval)
        if self.interval > self.min_interval:
            interval = (
                f"{interval}, stretched to {_format_duration(self.interval)} after "
                f"{self.empty_streak} answers in a row with no usable data"
            )
        last = self.last_queried_at
        if not self.locked and last is None:
            return f"{self.provider} quota query skipped: another aiuse process is querying it"
        if last is None:
            return f"{self.provider} quota queried at most every {interval}"
        age = _format_duration((self.now - last).total_seconds())
        nxt = self.next_allowed_at
        remaining = _format_duration((nxt - self.now).total_seconds()) if nxt else "0s"
        by = self.state.get("queried_by") or "aiuse"
        return (
            f"{self.provider} quota queried at most every {interval} "
            f"(last query {age} ago via {by}; next allowed in {remaining})"
        )

    def reuse(self, source: str) -> Any:
        """The payload ``source`` stored on its last allowed query, else a CollectorError."""
        entry = (self.state.get("sources") or {}).get(source)
        if isinstance(entry, dict):
            if "payload" in entry:
                return entry["payload"]
            if entry.get("error"):
                return CollectorError(f"{entry['error']} [{self.describe()}]")
        return CollectorError(self.describe())

    def reused_from(self, source: str) -> datetime | None:
        entry = (self.state.get("sources") or {}).get(source)
        if isinstance(entry, dict) and "payload" in entry:
            return parse_dt(entry.get("fetched_at"))
        return None


def next_query_at(
    provider: str,
    *,
    min_interval: float,
    timeout_backoff: float = 0.0,
    directory: Path | None = None,
    now: datetime | None = None,
) -> datetime | None:
    """When a live query for ``provider`` is next allowed, read from the throttle state; None without any.

    A read-only view of what ``QueryGate`` and ``TimeoutBackoff`` will enforce: the
    later of the gate's ``queried_at`` plus its interval in force (``min_interval``
    stretched by the empty-answer streak) and the end of the provider's
    timeout backoff (``timeout_backoff`` seconds base; 0 skips that part). It takes no
    lock and never writes. A reading's own time is only a lower bound for this:
    CodexBar's ``updatedAt`` can lag the query by many minutes.
    """
    gate = QueryGate(provider, min_interval=min_interval, wait=0.0, directory=directory)
    gate.state = gate._read_state()
    last = gate.last_queried_at
    # A ``queried_at`` in the future is clock skew: ``QueryGate.__enter__`` allows the
    # query then (as ``TimeoutBackoff.blocked_until`` ignores a future timeout), so the
    # gate must not report it closed.
    skewed = last is not None and last > (now or utcnow())
    candidates = [t for t in (None if skewed else gate.next_allowed_at,) if t is not None]
    if timeout_backoff > 0:
        until = TimeoutBackoff("codexbar", base=timeout_backoff, directory=directory).blocked_until(provider)
        if until is not None:
            candidates.append(until)
    return max(candidates) if candidates else None


class TimeoutBackoff:
    """Cross-process memory of providers whose live query hung until killed.

    A provider that hangs (CodexBar's ``alibabatokenplan`` waits forever when it
    cannot read browser cookies) costs its full timeout on every aiuse run and
    keeps the whole collection that slow. After a timeout the provider is
    skipped for ``base`` seconds, doubling with each further consecutive timeout
    up to ``cap``; a successful query (any answer that is not a timeout) clears
    it. State is one JSON file per source under :func:`throttle_dir`, shared by
    every aiuse process, so the scheduled sampler pays the hang once per
    backoff window instead of once per sample.
    """

    def __init__(
        self,
        source: str,
        *,
        base: float,
        cap: float | None = None,
        directory: Path | None = None,
    ) -> None:
        self.source = source
        self.base = max(0.0, float(base))
        self.cap = max(self.base, float(cap)) if cap is not None else self.base * 12
        self.directory = directory if directory is not None else throttle_dir()

    @property
    def enabled(self) -> bool:
        return self.base > 0

    @property
    def _path(self) -> Path:
        return self.directory / f"{self.source}-timeouts.json"

    def _read(self) -> dict[str, Any]:
        try:
            data = json.loads(self._path.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, json.JSONDecodeError, RecursionError, ValueError):
            return {}
        return data if isinstance(data, dict) else {}

    def _update(self, provider: str, change: Callable[[Any], dict[str, Any] | None]) -> None:
        """Replace ``provider``'s entry with ``change(previous)`` under the file lock (None drops it)."""
        try:
            self.directory.mkdir(parents=True, exist_ok=True)
            fd = os.open(self.directory / f"{self.source}-timeouts.lock", os.O_CREAT | os.O_RDWR, 0o600)
        except OSError:
            return
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            state = self._read()
            entry = change(state.get(provider))
            if entry is None:
                if provider not in state:
                    return
                state.pop(provider, None)
            else:
                state[provider] = entry
            tmp = self._path.with_suffix(f".json.{os.getpid()}.tmp")
            try:
                tmp.write_text(json.dumps(state, default=str), encoding="utf-8")
                os.replace(tmp, self._path)
            except OSError:
                tmp.unlink(missing_ok=True)
        finally:
            fcntl.flock(fd, fcntl.LOCK_UN)
            os.close(fd)

    def _window(self, count: int) -> float:
        steps = min(max(0, count - 1), _MAX_BACKOFF_STEPS)
        try:
            window = self.base * (2**steps)
        except OverflowError:
            return self.cap
        if not math.isfinite(window):
            return self.cap
        return min(self.cap, window)

    def blocked_until(self, provider: str) -> datetime | None:
        """When ``provider``'s timeout backoff ends, or None when it has none (a future timestamp is skew)."""
        if not self.enabled:
            return None
        entry = self._read().get(provider.lower())
        if not isinstance(entry, dict):
            return None
        last = parse_dt(entry.get("timed_out_at"))
        if last is None or last > utcnow():
            return None
        count = _coerce_count(entry.get("count"), 1, minimum=1)
        try:
            return last + timedelta(seconds=self._window(count))
        except OverflowError:
            return None

    def blocked(self, provider: str) -> str | None:
        """Why ``provider`` is skipped right now, or None when it may be queried."""
        if not self.enabled:
            return None
        entry = self._read().get(provider.lower())
        if not isinstance(entry, dict):
            return None
        last = parse_dt(entry.get("timed_out_at"))
        if last is None:
            return None
        count = _coerce_count(entry.get("count"), 1, minimum=1)
        now = utcnow()
        try:
            until = last + timedelta(seconds=self._window(count))
        except OverflowError:
            return None
        if last > now or now >= until:
            return None
        timeout = entry.get("timeout")
        took = ""
        if isinstance(timeout, (int, float)) and not isinstance(timeout, bool):
            timeout_val: float | None
            try:
                timeout_val = float(timeout)
            except (TypeError, ValueError, OverflowError):
                timeout_val = None
            if timeout_val is not None and math.isfinite(timeout_val) and timeout_val >= 0:
                took = f" ({_format_duration(timeout_val)})"
        times = "once" if count == 1 else f"{count} times in a row"
        return (
            f"skipped: query timed out{took} {times}, last {_format_duration((now - last).total_seconds())} ago; "
            f"next try in {_format_duration((until - now).total_seconds())}"
        )

    def record_timeout(self, provider: str, timeout: float) -> None:
        if not self.enabled:
            return

        def bump(previous: Any) -> dict[str, Any]:
            count = _coerce_count(previous.get("count"), 0, minimum=0) + 1 if isinstance(previous, dict) else 1
            return {"timed_out_at": utcnow().isoformat(), "count": count, "timeout": float(timeout)}

        self._update(provider.lower(), bump)

    def clear(self, provider: str) -> None:
        if not self.enabled or provider.lower() not in self._read():
            return
        self._update(provider.lower(), lambda _previous: None)
