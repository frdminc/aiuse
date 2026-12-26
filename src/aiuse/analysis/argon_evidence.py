"""Durable evidence that an Antigravity account has no Argon-own quota window.

Whether ``gemini-4-argon`` draws its own pool is a fact about the account's
plan (Google AI Pro reported "Gemini 4 Argon weekly"; Google AI Ultra shares
one Gemini pool across Carbon, Neon, Hydrogen and Argon), and CodexBar gives no
plan field. Folding the ``gemini_argon`` family into the shared ``gemini``
pool is therefore only safe on POSITIVE evidence that the plan has no Argon
window. One reading without the window proves nothing: the window can be hidden
(``[hidden_pools]``), unreadable, or missing from a partial reading, and folding
then turns an Argon refusal into a false exhaustion of the whole Flash pool
(schema 1.8 adversary review, finding 3).

This module keeps a small per-account record of consecutive readings that show
the shared Gemini (Flash) window and no Argon window. The fold is proven only after
``MIN_ABSENT_SECONDS`` and ``MIN_ABSENT_READINGS`` of such readings; one reading
that shows an Argon window resets the record. Everything else, including a
hidden Argon family and a missing or corrupt store, reads as "Argon may exist":
the family is treated as reported and nothing folds. The record is keyed by a
hash of the account name so the file holds no email address. The hash is
unsalted: the key is pseudonymous, not anonymous (see ``account_key``).

Only the COLLECTION path writes the store (``record_readings(record=True)``, reached
from ``history.save_snapshot``, so ``--available --live`` and ``--available`` with no
``latest.json`` write it: they collect). Every read path (cache ``--available``, cache
``--json``, serve, watch) uses the read-only ``proven_absent``, which neither writes nor
creates the directory, so re-reading one cached snapshot cannot advance the
evidence. A reading stamped in the future (clock skew) is skipped, never
clamped. A corrupt or foreign-typed record resets to "no evidence"; nothing in
this module raises on a damaged store.
"""

from __future__ import annotations

import contextlib
import fcntl
import hashlib
import json
import os
import stat
import tempfile
import time
from collections.abc import Iterable, Iterator, Mapping
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from aiuse.models import parse_dt

LOCK_WAIT_SECONDS = 2.0  # longest the collection path waits for the store lock before going without

ARGON_FAMILY = "gemini_argon"
GEMINI_FAMILY = "gemini"
# Consecutive no-Argon readings must span this long, and number at least this many.
MIN_ABSENT_SECONDS = 6 * 3600.0
MIN_ABSENT_READINGS = 3
_PRUNE_AFTER = timedelta(days=30)
_MAX_RECORDS = 50
_MAX_STORE_BYTES = 2 * 1024 * 1024
_DEFAULT_STORE = "~/.local/state/aiuse/argon-evidence.json"
_FALLBACK_STORE = Path(".local/state/aiuse/argon-evidence.json")
_O_CLOEXEC = getattr(os, "O_CLOEXEC", 0)
_O_NOFOLLOW = getattr(os, "O_NOFOLLOW", 0)
_O_NONBLOCK = getattr(os, "O_NONBLOCK", 0)
_NON_ITERABLE_TYPES = (str, bytes, bytearray, memoryview, Mapping)


def _expand_store_path(raw: str) -> Path | None:
    if "\x00" in raw:
        return None
    stripped = raw.strip()
    if not stripped or (raw != stripped and stripped.startswith("~")):
        return None
    if (stripped == "~" or stripped.startswith("~/")) and not os.environ.get("HOME"):
        return None
    try:
        expanded = Path(stripped).expanduser()
    except (RuntimeError, ValueError, OSError):
        return None
    expanded_text = os.fspath(expanded)
    if not expanded_text or "\x00" in expanded_text or expanded_text.startswith("~"):
        return None
    return expanded


def store_path() -> Path:
    override = os.environ.get("AIUSE_ARGON_EVIDENCE_STORE")
    if override is not None:
        resolved = _expand_store_path(override)
        if resolved is not None:
            return resolved
    return _expand_store_path(_DEFAULT_STORE) or _FALLBACK_STORE


def _resolve_store_path(path: object) -> Path | None:
    if path is None:
        return store_path()
    if isinstance(path, bytes) or not isinstance(path, (str, os.PathLike)):
        return None
    try:
        raw = os.fspath(path)
    except TypeError:
        return None
    if not isinstance(raw, str) or "\x00" in raw:
        return None
    stripped = raw.strip()
    if not stripped or stripped.startswith("~"):
        return None
    return Path(raw)


UNNAMED_ACCOUNT_KEY = "unnamed"


