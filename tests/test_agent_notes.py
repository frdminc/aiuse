"""Unit tests for aiuse.agent_notes guards, atomic writes, and CLI handling."""

from __future__ import annotations

import json
import os
import stat
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import pytest

from aiuse import agent_notes, paseo_refusals, quota_refusals


def _write_json(path: Path, payload: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload), encoding="utf-8")


# ── parse_resets_in ──────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("4h53m", timedelta(hours=4, minutes=53)),
        ("90m", timedelta(minutes=90)),
        ("2h", timedelta(hours=2)),
        ("1d2h", timedelta(days=1, hours=2)),
        ("30s", timedelta(seconds=30)),
        ("1.5h", timedelta(hours=1, minutes=30)),
        (" 4H53M ", timedelta(hours=4, minutes=53)),
    ],
)
def test_parse_resets_in_valid(text: str, expected: timedelta) -> None:
    assert agent_notes.parse_resets_in(text) == expected


@pytest.mark.parametrize(
    "text",
    [
        "",
        "   ",
        "0s",
        "0m",
        "0h0m",
        "0.0d",
        "999999999999d",
        "1" + "0" * 400 + "d",
        "soon",
        "1h bad",
        "5",
    ],
)
def test_parse_resets_in_rejects_invalid_and_overflow(text: str) -> None:
    with pytest.raises(ValueError):
        agent_notes.parse_resets_in(text)


# ── write_note ───────────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    "bad_value",
    [
        "../evil",
        "a/b",
        "a\\b",
        ".hidden",
        "foo..bar",
        "bad\x00name",
        "bad\nname",
        "bad\x1fname",
        "bad\x7fname",
        "",
        "   ",
    ],
)
def test_write_note_rejects_invalid_provider_and_family(bad_value: str) -> None:
    with pytest.raises(ValueError):
        agent_notes.write_note(
            provider=bad_value,
            pool_family=None,
            resets_at=None,
            reason="429",
        )
    with pytest.raises(ValueError):
        agent_notes.write_note(
            provider="codex",
            pool_family=bad_value,
            resets_at=None,
            reason="429",
        )
    assert not agent_notes.notes_dir().exists()


def test_write_note_rejects_non_string_slug_parts() -> None:
    bad: Any = 123
    with pytest.raises(ValueError):
        agent_notes.write_note(provider=bad, pool_family=None, resets_at=None, reason="429")
    with pytest.raises(ValueError):
        agent_notes.write_note(provider="codex", pool_family=bad, resets_at=None, reason="429")


