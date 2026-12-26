"""Mark source-checkout runs so a test build never reports a release version.

A run from a git checkout (``./aiuse-test.sh``, an editable install) reports
``5.6.2+git.<short-sha>`` (``.dirty`` appended when tracked files carry
uncommitted changes) instead of the bare ``5.6.2`` that released wheels,
Homebrew and pipx installs report. The label is a PEP 440 local version.
"""

from __future__ import annotations

import os
import re
import stat
import subprocess
from pathlib import Path

_GIT_TIMEOUT_S = 1.0
_MAX_PYPROJECT_BYTES = 1024 * 1024
_READ_CHUNK_BYTES = 64 * 1024
_NAME_RE = re.compile(r'(?m)^name\s*=\s*"aiuse"\s*$')
_cache: dict[str, str] = {}


def _as_str(value: object) -> str | None:
    return value if isinstance(value, str) else None


def _has_nul(value: object) -> bool:
    if not isinstance(value, (str, bytes, os.PathLike)):
        return True
    try:
        raw = os.fspath(value)
    except (TypeError, ValueError):
        return True
    if isinstance(raw, bytes):
        return b"\x00" in raw
    return "\x00" in raw


def _read_pyproject_text(path: Path) -> str | None:
    fd: int | None = None
    try:
        flags = os.O_RDONLY | getattr(os, "O_NONBLOCK", 0)
        fd = os.open(path, flags)
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode) or st.st_size < 0 or st.st_size > _MAX_PYPROJECT_BYTES:
            return None
        chunks: list[bytes] = []
        total = 0
        limit = _MAX_PYPROJECT_BYTES + 1
        while total < limit:
            chunk = os.read(fd, min(_READ_CHUNK_BYTES, limit - total))
            if not chunk:
                break
            chunks.append(chunk)
            total += len(chunk)
        if total > _MAX_PYPROJECT_BYTES:
            return None
        return b"".join(chunks).decode("utf-8", errors="strict")
    except (OSError, UnicodeDecodeError, ValueError):
        return None
    finally:
        if fd is not None:
            try:
                os.close(fd)
            except OSError:
                pass


def find_source_root(package_file: str | Path) -> Path | None:
    """Return the checkout root above ``package_file``, or None for an install.

    A checkout has ``.git`` (a directory, or the file a worktree leaves) beside
    a ``pyproject.toml`` whose project name is ``aiuse``.
    """
    try:
        if _has_nul(package_file):
            return None
        start = Path(package_file).resolve().parent
    except (OSError, RuntimeError, TypeError, ValueError):
        return None
    for candidate in (start, *start.parents):
        try:
            has_git = (candidate / ".git").exists()
        except OSError:
            continue
        if not has_git:
            continue
        text = _read_pyproject_text(candidate / "pyproject.toml")
        if text is None:
            return None
        return candidate if _NAME_RE.search(text) else None
    return None


def _git(root: Path, *args: str) -> str | None:
    if _has_nul(root):
        return None
    clean_args: list[str] = []
    for arg in args:
        text = _as_str(arg)
        if text is None or "\x00" in text:
            return None
        clean_args.append(text)
    try:
        proc = subprocess.run(  # noqa: S603 - fixed argv, no shell
            ["git", "-C", str(root), *clean_args],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=_GIT_TIMEOUT_S,
            check=False,
        )
    except (OSError, ValueError, subprocess.SubprocessError):
        return None
    if proc.returncode != 0:
        return None
    return _as_str(proc.stdout)


def git_label(root: Path) -> str:
    """``git.<sha>`` or ``git.<sha>.dirty``; ``git.unknown`` on any failure."""
    sha = (_git(root, "rev-parse", "--short", "HEAD") or "").strip()
    if not re.fullmatch(r"[0-9a-f]{4,40}", sha):
        return "git.unknown"
    status = _git(root, "status", "--porcelain", "--untracked-files=no")
    if status is None:
        return "git.unknown"
    return f"git.{sha}.dirty" if status.strip() else f"git.{sha}"


def build_version(base: str, package_file: str | Path) -> str:
    """``base`` for an installed release, ``base+git...`` for a source checkout."""
    base_text = _as_str(base) or ""
    key = f"{base_text}|{package_file}"
    if key not in _cache:
        root = find_source_root(package_file)
        _cache[key] = base_text if root is None else f"{base_text}+{git_label(root)}"
    return _cache[key]


def is_test_build(version: str) -> bool:
    text = _as_str(version)
    return text is not None and "+git." in text


def release_part(version: str) -> str:
    """The version without any local label (``5.6.2+git.abc`` -> ``5.6.2``)."""
    text = _as_str(version)
    return "" if text is None else text.split("+", 1)[0]