def account_key(provider: str, account: object) -> str:
    """Stable, email-free key for one account of a provider.

    A key is the first 16 hex characters of an UNSALTED sha256 of
    ``provider|account`` (lower-cased, stripped), so it is pseudonymous, not
    anonymous: anyone holding a candidate address can confirm a match, and
    accounts differing only by case or padding share one record. The store file
    is 0600 in the user's state directory. An account that is None or blank has
    no name to hash and gets the fixed non-hex ``UNNAMED_ACCOUNT_KEY``, which no
    real account's 16-hex key can equal.
    """
    if not isinstance(account, str):
        return UNNAMED_ACCOUNT_KEY
    name = account.strip().lower()
    if not name:
        return UNNAMED_ACCOUNT_KEY
    prov = provider.strip().lower() if isinstance(provider, str) else ""
    raw = f"{prov}|{name}"
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:16]


def _as_utc(value: object) -> datetime | None:
    """Normalize a datetime (naive treated as UTC) to aware UTC; anything else or unrepresentable is None."""
    if not isinstance(value, datetime):
        return None
    try:
        if value.tzinfo is None or value.utcoffset() is None:
            return value.replace(tzinfo=timezone.utc)
        return value.astimezone(timezone.utc)
    except (OverflowError, ValueError):
        return None


def _aware(value: object) -> datetime | None:
    """A timezone-aware UTC datetime from an ISO string; anything else (or an unrepresentable date) is None."""
    if not isinstance(value, str):
        return None
    try:
        parsed = parse_dt(value)
        if parsed is None or parsed.tzinfo is None or parsed.utcoffset() is None:
            return None
        return parsed.astimezone(timezone.utc)
    except (ValueError, OverflowError, TypeError):
        return None


_MAX_READINGS = 1_000_000


def _clean_record(record: object, now: datetime) -> dict[str, Any] | None:
    """A validated copy of one stored record, or None to reset it to "no evidence".

    The store is a plain JSON file a person, an older build or a newer one may
    have written: any field of the wrong type, a non-finite number, an
    unparsable or unrepresentable date, or a timestamp in the future (clock
    skew) throws the whole record away, so the account simply starts again.
    """
    if not isinstance(record, Mapping):
        return None
    last = _aware(record.get("last_reading"))
    if last is None or last > now:
        return None
    stamps: dict[str, str | None] = {"last_reading": last.isoformat()}
    for name in ("absent_since", "argon_last_seen"):
        raw = record.get(name)
        if raw is None:
            stamps[name] = None
            continue
        parsed = _aware(raw)
        if parsed is None or parsed > now:
            return None
        stamps[name] = parsed.isoformat()
    since = _aware(stamps["absent_since"])
    if since is not None and since > last:
        return None
    readings = record.get("readings_absent", 0)
    if readings is None:
        readings = 0
    if isinstance(readings, bool) or not isinstance(readings, int) or not 0 <= readings <= _MAX_READINGS:
        return None
    return {**stamps, "readings_absent": readings}


def _load(path: Path, now: datetime) -> dict[str, dict[str, Any]]:
    """The valid records of the store; a missing, unreadable or foreign-shaped file reads as empty."""
    now_utc = _as_utc(now)
    if now_utc is None or "\x00" in os.fspath(path):
        return {}
    fd: int | None = None
    try:
        fd = os.open(path, os.O_RDONLY | _O_NONBLOCK | _O_CLOEXEC | _O_NOFOLLOW)
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            return {}
        chunks: list[bytes] = []
        total = 0
        limit = _MAX_STORE_BYTES + 1
        while total < limit:
            chunk = os.read(fd, min(65536, limit - total))
            if not chunk:
                break
            chunks.append(chunk)
            total += len(chunk)
        if total > _MAX_STORE_BYTES:
            return {}
        data = json.loads(b"".join(chunks).decode("utf-8"))
    except (OSError, ValueError, UnicodeError, RecursionError):
        return {}
    finally:
        if fd is not None:
            try:
                os.close(fd)
            except OSError:
                pass
    records = data.get("accounts") if isinstance(data, dict) else None
    if not isinstance(records, dict):
        return {}
    cleaned = {str(k): _clean_record(v, now_utc) for k, v in records.items()}
    return {k: v for k, v in cleaned.items() if v is not None}


