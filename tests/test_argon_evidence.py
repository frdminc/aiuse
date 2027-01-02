"""Positive evidence that an Antigravity plan has no Argon-own window (schema 1.8 review, finding 3)."""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone

from aiuse.analysis.argon_evidence import (
    MIN_ABSENT_READINGS,
    MIN_ABSENT_SECONDS,
    account_key,
    argon_hidden,
    has_argon_window,
    record_readings,
    store_path,
)

T0 = datetime(2026, 11, 21, 0, 0, tzinfo=timezone.utc)
FLASH = {"label": "Gemini weekly", "used_percent": 5.0, "window_id": "antigravity-quota-summary-gemini-weekly"}
ARGON = {
    "label": "Gemini 4 Argon weekly",
    "used_percent": 5.0,
    "window_id": "antigravity-quota-summary-gemini-argon-wtu-weekly",
}


CLAUDE_GPT = {
    "label": "Claude/GPT weekly",
    "used_percent": 3.0,
    "window_id": "antigravity-quota-summary-claude-gpt-weekly",
}


def _reading(hours: float, *windows: dict, account: str = "acct") -> dict:
    return {
        "provider": "antigravity",
        "account": account,
        "collected_at": (T0 + timedelta(hours=hours)).isoformat(),
        "windows": list(windows),
    }


def _feed(hours: float, *windows: dict, account: str = "acct", hidden: object = None) -> bool:
    now = T0 + timedelta(hours=hours)
    proven = record_readings([_reading(hours, *windows, account=account)], hidden_pools=hidden, now=now)
    return proven[account_key("antigravity", account)]


def test_one_reading_without_argon_proves_nothing():
    assert _feed(0, FLASH) is False


def test_enough_readings_over_enough_time_prove_absence():
    assert MIN_ABSENT_READINGS == 3
    hours = MIN_ABSENT_SECONDS / 3600
    assert _feed(0, FLASH) is False
    assert _feed(hours / 2, FLASH) is False
    assert _feed(hours, FLASH) is True


def test_many_readings_inside_a_short_span_prove_nothing():
    results = [_feed(h / 60, FLASH) for h in range(0, 30, 5)]
    assert not any(results)


def test_a_reading_with_an_argon_window_resets_the_evidence():
    for hours in (0, 4, 8):
        _feed(hours, FLASH)
    assert _feed(8, FLASH) is True
    assert _feed(9, FLASH, ARGON) is False  # the window is back: it was only missing
    assert _feed(10, FLASH) is False  # and a single new absence starts the clock again


def test_an_unreadable_argon_window_still_counts_as_present():
    unreadable = {**ARGON, "used_percent": None}
    for hours in (0, 4, 8):
        assert _feed(hours, FLASH, unreadable) is False


def test_hidden_argon_family_is_never_evidence():
    hidden = {"antigravity/gemini_argon": "operator hides Argon"}
    assert argon_hidden(hidden) is True
    for hours in (0, 4, 8, 12):
        assert _feed(hours, FLASH, hidden=hidden) is False


def test_an_older_reading_does_not_advance_the_evidence():
    for hours in (0, 4, 8):
        _feed(hours, FLASH)
    before = store_path().read_text()
    old = _reading(2, FLASH)  # collected 6 h before the stored record, seen again at hour 8
    proven = record_readings([old], now=T0 + timedelta(hours=8))
    assert proven[account_key("antigravity", "acct")] is True  # state already proves it; the old reading adds nothing
    assert store_path().read_text() == before


def test_accounts_are_judged_independently_and_the_store_holds_no_account_name():
    for hours in (0, 4, 8):
        _feed(hours, FLASH, account="ultra-user@example.test")
    assert _feed(8, FLASH, ARGON, account="pro-user@example.test") is False
    text = store_path().read_text()
    assert "ultra-user" not in text
    assert "pro-user" not in text
    assert len(json.loads(text)["accounts"]) == 2


def test_missing_or_corrupt_store_reads_as_no_evidence():
    store_path().write_text("{not json")
    assert _feed(0, FLASH) is False


def test_has_argon_window_reads_label_id_and_family():
    assert has_argon_window([ARGON])
    assert has_argon_window([{"label": "x", "pool_family": "gemini_argon"}])
    assert not has_argon_window([FLASH])


