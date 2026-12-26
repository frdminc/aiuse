"""Unit tests for aiuse.omp_rate_events hardening and parsing contracts."""

from __future__ import annotations

import json
import math
import os
import sqlite3
import types
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import pytest

from aiuse import omp_rate_events
from aiuse.omp_rate_events import (
    _clean_id,
    _event_id,
    _is_valid_number,
    _parse_retry_after,
    omp_has_active_api_key,
    scan_omp_rate_limit_events,
)


def _create_agent_db(path: Path, *, active_key: bool = True) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path)
    try:
        conn.execute(
            "CREATE TABLE auth_credentials "
            "(id INTEGER PRIMARY KEY, provider TEXT, credential_type TEXT, data TEXT, disabled_cause TEXT)"
        )
        conn.execute(
            "CREATE TABLE auth_credential_blocks "
            "(credential_id INTEGER, provider_key TEXT, block_scope TEXT, blocked_until_ms INTEGER, updated_at INTEGER)"
        )
        if active_key:
            conn.execute("INSERT INTO auth_credentials VALUES (1, 'anthropic', 'api_key', '{}', NULL)")
        conn.commit()
    finally:
        conn.close()


def _make_record(
    *,
    timestamp: Any = "2026-10-22T19:49:07.928-04:00",
    url: Any = "api.anthropic.com/v1/messages",
    status: Any = 429,
    retry_after: Any = "3600",
    request_id: Any = "req_abc123",
    headers_extra: dict[str, Any] | None = None,
    record_extra: dict[str, Any] | None = None,
) -> str:
    headers: dict[str, Any] = {}
    if retry_after is not None:
        headers["retry-after"] = retry_after
    if request_id is not None:
        headers["request-id"] = request_id
    if headers_extra:
        headers.update(headers_extra)
    record: dict[str, Any] = {
        "timestamp": timestamp,
        "message": "cowork transport rejected",
        "url": url,
        "status": status,
        "headers": headers,
    }
    if record_extra:
        record.update(record_extra)
    return json.dumps(record)


def test_clean_id_and_is_valid_number_helpers():
    assert _clean_id("  req_123 \n\t\x00\x1f\x7f  ") == "req_123"
    assert _clean_id("\x00\x07\x1b\x7f  \n") is None
    assert _clean_id("") is None
    assert _clean_id(123) is None
    assert _clean_id({"id": "x"}) is None
    assert _clean_id(True) is None

    assert _is_valid_number(0) is True
    assert _is_valid_number(3.5) is True
    assert _is_valid_number(True) is False
    assert _is_valid_number(False) is False
    assert _is_valid_number("3.5") is False
    assert _is_valid_number(None) is False


def test_omp_has_active_api_key_special_uri_chars(tmp_path: Path):
    db_path = tmp_path / "dir with ? # % spaces" / "agent?mode=rw#frag%20name.db"
    _create_agent_db(db_path, active_key=True)
    now = datetime(2026, 10, 22, 12, 0, tzinfo=timezone.utc)
    assert omp_has_active_api_key(db_path=db_path, now=now) is True


def test_omp_has_active_api_key_nul_byte_returns_false():
    assert omp_has_active_api_key(db_path="bad\x00path/agent.db") is False