def _write(path: Path, records: Mapping[str, Any]) -> bool:
    """Replace the store atomically; the temp file is created 0600 and removed on any failure."""
    if "\x00" in os.fspath(path):
        return False
    tmp: Path | None = None
    try:
        payload = (
            json.dumps({"schema_version": 1, "accounts": records}, indent=1, sort_keys=True, allow_nan=False) + "\n"
        )
        path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent))
        tmp = Path(tmp_name)
        try:
            os.fchmod(fd, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                fd = -1
                handle.write(payload)
                handle.flush()
                os.fsync(handle.fileno())
        except BaseException:
            if fd >= 0:
                try:
                    os.close(fd)
                except OSError:
                    pass
            try:
                tmp.unlink(missing_ok=True)
            except OSError:
                pass
            tmp = None
            raise
        os.replace(tmp, path)
    except (OSError, ValueError):
        if tmp is not None:
            try:
                tmp.unlink(missing_ok=True)
            except OSError:
                pass
        return False  # durability only: the in-process decision still applies
    return True


def argon_hidden(hidden_pools: object) -> bool:
    """True when ``[hidden_pools]`` hides the antigravity Argon family (``snap["hidden_pools"]`` keys)."""
    if not isinstance(hidden_pools, Mapping):
        return False
    return any(
        isinstance(key, str) and key.strip().lower() in ("antigravity/gemini_argon", "antigravity", "antigravity/*")
        for key in hidden_pools
    )


def _has_family_window(windows: Iterable[Any], family: str, provider: str) -> bool:
    from aiuse.analysis.pace import independent_pool_key

    if isinstance(windows, _NON_ITERABLE_TYPES) or not isinstance(windows, Iterable):
        return False
    prov = provider if isinstance(provider, str) else None
    for window in windows:
        if not isinstance(window, Mapping):
            continue
        pool_family = window.get("pool_family")
        if isinstance(pool_family, str) and pool_family == family:
            return True
        raw_wid = window.get("window_id")
        wid = raw_wid.strip().casefold() or None if isinstance(raw_wid, str) else None
        raw_label = window.get("label")
        label = raw_label if isinstance(raw_label, str) else ""
        if independent_pool_key(label, window_id=wid, provider=prov) == family:
            return True
    return False


def has_argon_window(windows: Iterable[Any], provider: str = "antigravity") -> bool:
    """True when any window is (or names itself) an Argon-own window, whatever its reading."""
    return _has_family_window(windows, ARGON_FAMILY, provider)


def has_gemini_window(windows: Iterable[Any], provider: str = "antigravity") -> bool:
    """True when any window is (or names itself) the shared Gemini (Flash) window, whatever its reading."""
    return _has_family_window(windows, GEMINI_FAMILY, provider)


def record_readings(
    accounts: Iterable[Mapping[str, Any]],
    *,
    collected_at: object = None,
    hidden_pools: object = None,
    now: datetime,
    path: str | Path | None = None,
    record: bool = True,
) -> dict[str, bool]:
    """Judge this snapshot's antigravity readings against the store; return ``account key -> proven``.

    Evidence of absence is a reading that shows the shared Gemini (Flash) window
    and no Argon window. A reading without the Gemini window (a partial one) is
    skipped: nothing recorded, nothing proven.

    With ``record=True`` (the collection path only: ``history.save_snapshot``, where a
    reading is first collected) each new reading is also folded into the store,
    which is rewritten when it changed. With ``record=False`` (every read path:
    cache ``--available``, cache ``--json``, serve, watch) the store is only read: nothing is
    written and no directory is created, so re-reading one cached snapshot can
    never advance the evidence. See :func:`proven_absent`.

    A reading counts only when the account has antigravity windows. A hidden
    Argon family is never evidence of absence (the window was dropped before
    this reading), so nothing is recorded and nothing is proven. A reading
    older than the stored one is ignored. A reading stamped in the future (clock
    skew) is skipped, never clamped to ``now``: clamping let one future-stamped
    snapshot count as a fresh reading on every re-read.
    """
    target = _resolve_store_path(path)
    now_utc = _as_utc(now)
    if (
        target is None
        or now_utc is None
        or isinstance(accounts, _NON_ITERABLE_TYPES)
        or not isinstance(accounts, Iterable)
    ):
        return {}
    with _store_lock(target) if record else contextlib.nullcontext():
        return _judge(accounts, collected_at, hidden_pools, now_utc, target, record)


@contextlib.contextmanager
def _store_lock(path: Path) -> Iterator[None]:
    """Hold an exclusive ``flock`` on ``<store>.lock`` for a load-modify-write, as the throttle does.

    The wait is bounded (:data:`LOCK_WAIT_SECONDS`, polled non-blocking, like
    ``QueryGate``): a lock that cannot be taken in time (a holder stopped inside its
    window, a read-only directory, an odd filesystem) degrades to no lock, so the
    collection path never hangs. The evidence is durability only and heals at the
    next reading.
    """
    fd: int | None = None
    try:
        if "\x00" in os.fspath(path):
            raise OSError("NUL in lock path")
        path.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(path.with_name(path.name + ".lock"), os.O_CREAT | os.O_RDWR | _O_NOFOLLOW | _O_CLOEXEC, 0o600)
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise OSError("lock path is not a regular file")
        os.fchmod(fd, 0o600)
        deadline = time.monotonic() + LOCK_WAIT_SECONDS
        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    raise
                time.sleep(0.05)
    except OSError:  # includes BlockingIOError once the deadline passes
        if fd is not None:
            try:
                os.close(fd)
            except OSError:
                pass
            fd = None
    try:
        yield
    finally:
        if fd is not None:
            try:
                fcntl.flock(fd, fcntl.LOCK_UN)
            except OSError:
                pass
            try:
                os.close(fd)
            except OSError:
                pass


def _judge(
    accounts: object,
    collected_at: object,
    hidden_pools: object,
    now: datetime,
    target: Path,
    record: bool,
) -> dict[str, bool]:
    now_utc = _as_utc(now)
    if now_utc is None or isinstance(accounts, _NON_ITERABLE_TYPES) or not isinstance(accounts, Iterable):
        return {}
    hidden = argon_hidden(hidden_pools)
    records = _load(target, now_utc)
    before = json.dumps(records, sort_keys=True, allow_nan=False)
    proven: dict[str, bool] = {}
    for account in accounts:
        if not isinstance(account, Mapping):
            continue
        provider = account.get("provider")
        if not isinstance(provider, str) or provider != "antigravity":
            continue
        raw_windows = account.get("windows")
        if isinstance(raw_windows, _NON_ITERABLE_TYPES) or not isinstance(raw_windows, Iterable):
            windows: list[Mapping[str, Any]] = []
        else:
            windows = [w for w in raw_windows if isinstance(w, Mapping)]
        key = account_key("antigravity", account.get("account"))
        read_at = _aware(account.get("collected_at")) or _aware(collected_at)
        if not windows or read_at is None or read_at > now_utc or hidden:
            proven[key] = False
            continue
        argon = has_argon_window(windows)
        if not argon and not has_gemini_window(windows):
            # A partial reading (say, only the Claude/GPT window) says nothing about
            # Gemini: it is neither evidence of absence nor a reason to reset.
            proven[key] = False
            continue
        if not record:
            proven[key] = not argon and _span_proves(records.get(key, {}))
            continue
        entry = records.setdefault(key, {})
        last = _aware(entry.get("last_reading"))
        if last is None or read_at > last:
            if argon:
                entry.update(
                    argon_last_seen=read_at.isoformat(),
                    absent_since=None,
                    readings_absent=0,
                    last_reading=read_at.isoformat(),
                )
            else:
                since = _aware(entry.get("absent_since"))
                prev_readings = entry.get("readings_absent")
                if isinstance(prev_readings, bool) or not isinstance(prev_readings, int) or prev_readings < 0:
                    prev_readings = 0
                entry.update(
                    absent_since=(since or read_at).isoformat(),
                    readings_absent=min(prev_readings + 1, _MAX_READINGS),
                    last_reading=read_at.isoformat(),
                )
        proven[key] = not argon and _span_proves(entry)
    if not record:
        return proven
    try:
        cutoff: datetime | None = now_utc - _PRUNE_AFTER
    except OverflowError:
        cutoff = None
    if cutoff is not None:
        for key in [k for k, r in records.items() if (_aware(r.get("last_reading")) or cutoff) < cutoff]:
            records.pop(key)
    if len(records) > _MAX_RECORDS:
        for key in sorted(records, key=lambda k: str(records[k].get("last_reading") or ""))[
            : len(records) - _MAX_RECORDS
        ]:
            records.pop(key)
    if json.dumps(records, sort_keys=True, allow_nan=False) != before:
        _write(target, records)
    return proven


def proven_absent(
    accounts: Iterable[Mapping[str, Any]],
    *,
    collected_at: object = None,
    hidden_pools: object = None,
    now: datetime,
    path: str | Path | None = None,
) -> dict[str, bool]:
    """Read-only :func:`record_readings`: what the stored evidence proves, with no write of any kind."""
    return record_readings(
        accounts, collected_at=collected_at, hidden_pools=hidden_pools, now=now, path=path, record=False
    )


def _span_proves(record: object) -> bool:
    if not isinstance(record, Mapping):
        return False
    since = _aware(record.get("absent_since"))
    last = _aware(record.get("last_reading"))
    if since is None or last is None:
        return False
    readings = record.get("readings_absent")
    if isinstance(readings, bool) or not isinstance(readings, int):
        return False
    try:
        span = (last - since).total_seconds()
    except OverflowError:
        return False
    return readings >= MIN_ABSENT_READINGS and span >= MIN_ABSENT_SECONDS
