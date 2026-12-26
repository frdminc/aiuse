"""Issue #33: the agy CLI burst lockout is visible without probing agy."""

from __future__ import annotations

import math
import os
from datetime import datetime, timedelta, timezone

from aiuse import client_limits
from aiuse.analysis.selfdescribe import available_pools, enrich_snapshot, summary_line
from aiuse.collectors.runner import _apply_client_limit_notes
from aiuse.models import AccountUsage

NOW = datetime(2026, 10, 6, 10, 40, tzinfo=timezone.utc)


def _glog_stamp(at: datetime) -> str:
    local = at.astimezone()
    return local.strftime("%m%d %H:%M:%S.%f")


def _write_log(directory, name: str, lines: list[str], *, mtime: datetime = NOW) -> None:
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / name
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    os.utime(path, (mtime.timestamp(), mtime.timestamp()))


def _failed(at: datetime, attempt: int) -> str:
    return (
        f"I{_glog_stamp(at)}    2773 run.go:395] Run: attempt {attempt} failed "
        "(RESOURCE_EXHAUSTED (code 429): Resource has been exhausted (e.g. check quota).), retrying in 4s"
    )


def _name(at: datetime) -> str:
    return "cli-" + at.astimezone().strftime("%Y%m%d_%H%M%S") + ".log"


def test_recent_429_attempts_mark_the_cli_limited(tmp_path):
    started = NOW - timedelta(minutes=10)
    _write_log(
        tmp_path,
        _name(started),
        [
            f"I{_glog_stamp(started)}       1 printmode.go:202] Print mode: starting (promptLength=6)",
            _failed(started + timedelta(seconds=4), 1),
            _failed(started + timedelta(seconds=9), 2),
        ],
    )
    limit = client_limits.scan_agy_cli_lockout(now=NOW, log_dir=tmp_path)
    assert limit is not None
    assert (limit["client"], limit["state"], limit["source"]) == ("cli", "limited", "agy-cli-log")
    assert limit["failed_attempts"] == 2 and limit["runs"] == 1
    assert limit["error"] == "RESOURCE_EXHAUSTED (code 429)"
    assert limit["last_limited_at"] == (started + timedelta(seconds=9)).isoformat()
    assert "last 9m ago" in limit["message"]
    assert "clients share subscription quota" in limit["message"]
    assert "configured native provider only after fresh quota and client-availability checks" in limit["message"]
    assert "acp-run" not in limit["message"]


def test_old_429s_and_usage_only_logs_are_ignored(tmp_path):
    old = NOW - timedelta(hours=3)
    _write_log(tmp_path, _name(old), [_failed(old, 1)], mtime=old)
    # A file touched recently but whose 429 lines are older than the lookback.
    _write_log(tmp_path, "cli-recent-touch.log", [_failed(old, 2)])
    _write_log(
        tmp_path,
        _name(NOW - timedelta(minutes=2)),
        [f"I{_glog_stamp(NOW)}       1 printmode.go:325] Print mode: running slash command /usage"],
    )
    assert client_limits.scan_agy_cli_lockout(now=NOW, log_dir=tmp_path) is None


def test_missing_log_dir_or_zero_lookback_is_quiet(tmp_path):
    assert client_limits.scan_agy_cli_lockout(now=NOW, log_dir=tmp_path / "nope") is None
    _write_log(tmp_path, _name(NOW), [_failed(NOW - timedelta(minutes=1), 1)])
    assert client_limits.scan_agy_cli_lockout(lookback=timedelta(0), now=NOW, log_dir=tmp_path) is None
    assert client_limits.load_client_limits({"analysis": {"agy_cli_lockout_minutes": 0}}) == {}


def test_lookback_minutes_reads_config():
    assert client_limits.lookback_minutes({}) == 60
    assert client_limits.lookback_minutes({"analysis": {"agy_cli_lockout_minutes": 15}}) == 15
    assert client_limits.lookback_minutes({"analysis": {"agy_cli_lockout_minutes": "x"}}) == 60