def test_write_note_rejects_path_escape(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    notes_root = tmp_path / "agent-notes"
    monkeypatch.setattr(agent_notes, "notes_dir", lambda: notes_root)
    real_resolve = Path.resolve

    def fake_resolve(self: Path, strict: bool = False) -> Path:
        if self.name == "codex.json":
            return tmp_path / "outside" / "codex.json"
        return real_resolve(self, strict=strict)

    monkeypatch.setattr(Path, "resolve", fake_resolve)
    with pytest.raises(ValueError, match="escapes"):
        agent_notes.write_note(provider="codex", pool_family=None, resets_at=None, reason="429")


def test_write_note_atomic_mode_and_ascii_json() -> None:
    resets = datetime(2026, 12, 21, 12, 0, tzinfo=timezone.utc)
    path = agent_notes.write_note(
        provider="codex",
        pool_family="main",
        resets_at=resets,
        reason="quota hit \u2014 retry later",
    )
    assert path == agent_notes.notes_dir() / "codex-main.json"
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert stat.S_IMODE(path.parent.stat().st_mode) == 0o700
    raw = path.read_text(encoding="ascii")
    assert "\\u2014" in raw
    data = json.loads(raw)
    assert data["provider"] == "codex"
    assert data["pool_family"] == "main"
    assert data["source"] == "agent-reported"
    assert list(path.parent.glob(".*.tmp")) == []


def test_write_note_cleans_up_on_fchmod_failure(monkeypatch: pytest.MonkeyPatch) -> None:
    closed_fds: list[int] = []
    real_close = os.close

    def track_close(fd: int) -> None:
        closed_fds.append(fd)
        real_close(fd)

    def fail_fchmod(fd: int, mode: int) -> None:
        raise OSError("fchmod failed")

    monkeypatch.setattr(os, "fchmod", fail_fchmod)
    monkeypatch.setattr(os, "close", track_close)

    with pytest.raises(OSError, match="fchmod failed"):
        agent_notes.write_note(provider="codex", pool_family=None, resets_at=None, reason="429")

    assert len(closed_fds) == 1
    assert list(agent_notes.notes_dir().glob(".*.tmp")) == []
    assert not (agent_notes.notes_dir() / "codex.json").exists()


def test_write_note_cleans_up_on_fdopen_failure(monkeypatch: pytest.MonkeyPatch) -> None:
    closed_fds: list[int] = []
    real_close = os.close

    def track_close(fd: int) -> None:
        closed_fds.append(fd)
        real_close(fd)

    def fail_fdopen(*args: Any, **kwargs: Any) -> Any:
        raise OSError("fdopen failed")

    monkeypatch.setattr(os, "close", track_close)
    monkeypatch.setattr(os, "fdopen", fail_fdopen)

    with pytest.raises(OSError, match="fdopen failed"):
        agent_notes.write_note(provider="codex", pool_family=None, resets_at=None, reason="429")

    assert len(closed_fds) == 1
    assert list(agent_notes.notes_dir().glob(".*.tmp")) == []
    assert not (agent_notes.notes_dir() / "codex.json").exists()


def test_write_note_cleans_up_on_replace_failure(monkeypatch: pytest.MonkeyPatch) -> None:
    closed_fds: list[int] = []
    real_close = os.close

    def track_close(fd: int) -> None:
        closed_fds.append(fd)
        real_close(fd)

    def fail_replace(src: Any, dst: Any) -> None:
        raise OSError("replace failed")

    monkeypatch.setattr(os, "close", track_close)
    monkeypatch.setattr(os, "replace", fail_replace)

    with pytest.raises(OSError, match="replace failed"):
        agent_notes.write_note(provider="codex", pool_family=None, resets_at=None, reason="429")

    assert closed_fds == []
    assert list(agent_notes.notes_dir().glob(".*.tmp")) == []
    assert not (agent_notes.notes_dir() / "codex.json").exists()


@pytest.mark.parametrize("exc_cls", [OverflowError, OSError])
def test_write_note_astimezone_fallback(exc_cls: type[Exception]) -> None:
    class _FailingDateTime(datetime):
        def astimezone(self, tz: Any = None) -> _FailingDateTime:
            raise exc_cls("tz conversion failed")

    resets = _FailingDateTime(2026, 12, 21, 12, 0, tzinfo=timezone.utc)
    path = agent_notes.write_note(provider="codex", pool_family=None, resets_at=resets, reason="429")
    data = json.loads(path.read_text(encoding="utf-8"))
    assert data["resets_at"] == resets.isoformat()


# ── load_active_notes ────────────────────────────────────────────────────────


def test_load_active_notes_skips_corrupt_non_dict_and_recursion_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ndir = agent_notes.notes_dir()
    ndir.mkdir(parents=True, exist_ok=True)
    now = datetime(2026, 12, 20, 12, 0, tzinfo=timezone.utc)
    future = (now + timedelta(hours=2)).isoformat()

    (ndir / "nonutf8.json").write_bytes(b"\xff\xfe\x80\x81")
    (ndir / "broken.json").write_text("{not json", encoding="utf-8")
    _write_json(ndir / "array.json", [{"provider": "codex", "resets_at": future}])
    _write_json(ndir / "scalar.json", 42)
    _write_json(ndir / "deep.json", {"provider": "deep", "resets_at": future})
    _write_json(ndir / "valid.json", {"provider": "codex", "resets_at": future, "source": "agent-reported"})

    real_loads = json.loads

    def flaky_loads(text: str, *args: Any, **kwargs: Any) -> Any:
        if '"deep"' in text:
            raise RecursionError("too deep")
        return real_loads(text, *args, **kwargs)

    monkeypatch.setattr(json, "loads", flaky_loads)

    notes = agent_notes.load_active_notes(now=now, discover_acp=False)
    assert [n["provider"] for n in notes] == ["codex"]


def test_load_active_notes_handles_unreadable_directory(monkeypatch: pytest.MonkeyPatch) -> None:
    ndir = agent_notes.notes_dir()
    ndir.mkdir(parents=True, exist_ok=True)

    def fail_iterdir(self: Path) -> Any:
        raise OSError("permission denied")

    monkeypatch.setattr(Path, "iterdir", fail_iterdir)
    assert agent_notes.load_active_notes(discover_acp=False) == []


def test_load_active_notes_normalizes_naive_and_aware_datetimes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ndir = agent_notes.notes_dir()
    ndir.mkdir(parents=True, exist_ok=True)
    aware_now = datetime(2026, 12, 20, 12, 0, tzinfo=timezone.utc)
    naive_now = datetime(2026, 12, 20, 12, 0)

    _write_json(
        ndir / "future.json",
        {"provider": "codex", "resets_at": (aware_now + timedelta(hours=1)).isoformat()},
    )
    _write_json(
        ndir / "past.json",
        {"provider": "claude", "resets_at": (aware_now - timedelta(hours=1)).isoformat()},
    )

    # Aware resets vs naive now.
    notes = agent_notes.load_active_notes(now=naive_now, prune=False, discover_acp=False)
    assert [n["provider"] for n in notes] == ["codex"]

    # Naive resets vs aware now.
    def fake_parse_dt(value: str | None) -> datetime | None:
        if not value:
            return None
        return datetime.fromisoformat(value).replace(tzinfo=None)

    monkeypatch.setattr(agent_notes, "parse_dt", fake_parse_dt)
    notes = agent_notes.load_active_notes(now=aware_now, prune=True, discover_acp=False)
    assert [n["provider"] for n in notes] == ["codex"]
    assert not (ndir / "past.json").exists()
    assert (ndir / "future.json").exists()


def test_load_active_notes_skips_malformed_and_retains_unwritable_refusal(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    now = datetime(2026, 12, 20, 12, 0, tzinfo=timezone.utc)
    future = (now + timedelta(hours=5)).isoformat()
    refusals: list[Any] = [
        "not-a-dict",
        {"resets_at": future},
        {"provider": 123, "resets_at": future},
        {"provider": "   ", "resets_at": future},
        {"provider": "../escape", "resets_at": future},
        {"provider": "unwritable", "resets_at": future, "reason": "429"},
        {"provider": "good", "resets_at": future, "reason": "quota exhausted"},
    ]
    monkeypatch.setattr(quota_refusals, "scan_acp_quota_refusals", lambda now=None: refusals)
    monkeypatch.setattr(paseo_refusals, "scan_paseo_quota_refusals", lambda now=None: [])

    real_write_note = agent_notes.write_note

    def flaky_write_note(**kwargs: Any) -> Path:
        if kwargs.get("provider") == "unwritable":
            raise OSError("disk full")
        return real_write_note(**kwargs)

    monkeypatch.setattr(agent_notes, "write_note", flaky_write_note)

    notes = agent_notes.load_active_notes(now=now, discover_acp=True)
    assert [n["provider"] for n in notes] == ["unwritable", "good"]
    assert not (agent_notes.notes_dir() / "unwritable.json").exists()
    assert (agent_notes.notes_dir() / "good.json").is_file()


def test_load_active_notes_prunes_expired_and_gone_evidence(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ndir = agent_notes.notes_dir()
    ndir.mkdir(parents=True, exist_ok=True)
    now = datetime(2026, 12, 20, 12, 0, tzinfo=timezone.utc)

    _write_json(ndir / "expired.json", {"provider": "expired", "resets_at": (now - timedelta(minutes=1)).isoformat()})
    _write_json(
        ndir / "stale-evidence.json",
        {
            "provider": "stale",
            "resets_at": (now + timedelta(hours=3)).isoformat(),
            "evidence": "/some/evidence.json",
        },
    )
    _write_json(
        ndir / "active.json",
        {"provider": "active", "resets_at": (now + timedelta(hours=3)).isoformat()},
    )
    _write_json(
        ndir / "blocked.json",
        {"provider": "blocked", "resets_at": None, "state": "blocked"},
    )

    monkeypatch.setattr(
        paseo_refusals,
        "paseo_note_evidence_gone",
        lambda evidence: evidence == "/some/evidence.json",
    )

    kept = agent_notes.load_active_notes(now=now, prune=False, discover_acp=False)
    assert {n["provider"] for n in kept} == {"stale", "active", "blocked"}
    assert (ndir / "expired.json").exists()
    assert (ndir / "stale-evidence.json").exists()

    pruned = agent_notes.load_active_notes(now=now, prune=True, discover_acp=False)
    assert {n["provider"] for n in pruned} == {"active", "blocked"}
    assert not (ndir / "expired.json").exists()
    assert not (ndir / "stale-evidence.json").exists()
    assert (ndir / "active.json").exists()
    assert (ndir / "blocked.json").exists()


# ── run_note_exhausted ───────────────────────────────────────────────────────


def test_run_note_exhausted_returns_1_on_invalid_provider(
    capsys: pytest.CaptureFixture[str],
) -> None:
    rc = agent_notes.run_note_exhausted(["../evil", "--resets-in", "1h"])
    assert rc == 1
    assert "error:" in capsys.readouterr().err


def test_run_note_exhausted_returns_1_on_overflow_delta(
    capsys: pytest.CaptureFixture[str],
) -> None:
    rc = agent_notes.run_note_exhausted(["codex", "--resets-in", "9999999d"])
    assert rc == 1
    assert "error:" in capsys.readouterr().err


def test_run_note_exhausted_returns_1_on_write_oserror(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    def fail_write_note(**kwargs: Any) -> Path:
        raise OSError("read-only filesystem")

    monkeypatch.setattr(agent_notes, "write_note", fail_write_note)
    rc = agent_notes.run_note_exhausted(["codex", "--resets-in", "1h"])
    assert rc == 1
    assert "read-only filesystem" in capsys.readouterr().err
