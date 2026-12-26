"""Source-checkout runs report ``X.Y.Z+git.<sha>[.dirty]``; installs stay ``X.Y.Z``."""

from __future__ import annotations

import os
import stat
import subprocess
from pathlib import Path
from typing import Any

import pytest

from aiuse import buildinfo


@pytest.fixture(autouse=True)
def _clear_cache() -> None:
    buildinfo._cache.clear()


def _checkout(tmp_path: Path, name: str = "aiuse") -> Path:
    (tmp_path / ".git").mkdir()
    (tmp_path / "pyproject.toml").write_text(f'[project]\nname = "{name}"\nversion = "1.0.0"\n', encoding="utf-8")
    pkg = tmp_path / "src" / "aiuse"
    pkg.mkdir(parents=True)
    (pkg / "__init__.py").write_text("", encoding="utf-8")
    return pkg / "__init__.py"


def _fake_git(monkeypatch: pytest.MonkeyPatch, sha: str = "7a32b46", status: str = "", rc: int = 0) -> list[list[str]]:
    calls: list[list[str]] = []

    def run(argv: list[str], **kw: object) -> subprocess.CompletedProcess[str]:
        calls.append(argv)
        assert kw.get("timeout") and "shell" not in kw
        out = sha + "\n" if "rev-parse" in argv else status
        return subprocess.CompletedProcess(argv, rc, out, "")

    monkeypatch.setattr(buildinfo.subprocess, "run", run)
    return calls