_CORRUPT_RECORD_FIELDS = [
    ("readings_absent", '"x"'),
    ("readings_absent", "[1]"),
    ("readings_absent", '{"a": 1}'),
    ("readings_absent", "NaN"),
    ("readings_absent", "Infinity"),
    ("readings_absent", "-Infinity"),
    ("readings_absent", "1e400"),
    ("readings_absent", "true"),
    ("readings_absent", "-4"),
    ("readings_absent", "2.5"),
    ("last_reading", "NaN"),
    ("last_reading", "Infinity"),
    ("last_reading", "[]"),
    ("last_reading", '{"a": 1}'),
    ("last_reading", '"not a date"'),
    ("last_reading", "12345"),
    ("last_reading", '"0001-01-01T00:00:00+05:00"'),
    ("last_reading", '"9999-12-31T23:59:59+00:00"'),
    ("absent_since", "NaN"),
    ("absent_since", "[1, 2]"),
    ("absent_since", '"0001-01-01T00:00:00+05:00"'),
    ("absent_since", '"9999-12-31T23:59:59+00:00"'),
    ("argon_last_seen", "Infinity"),
    ("argon_last_seen", '"9999-12-31T23:59:59+00:00"'),
]


def _corrupt_store(field: str, raw: str) -> None:
    key = account_key("antigravity", "acct")
    last = (T0 - timedelta(hours=1)).isoformat()
    fields = {
        "absent_since": f'"{(T0 - timedelta(hours=9)).isoformat()}"',
        "last_reading": f'"{last}"',
        "readings_absent": "5",
        "argon_last_seen": "null",
    }
    fields[field] = raw
    body = ", ".join(f'"{name}": {value}' for name, value in fields.items())
    store_path().write_text('{"schema_version": 1, "accounts": {"' + key + '": {' + body + "}}}")


def test_a_corrupt_record_field_resets_that_record_and_never_raises():
    import pytest

    for field, raw in _CORRUPT_RECORD_FIELDS:
        _corrupt_store(field, raw)
        try:
            proven = _feed(0, FLASH)
        except Exception as exc:  # noqa: BLE001
            pytest.fail(f"{field}={raw} raised {exc!r}")
        assert proven is False, f"{field}={raw} must read as no evidence"
        saved = json.loads(store_path().read_text())["accounts"][account_key("antigravity", "acct")]
        assert saved["readings_absent"] == 1, f"{field}={raw}: the record restarts from this reading"


def test_corrupt_records_do_not_hide_the_good_ones():
    good = account_key("antigravity", "good")
    bad = account_key("antigravity", "bad")
    store_path().write_text(
        json.dumps(
            {
                "schema_version": 1,
                "accounts": {
                    good: {
                        "absent_since": (T0 - timedelta(hours=9)).isoformat(),
                        "last_reading": (T0 - timedelta(hours=1)).isoformat(),
                        "readings_absent": 5,
                    },
                    bad: {"readings_absent": "x", "last_reading": "y"},
                },
            }
        )
    )
    assert _feed(0, FLASH, account="good") is True
    assert _feed(0, FLASH, account="bad") is False


def test_a_store_of_any_shape_never_raises():
    shapes = [
        "[]",
        "null",
        "7",
        '"text"',
        "{}",
        '{"accounts": []}',
        '{"accounts": {"k": []}}',
        '{"accounts": {"k": 5}}',
        '{"accounts": {"k": {"last_reading": NaN}}}',
        "[" * 100000,
        "\x00\xff garbage",
    ]
    for text in shapes:
        store_path().write_text(text, encoding="utf-8", errors="replace")
        assert _feed(0, FLASH) is False


def test_a_non_finite_or_unparsable_reading_time_records_nothing(tmp_path):
    reading = _reading(0, FLASH)
    for bad in ("not a date", "0001-01-01T00:00:00+05:00", None, 7, float("nan"), float("inf")):
        reading["collected_at"] = bad
        proven = record_readings([reading], now=T0)
        assert proven[account_key("antigravity", "acct")] is False
    assert not store_path().exists()


