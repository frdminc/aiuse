"""Tests for terminal attribute save/restore helpers."""

from __future__ import annotations

import pytest

from aiuse import tty
from aiuse.collectors import runner
from aiuse.tty import restore_stdin_tty, save_stdin_tty


class _Stream:
    def __init__(self, *, is_tty: bool, fd: int) -> None:
        self._is_tty = is_tty
        self._fd = fd

    def isatty(self) -> bool:
        return self._is_tty

    def fileno(self) -> int:
        return self._fd


def _streams(monkeypatch, *, stdin: bool, stdout: bool, stderr: bool) -> None:
    monkeypatch.setattr(tty.sys, "stdin", _Stream(is_tty=stdin, fd=0))
    monkeypatch.setattr(tty.sys, "stdout", _Stream(is_tty=stdout, fd=1))
    monkeypatch.setattr(tty.sys, "stderr", _Stream(is_tty=stderr, fd=2))


def test_save_restore_noop_when_not_tty(monkeypatch):
    _streams(monkeypatch, stdin=False, stdout=False, stderr=False)
    assert save_stdin_tty() is None
    restore_stdin_tty(None)  # must not raise


def test_restore_ignores_corrupt_saved(monkeypatch):
    # Passing an invalid snapshot must not raise.
    restore_stdin_tty(["not", "real", "termios"])
    restore_stdin_tty((999999, ["nope"]))


def test_save_uses_stdout_when_stdin_is_redirected(monkeypatch):
    """``aiuse </dev/null`` still has a terminal to protect on stdout."""
    import termios

    _streams(monkeypatch, stdin=False, stdout=True, stderr=True)
    monkeypatch.setattr(termios, "tcgetattr", lambda fd: ["attrs", fd])
    assert save_stdin_tty() == (1, ["attrs", 1])


def test_restore_targets_the_saved_fd(monkeypatch):
    import termios

    calls: list[tuple[int, int, object]] = []
    monkeypatch.setattr(termios, "tcgetattr", lambda fd: ["raw"])
    monkeypatch.setattr(termios, "tcsetattr", lambda fd, when, attrs: calls.append((fd, when, attrs)))
    monkeypatch.setattr(tty, "_owns_terminal", lambda fd: True)
    restore_stdin_tty((2, ["attrs"]))
    assert calls == [(2, termios.TCSADRAIN, ["attrs"])]


def test_restore_is_a_noop_when_nothing_changed(monkeypatch):
    """No tcsetattr at all in the common case (no SIGTTOU risk, no drain)."""
    import termios

    monkeypatch.setattr(termios, "tcgetattr", lambda fd: ["attrs"])
    monkeypatch.setattr(termios, "tcsetattr", lambda *_a: pytest.fail("tcsetattr on unchanged attrs"))
    monkeypatch.setattr(tty, "_owns_terminal", lambda fd: pytest.fail("checked pgrp on unchanged attrs"))
    restore_stdin_tty((2, ["attrs"]))


def test_restore_never_writes_from_a_background_job(monkeypatch):
    """``aiuse --version &`` with stderr on the tty: tcsetattr would SIGTTOU-stop us.

    Regression: 3.3.1's ``brew test`` hung for five minutes in state T.
    """
    import termios

    monkeypatch.setattr(termios, "tcgetattr", lambda fd: ["raw"])
    monkeypatch.setattr(termios, "tcsetattr", lambda *_a: pytest.fail("tcsetattr from a background process group"))
    monkeypatch.setattr(tty.os, "tcgetpgrp", lambda fd: 4242)
    monkeypatch.setattr(tty.os, "getpgrp", lambda: 1)
    restore_stdin_tty((2, ["attrs"]))


def test_owns_terminal_matches_foreground_pgrp(monkeypatch):
    monkeypatch.setattr(tty.os, "tcgetpgrp", lambda fd: 7)
    monkeypatch.setattr(tty.os, "getpgrp", lambda: 7)
    assert tty._owns_terminal(2)
    monkeypatch.setattr(tty.os, "tcgetpgrp", lambda fd: (_ for _ in ()).throw(OSError("not a tty")))
    assert not tty._owns_terminal(2)


