"""Tests for tokscale caching, throttling, and ledger reuse."""

from __future__ import annotations

import math
from datetime import datetime, timedelta, timezone

import pytest

from aiuse import ledger
from aiuse.collectors import tokscale
from aiuse.collectors.base import CollectorNotInstalled

_SAMPLE_PAYLOAD = [
    {
        "provider": "Claude",
        "email": "user@example.com",
        "metrics": [
            {"label": "5h", "used_percent": 15, "remaining_percent": 85},
            {"label": "Weekly", "used_percent": 40, "remaining_percent": 60},
        ],
    }
]


def test_collect_tokscale_requires_binary_on_path(monkeypatch):
    monkeypatch.setattr(tokscale, "which", lambda _cmd: None)
    with pytest.raises(CollectorNotInstalled):
        tokscale.collect_tokscale()


def test_collect_tokscale_writes_and_reuses_file_cache(tmp_path, monkeypatch):
    monkeypatch.setattr(tokscale, "which", lambda _cmd: "/usr/local/bin/tokscale")
    calls: list[list[str]] = []

    def fake_run(cmd, timeout=45.0):
        calls.append(cmd)
        return _SAMPLE_PAYLOAD

    cache_file = tmp_path / "tokscale-cache.json"

    # First call: executes query, writes cache
    res1 = tokscale.collect_tokscale(cache_path=cache_file, run=fake_run, max_cache_age=600.0)
    assert len(calls) == 1
    assert len(res1) == 1
    assert res1[0].provider == "claude"
    assert "Live data fetched by tokscale" in res1[0].notes[0]
    assert cache_file.is_file()

    # Second call within TTL: reuses file cache, does not execute run
    res2 = tokscale.collect_tokscale(cache_path=cache_file, run=fake_run, max_cache_age=600.0)
    assert len(calls) == 1  # No new call!
    assert len(res2) == 1
    assert res2[0].provider == "claude"
    assert "Data cached from tokscale" in res2[0].notes[0]


def test_collect_tokscale_bypasses_cache_when_disabled(tmp_path, monkeypatch):
    monkeypatch.setattr(tokscale, "which", lambda _cmd: "/usr/local/bin/tokscale")
    calls: list[list[str]] = []

    def fake_run(cmd, timeout=45.0):
        calls.append(cmd)
        return _SAMPLE_PAYLOAD

    cache_file = tmp_path / "tokscale-cache.json"

    tokscale.collect_tokscale(cache_path=cache_file, run=fake_run, max_cache_age=600.0)
    assert len(calls) == 1

    # With use_cache=False, ignores cache file and queries live (min_interval=0 to allow gate)
    tokscale.collect_tokscale(cache_path=cache_file, run=fake_run, use_cache=False, min_interval=0.0)
    assert len(calls) == 2


def test_collect_tokscale_reuses_querygate_throttled_payload(tmp_path, monkeypatch):
    monkeypatch.setattr(tokscale, "which", lambda _cmd: "/usr/local/bin/tokscale")
    calls: list[list[str]] = []

    def fake_run(cmd, timeout=45.0):
        calls.append(cmd)
        return _SAMPLE_PAYLOAD

    cache_file = tmp_path / "tokscale-cache.json"

    # Call 1: records into query gate
    tokscale.collect_tokscale(cache_path=cache_file, run=fake_run, min_interval=600.0)
    assert len(calls) == 1

    # Remove cache file to simulate cache miss
    cache_file.unlink()

    # Call 2: cache file missing, but QueryGate throttles and reuses recorded payload
    res = tokscale.collect_tokscale(cache_path=cache_file, run=fake_run, min_interval=600.0)
    assert len(calls) == 1  # QueryGate reused payload, run was NOT called!
    assert len(res) == 1
    assert res[0].provider == "claude"


def test_capture_tokscale_ledger_reuses_recent_previous():
    now = datetime(2026, 11, 10, 14, 0, tzinfo=timezone.utc)
    today = now.astimezone().date().isoformat()
    previous = {
        "schema_version": "1.0",
        "source": "tokscale",
        "captured_at": (now - timedelta(seconds=120)).isoformat(),
        "days": {today: [{"client": "claude", "model": "opus", "provider": "anthropic", "input": 500}]},
    }

    calls: list[list[str]] = []

    def fake_run(cmd, timeout=45.0):
        calls.append(cmd)
        return {"entries": []}

    res = ledger.capture_tokscale_ledger(now=now, previous=previous, max_cache_age=300.0, run=fake_run)
    assert len(calls) == 0  # Reused from previous!
    assert res["days"][today][0]["input"] == 500


def test_capture_tokscale_ledger_queries_when_previous_expired():
    now = datetime(2026, 11, 10, 14, 0, tzinfo=timezone.utc)
    today = now.astimezone().date().isoformat()
    previous = {
        "schema_version": "1.0",
        "source": "tokscale",
        "captured_at": (now - timedelta(seconds=600)).isoformat(),  # 10 min old > 5 min max_cache_age
        "days": {today: [{"client": "claude", "model": "opus", "provider": "anthropic", "input": 500}]},
    }

    calls: list[list[str]] = []

    def fake_run(cmd, timeout=45.0):
        calls.append(cmd)
        return {"entries": [{"client": "claude", "model": "opus", "provider": "anthropic", "input": 800}]}

    res = ledger.capture_tokscale_ledger(now=now, previous=previous, max_cache_age=300.0, run=fake_run)
    assert len(calls) == 1  # Re-queried!
    assert res["days"][today][0]["input"] == 800