LIMIT = {
    "client": "cli",
    "cli_binary": "agy",
    "state": "limited",
    "source": "agy-cli-log",
    "last_limited_at": "2026-10-06T10:31:01+00:00",
    "failed_attempts": 8,
    "message": "agy CLI got RESOURCE_EXHAUSTED (429) ...",
}


def _agy_snapshot() -> dict:
    return {
        "collected_at": NOW.isoformat(),
        "accounts": [
            {
                "provider": "antigravity",
                "cli_binary": "agy",
                "client_limits": [{"stale": True}],
                "windows": [
                    {"label": "Gemini 5-hour", "used_percent": 1.0, "remaining_percent": 99.0},
                    {"label": "Claude/GPT weekly", "used_percent": 51.0, "remaining_percent": 49.0},
                ],
            },
            {"provider": "codex", "windows": [{"label": "codex weekly", "used_percent": 10, "remaining_percent": 90}]},
        ],
    }


def test_enrichment_attaches_limits_but_keeps_the_pool_usable():
    snap = enrich_snapshot(_agy_snapshot(), client_limits={"antigravity": [LIMIT]})
    agy = snap["accounts"][0]
    assert agy["client_limits"] == [LIMIT]
    assert agy["usable_now"] is True  # client availability is checked separately from quota
    assert "client_limits" not in snap["accounts"][1]
    pools = [p for p in available_pools(snap) if p["provider"] == "antigravity"]
    assert pools and all(p["client_limits"] == [LIMIT] for p in pools)
    line = summary_line(pools[0])
    assert "[agy cli rate-limited: 429 x8" in line
    assert "native provider requires fresh quota and client checks]" in line
    assert "ACP may still work" not in line
    assert "client_limits" in snap["semantics"]


def test_read_time_scan_replaces_a_stale_cached_entry():
    snap = enrich_snapshot(_agy_snapshot(), client_limits={})
    assert "client_limits" not in snap["accounts"][0]
    # Without a scan result (old callers), whatever the cache held stays.
    assert enrich_snapshot(_agy_snapshot())["accounts"][0]["client_limits"] == [{"stale": True}]


def test_collection_adds_a_note_to_antigravity_rows(monkeypatch):
    monkeypatch.setattr(client_limits, "load_client_limits", lambda config=None: {"antigravity": [LIMIT]})
    agy = AccountUsage(source="codexbar", provider="antigravity")
    other = AccountUsage(source="codexbar", provider="codex")
    _apply_client_limit_notes([agy, other], {})
    _apply_client_limit_notes([agy, other], {})
    assert agy.notes == [LIMIT["message"]]
    assert other.notes == []


def test_lookback_minutes_guards_invalid_and_extreme_values():
    default = client_limits.DEFAULT_LOOKBACK_MINUTES
    for bad_config in (None, "bad", [], 42, {"analysis": "bad"}):
        assert client_limits.lookback_minutes(bad_config) == default
    for bad_value in (True, False, float("nan"), "nan", float("inf"), float("-inf"), "inf", "-inf", 10**400):
        assert client_limits.lookback_minutes({"analysis": {"agy_cli_lockout_minutes": bad_value}}) == default
    assert client_limits.lookback_minutes({"analysis": {"agy_cli_lockout_minutes": -5}}) == 0.0
    neg_zero = client_limits.lookback_minutes({"analysis": {"agy_cli_lockout_minutes": -0.0}})
    assert neg_zero == 0.0
    assert math.copysign(1.0, neg_zero) == 1.0
    max_minutes = client_limits._MAX_LOOKBACK_MINUTES
    assert client_limits.lookback_minutes({"analysis": {"agy_cli_lockout_minutes": max_minutes + 10}}) == max_minutes