def test_run_collectors_restores_the_terminal_before_returning(monkeypatch):
    """A child that leaves the terminal raw must not corrupt the report printed next."""
    events: list[str] = []
    monkeypatch.setattr(runner, "save_stdin_tty", lambda: events.append("save") or "token")
    monkeypatch.setattr(runner, "restore_stdin_tty", lambda saved: events.append(f"restore:{saved}"))

    def fake_inner(config, on_progress=None):
        events.append("collect")
        return "snapshot"

    monkeypatch.setattr(runner, "_run_collectors", fake_inner)
    assert runner.run_collectors({}) == "snapshot"
    assert events == ["save", "collect", "restore:token"]

    def failing_inner(config, on_progress=None):
        raise RuntimeError("boom")

    monkeypatch.setattr(runner, "_run_collectors", failing_inner)
    events.clear()
    try:
        runner.run_collectors({})
    except RuntimeError:
        pass
    assert events == ["save", "restore:token"]


class _BadFilenoStream:
    def __init__(self, result: object) -> None:
        self._result = result

    def isatty(self) -> bool:
        return True

    def fileno(self) -> object:
        if isinstance(self._result, BaseException):
            raise self._result
        return self._result


@pytest.mark.parametrize("bad_fileno", [True, -1, "1", OverflowError("too big"), RuntimeError("boom")])
def test_terminal_fd_skips_invalid_fileno_results(monkeypatch, bad_fileno):
    monkeypatch.setattr(tty.sys, "stdin", _BadFilenoStream(bad_fileno))
    monkeypatch.setattr(tty.sys, "stdout", _Stream(is_tty=True, fd=1))
    monkeypatch.setattr(tty.sys, "stderr", _Stream(is_tty=True, fd=2))
    assert tty._terminal_fd() == 1


@pytest.mark.parametrize("bad_fd", [True, False, -1, 10**20, None, "0"])
def test_owns_terminal_rejects_invalid_fds(monkeypatch, bad_fd):
    monkeypatch.setattr(tty.os, "tcgetpgrp", lambda fd: pytest.fail(f"tcgetpgrp called with {fd!r}"))
    assert not tty._owns_terminal(bad_fd)


@pytest.mark.parametrize("fg_pgrp", [0, -5])
def test_owns_terminal_rejects_non_positive_pgrp(monkeypatch, fg_pgrp):
    monkeypatch.setattr(tty.os, "tcgetpgrp", lambda fd: fg_pgrp)
    monkeypatch.setattr(tty.os, "getpgrp", lambda: fg_pgrp)
    assert not tty._owns_terminal(2)


@pytest.mark.parametrize(
    "bad_saved",
    [
        "01",
        b"01",
        {0: "a", 1: "b"},
        (True, ["attrs"]),
        (-1, ["attrs"]),
        (1.5, ["attrs"]),
        (10**30, ["attrs"]),
        (2, "not-a-list"),
        ("2", ["attrs"]),
    ],
)
def test_restore_rejects_malformed_saved_without_termios_calls(monkeypatch, bad_saved):
    import termios

    monkeypatch.setattr(termios, "tcgetattr", lambda *_a: pytest.fail("tcgetattr called on invalid saved token"))
    monkeypatch.setattr(termios, "tcsetattr", lambda *_a: pytest.fail("tcsetattr called on invalid saved token"))
    restore_stdin_tty(bad_saved)


@pytest.mark.parametrize("exc", [OverflowError("fd overflow"), TypeError("bad fd")])
def test_save_returns_none_on_tcgetattr_errors(monkeypatch, exc):
    import termios

    _streams(monkeypatch, stdin=True, stdout=False, stderr=False)

    def raise_exc(fd):
        raise exc

    monkeypatch.setattr(termios, "tcgetattr", raise_exc)
    assert save_stdin_tty() is None


def test_restore_handles_overflow_from_tcgetattr_and_tcsetattr(monkeypatch):
    import termios

    def raise_overflow(*_a):
        raise OverflowError("fd overflow")

    monkeypatch.setattr(termios, "tcgetattr", raise_overflow)
    monkeypatch.setattr(termios, "tcsetattr", lambda *_a: pytest.fail("tcsetattr should not run after tcgetattr error"))
    restore_stdin_tty((2, ["attrs"]))

    monkeypatch.setattr(termios, "tcgetattr", lambda fd: ["raw"])
    monkeypatch.setattr(tty, "_owns_terminal", lambda fd: True)
    monkeypatch.setattr(termios, "tcsetattr", raise_overflow)
    restore_stdin_tty((2, ["attrs"]))
