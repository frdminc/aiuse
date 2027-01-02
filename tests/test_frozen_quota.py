"""Tests for numeric, timezone, shape, and I/O hardening in frozen_quota."""

from __future__ import annotations

import json
import os
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import MappingProxyType
from typing import Any

import pytest

from aiuse.analysis import frozen_quota
from aiuse.analysis.frozen_quota import (
    _MAX_HISTORY_HOURS,
    _MAX_HISTORY_MAX,
    _MAX_LOG_BYTES,
    DEFAULT_MIN_FROZEN_SECONDS,
    _as_utc,
    _event_times,
    _filename_start,
    _finite_float,
    _history_rows,
    _iter_account_windows,
    _models_from_text,
    _read_bounded_text,
    _reported_by_fingerprint,
    _resolve_dir,
    _safe_iterable,
    _window_fingerprint,
    apply_frozen_measurements,
    scan_acp_pool_activity,
)

NOW = datetime(2026, 10, 18, 13, 48, 0, tzinfo=timezone.utc)
RESET = "2026-10-24T18:18:05+00:00"


def _make_window(
    *,
    label: Any = "Claude/GPT weekly",
    used: Any = 59.0,
    minutes: Any = 10080,
    resets_at: Any = RESET,
    quota_scope: Any = None,
    pool_family: Any = None,
) -> dict[str, Any]:
    window: dict[str, Any] = {
        "label": label,
        "used_percent": used,
        "remaining_percent": 41.0,
        "window_minutes": minutes,
        "resets_at": resets_at,
    }
    if quota_scope is not None:
        window["quota_scope"] = quota_scope
    if pool_family is not None:
        window["pool_family"] = pool_family
    return window


def _make_snap(
    collected: datetime | str,
    *,
    provider: Any = "antigravity",
    windows: Any = None,
    used: Any = 59.0,
) -> dict[str, Any]:
    ts = collected.isoformat() if isinstance(collected, datetime) else collected
    return {
        "collected_at": ts,
        "accounts": [
            {
                "provider": provider,
                "usable_now": True,
                "windows": [_make_window(used=used)] if windows is None else windows,
            }
        ],
    }


def _log_name(when: datetime, agent: str = "agy", pid: int = 1, ext: str = "jsonl") -> str:
    local = when.astimezone()
    return f"{local.strftime('%Y%m%d-%H%M%S')}-{agent}-{pid}.{ext}"


def test_finite_float_and_as_utc_and_safe_iterable() -> None:
    assert _finite_float(True) is None
    assert _finite_float(False) is None
    assert _finite_float(float("nan")) is None
    assert _finite_float(float("inf")) is None
    assert _finite_float(float("-inf")) is None
    assert _finite_float(10**400) is None
    assert _finite_float("12.5") is None
    assert _finite_float(-0.0) == 0.0
    assert str(_finite_float(-0.0)) == "0.0"
    assert _finite_float(42) == 42.0

    naive = datetime(2026, 10, 18, 12, 0, 0)
    assert _as_utc(naive) == datetime(2026, 10, 18, 12, 0, 0, tzinfo=timezone.utc)
    plus_two = datetime(2026, 10, 18, 14, 0, 0, tzinfo=timezone(timedelta(hours=2)))
    assert _as_utc(plus_two) == datetime(2026, 10, 18, 12, 0, 0, tzinfo=timezone.utc)
    overflow_dt = datetime(9999, 12, 31, 23, 59, 59, tzinfo=timezone(timedelta(hours=-5)))
    assert _as_utc(overflow_dt) is None
    assert _as_utc("2026-10-18T12:00:00Z") is None

    for bad in ("abc", b"abc", bytearray(b"abc"), memoryview(b"abc"), {"a": 1}, 123, None):
        assert list(_safe_iterable(bad)) == []
    assert list(_safe_iterable([1, 2])) == [1, 2]


@pytest.mark.parametrize(
    "bad_used",
    [float("nan"), float("inf"), float("-inf"), True, False, 10**400, "59", None, []],
)
def test_window_fingerprint_rejects_invalid_used_percent(bad_used: Any) -> None:
    window = _make_window(used=bad_used)
    assert _window_fingerprint("antigravity", window) is None