def test_read_tokscale_cache_rejects_large_int_json(tmp_path):
    cache_file = tmp_path / "tokscale-cache.json"
    now_iso = datetime.now(timezone.utc).isoformat()
    cache_file.write_text(
        f'{{"fetched_at": "{now_iso}", "payload": {{"n": {"9" * 5000}}}}}',
        encoding="utf-8",
    )
    assert tokscale._read_tokscale_cache(cache_file, 600.0) is None


def test_read_tokscale_cache_rejects_deeply_nested_json(tmp_path):
    cache_file = tmp_path / "tokscale-cache.json"
    depth = 5000
    cache_file.write_text("[" * depth + "]" * depth, encoding="utf-8")
    assert tokscale._read_tokscale_cache(cache_file, 600.0) is None


def test_read_tokscale_cache_rejects_invalid_utf8(tmp_path):
    cache_file = tmp_path / "tokscale-cache.json"
    cache_file.write_bytes(b"\xff\xfe\x00\x01")
    assert tokscale._read_tokscale_cache(cache_file, 600.0) is None


def test_read_tokscale_cache_rejects_year_1_offset_fetched_at(tmp_path):
    cache_file = tmp_path / "tokscale-cache.json"
    cache_file.write_text(
        '{"fetched_at": "0001-01-01T00:00:00+05:00", "payload": []}',
        encoding="utf-8",
    )
    assert tokscale._read_tokscale_cache(cache_file, 600.0) is None


@pytest.mark.parametrize(
    "max_age",
    [float("nan"), float("inf"), float("-inf"), -1, 0, -0.0, True, 10**400, -(10**400), 10**309],
)
def test_read_tokscale_cache_rejects_invalid_max_age(tmp_path, max_age):
    cache_file = tmp_path / "tokscale-cache.json"
    now = datetime.now(timezone.utc)
    tokscale._write_tokscale_cache(cache_file, _SAMPLE_PAYLOAD, now)
    assert tokscale._read_tokscale_cache(cache_file, max_age) is None


def test_write_tokscale_cache_leaves_no_tmp_files(tmp_path):
    cache_file = tmp_path / "tokscale-cache.json"
    tokscale._write_tokscale_cache(cache_file, _SAMPLE_PAYLOAD, datetime.now(timezone.utc))
    assert cache_file.is_file()
    assert [p.name for p in tmp_path.iterdir()] == ["tokscale-cache.json"]


def test_write_tokscale_cache_cleans_up_tmp_on_replace_failure(tmp_path, monkeypatch):
    cache_file = tmp_path / "tokscale-cache.json"

    def fail_replace(_src, _dst):
        raise OSError("replace failed")

    monkeypatch.setattr(tokscale.os, "replace", fail_replace)
    tokscale._write_tokscale_cache(cache_file, _SAMPLE_PAYLOAD, datetime.now(timezone.utc))
    assert not cache_file.exists()
    assert list(tmp_path.iterdir()) == []


@pytest.mark.parametrize(
    "bad_age",
    [float("nan"), float("inf"), float("-inf"), -1, 0, -0.0, True, 10**400, -(10**400), 10**309],
)
def test_collect_tokscale_bypasses_cache_on_invalid_max_cache_age(tmp_path, monkeypatch, bad_age):
    monkeypatch.setattr(tokscale, "which", lambda _cmd: "/usr/local/bin/tokscale")
    cache_file = tmp_path / "tokscale-cache.json"
    tokscale._write_tokscale_cache(cache_file, _SAMPLE_PAYLOAD, datetime.now(timezone.utc))
    calls: list[list[str]] = []

    def fake_run(cmd, timeout=45.0):
        calls.append(cmd)
        return _SAMPLE_PAYLOAD

    tokscale.collect_tokscale(
        cache_path=cache_file,
        run=fake_run,
        max_cache_age=bad_age,
        min_interval=0.0,
    )
    assert len(calls) == 1


def test_collect_tokscale_guards_min_interval_and_wait_timeout(tmp_path, monkeypatch):
    monkeypatch.setattr(tokscale, "which", lambda _cmd: "/usr/local/bin/tokscale")
    seen: list[tuple[float, float]] = []
    seen_timeouts: list[object] = []

    class FakeGate:
        allowed = True

        def __init__(self, _name, *, min_interval, wait):
            seen.append((min_interval, wait))

        def __enter__(self):
            return self

        def __exit__(self, *_exc):
            return False

        def record(self, _name, _payload):
            pass

    monkeypatch.setattr(tokscale, "QueryGate", FakeGate)
    cache_file = tmp_path / "tokscale-cache.json"

    def fake_run(_cmd, timeout=45.0):
        seen_timeouts.append(timeout)
        return _SAMPLE_PAYLOAD

    cases = [
        (float("nan"), float("nan")),
        (float("inf"), float("inf")),
        (float("-inf"), float("-inf")),
        (-5.0, -1.0),
        (-0.0, -0.0),
        (True, True),
        (10**400, 10**400),
        (-(10**400), -(10**400)),
        (10**309, 10**309),
    ]
    for min_interval, timeout in cases:
        tokscale.collect_tokscale(
            cache_path=cache_file,
            use_cache=False,
            min_interval=min_interval,
            timeout=timeout,
            run=fake_run,
        )

    assert seen == [(0.0, 15.0)] * len(cases)
    assert all(math.copysign(1.0, interval) == 1.0 for interval, _ in seen)
    assert all(got is expected for got, (_, expected) in zip(seen_timeouts, cases, strict=True))
