"""Security and robustness tests for aiuse.quota_refusals."""

from __future__ import annotations

import json
import os
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import pytest

from aiuse import quota_refusals
from aiuse.quota_refusals import (
    _agent_of,
    _as_utc,
    _clean_text,
    _extract_refusal,
    _read_bounded_text,
    nominal_pool_family_for_acp_model,
    persist_acp_quota_refusals,
    pool_family_for_acp_model,
    scan_acp_quota_refusals,
    scan_pi_quota_refusals,
    scan_transport_burst_lockouts,
)

UTC = timezone.utc
NOW = datetime(2026, 12, 20, 12, 0, 0, tzinfo=UTC)


class _TrackingScandir:
    """Fake os.scandir context manager that records enter/exit balance."""

    def __init__(self, entries: list[Any], *, raise_on_iter: OSError | None = None) -> None:
        self._entries = entries
        self._raise_on_iter = raise_on_iter
        self.entered = False
        self.exited = False

    def __enter__(self) -> _TrackingScandir:
        self.entered = True
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self.exited = True

    def __iter__(self) -> Any:
        for entry in self._entries:
            yield entry
        if self._raise_on_iter is not None:
            raise self._raise_on_iter


def test_bounded_tail_read_catches_recent_refusal_in_oversized_acp_log(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(quota_refusals, "_MAX_LOG_BYTES", 320)
    log_dir = tmp_path / "acp-run"
    log_dir.mkdir()
    future = (NOW + timedelta(days=3)).strftime("%Y-%m-%dT%H:%M:%SZ")
    tail = f"Individual quota reached. quotaResetTimeStamp:{future} model:claude-opus-5-5-high reason:QUOTA_EXHAUSTED\n"
    log_path = log_dir / "20261220-110000-agy-7.jsonl"
    # Padding well above the cap plus a multi-byte UTF-8 character across the seek boundary.
    padding = ("x" * 1024) + "\u2603" * 20
    log_path.write_text(padding + "\n" + tail, encoding="utf-8")
    os.utime(log_path, (NOW.timestamp(), NOW.timestamp()))

    refusals = scan_acp_quota_refusals(log_dir=log_dir, now=NOW)
    assert len(refusals) == 1
    assert refusals[0]["provider"] == "antigravity"
    assert refusals[0]["pool_family"] == "claude_gpt"
    assert refusals[0]["resets_at"] == future.replace("Z", "+00:00")


def test_bounded_tail_read_catches_recent_refusal_in_oversized_pi_log(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(quota_refusals, "_MAX_LOG_BYTES", 400)
    sess = tmp_path / "proj" / "session.jsonl"
    sess.parent.mkdir(parents=True)
    future = (NOW + timedelta(days=3)).strftime("%Y-%m-%dT%H:%M:%SZ")
    tail_line = json.dumps(
        {
            "type": "message",
            "message": {
                "role": "assistant",
                "provider": "zai",
                "model": "glm-5.3-flash",
                "errorMessage": f"429 QUOTA_EXHAUSTED quotaResetTimeStamp:{future}",
            },
        }
    )
    sess.write_text(("z" * 1024) + "\n" + tail_line + "\n", encoding="utf-8")
    os.utime(sess, (NOW.timestamp(), NOW.timestamp()))

    hits = scan_pi_quota_refusals(sessions_dir=tmp_path, now=NOW)
    assert len(hits) == 1
    assert hits[0]["provider"] == "zai"
    assert hits[0]["resets_at"] == NOW + timedelta(days=3)


def test_read_bounded_text_respects_limit_and_refuses_invalid_inputs(tmp_path: Path) -> None:
    sample = tmp_path / "sample.log"
    sample.write_text("HEADER-" + ("a" * 50) + "-TAIL", encoding="utf-8")
    tail = _read_bounded_text(sample, max_bytes=10)
    assert tail is not None
    assert tail.endswith("-TAIL")
    assert len(tail.encode("utf-8")) <= 10
    assert _read_bounded_text(sample, max_bytes=0) is None
    assert _read_bounded_text(tmp_path / "bad\x00name.log") is None
    assert _read_bounded_text(tmp_path) is None


@pytest.mark.skipif(not hasattr(os, "mkfifo"), reason="POSIX mkfifo required")
def test_fifo_and_non_regular_files_refused_without_hanging(tmp_path: Path) -> None:
    log_dir = tmp_path / "logs"
    log_dir.mkdir()
    fifo_path = log_dir / "20261220-110000-agy-9.jsonl"
    os.mkfifo(fifo_path)
    os.utime(fifo_path, (NOW.timestamp(), NOW.timestamp()))

    assert _read_bounded_text(fifo_path) is None
    assert scan_acp_quota_refusals(log_dir=log_dir, now=NOW) == []
    assert scan_pi_quota_refusals(sessions_dir=log_dir, now=NOW) == []


def test_invalid_log_dirs_return_empty(monkeypatch: pytest.MonkeyPatch) -> None:
    bad_dirs: list[Any] = [
        b"/bytes/not/allowed",
        "/some/path\x00with/nul",
        Path("/some/path\x00with/nul"),
        12345,
        object(),
    ]
    for bad in bad_dirs:
        assert scan_acp_quota_refusals(log_dir=bad, now=NOW) == []
        assert scan_pi_quota_refusals(sessions_dir=bad, now=NOW) == []
        assert scan_transport_burst_lockouts(agy_log_dir=bad, now=NOW) == {}

    monkeypatch.setattr(os.path, "expanduser", lambda p: p)
    for unexpanded in ("~", "~/logs", "~" + os.sep + "logs"):
        assert scan_acp_quota_refusals(log_dir=unexpanded, now=NOW) == []
        assert scan_pi_quota_refusals(sessions_dir=unexpanded, now=NOW) == []
        assert scan_transport_burst_lockouts(agy_log_dir=unexpanded, now=NOW) == {}

    def _boom() -> Path:
        raise RuntimeError("no home directory")

    monkeypatch.setattr(quota_refusals, "default_acp_log_dir", _boom)
    assert scan_acp_quota_refusals(log_dir=None, now=NOW) == []
    assert scan_acp_quota_refusals(log_dir="   ", now=NOW) == []


def test_naive_now_huge_lookback_and_invalid_temporal_inputs(tmp_path: Path) -> None:
    log_dir = tmp_path / "acp-run"
    log_dir.mkdir()
    future = (NOW + timedelta(days=3)).strftime("%Y-%m-%dT%H:%M:%SZ")
    log = log_dir / "20261220-110000-agy-1.jsonl"
    log.write_text(
        f"Individual quota reached. quotaResetTimeStamp:{future} model:claude-opus-5-5-high reason:QUOTA_EXHAUSTED\n",
        encoding="utf-8",
    )
    os.utime(log, (NOW.timestamp(), NOW.timestamp()))

    naive_now = NOW.replace(tzinfo=None)
    refusals = scan_acp_quota_refusals(log_dir=log_dir, now=naive_now)
    assert len(refusals) == 1
    assert refusals[0]["created_at"].endswith("+00:00")

    bad_lookback: Any = "6h"
    bad_now: Any = "not-a-datetime"
    assert scan_acp_quota_refusals(log_dir=log_dir, lookback=timedelta.max, now=NOW) == []
    assert scan_acp_quota_refusals(log_dir=log_dir, lookback=timedelta(0), now=NOW) == []
    assert scan_acp_quota_refusals(log_dir=log_dir, lookback=timedelta(seconds=-5), now=NOW) == []
    assert scan_acp_quota_refusals(log_dir=log_dir, lookback=bad_lookback, now=NOW) == []
    assert scan_acp_quota_refusals(log_dir=log_dir, now=bad_now) == []

    assert scan_pi_quota_refusals(sessions_dir=log_dir, lookback=timedelta.max, now=NOW) == []
    assert scan_pi_quota_refusals(sessions_dir=log_dir, lookback=bad_lookback, now=NOW) == []
    assert scan_pi_quota_refusals(sessions_dir=log_dir, now=bad_now) == []

    assert scan_transport_burst_lockouts(agy_log_dir=log_dir, lookback=timedelta.max, now=NOW) == {}
    assert scan_transport_burst_lockouts(agy_log_dir=log_dir, lookback=bad_lookback, now=NOW) == {}
    assert scan_transport_burst_lockouts(agy_log_dir=log_dir, now=bad_now) == {}

    assert persist_acp_quota_refusals(now=bad_now) == []

    bad_tz_dt = datetime(1, 1, 1, 0, 0, tzinfo=timezone(timedelta(hours=5)))
    assert _as_utc(bad_tz_dt) is None
    assert _as_utc(bad_now) is None


def test_retry_after_bounds_and_overflow_guards() -> None:
    weekly_zero = _extract_refusal("user_weekly_rate_limited retry-after: 0", now=NOW, provider="copilot")
    assert weekly_zero is not None
    assert weekly_zero["resets_at"] == NOW + timedelta(days=7)

    session_neg = _extract_refusal("user_session_rate_limited retry-after: -10", now=NOW, provider="copilot")
    assert session_neg is not None
    assert session_neg["resets_at"] == NOW + timedelta(days=1)

    huge = _extract_refusal("user_weekly_rate_limited retry-after: 999999999999", now=NOW, provider="copilot")
    assert huge is not None
    assert huge["resets_at"] == NOW + timedelta(days=7)

    valid = _extract_refusal("user_session_rate_limited retry-after: 1800", now=NOW, provider="copilot")
    assert valid is not None
    assert valid["resets_at"] == NOW + timedelta(seconds=1800)

    near_max = datetime(9999, 12, 31, 23, 0, 0, tzinfo=UTC)
    assert _extract_refusal("user_weekly_rate_limited retry-after: 7200", now=near_max, provider="copilot") is None


def test_naive_parse_dt_normalized_without_type_error(monkeypatch: pytest.MonkeyPatch) -> None:
    future_naive = (NOW + timedelta(days=3)).replace(tzinfo=None)
    monkeypatch.setattr(quota_refusals, "parse_dt", lambda _val: future_naive)

    future_str = (NOW + timedelta(days=3)).strftime("%Y-%m-%dT%H:%M:%SZ")
    agy_hit = _extract_refusal(
        f"Individual quota reached. quotaResetTimeStamp:{future_str} model:claude-opus-5-5-high reason:QUOTA_EXHAUSTED",
        now=NOW,
        provider="antigravity",
    )
    assert agy_hit is not None
    assert agy_hit["resets_at"] == NOW + timedelta(days=3)
    assert agy_hit["resets_at"].utcoffset() == timedelta(0)

    copilot_hit = _extract_refusal(
        f"user_weekly_rate_limited {future_str}",
        now=NOW.replace(tzinfo=None),
        provider="copilot",
    )
    assert copilot_hit is not None
    assert copilot_hit["resets_at"] == NOW + timedelta(days=3)
    assert copilot_hit["resets_at"].utcoffset() == timedelta(0)


def test_control_chars_ansi_and_newlines_sanitized(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    assert _clean_text("a\x1b[31m\n\r\t\x00\x7fb") == "a [31m b"
    assert _clean_text(None) == ""

    future = (NOW + timedelta(days=3)).strftime("%Y-%m-%dT%H:%M:%SZ")
    noisy = f"Individual quota reached\x1b[31m\n\r\x00\x7f quotaResetTimeStamp:{future} reason:QUOTA_EXHAUSTED"
    extracted = _extract_refusal(noisy, now=NOW, provider="antigravity")
    assert extracted is not None
    for ch in ("\x1b", "\n", "\r", "\x00", "\x7f"):
        assert ch not in extracted["snippet"]

    log_dir = tmp_path / "acp-run"
    log_dir.mkdir()
    monkeypatch.setitem(quota_refusals.ACP_AGENT_PROVIDERS, "agy\x1b\r\x7f", "antigravity")
    ctrl_name = "20261220-110000-agy\x1b\r\x7f-3.stderr"
    log = log_dir / ctrl_name
    log.write_text(noisy, encoding="utf-8")
    os.utime(log, (NOW.timestamp(), NOW.timestamp()))
    acp_hits = scan_acp_quota_refusals(log_dir=log_dir, now=NOW)
    assert len(acp_hits) == 1
    for ch in ("\x1b", "\n", "\r", "\x00", "\x7f"):
        assert ch not in acp_hits[0]["reason"]

    sess_dir = tmp_path / "pi"
    sess_dir.mkdir()
    sess = sess_dir / "session.jsonl"
    sess.write_text(
        json.dumps(
            {
                "type": "message",
                "message": {
                    "role": "assistant",
                    "provider": "antigravity",
                    "model": "claude-opus\x1b[31m\n5",
                    "errorMessage": f"QUOTA_EXHAUSTED quotaResetTimeStamp:{future}",
                },
            }
        )
        + "\n",
        encoding="utf-8",
    )
    os.utime(sess, (NOW.timestamp(), NOW.timestamp()))
    pi_hits = scan_pi_quota_refusals(sessions_dir=sess_dir, now=NOW)
    assert len(pi_hits) == 1
    for ch in ("\x1b", "\n", "\r", "\x00", "\x7f"):
        assert ch not in pi_hits[0]["reason"]
        assert ch not in pi_hits[0]["model"]


def test_non_str_inputs_guarded_cleanly() -> None:
    bad_values: tuple[Any, ...] = (None, 123, b"antigravity", ["gemini-4-argon"], {})
    for bad in bad_values:
        assert _agent_of(bad) is None
        assert nominal_pool_family_for_acp_model(bad, "claude-opus-5") is None
        assert nominal_pool_family_for_acp_model("antigravity", bad) is None
        assert pool_family_for_acp_model(bad, "claude-opus-5") is None
        assert pool_family_for_acp_model("antigravity", bad) is None
        assert _extract_refusal(bad, now=NOW, provider=bad) is None

    bad_now: Any = "2026-12-20"
    assert _extract_refusal("QUOTA_EXHAUSTED", now=bad_now) is None


def test_scandir_context_manager_closed_cleanly(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    log_dir = tmp_path / "logs"
    log_dir.mkdir()
    trackers: list[_TrackingScandir] = []

    def _fake_scandir(_path: Any) -> _TrackingScandir:
        ctx = _TrackingScandir([], raise_on_iter=OSError("boom"))
        trackers.append(ctx)
        return ctx

    monkeypatch.setattr(os, "scandir", _fake_scandir)
    assert scan_acp_quota_refusals(log_dir=log_dir, now=NOW) == []
    assert scan_pi_quota_refusals(sessions_dir=log_dir, now=NOW) == []
    assert len(trackers) == 2
    assert all(t.entered and t.exited for t in trackers)