def test_window_fingerprint_sanitizes_shapes_and_unhashable_minutes() -> None:
    fp_list_min = _window_fingerprint(
        "antigravity",
        _make_window(used=-0.0, minutes=["bad"], label=123, resets_at={"bad": 1}),
    )
    assert fp_list_min is not None
    assert hash(fp_list_min) is not None
    assert fp_list_min[2] is None
    assert fp_list_min[3] == 0
    assert fp_list_min[4] == ""

    fp_dict_min = _window_fingerprint(
        "antigravity",
        _make_window(used=0.0, minutes={"k": "v"}),
    )
    assert fp_dict_min is not None
    assert fp_dict_min[2] is None

    fp_bool_min = _window_fingerprint("antigravity", _make_window(minutes=True))
    fp_nan_min = _window_fingerprint("antigravity", _make_window(minutes=float("nan")))
    assert fp_bool_min is not None and fp_bool_min[2] is None
    assert fp_nan_min is not None and fp_nan_min[2] is None

    fp_float_min = _window_fingerprint("antigravity", _make_window(minutes=300.5))
    assert fp_float_min is not None and fp_float_min[2] == 300.5

    bad_provider: Any = 123
    bad_window: Any = "not-a-mapping"
    assert _window_fingerprint(bad_provider, _make_window()) is None
    assert _window_fingerprint("antigravity", bad_window) is None


def test_iter_and_reported_accept_mapping_and_skip_malformed() -> None:
    frozen_window = MappingProxyType(_make_window())
    frozen_account = MappingProxyType({"provider": "antigravity", "windows": (frozen_window,)})
    bad_accounts = (
        frozen_account,
        {"provider": "", "windows": [_make_window()]},
        {"provider": 42, "windows": [_make_window()]},
        {"provider": "codex", "windows": "not-iterable"},
        {"provider": "codex", "windows": {"label": "not-a-list"}},
        "bad-account",
    )
    snap: Any = MappingProxyType({"accounts": bad_accounts})
    rows = _iter_account_windows(snap)
    assert len(rows) == 1
    assert rows[0][0] == "antigravity"

    reported = _reported_by_fingerprint(snap)
    assert len(reported) == 1
    families = next(iter(reported.values()))
    assert families == [{"claude_gpt", "gemini_argon"}]

    non_mapping: Any = "not-a-snap"
    assert _iter_account_windows(non_mapping) == []
    assert _reported_by_fingerprint(non_mapping) == {}