def test_line_time_handles_year_9999_rollover_and_astimezone_overflow(monkeypatch):
    match = client_limits._LINE.match(
        "I0101 00:00:01.000000    1 run.go:1] Run: attempt 1 failed (RESOURCE_EXHAUSTED (code 429))"
    )
    assert match is not None
    assert client_limits._line_time(match, 9999, 12) is None

    class _OverflowDatetime(datetime):
        def astimezone(self, tz=None):
            raise OverflowError("year out of range")

    class _FakeDatetime:
        @staticmethod
        def strptime(date_string: str, fmt: str) -> _OverflowDatetime:
            dt = datetime.strptime(date_string, fmt)
            return _OverflowDatetime(dt.year, dt.month, dt.day, dt.hour, dt.minute, dt.second, dt.microsecond)

    monkeypatch.setattr(client_limits, "datetime", _FakeDatetime)
    assert client_limits._line_time(match, 2026, 1) is None


def test_scan_agy_cli_lockout_huge_lookback_and_naive_now(tmp_path):
    assert client_limits.scan_agy_cli_lockout(lookback=timedelta.max, now=NOW, log_dir=tmp_path) is None
    at = NOW - timedelta(minutes=5)
    _write_log(tmp_path, _name(at), [_failed(at, 1)])
    limit = client_limits.scan_agy_cli_lockout(now=NOW.replace(tzinfo=None), log_dir=tmp_path)
    assert limit is not None
    assert limit["last_limited_at"] == at.isoformat()


def test_scan_agy_cli_lockout_skips_vanished_entry_and_closes_scandir(tmp_path, monkeypatch):
    at = NOW - timedelta(minutes=5)
    good_name = _name(at)
    _write_log(tmp_path, good_name, [_failed(at, 1)])
    real_scandir = os.scandir
    with real_scandir(tmp_path) as it:
        real_entries = list(it)
    state = {"entered": False, "exited": False}

    class _VanishedIsFile:
        name = "cli-vanished-isfile.log"
        path = str(tmp_path / "cli-vanished-isfile.log")

        def is_file(self) -> bool:
            raise FileNotFoundError("vanished before is_file")

        def stat(self) -> os.stat_result:
            raise AssertionError("should not stat")

    class _VanishedStat:
        name = "cli-vanished-stat.log"
        path = str(tmp_path / "cli-vanished-stat.log")

        def is_file(self) -> bool:
            return True

        def stat(self) -> os.stat_result:
            raise FileNotFoundError("vanished before stat")

    class _FakeScandir:
        def __enter__(self):
            state["entered"] = True
            return iter([_VanishedIsFile(), _VanishedStat(), *real_entries])

        def __exit__(self, exc_type, exc, tb):
            state["exited"] = True
            return False

    monkeypatch.setattr(client_limits.os, "scandir", lambda _path: _FakeScandir())
    limit = client_limits.scan_agy_cli_lockout(now=NOW, log_dir=tmp_path)
    assert state == {"entered": True, "exited": True}
    assert limit is not None
    assert limit["runs"] == 1
    assert limit["failed_attempts"] == 1
    assert limit["evidence"] == str(tmp_path / good_name)


def test_scan_agy_cli_lockout_sanitizes_control_chars_in_error(tmp_path):
    at = NOW - timedelta(minutes=5)
    noisy_line = (
        f"I{_glog_stamp(at)}    2773 run.go:395] Run: attempt 1 failed "
        "(RESOURCE_EXHAUSTED\x1b[31m\t(code 429\x00\x7f): boom), retrying in 4s"
    )
    _write_log(tmp_path, _name(at), [noisy_line])
    limit = client_limits.scan_agy_cli_lockout(now=NOW, log_dir=tmp_path)
    assert limit is not None
    assert limit["error"] == "RESOURCE_EXHAUSTED [31m (code 429  )"
    assert all(ord(ch) >= 32 and ord(ch) != 127 for ch in limit["error"])
    assert client_limits._clean_error("\x00 err\t\x1b\x7f\n") == "err"