def test_the_store_is_created_private_from_the_start_and_no_temp_file_is_left(monkeypatch):
    import os

    modes: list[int] = []
    real_replace = os.replace

    def spy(src, dst):
        modes.append(os.stat(src).st_mode & 0o777)
        return real_replace(src, dst)

    monkeypatch.setattr(os, "replace", spy)
    _feed(0, FLASH)
    assert modes == [0o600]
    assert os.stat(store_path()).st_mode & 0o777 == 0o600


def test_a_failed_write_unlinks_its_temp_file():
    store_path().mkdir()  # os.replace onto a directory fails
    assert _feed(0, FLASH) is False
    assert [p.name for p in store_path().parent.iterdir() if p.name.endswith(".tmp")] == []


def _cached_snapshot(hours: float, *windows: dict, account: str = "acct") -> dict:
    return {
        "collected_at": (T0 + timedelta(hours=hours)).isoformat(),
        "accounts": [_reading(hours, *windows, account=account)],
    }


def test_rereading_one_future_stamped_snapshot_never_advances_the_evidence():
    """Review round 2, important B: a snapshot stamped 1 day ahead proved absence on its third re-read."""
    from aiuse.analysis.argon_evidence import proven_absent

    future = _reading(24, FLASH)
    key = account_key("antigravity", "acct")
    results = []
    for hours in (0, 3, MIN_ABSENT_SECONDS / 3600 + 0.1):
        now = T0 + timedelta(hours=hours)
        results.append(record_readings([future], now=now)[key])
        results.append(proven_absent([future], now=now)[key])
    assert results == [False] * 6
    assert not store_path().exists()  # a reading from the future is skipped, not clamped and recorded


def test_the_read_path_never_writes_the_store_or_creates_its_directory(tmp_path, monkeypatch):
    from aiuse.analysis.selfdescribe import enrich_snapshot

    target = tmp_path / "not-yet" / "state" / "argon-evidence.json"
    monkeypatch.setenv("AIUSE_ARGON_EVIDENCE_STORE", str(target))
    for hours in (0, 4, 8):
        enrich_snapshot(_cached_snapshot(hours, FLASH), now=T0 + timedelta(hours=hours))
    assert not target.parent.exists()


def test_enrich_snapshot_on_a_read_path_leaves_the_store_byte_identical():
    from aiuse.analysis.selfdescribe import enrich_snapshot

    record_readings([_reading(0, FLASH)], now=T0)
    before = store_path().read_bytes()
    for hours in (4, 8, 12):
        enrich_snapshot(_cached_snapshot(hours, FLASH), now=T0 + timedelta(hours=hours))
    assert store_path().read_bytes() == before


def test_a_read_path_looks_the_proof_up_but_cannot_build_it():
    from aiuse.analysis.argon_evidence import proven_absent

    key = account_key("antigravity", "acct")
    for hours in (0, 4):
        record_readings([_reading(hours, FLASH)], now=T0 + timedelta(hours=hours))
    for hours in (5, 8, 20):  # many cached re-reads never make the third reading
        assert proven_absent([_reading(hours, FLASH)], now=T0 + timedelta(hours=hours))[key] is False
    record_readings([_reading(8, FLASH)], now=T0 + timedelta(hours=8))
    assert proven_absent([_reading(9, FLASH)], now=T0 + timedelta(hours=9))[key] is True
    assert proven_absent([_reading(9, FLASH, ARGON)], now=T0 + timedelta(hours=9))[key] is False


def test_the_collection_path_records_and_a_read_path_then_sees_the_proof():
    from aiuse.analysis.argon_evidence import proven_absent
    from aiuse.analysis.selfdescribe import enrich_snapshot

    key = account_key("antigravity", "acct")
    seen = []
    for hours in (0, 4, 8):
        now = T0 + timedelta(hours=hours)
        snap = _cached_snapshot(hours, FLASH)
        enrich_snapshot(snap, now=now, record_argon_evidence=True)
        seen.append(proven_absent(snap["accounts"], now=now)[key])
    assert seen == [False, False, True]