def test_history_rows_handles_invalid_bounds_and_timestamps(monkeypatch: pytest.MonkeyPatch) -> None:
    t_old = NOW - timedelta(hours=2)
    t_new = NOW - timedelta(minutes=30)
    history: Any = [
        {"collected_at": t_old.isoformat()},
        {"collected_at": t_new.isoformat()},
        "not-a-mapping",
    ]
    naive_now = NOW.replace(tzinfo=None)
    assert len(_history_rows(history, now=naive_now, history_hours=6.0, history_max=10)) == 2

    bad_now: Any = "not-a-datetime"
    assert _history_rows(history, now=bad_now, history_hours=6.0, history_max=10) == []

    for bad_hours in (0, -1, float("nan"), float("inf"), True, False, 10**400):
        bh: Any = bad_hours
        assert _history_rows(history, now=NOW, history_hours=bh, history_max=10) == []

    for bad_max in (0, -5, True, False, 2.5, "10"):
        bm: Any = bad_max
        assert _history_rows(history, now=NOW, history_hours=6.0, history_max=bm) == []

    captured: dict[str, int] = {}

    def fake_load(*, retention_days: int, max_count: int) -> list[dict[str, Any]]:
        captured["retention_days"] = retention_days
        captured["max_count"] = max_count
        return [{"collected_at": t_new.isoformat()}]

    monkeypatch.setattr("aiuse.analysis.history.load_recent_snapshots", fake_load)
    rows = _history_rows(None, now=NOW, history_hours=_MAX_HISTORY_HOURS * 10, history_max=_MAX_HISTORY_MAX * 10)
    assert len(rows) == 1
    assert captured["max_count"] == _MAX_HISTORY_MAX
    assert captured["retention_days"] == int(_MAX_HISTORY_HOURS / 24) + 1

    # Extreme now triggers cutoff OverflowError fallback rather than raising.
    min_now = datetime(1, 1, 1, 0, 1, tzinfo=timezone.utc)
    assert (
        len(_history_rows([{"collected_at": "0001-01-01T00:00:30+00:00"}], now=min_now, history_hours=6, history_max=5))
        == 1
    )

    # Non-iterable history inputs return [].
    for bad_hist in ("abc", b"abc", {"collected_at": t_new.isoformat()}, 123):
        bh_any: Any = bad_hist
        assert _history_rows(bh_any, now=NOW, history_hours=6.0, history_max=10) == []

    # Guard parse_dt returning naive datetime or raising OverflowError/TypeError.
    def flaky_parse(value: Any) -> datetime | None:
        if value == "naive":
            return t_new.replace(tzinfo=None)
        if value == "overflow":
            raise OverflowError("out of range")
        if value == "type":
            raise TypeError("bad type")
        return None

    monkeypatch.setattr(frozen_quota, "parse_dt", flaky_parse)
    flaky_history = [
        {"collected_at": "naive"},
        {"collected_at": "overflow"},
        {"collected_at": "type"},
    ]
    rows = _history_rows(flaky_history, now=NOW, history_hours=6.0, history_max=10)
    assert rows == [(t_new, {"collected_at": "naive"})]


def test_filename_start_models_and_event_times_guards() -> None:
    bad_str: Any = 123
    assert _filename_start(bad_str) is None
    assert _filename_start("20269999-999999-agy-1.jsonl") is None
    assert _filename_start("00010101-000000-agy-1.jsonl") is None or isinstance(
        _filename_start("00010101-000000-agy-1.jsonl"), datetime
    )

    assert _models_from_text(bad_str) == []
    deep_json = '{"id":"model",' + "[" * 2000 + "]" * 2000
    assert _models_from_text(deep_json) == []
    assert set(
        _models_from_text(
            'applied: model=claude-opus-5-5\n{"kind":"set_config","data":{"id":"model","value":"gpt-5"}}\n'
        )
    ) == {"claude-opus-5-5", "gpt-5"}

    assert _event_times(bad_str) == []
    valid_ts = NOW.timestamp()
    lines = [
        json.dumps({"t": True}),
        json.dumps({"t": False}),
        '{"t": NaN}',
        '{"t": Infinity}',
        '{"t": -Infinity}',
        '{"t": 1e300}',
        '{"t": ' + str(10**400) + "}",
        '{"t": ' + "[" * 2000 + "]" * 2000,
        json.dumps({"t": -1e20}),
        json.dumps({"t": valid_ts}),
    ]
    assert _event_times("\n".join(lines)) == [NOW]