def test_omp_has_active_api_key_closes_connection(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    db_path = tmp_path / "agent.db"
    _create_agent_db(db_path, active_key=True)

    real_connect = sqlite3.connect
    captured: list[tuple[str, bool, float, list[bool]]] = []

    class _TrackingConn:
        def __init__(self, conn: sqlite3.Connection, closed_flag: list[bool]) -> None:
            self._conn = conn
            self._closed_flag = closed_flag

        def cursor(self) -> sqlite3.Cursor:
            return self._conn.cursor()

        def close(self) -> None:
            self._closed_flag.append(True)
            self._conn.close()

    def _spy_connect(database: str, *args: Any, **kwargs: Any) -> Any:
        closed_flag: list[bool] = []
        captured.append((database, bool(kwargs.get("uri")), float(kwargs.get("timeout", -1)), closed_flag))
        return _TrackingConn(real_connect(database, *args, **kwargs), closed_flag)

    monkeypatch.setattr(omp_rate_events.sqlite3, "connect", _spy_connect)
    assert omp_has_active_api_key(db_path=db_path) is True
    assert len(captured) == 1
    uri, is_uri, timeout, closed_flag = captured[0]
    assert uri == f"{db_path.resolve().as_uri()}?mode=ro"
    assert is_uri is True
    assert timeout == 5.0
    assert closed_flag == [True]


@pytest.mark.parametrize(
    "bad_ts",
    [
        OverflowError("timestamp out of range"),
        OSError("invalid timestamp"),
        ValueError("bad timestamp"),
        float("inf"),
        float("-inf"),
        float("nan"),
        1e308,
    ],
)
def test_omp_has_active_api_key_handles_bad_now_timestamp(tmp_path: Path, bad_ts: Any):
    db_path = tmp_path / "agent.db"
    _create_agent_db(db_path, active_key=True)

    class _BadMoment:
        def timestamp(self) -> float:
            if isinstance(bad_ts, BaseException):
                raise bad_ts
            return float(bad_ts)

    moment: Any = _BadMoment()
    assert omp_has_active_api_key(db_path=db_path, now=moment) is False


@pytest.mark.parametrize(
    "raw",
    [
        float("nan"),
        float("inf"),
        float("-inf"),
        "NaN",
        "Inf",
        "-inf",
        "1e500",
        10**400,
        True,
        False,
        None,
        "HTTP-date",
        {"seconds": 60},
    ],
)
def test_parse_retry_after_rejects_invalid_and_non_finite(raw: object):
    assert _parse_retry_after(raw) is None


def test_parse_retry_after_normalizes_negative_zero_and_valid_values():
    for zero in (-0.0, "-0.0", " -0 ", 0, 0.0):
        res = _parse_retry_after(zero)
        assert res == 0.0
        assert res is not None and math.copysign(1.0, res) > 0
    assert _parse_retry_after(42) == 42.0
    assert _parse_retry_after(" 12.5 ") == 12.5


def test_scan_nul_byte_log_dir_returns_empty():
    assert scan_omp_rate_limit_events(log_dir="bad\x00dir") == []


@pytest.mark.parametrize("bad_age", [True, False, float("nan"), float("inf"), float("-inf"), -1.0, 1e15, 10**400])
def test_scan_rejects_invalid_max_age_days(tmp_path: Path, bad_age: Any):
    log_dir = tmp_path / "logs"
    log_dir.mkdir()
    (log_dir / "omp.1.log").write_text(_make_record() + "\n", encoding="utf-8")
    now = datetime(2026, 10, 23, 0, 0, tzinfo=timezone.utc)
    assert scan_omp_rate_limit_events(log_dir=log_dir, max_age_days=bad_age, now=now) == []


@pytest.mark.parametrize("bad_files", [0, -1, True, False, 1.5, "1"])
def test_scan_rejects_invalid_max_files(tmp_path: Path, bad_files: Any):
    log_dir = tmp_path / "logs"
    log_dir.mkdir()
    (log_dir / "omp.1.log").write_text(_make_record() + "\n", encoding="utf-8")
    now = datetime(2026, 10, 23, 0, 0, tzinfo=timezone.utc)
    assert scan_omp_rate_limit_events(log_dir=log_dir, max_files=bad_files, now=now) == []


def test_scan_toctou_directory_and_bad_mtime(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    log_dir = tmp_path / "logs"
    log_dir.mkdir()
    (log_dir / "omp.dir.log").mkdir()
    vanished = log_dir / "omp.vanished.log"
    vanished.write_text(_make_record(request_id="req_vanished") + "\n", encoding="utf-8")
    bad_mtime = log_dir / "omp.badmtime.log"
    bad_mtime.write_text(_make_record(request_id="req_badmtime") + "\n", encoding="utf-8")
    good = log_dir / "omp.good.log"
    good.write_text(_make_record(request_id="req_good") + "\n", encoding="utf-8")

    now = datetime(2026, 10, 23, 0, 0, tzinfo=timezone.utc)
    good_ts = now.timestamp()
    os.utime(good, (good_ts, good_ts))

    real_stat = Path.stat
    stat_calls: dict[Path, int] = {}

    def _mock_stat(self: Path, *, follow_symlinks: bool = True) -> Any:
        stat_calls[self] = stat_calls.get(self, 0) + 1
        if self == vanished:
            raise FileNotFoundError(self)
        if self == bad_mtime:
            real = real_stat(self, follow_symlinks=follow_symlinks)
            return types.SimpleNamespace(st_mode=real.st_mode, st_mtime=1e20)
        return real_stat(self, follow_symlinks=follow_symlinks)

    monkeypatch.setattr(Path, "stat", _mock_stat)
    events = scan_omp_rate_limit_events(log_dir=log_dir, now=now)
    assert [e.event_id for e in events] == ["omp-log:req_good"]
    assert stat_calls[good] == 1
    assert stat_calls[vanished] == 1
    assert stat_calls[bad_mtime] == 1


def test_scan_handles_mocked_recursion_error_in_json_loads(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    log_dir = tmp_path / "logs"
    log_dir.mkdir()
    now = datetime(2026, 10, 23, 0, 0, tzinfo=timezone.utc)
    (log_dir / "omp.1.log").write_text(
        _make_record(request_id="req_boom") + "\n" + _make_record(request_id="req_ok") + "\n",
        encoding="utf-8",
    )

    real_loads = json.loads

    def _mock_loads(text: str, *args: Any, **kwargs: Any) -> Any:
        if "req_boom" in text:
            raise RecursionError("maximum recursion depth exceeded")
        return real_loads(text, *args, **kwargs)

    monkeypatch.setattr(omp_rate_events.json, "loads", _mock_loads)
    events = scan_omp_rate_limit_events(log_dir=log_dir, now=now)
    assert [e.event_id for e in events] == ["omp-log:req_ok"]


def test_scan_rejects_bad_types_and_timedelta_overflow(tmp_path: Path):
    log_dir = tmp_path / "logs"
    log_dir.mkdir()
    now = datetime(2026, 10, 23, 0, 0, tzinfo=timezone.utc)
    lines = [
        _make_record(status=True, request_id="bad_bool_status"),
        _make_record(status=429.0, request_id="bad_float_status"),
        _make_record(status="429", request_id="bad_str_status"),
        _make_record(url=["api.anthropic.com/v1/messages"], request_id="bad_list_url"),
        _make_record(timestamp=1761176947, request_id="bad_int_ts"),
        _make_record(retry_after="1e15", request_id="overflow_retry_1e15"),
        _make_record(retry_after=1e308, request_id="overflow_retry_1e308"),
        _make_record(timestamp="9999-12-31T23:59:59+00:00", retry_after="10", request_id="overflow_max_dt"),
        _make_record(request_id="req_valid", retry_after="120"),
    ]
    (log_dir / "omp.1.log").write_text("\n".join(lines) + "\n", encoding="utf-8")
    events = scan_omp_rate_limit_events(log_dir=log_dir, now=now)
    assert [e.event_id for e in events] == ["omp-log:req_valid"]
    assert events[0].retry_after_seconds == 120.0


def test_event_id_sanitization_and_precedence():
    log_path = Path("omp.1.log")
    line = '{"url":"api.anthropic.com"}'

    # Normal IDs preserve exact format
    assert _event_id({}, {"request-id": "req_1"}, line, log_path) == "omp-log:req_1"
    assert _event_id({}, {"request_id": "req_2"}, line, log_path) == "omp-log:req_2"
    assert _event_id({"request_id": "req_3"}, {}, line, log_path) == "omp-log:req_3"
    assert _event_id({"requestId": "req_4"}, {}, line, log_path) == "omp-log:req_4"
    assert _event_id({}, {"cf-ray": "ray_1"}, line, log_path) == "omp-log:cf-ray_1"

    # Control chars stripped; non-str and control-char-only fall through
    assert _event_id({}, {"request-id": " req_\x00\x1f1\x7f\n"}, line, log_path) == "omp-log:req_1"
    assert (
        _event_id(
            {"request_id": "rec_ok"},
            {"request-id": {"bad": True}, "request_id": "\x00\x07"},
            line,
            log_path,
        )
        == "omp-log:rec_ok"
    )
    assert (
        _event_id(
            {"request_id": "\n\t", "requestId": 999},
            {"request-id": False, "cf-ray": " \x1babc\x7f "},
            line,
            log_path,
        )
        == "omp-log:cf-abc"
    )
    hashed = _event_id(
        {"request_id": {"x": 1}, "requestId": True},
        {"request-id": "\x00\x1f\x7f", "cf-ray": "\r\n "},
        line,
        log_path,
    )
    assert hashed.startswith("omp-log:hash-")
    assert len(hashed) == len("omp-log:hash-") + 16


def test_scan_sanitizes_request_id_and_deduplicates_newest_first(tmp_path: Path):
    log_dir = tmp_path / "logs"
    log_dir.mkdir()
    now = datetime(2026, 10, 23, 0, 0, tzinfo=timezone.utc)
    lines = [
        _make_record(
            timestamp="2026-10-22T18:00:00+00:00",
            request_id="req_dup\x00\n",
            retry_after="100",
        ),
        _make_record(
            timestamp="2026-10-22T19:00:00+00:00",
            request_id=" req_dup ",
            retry_after="200",
        ),
        _make_record(
            timestamp="2026-10-22T20:00:00+00:00",
            request_id={"bad": 1},
            headers_extra={"cf-ray": "\x00ray_9\x7f"},
            retry_after="300",
        ),
        _make_record(
            timestamp="2026-10-22T17:00:00",  # naive -> UTC
            request_id="\x00\x1f\x7f",
            retry_after="400",
        ),
    ]
    (log_dir / "omp.1.log").write_text("\n".join(lines) + "\n", encoding="utf-8")

    events = scan_omp_rate_limit_events(log_dir=log_dir, now=now)
    assert len(events) == 3
    assert events[0].event_id == "omp-log:cf-ray_9"
    assert events[0].request_id is None
    assert events[1].event_id == "omp-log:req_dup"
    assert events[1].request_id == "req_dup"
    assert events[1].retry_after_seconds == 200.0
    assert events[1].resets_at == datetime(2026, 10, 22, 19, 3, 20, tzinfo=timezone.utc)
    assert events[2].event_id.startswith("omp-log:hash-")
    assert events[2].request_id is None
    assert events[2].observed_at == datetime(2026, 10, 22, 17, 0, tzinfo=timezone.utc)
    assert events[2].resets_at == events[2].observed_at + timedelta(seconds=400)