def test_save_snapshot_is_the_collection_path_that_writes_the_store():
    from aiuse.analysis.argon_evidence import proven_absent
    from aiuse.analysis.history import save_snapshot
    from aiuse.models import AccountUsage, QuotaWindow, Snapshot, utcnow

    now = utcnow()
    key = account_key("antigravity", "acct")
    assert not store_path().exists()
    for ago in (8.0, 4.0, 0.0):
        row = AccountUsage(
            source="codexbar",
            provider="antigravity",
            account="acct",
            windows=[QuotaWindow(label="Gemini weekly", used_percent=5.0, remaining_percent=95.0)],
        )
        save_snapshot(Snapshot(collected_at=now - timedelta(hours=ago), accounts=[row]), [])
    reading = _reading(0, FLASH)
    reading["collected_at"] = now.isoformat()
    assert proven_absent([reading], now=now)[key] is True


def test_a_partial_reading_without_a_shared_gemini_window_is_not_evidence_of_absence():
    """Review round 2, nit 1: readings holding only the Claude/GPT window proved absence."""
    for hours in (0, 4, 8):
        assert _feed(hours, CLAUDE_GPT) is False
    assert not store_path().exists()  # nothing was recorded, so nothing can later count
    assert _feed(9, FLASH) is False  # the first reading that shows the Flash window starts the clock


def test_partial_readings_do_not_extend_or_reset_real_evidence():
    for hours in (0, 4):
        _feed(hours, FLASH)
    before = store_path().read_text()
    assert _feed(7, CLAUDE_GPT) is False  # this reading says nothing about Gemini
    assert store_path().read_text() == before
    assert _feed(8, FLASH) is True  # and the third real reading still proves it


def test_has_gemini_window_reads_label_id_and_family():
    from aiuse.analysis.argon_evidence import has_gemini_window

    assert has_gemini_window([FLASH])
    assert has_gemini_window([{"label": "x", "pool_family": "gemini"}])
    assert not has_gemini_window([CLAUDE_GPT])
    assert not has_gemini_window([ARGON])