def test_resolve_dir_rejects_invalid_paths(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    class BadFspathValue:
        def __fspath__(self) -> str:
            raise ValueError("bad fspath value")

    class BadFspathType:
        def __fspath__(self) -> str:
            raise TypeError("bad fspath type")

    class BytesFspath:
        def __fspath__(self) -> bytes:
            return b"acp-logs"

    monkeypatch.delenv("AIUSE_ACP_LOG_DIR", raising=False)
    monkeypatch.setenv("HOME", str(tmp_path))

    assert _resolve_dir("") is None
    assert _resolve_dir("bad\x00dir") is None
    assert _resolve_dir(b"acp-logs") is None
    assert _resolve_dir(123) is None
    assert _resolve_dir(BadFspathValue()) is None
    assert _resolve_dir(BadFspathType()) is None
    assert _resolve_dir(BytesFspath()) is None
    assert _resolve_dir("  ~/logs") is None
    assert _resolve_dir("\t~") is None
    assert _resolve_dir("  ~nosuchuser/logs") is None
    assert _resolve_dir("~nosuchuser/logs") is None

    # Empty, whitespace-only, or unset HOME rejects ~, ~/, and default dir.
    for empty_home in (None, "", "   "):
        if empty_home is None:
            monkeypatch.delenv("HOME", raising=False)
        else:
            monkeypatch.setenv("HOME", empty_home)
        monkeypatch.delenv("AIUSE_ACP_LOG_DIR", raising=False)
        assert _resolve_dir("~") is None
        assert _resolve_dir("~/acp-run") is None
        assert _resolve_dir(None) is None
        monkeypatch.setenv("AIUSE_ACP_LOG_DIR", "~/acp-override")
        assert _resolve_dir(None) is None
        monkeypatch.setenv("AIUSE_ACP_LOG_DIR", "  ~/acp-override")
        assert _resolve_dir(None) is None
        monkeypatch.setenv("AIUSE_ACP_LOG_DIR", str(tmp_path))
        assert _resolve_dir(None) == tmp_path

    # Leading-whitespace ~ and unexpanded ~user in AIUSE_ACP_LOG_DIR are rejected even with HOME set.
    monkeypatch.setenv("HOME", str(tmp_path))
    for bad_env in ("  ~/logs", "\t~", "~nosuchuser/logs"):
        monkeypatch.setenv("AIUSE_ACP_LOG_DIR", bad_env)
        assert _resolve_dir(None) is None

    monkeypatch.delenv("AIUSE_ACP_LOG_DIR", raising=False)
    assert _resolve_dir("~/acp-run") == tmp_path / "acp-run"

    def raise_runtime(self: Path) -> Path:
        raise RuntimeError("no home")

    monkeypatch.setattr(Path, "expanduser", raise_runtime)
    assert _resolve_dir("~/acp-run") is None

    def raise_oserror(self: Path) -> Path:
        raise OSError("pwd lookup failed")

    monkeypatch.setattr(Path, "expanduser", raise_oserror)
    assert _resolve_dir("~nosuchuser/logs") is None

    monkeypatch.setattr(Path, "expanduser", lambda self: self)
    assert _resolve_dir("~") is None
    assert _resolve_dir("~/acp-run") is None
    assert _resolve_dir("~nosuchuser/logs") is None
    monkeypatch.setenv("AIUSE_ACP_LOG_DIR", "~nosuchuser/logs")
    assert _resolve_dir(None) is None
    monkeypatch.delenv("AIUSE_ACP_LOG_DIR", raising=False)
    assert _resolve_dir(tmp_path) == tmp_path

    def raise_default() -> Path:
        raise OSError("missing home")

    monkeypatch.setattr(frozen_quota, "default_acp_log_dir", raise_default)
    assert _resolve_dir(None) is None


def test_scan_scandir_context_manager_closes_on_error(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    closed = False

    class BoomEntry:
        name = _log_name(NOW)
        path = str(tmp_path / name)

        def is_symlink(self) -> bool:
            return False

        def is_file(self, *, follow_symlinks: bool = True) -> bool:
            return True

        def stat(self, *, follow_symlinks: bool = True) -> os.stat_result:
            raise RuntimeError("unexpected stat failure")

    class FakeScanDir:
        def __enter__(self) -> FakeScanDir:
            return self

        def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
            nonlocal closed
            closed = True

        def __iter__(self) -> Any:
            yield BoomEntry()

    monkeypatch.setattr(os, "scandir", lambda _root: FakeScanDir())
    with pytest.raises(RuntimeError, match="unexpected stat failure"):
        scan_acp_pool_activity(since=NOW - timedelta(hours=1), until=NOW, log_dir=tmp_path)
    assert closed is True


def test_scan_skips_entry_oserror_and_handles_mtime_fallback_error(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    turn_when = NOW - timedelta(minutes=15)
    good_name = _log_name(turn_when, pid=7)
    good_path = tmp_path / good_name
    good_path.write_text(
        json.dumps(
            {"t": turn_when.timestamp(), "kind": "set_config", "data": {"id": "model", "value": "claude-opus-5-5"}}
        )
        + "\n",
        encoding="utf-8",
    )

    class GoodEntry:
        name = good_name
        path = str(good_path)

        def is_symlink(self) -> bool:
            return False

        def is_file(self, *, follow_symlinks: bool = True) -> bool:
            return True

        def stat(self, *, follow_symlinks: bool = True) -> os.stat_result:
            return good_path.stat(follow_symlinks=follow_symlinks)

    class BrokenEntry:
        name = _log_name(turn_when, pid=8)
        path = str(tmp_path / name)

        def is_symlink(self) -> bool:
            raise OSError("vanished")

        def is_file(self, *, follow_symlinks: bool = True) -> bool:
            raise OSError("vanished")

        def stat(self, *, follow_symlinks: bool = True) -> os.stat_result:
            raise OSError("vanished")

    class FakeScanDir:
        def __enter__(self) -> FakeScanDir:
            return self

        def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
            return None

        def __iter__(self) -> Any:
            yield BrokenEntry()
            yield GoodEntry()

    real_scandir = os.scandir
    monkeypatch.setattr(os, "scandir", lambda _root: FakeScanDir())
    found = scan_acp_pool_activity(since=NOW - timedelta(hours=1), until=NOW, log_dir=tmp_path)
    assert found == {("antigravity", "claude_gpt")}

    # Invalid/reversed/overflowing bounds return empty set safely.
    assert scan_acp_pool_activity(since=NOW, until=NOW - timedelta(seconds=1), log_dir=tmp_path) == set()
    bad_dt: Any = "bad"
    assert scan_acp_pool_activity(since=bad_dt, until=NOW, log_dir=tmp_path) == set()
    min_since = datetime(1, 1, 1, 0, 1, tzinfo=timezone.utc)
    assert scan_acp_pool_activity(since=min_since, until=min_since + timedelta(minutes=1), log_dir=tmp_path) == set()

    # Fallback path.stat() error when file has no parseable timestamps.
    monkeypatch.setattr(os, "scandir", real_scandir)
    fallback_dir = tmp_path / "fallback"
    fallback_dir.mkdir()
    bad_file = fallback_dir / _log_name(turn_when, pid=9)
    bad_file.write_text('{"kind":"note"}\n', encoding="utf-8")
    monkeypatch.setattr(frozen_quota, "_filename_start", lambda _name: None)
    real_stat = Path.stat

    def flaky_stat(self: Path, *args: Any, **kwargs: Any) -> os.stat_result:
        if self == bad_file:
            raise OverflowError("bad mtime")
        return real_stat(self, *args, **kwargs)

    monkeypatch.setattr(Path, "stat", flaky_stat)
    assert scan_acp_pool_activity(since=NOW - timedelta(hours=1), until=NOW, log_dir=fallback_dir) == set()


def test_bounded_tail_read_and_fifo_refusal(tmp_path: Path) -> None:
    turn_when = NOW - timedelta(minutes=15)
    early_when = NOW - timedelta(days=5)
    log_path = tmp_path / _log_name(early_when, pid=11)
    early_line = (
        json.dumps(
            {"t": early_when.timestamp(), "kind": "set_config", "data": {"id": "model", "value": "gemini-3.8-flash"}}
        )
        + "\n"
    ).encode("utf-8")
    late_line = (
        json.dumps(
            {"t": turn_when.timestamp(), "kind": "set_config", "data": {"id": "model", "value": "claude-opus-5-5"}}
        )
        + "\n"
    ).encode("utf-8")
    padding = b"x" * (_MAX_LOG_BYTES + 1024) + b"\n"
    log_path.write_bytes(early_line + padding + late_line)

    tail = _read_bounded_text(log_path)
    assert tail is not None
    assert len(tail.encode("utf-8")) == _MAX_LOG_BYTES
    assert "gemini-3.8-flash" not in tail
    assert "claude-opus-5-5" in tail

    found = scan_acp_pool_activity(since=NOW - timedelta(hours=1), until=NOW, log_dir=tmp_path)
    assert found == {("antigravity", "claude_gpt")}

    # Directory is rejected as non-regular file.
    assert _read_bounded_text(tmp_path) is None

    if hasattr(os, "mkfifo"):
        fifo_dir = tmp_path / "fifo"
        fifo_dir.mkdir()
        fifo_path = fifo_dir / _log_name(turn_when, pid=12)
        os.mkfifo(fifo_path)
        assert _read_bounded_text(fifo_path) is None
        assert scan_acp_pool_activity(since=NOW - timedelta(hours=1), until=NOW, log_dir=fifo_dir) == set()


def test_symlinked_log_file_refused_and_skipped(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    turn_when = NOW - timedelta(minutes=15)
    outside_dir = tmp_path / "outside"
    outside_dir.mkdir()
    target = outside_dir / _log_name(turn_when, pid=13)
    target.write_text(
        json.dumps(
            {"t": turn_when.timestamp(), "kind": "set_config", "data": {"id": "model", "value": "claude-opus-5-5"}}
        )
        + "\n",
        encoding="utf-8",
    )

    log_dir = tmp_path / "logs"
    log_dir.mkdir()
    link_path = log_dir / _log_name(turn_when, pid=14)
    if not hasattr(os, "symlink"):
        pytest.skip("symlinks unavailable on this platform")
    link_path.symlink_to(target)

    seen_flags: list[int] = []
    real_open = os.open

    def spy_open(path: Any, flags: int, *args: Any, **kwargs: Any) -> int:
        seen_flags.append(flags)
        return real_open(path, flags, *args, **kwargs)

    monkeypatch.setattr(os, "open", spy_open)
    assert _read_bounded_text(link_path) is None
    if hasattr(os, "O_NOFOLLOW"):
        assert len(seen_flags) == 1
        assert seen_flags[0] & os.O_NOFOLLOW
    assert scan_acp_pool_activity(since=NOW - timedelta(hours=1), until=NOW, log_dir=log_dir) == set()
    if hasattr(os, "O_NOFOLLOW"):
        assert len(seen_flags) == 1

    # Even if a DirEntry race bypasses is_symlink(), follow_symlinks=False must be passed to is_file/stat.
    follow_calls: list[tuple[str, bool]] = []

    class RecordingEntry:
        name = _log_name(turn_when, pid=15)
        path = str(link_path)

        def is_symlink(self) -> bool:
            return False

        def is_file(self, *, follow_symlinks: bool = True) -> bool:
            follow_calls.append(("is_file", follow_symlinks))
            return False

        def stat(self, *, follow_symlinks: bool = True) -> os.stat_result:
            follow_calls.append(("stat", follow_symlinks))
            return link_path.stat(follow_symlinks=follow_symlinks)

    class FakeScanDir:
        def __enter__(self) -> FakeScanDir:
            return self

        def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
            return None

        def __iter__(self) -> Any:
            yield RecordingEntry()

    monkeypatch.setattr(os, "scandir", lambda _root: FakeScanDir())
    assert scan_acp_pool_activity(since=NOW - timedelta(hours=1), until=NOW, log_dir=log_dir) == set()
    assert ("is_file", False) in follow_calls

    # Also verify stat receives follow_symlinks=False when is_file returns True.
    follow_calls.clear()

    class RegularRecordingEntry:
        name = _log_name(turn_when, pid=16)
        path = str(target)

        def is_symlink(self) -> bool:
            return False

        def is_file(self, *, follow_symlinks: bool = True) -> bool:
            follow_calls.append(("is_file", follow_symlinks))
            return True

        def stat(self, *, follow_symlinks: bool = True) -> os.stat_result:
            follow_calls.append(("stat", follow_symlinks))
            return target.stat(follow_symlinks=follow_symlinks)

    class FakeRegularScanDir:
        def __enter__(self) -> FakeRegularScanDir:
            return self

        def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
            return None

        def __iter__(self) -> Any:
            yield RegularRecordingEntry()

    monkeypatch.setattr(os, "scandir", lambda _root: FakeRegularScanDir())
    assert scan_acp_pool_activity(since=NOW - timedelta(hours=1), until=NOW, log_dir=log_dir) == {
        ("antigravity", "claude_gpt")
    }
    assert ("is_file", False) in follow_calls
    assert ("stat", False) in follow_calls


def test_read_bounded_text_closes_fd_on_read_error(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    target = tmp_path / "sample.jsonl"
    target.write_text("hello\n", encoding="utf-8")
    closed_fds: list[int] = []
    real_close = os.close

    def track_close(fd: int) -> None:
        closed_fds.append(fd)
        real_close(fd)

    def fail_read(_fd: int, _n: int) -> bytes:
        raise OSError("boom")

    monkeypatch.setattr(os, "close", track_close)
    monkeypatch.setattr(os, "read", fail_read)
    assert _read_bounded_text(target) is None
    assert len(closed_fds) == 1


def test_apply_frozen_measurements_guards_and_end_to_end() -> None:
    t0 = NOW - timedelta(hours=2)
    t1 = NOW - timedelta(minutes=10)
    history = [_make_snap(t0), _make_snap(t1)]

    # Non-dict snap returned untouched.
    mapping_snap: Any = MappingProxyType({"accounts": []})
    assert apply_frozen_measurements(mapping_snap, now=NOW, history=history) is mapping_snap

    # Invalid min_frozen_seconds leaves snap untouched.
    for bad_min in (0, -10, float("nan"), float("inf"), True, False, 10**400):
        snap = _make_snap(t1)
        bm: Any = bad_min
        out = apply_frozen_measurements(
            snap,
            now=NOW,
            history=history,
            min_frozen_seconds=bm,
            activity={("antigravity", "claude_gpt")},
        )
        assert out is snap
        assert snap["accounts"][0].get("measurement_frozen") is not True

    # Invalid now leaves snap untouched.
    snap_bad_now = _make_snap(t1)
    bad_now: Any = "2026-10-18"
    apply_frozen_measurements(
        snap_bad_now,
        now=bad_now,
        history=history,
        activity={("antigravity", "claude_gpt")},
    )
    assert snap_bad_now["accounts"][0].get("measurement_frozen") is not True

    # Invalid activity does not crash or mark frozen (and does not scan disk).
    for bad_activity in (
        "antigravity",
        {("antigravity", 123), ("antigravity",), ("antigravity", None, "extra")},
        123,
    ):
        snap = _make_snap(t1)
        bad_activity_arg: Any = bad_activity
        apply_frozen_measurements(snap, now=NOW, history=history, activity=bad_activity_arg)
        assert snap["accounts"][0].get("measurement_frozen") is not True

    # End-to-end frozen marking with naive now, MappingProxyType sibling, and unhashable quota_scope.
    snap_e2e: dict[str, Any] = {
        "collected_at": t1.isoformat(),
        "accounts": [
            MappingProxyType({"provider": "antigravity", "windows": (MappingProxyType(_make_window()),)}),
            {
                "provider": "antigravity",
                "usable_now": True,
                "windows": [_make_window(quota_scope=["unhashable"])],
            },
        ],
    }
    ret = apply_frozen_measurements(
        snap_e2e,
        now=NOW.replace(tzinfo=None),
        history=history,
        min_frozen_seconds=DEFAULT_MIN_FROZEN_SECONDS,
        activity={("antigravity", "claude_gpt")},
    )
    assert ret is snap_e2e
    mutable_account = snap_e2e["accounts"][1]
    assert mutable_account["usable_now"] is False
    assert mutable_account["measurement_frozen"] is True
    win = mutable_account["windows"][0]
    assert win["measurement_frozen"] is True
    assert win["fresh"] is False
    assert win["stale"] is True
    assert win["frozen_span_seconds"] == int((t1 - t0).total_seconds())
    assert "unchanged for" in win["frozen_note"]

    # model_sublimit window marked frozen does not flip account usable_now false.
    sublimit_snap = _make_snap(t1, windows=[_make_window(quota_scope="model_sublimit")])
    apply_frozen_measurements(
        sublimit_snap,
        now=NOW,
        history=history,
        activity={("antigravity", "claude_gpt")},
    )
    assert sublimit_snap["accounts"][0]["windows"][0]["measurement_frozen"] is True
    assert sublimit_snap["accounts"][0]["usable_now"] is True