def test_checkout_gets_git_sha(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    calls = _fake_git(monkeypatch)
    assert buildinfo.build_version("5.6.2", _checkout(tmp_path)) == "5.6.2+git.7a32b46"
    assert calls[0][:3] == ["git", "-C", str(tmp_path.resolve())]
    assert ["status", "--porcelain", "--untracked-files=no"] == calls[1][3:]


def test_dirty_checkout(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _fake_git(monkeypatch, status=" M src/aiuse/cli.py\n")
    assert buildinfo.build_version("5.6.2", _checkout(tmp_path)) == "5.6.2+git.7a32b46.dirty"


def test_git_failure_is_unknown(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _fake_git(monkeypatch, rc=128)
    assert buildinfo.build_version("5.6.2", _checkout(tmp_path)) == "5.6.2+git.unknown"


def test_git_missing_or_timeout_is_unknown(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    def boom(argv: list[str], **kw: object) -> subprocess.CompletedProcess[str]:
        raise subprocess.TimeoutExpired(argv, 1)

    monkeypatch.setattr(buildinfo.subprocess, "run", boom)
    assert buildinfo.build_version("5.6.2", _checkout(tmp_path)) == "5.6.2+git.unknown"


def test_worktree_git_file_counts(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    init = _checkout(tmp_path)
    (tmp_path / ".git").rmdir()
    (tmp_path / ".git").write_text("gitdir: /elsewhere\n", encoding="utf-8")
    _fake_git(monkeypatch)
    assert buildinfo.build_version("5.6.2", init) == "5.6.2+git.7a32b46"


def test_installed_package_stays_plain(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    calls = _fake_git(monkeypatch)
    site = tmp_path / "lib" / "site-packages" / "aiuse"
    site.mkdir(parents=True)
    assert buildinfo.build_version("5.6.2", site / "__init__.py") == "5.6.2"
    assert calls == []


def test_other_project_checkout_is_not_ours(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    calls = _fake_git(monkeypatch)
    assert buildinfo.build_version("5.6.2", _checkout(tmp_path, name="other")) == "5.6.2"
    assert calls == []


def test_cached_once(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    calls = _fake_git(monkeypatch)
    init = _checkout(tmp_path)
    buildinfo.build_version("5.6.2", init)
    buildinfo.build_version("5.6.2", init)
    assert len(calls) == 2


def test_helpers() -> None:
    assert buildinfo.release_part("5.6.2+git.abc.dirty") == "5.6.2"
    assert buildinfo.release_part("5.6.2") == "5.6.2"
    assert buildinfo.is_test_build("5.6.2+git.abc")
    assert not buildinfo.is_test_build("5.6.2")


def test_find_source_root_rejects_invalid_and_symlink_loop(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    class _BytesNulPath:
        def __fspath__(self) -> bytes:
            return b"bad\x00path"

    class _StrNulPath:
        def __fspath__(self) -> str:
            return "bad\x00path"

    class _BrokenPath:
        def __fspath__(self) -> str:
            raise ValueError("invalid path")

    bad_values: list[Any] = [
        "src/\x00aiuse/__init__.py",
        _BytesNulPath(),
        _StrNulPath(),
        _BrokenPath(),
        None,
        123,
        b"bytes/path",
    ]
    for bad in bad_values:
        assert buildinfo.find_source_root(bad) is None

    loop_a = tmp_path / "loop_a"
    loop_b = tmp_path / "loop_b"
    loop_a.symlink_to(loop_b)
    loop_b.symlink_to(loop_a)
    assert buildinfo.find_source_root(loop_a / "__init__.py") is None

    def _raise_loop(self: Path, strict: bool = False) -> Path:
        raise RuntimeError("Symlink loop")

    monkeypatch.setattr(Path, "resolve", _raise_loop)
    assert buildinfo.find_source_root(tmp_path / "__init__.py") is None


def test_find_source_root_skips_unreadable_git_parent(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    init = _checkout(tmp_path)
    blocked = tmp_path / "src" / "aiuse" / ".git"
    real_exists = Path.exists

    def _exists(self: Path) -> bool:
        if self == blocked:
            raise PermissionError("denied")
        return real_exists(self)

    monkeypatch.setattr(Path, "exists", _exists)
    assert buildinfo.find_source_root(init) == tmp_path.resolve()


def test_find_source_root_rejects_oversized_invalid_utf8_and_fifo(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    init = _checkout(tmp_path)
    pyproject = tmp_path / "pyproject.toml"

    header = b'[project]\nname = "aiuse"\n# '
    exact_payload = header + b"x" * (buildinfo._MAX_PYPROJECT_BYTES - len(header))
    pyproject.write_bytes(exact_payload)
    assert buildinfo.find_source_root(init) == tmp_path.resolve()

    pyproject.write_bytes(exact_payload + b"x")
    assert buildinfo.find_source_root(init) is None

    pyproject.write_bytes(b'[project]\nname = "aiuse"\n# \xff\xfe\n')
    assert buildinfo.find_source_root(init) is None

    pyproject.write_text('[project]\nname = "aiuse"\n', encoding="utf-8")
    real_open = os.open
    real_fstat = os.fstat
    real_close = os.close
    seen_flags: list[int] = []
    closed_fds: list[int] = []
    opened_fds: list[int] = []

    def _open(path: Any, flags: int, *args: Any, **kwargs: Any) -> int:
        seen_flags.append(flags)
        fd = real_open(path, flags, *args, **kwargs)
        opened_fds.append(fd)
        return fd

    def _fifo_fstat(fd: int) -> os.stat_result:
        st = real_fstat(fd)
        return os.stat_result((stat.S_IFIFO | 0o600, *st[1:]))

    def _close(fd: int) -> None:
        closed_fds.append(fd)
        real_close(fd)

    monkeypatch.setattr(buildinfo.os, "open", _open)
    monkeypatch.setattr(buildinfo.os, "fstat", _fifo_fstat)
    monkeypatch.setattr(buildinfo.os, "close", _close)
    assert buildinfo.find_source_root(init) is None
    if hasattr(os, "O_NONBLOCK"):
        assert seen_flags and (seen_flags[0] & os.O_NONBLOCK)
    assert closed_fds == opened_fds


def test_read_pyproject_text_rejects_growth_past_limit(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    pyproject = tmp_path / "pyproject.toml"
    pyproject.write_text('[project]\nname = "aiuse"\n', encoding="utf-8")
    chunks = iter([b"a" * (buildinfo._MAX_PYPROJECT_BYTES // 2), b"b" * (buildinfo._MAX_PYPROJECT_BYTES // 2 + 1)])

    def _read(_fd: int, _n: int) -> bytes:
        return next(chunks, b"")

    monkeypatch.setattr(buildinfo.os, "read", _read)
    assert buildinfo._read_pyproject_text(pyproject) is None


def test_git_guards_and_subprocess_options(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    seen_kwargs: list[dict[str, object]] = []

    def _ok(argv: list[str], **kw: object) -> subprocess.CompletedProcess[str]:
        seen_kwargs.append(kw)
        return subprocess.CompletedProcess(argv, 0, "abc1234\n", "")

    monkeypatch.setattr(buildinfo.subprocess, "run", _ok)
    assert buildinfo._git(tmp_path, "rev-parse", "--short", "HEAD") == "abc1234\n"
    assert seen_kwargs[0]["stdin"] is subprocess.DEVNULL
    assert seen_kwargs[0]["encoding"] == "utf-8"
    assert seen_kwargs[0]["errors"] == "replace"

    seen_kwargs.clear()
    bad_root: Any = str(tmp_path) + "\x00bad"
    bad_arg: Any = 42
    assert buildinfo._git(bad_root, "status") is None
    assert buildinfo._git(tmp_path, "status\x00bad") is None
    assert buildinfo._git(tmp_path, bad_arg) is None
    assert seen_kwargs == []

    def _value_error(argv: list[str], **kw: object) -> subprocess.CompletedProcess[str]:
        raise ValueError("embedded null byte")

    monkeypatch.setattr(buildinfo.subprocess, "run", _value_error)
    assert buildinfo._git(tmp_path, "status") is None

    def _stdout_none(argv: list[str], **kw: object) -> Any:
        return subprocess.CompletedProcess(argv, 0, None, "")

    monkeypatch.setattr(buildinfo.subprocess, "run", _stdout_none)
    assert buildinfo._git(tmp_path, "status") is None


def test_non_str_inputs_to_helpers_and_build_version(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    non_str: Any = 123
    none_val: Any = None
    assert buildinfo.is_test_build(non_str) is False
    assert buildinfo.is_test_build(none_val) is False
    assert buildinfo.release_part(non_str) == ""
    assert buildinfo.release_part(none_val) == ""

    _fake_git(monkeypatch)
    repo = tmp_path / "repo"
    repo.mkdir()
    init = _checkout(repo)
    install = tmp_path / "install" / "__init__.py"
    assert buildinfo.build_version(non_str, install) == ""
    assert buildinfo.build_version(none_val, init) == "+git.7a32b46"