def test_concurrent_writers_lose_no_record(monkeypatch):
    """Review round 2, nit 2: the load-modify-write was unlocked, so a concurrent writer overwrote another's record."""
    import threading
    import time

    from aiuse.analysis import argon_evidence

    real_load = argon_evidence._load

    def slow_load(path, now):
        records = real_load(path, now)
        time.sleep(0.15)  # widen the window between read and write
        return records

    monkeypatch.setattr(argon_evidence, "_load", slow_load)
    errors: list[BaseException] = []

    def feed(name: str) -> None:
        try:
            record_readings([_reading(0, FLASH, account=name)], now=T0)
        except BaseException as exc:  # noqa: BLE001
            errors.append(exc)

    threads = [threading.Thread(target=feed, args=(f"acct-{i}",)) for i in range(4)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert errors == []
    assert len(json.loads(store_path().read_text())["accounts"]) == 4


def test_the_lock_file_sits_beside_the_store_and_is_private():
    import os

    _feed(0, FLASH)
    lock = store_path().with_name(store_path().name + ".lock")
    assert lock.exists()
    assert os.stat(lock).st_mode & 0o777 == 0o600


def test_a_held_lock_delays_the_collection_path_by_a_bounded_wait_then_degrades_to_no_lock():
    """Round 3, nit 1: a stopped holder must not hang the sampler or save_snapshot."""
    import fcntl
    import os
    import threading
    import time

    _feed(0, FLASH)  # creates the store and the lock file
    lock = store_path().with_name(store_path().name + ".lock")
    held = threading.Event()
    release = threading.Event()

    def hold() -> None:
        fd = os.open(lock, os.O_RDWR)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            held.set()
            release.wait(15)
        finally:
            fcntl.flock(fd, fcntl.LOCK_UN)
            os.close(fd)

    holder = threading.Thread(target=hold)
    holder.start()
    try:
        assert held.wait(5)
        started = time.monotonic()
        key = account_key("antigravity", "acct")
        proven = record_readings([_reading(1, FLASH)], now=T0 + timedelta(hours=1))
        elapsed = time.monotonic() - started
        assert elapsed < 3.5, elapsed  # holder keeps the lock for up to 15 s
        assert elapsed >= 1.0, elapsed  # it did wait for the lock first
        assert key in proven
        assert json.loads(store_path().read_text())["accounts"][key]  # degraded to no lock, still recorded
    finally:
        release.set()
        holder.join()


def test_unnamed_accounts_get_a_distinct_sentinel_key_never_shared_with_a_real_account():
    """Review round 2, nit 3: None and an empty name hashed to one ordinary-looking record."""
    import re

    sentinel = account_key("antigravity", None)
    assert account_key("antigravity", "") == account_key("antigravity", "   ") == sentinel
    assert not re.fullmatch(r"[0-9a-f]{16}", sentinel)  # a real account's key is always 16 hex characters
    for real in ("acct", "none", "None", "null", "unnamed", "unknown", "default", "antigravity", "a|b"):
        key = account_key("antigravity", real)
        assert key != sentinel
        assert re.fullmatch(r"[0-9a-f]{16}", key), real
    assert account_key("antigravity", "Acct") == account_key(
        "antigravity", " acct "
    )  # case and padding fold, as before


def test_an_unnamed_account_and_a_named_one_keep_separate_records():
    _feed(0, FLASH, account="acct")
    record_readings([{**_reading(0, FLASH), "account": None}], now=T0)
    record_readings([{**_reading(0, FLASH), "account": ""}], now=T0 + timedelta(minutes=1))
    records = json.loads(store_path().read_text())["accounts"]
    assert set(records) == {account_key("antigravity", "acct"), account_key("antigravity", None)}
    assert records[account_key("antigravity", None)]["readings_absent"] == 1  # same reading time: counted once


def test_load_rejects_oversized_fifo_directory_and_nul_store_paths(tmp_path):
    import os
    from pathlib import Path

    from aiuse.analysis.argon_evidence import _MAX_STORE_BYTES, _load

    key = account_key("antigravity", "acct")
    valid_payload = json.dumps(
        {
            "schema_version": 1,
            "accounts": {
                key: {
                    "absent_since": (T0 - timedelta(hours=9)).isoformat(),
                    "last_reading": (T0 - timedelta(hours=1)).isoformat(),
                    "readings_absent": 3,
                }
            },
        }
    ).encode("utf-8")

    exact = tmp_path / "exact.json"
    exact.write_bytes(valid_payload + b" " * (_MAX_STORE_BYTES - len(valid_payload)))
    assert key in _load(exact, T0)

    oversized = tmp_path / "oversized.json"
    oversized.write_bytes(valid_payload + b" " * (_MAX_STORE_BYTES + 1 - len(valid_payload)))
    assert _load(oversized, T0) == {}

    fifo = tmp_path / "fifo.json"
    os.mkfifo(fifo)
    assert _load(fifo, T0) == {}

    directory = tmp_path / "dir.json"
    directory.mkdir()
    assert _load(directory, T0) == {}

    assert _load(Path(f"{tmp_path}/bad\x00.json"), T0) == {}


def test_naive_now_is_treated_as_utc_and_non_datetime_now_returns_empty(monkeypatch):
    from aiuse.analysis import argon_evidence
    from aiuse.analysis.argon_evidence import _as_utc, _aware, _load

    naive_t0 = T0.replace(tzinfo=None)
    hours = MIN_ABSENT_SECONDS / 3600
    assert record_readings([_reading(0, FLASH)], now=naive_t0)[account_key("antigravity", "acct")] is False
    assert (
        record_readings([_reading(hours / 2, FLASH)], now=naive_t0 + timedelta(hours=hours / 2))[
            account_key("antigravity", "acct")
        ]
        is False
    )
    assert (
        record_readings([_reading(hours, FLASH)], now=naive_t0 + timedelta(hours=hours))[
            account_key("antigravity", "acct")
        ]
        is True
    )
    assert account_key("antigravity", "acct") in _load(store_path(), naive_t0 + timedelta(hours=hours))

    for bad_now in ("2026-11-21T00:00:00+00:00", None, 12345):
        assert record_readings([_reading(0, FLASH)], now=bad_now) == {}
        assert _load(store_path(), bad_now) == {}

    assert _as_utc(datetime(1, 1, 1, 0, 0, tzinfo=timezone(timedelta(hours=5)))) is None
    monkeypatch.setattr(argon_evidence, "parse_dt", lambda _v: datetime(2026, 11, 21, 0, 0))
    assert _aware("2026-11-21T00:00:00") is None


def test_datetime_min_now_skips_prune_overflow_and_still_records(monkeypatch):
    from aiuse.analysis import argon_evidence
    from aiuse.analysis.argon_evidence import _span_proves

    early = datetime.min.replace(tzinfo=timezone.utc)
    reading = {
        "provider": "antigravity",
        "account": "acct",
        "collected_at": early.isoformat(),
        "windows": [FLASH],
    }
    proven = record_readings([reading], now=early)
    key = account_key("antigravity", "acct")
    assert proven == {key: False}
    assert json.loads(store_path().read_text())["accounts"][key]["readings_absent"] == 1

    assert _span_proves("not-a-mapping") is False
    assert _span_proves(None) is False
    fake_since = datetime(2026, 11, 21, 0, 0, tzinfo=timezone.utc)

    class _BadDelta(datetime):
        def __sub__(self, other):
            raise OverflowError("span overflow")

    monkeypatch.setattr(
        argon_evidence,
        "_aware",
        lambda v: _BadDelta(2026, 11, 22, 0, 0, tzinfo=timezone.utc) if v == "last" else fake_since,
    )
    assert _span_proves({"absent_since": "since", "last_reading": "last", "readings_absent": 5}) is False


def test_record_readings_rejects_invalid_paths(tmp_path):
    from pathlib import Path

    from aiuse.analysis.argon_evidence import _write

    class _BytesPath:
        def __fspath__(self) -> bytes:
            return b"argon.json"

    class _BadPath:
        def __fspath__(self):
            raise TypeError("bad fspath")

    invalid_paths = [
        b"argon.json",
        f"{tmp_path}/bad\x00.json",
        "~",
        "~/argon.json",
        Path("~/argon.json"),
        "",
        "   ",
        123,
        _BytesPath(),
        _BadPath(),
    ]
    for bad in invalid_paths:
        assert record_readings([_reading(0, FLASH)], now=T0, path=bad) == {}
    assert not store_path().exists()
    assert _write(Path(f"{tmp_path}/bad\x00.json"), {}) is False
    bad_nan_target = tmp_path / "nan.json"
    assert _write(bad_nan_target, {"k": float("nan")}) is False
    assert not bad_nan_target.exists()
    assert [p.name for p in tmp_path.iterdir() if p.name.endswith(".tmp")] == []


def test_store_path_ignores_blank_nul_and_unexpanded_tilde_overrides(tmp_path, monkeypatch):
    import os
    from pathlib import Path

    from aiuse.analysis.argon_evidence import _FALLBACK_STORE

    fake_home = tmp_path / "home"
    fake_home.mkdir()
    monkeypatch.setenv("HOME", str(fake_home))
    default_expected = fake_home / ".local" / "state" / "aiuse" / "argon-evidence.json"

    for bad in ("", "   "):
        monkeypatch.setenv("AIUSE_ARGON_EVIDENCE_STORE", bad)
        assert store_path() == default_expected

    with monkeypatch.context() as ctx:
        fake_env = {**dict(os.environ), "AIUSE_ARGON_EVIDENCE_STORE": f"{tmp_path}/a\x00b.json"}
        ctx.setattr(os, "environ", fake_env)
        assert store_path() == default_expected

    padded = tmp_path / "custom.json"
    monkeypatch.setenv("AIUSE_ARGON_EVIDENCE_STORE", f"  {padded}  ")
    assert store_path() == padded

    monkeypatch.setenv("AIUSE_ARGON_EVIDENCE_STORE", "~/custom-argon.json")
    assert store_path() == fake_home / "custom-argon.json"

    monkeypatch.setattr(Path, "expanduser", lambda self: self)
    assert store_path() == _FALLBACK_STORE

    def _raise_runtime(self):
        raise RuntimeError("no home")

    monkeypatch.setattr(Path, "expanduser", _raise_runtime)
    assert store_path() == _FALLBACK_STORE


def test_account_key_and_window_guards_handle_non_str_provider_and_account():
    from aiuse.analysis.argon_evidence import UNNAMED_ACCOUNT_KEY, has_gemini_window

    for bad_account in (None, 123, True, ["acct"], {"name": "acct"}):
        assert account_key("antigravity", bad_account) == UNNAMED_ACCOUNT_KEY
    assert account_key(123, "acct") == account_key("", "acct")

    class _SpoofStr:
        def __str__(self) -> str:
            return "antigravity"

    assert argon_hidden({123: "x", None: "y", _SpoofStr(): "z"}) is False
    assert (
        has_argon_window([{"label": 123, "window_id": ["bad"], "pool_family": object()}, ARGON], provider=123) is True
    )
    assert has_gemini_window([{"label": 123, "window_id": None, "pool_family": 42}], provider=None) is False
    for bad_windows in ("Gemini weekly", b"Gemini weekly", bytearray(b"x"), memoryview(b"x"), ARGON, 123, None):
        assert has_argon_window(bad_windows) is False


def test_record_readings_and_windows_reject_non_iterable_str_mapping_and_non_mapping_entries():
    for bad_accounts in (
        "antigravity",
        b"abc",
        bytearray(b"abc"),
        memoryview(b"abc"),
        {"provider": "antigravity"},
        123,
        None,
    ):
        assert record_readings(bad_accounts, now=T0) == {}
    assert not store_path().exists()
    assert not store_path().with_name(store_path().name + ".lock").exists()

    key = account_key("antigravity", "acct")
    mixed = [
        "bad",
        None,
        42,
        {"provider": 123, "account": "other", "windows": [FLASH]},
        {**_reading(0, FLASH, account="bad-win"), "windows": "Gemini weekly"},
        {**_reading(0, FLASH, account="map-win"), "windows": FLASH},
        _reading(0, FLASH),
    ]
    proven = record_readings(mixed, now=T0)
    assert proven[key] is False
    assert proven[account_key("antigravity", "bad-win")] is False
    assert proven[account_key("antigravity", "map-win")] is False
    assert set(json.loads(store_path().read_text())["accounts"]) == {key}


def test_judge_guards_corrupt_readings_absent_before_increment(monkeypatch):
    from aiuse.analysis import argon_evidence

    key = account_key("antigravity", "acct")
    for bad_count in ("bad", -3, True, None):
        monkeypatch.setattr(
            argon_evidence,
            "_load",
            lambda _path, _now, count=bad_count: {
                key: {
                    "absent_since": (T0 - timedelta(hours=8)).isoformat(),
                    "last_reading": (T0 - timedelta(hours=1)).isoformat(),
                    "readings_absent": count,
                    "argon_last_seen": None,
                }
            },
        )
        record_readings([_reading(0, FLASH)], now=T0)
        saved = json.loads(store_path().read_text())["accounts"][key]
        assert saved["readings_absent"] == 1


def test_store_lock_refuses_symlink_and_closes_fd_when_lock_un_fails(tmp_path, monkeypatch):
    import fcntl
    import os

    from aiuse.analysis.argon_evidence import _store_lock

    target = tmp_path / "real.txt"
    target.write_text("keep", encoding="utf-8")
    os.chmod(target, 0o644)
    store = tmp_path / "store.json"
    lock = store.with_name(store.name + ".lock")
    lock.symlink_to(target)

    with _store_lock(store):
        pass
    assert lock.is_symlink()
    assert target.read_text(encoding="utf-8") == "keep"
    assert os.stat(target).st_mode & 0o777 == 0o644

    lock.unlink()
    os.mkfifo(lock)
    with _store_lock(store):
        pass
    lock.unlink()

    closed: list[int] = []
    opened: list[int] = []
    real_open = os.open
    real_flock = fcntl.flock
    real_close = os.close

    def spy_open(*args, **kwargs):
        fd = real_open(*args, **kwargs)
        opened.append(fd)
        return fd

    def fail_unlock(fd, op):
        if op == fcntl.LOCK_UN:
            raise OSError("unlock failed")
        return real_flock(fd, op)

    def spy_close(fd):
        closed.append(fd)
        return real_close(fd)

    monkeypatch.setattr(os, "open", spy_open)
    monkeypatch.setattr(fcntl, "flock", fail_unlock)
    monkeypatch.setattr(os, "close", spy_close)
    with _store_lock(store):
        pass
    assert len(opened) == 1
    assert closed == opened


def test_write_uses_unique_tmp_files_ending_in_tmp(monkeypatch):
    import os

    from aiuse.analysis.argon_evidence import _write

    stale = store_path().with_name(f".{store_path().name}.{os.getpid()}.tmp")
    stale.write_text("stale", encoding="utf-8")

    names: list[str] = []
    real_replace = os.replace

    def spy_replace(src, dst):
        names.append(os.path.basename(src))
        return real_replace(src, dst)

    monkeypatch.setattr(os, "replace", spy_replace)
    assert _write(store_path(), {"a": {"readings_absent": 1}}) is True
    assert _write(store_path(), {"a": {"readings_absent": 2}}) is True
    assert len(names) == 2
    assert names[0] != names[1]
    assert all(name.endswith(".tmp") for name in names)
    assert stale.read_text(encoding="utf-8") == "stale"
    assert [p.name for p in store_path().parent.iterdir() if p.name.endswith(".tmp")] == [stale.name]


def test_store_path_helpers_reject_tilde_user_empty_home_leading_space_and_unexpanded_expanduser(tmp_path, monkeypatch):
    from pathlib import Path

    from aiuse.analysis.argon_evidence import _FALLBACK_STORE, _expand_store_path, _resolve_store_path

    fake_home = tmp_path / "home"
    fake_home.mkdir()
    monkeypatch.setenv("HOME", str(fake_home))
    default_expected = fake_home / ".local" / "state" / "aiuse" / "argon-evidence.json"

    assert _resolve_store_path("~nosuchuser/argon.json") is None
    assert _expand_store_path("~nosuchuser/argon.json") is None
    monkeypatch.setenv("AIUSE_ARGON_EVIDENCE_STORE", "~nosuchuser/argon.json")
    assert store_path() == default_expected

    assert _resolve_store_path("  ~/argon.json") is None
    assert _expand_store_path("  ~/argon.json") is None
    monkeypatch.setenv("AIUSE_ARGON_EVIDENCE_STORE", "  ~/argon.json")
    assert store_path() == default_expected

    monkeypatch.setenv("HOME", "")
    assert _resolve_store_path("~/argon.json") is None
    assert _expand_store_path("~/argon.json") is None
    monkeypatch.setenv("AIUSE_ARGON_EVIDENCE_STORE", "~/argon.json")
    assert store_path() == _FALLBACK_STORE

    monkeypatch.setenv("HOME", str(fake_home))
    monkeypatch.setattr(Path, "expanduser", lambda _self: Path("~still-unexpanded/argon.json"))
    assert _expand_store_path("~/argon.json") is None
    assert _expand_store_path("~nosuchuser/argon.json") is None
    assert _resolve_store_path("~/argon.json") is None
    assert _resolve_store_path("~nosuchuser/argon.json") is None
    monkeypatch.setenv("AIUSE_ARGON_EVIDENCE_STORE", "~/argon.json")
    assert store_path() == _FALLBACK_STORE

    for exc_type in (ValueError, OSError):

        def _raise(_self, _exc=exc_type):
            raise _exc("bad home")

        monkeypatch.setattr(Path, "expanduser", _raise)
        assert _expand_store_path("~/argon.json") is None
        assert store_path() == _FALLBACK_STORE


def test_load_refuses_symlink_pointing_to_valid_store(tmp_path):
    from aiuse.analysis.argon_evidence import _load

    key = account_key("antigravity", "acct")
    valid_payload = json.dumps(
        {
            "schema_version": 1,
            "accounts": {
                key: {
                    "absent_since": (T0 - timedelta(hours=9)).isoformat(),
                    "last_reading": (T0 - timedelta(hours=1)).isoformat(),
                    "readings_absent": 3,
                }
            },
        }
    )
    target = tmp_path / "real.json"
    target.write_text(valid_payload, encoding="utf-8")
    assert key in _load(target, T0)

    link = tmp_path / "link.json"
    link.symlink_to(target)
    assert _load(link, T0) == {}
    assert link.is_symlink()
