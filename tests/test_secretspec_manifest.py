"""The installed SecretSpec manifest declares the admin keys and upgrades older ones."""

from __future__ import annotations

import os
import re
import stat
import subprocess
from pathlib import Path

import pytest

from aiuse.secretspec import ensure_manifest, resolve_manifest_path

ROOT = Path(__file__).resolve().parents[1]
PLIST = ROOT / "packaging/launchd/com.djbclark.aiuse-credits-refresh.plist"


def test_new_manifest_declares_the_admin_key_as_optional(tmp_path):
    path = tmp_path / "secretspec.toml"
    ensure_manifest(path)
    line = next(x for x in path.read_text().splitlines() if x.startswith("ANTHROPIC_ADMIN_KEY"))
    assert "required = false" in line


def test_existing_manifest_without_the_key_gets_it_appended_once(tmp_path):
    path = tmp_path / "secretspec.toml"
    path.write_text('[project]\nname = "aiuse"\n\n[profiles.default]\nOPENCODE_ZEN_COOKIE = { required = false }')
    ensure_manifest(path)
    ensure_manifest(path)
    text = path.read_text()
    assert text.count("ANTHROPIC_ADMIN_KEY =") == 1 and text.startswith("[project]")
    assert "OPENCODE_ZEN_COOKIE = { required = false }\n" in text


def test_installed_manifest_declares_openai_admin_key_once(tmp_path):
    """A wheel or Homebrew install has no checkout secretspec.toml: the key must come from ensure_manifest."""
    new = tmp_path / "new.toml"
    ensure_manifest(new)
    line = next(x for x in new.read_text().splitlines() if x.startswith("OPENAI_ADMIN_KEY"))
    assert "required = false" in line
    old = tmp_path / "old.toml"
    old.write_text('[project]\nname = "aiuse"\n\n[profiles.default]\nOPENCODE_ZEN_COOKIE = { required = false }')
    ensure_manifest(old)
    ensure_manifest(old)
    assert old.read_text().count("OPENAI_ADMIN_KEY =") == 1


def test_plist_substitution_leaves_valid_key_names(tmp_path):
    """The README substitution must not rewrite the AIUSE_BIN <key>, only values."""
    out = subprocess.run(  # noqa: S603
        [
            "python3",
            "-c",
            "import sys,re;t=open(sys.argv[1]).read();"
            "t=t.replace('@REFRESH_BIN_PATH@','/r/refresh').replace('@AIUSE_BIN_PATH@','/a/aiuse');print(t)",
            str(PLIST),
        ],
        capture_output=True,
        text=True,
        check=True,
    ).stdout
    assert "<key>AIUSE_BIN</key>" in out and "<string>/a/aiuse</string>" in out
    assert not re.search(r"<key>/", out) and "@" not in re.sub(r"<!--.*?-->", "", out, flags=re.S)


def test_launchd_refresh_wrapper_runs_both_pools_even_when_first_fails(tmp_path):
    """Hourly launchd wrapper refreshes both claude-api and openai-api independently."""
    wrapper = ROOT / "packaging/launchd/aiuse-credits-refresh"
    log = tmp_path / "calls.log"
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    sudo_stub = bin_dir / "sudo-secretspec"
    sudo_stub.write_text(
        "#!/usr/bin/env python3\n"
        "import os, sys\n"
        "args = sys.argv[1:]\n"
        "with open(os.environ['CALL_LOG'], 'a', encoding='utf-8') as f:\n"
        "    f.write(' '.join(args) + '\\n')\n"
        "if os.environ.get('FAIL_POOL') and os.environ['FAIL_POOL'] in args:\n"
        "    sys.exit(2)\n",
        encoding="utf-8",
    )
    sudo_stub.chmod(0o755)
    env = {"PATH": f"{bin_dir}:/usr/bin:/bin", "AIUSE_BIN": "/a/aiuse", "CALL_LOG": str(log)}

    res_ok = subprocess.run([str(wrapper)], env=env, capture_output=True, text=True, check=False)  # noqa: S603
    assert res_ok.returncode == 0
    lines = log.read_text(encoding="utf-8").splitlines()
    assert lines == [
        "run --reason aiuse cost report -- /a/aiuse refresh-credits claude-api",
        "run --reason aiuse cost report -- /a/aiuse refresh-credits openai-api",
    ]

    log.unlink()
    res_fail = subprocess.run(  # noqa: S603
        [str(wrapper)],
        env={**env, "FAIL_POOL": "claude-api"},
        capture_output=True,
        text=True,
        check=False,
    )
    assert res_fail.returncode == 2
    assert len(log.read_text(encoding="utf-8").splitlines()) == 2


def test_new_manifest_has_0600_mode(tmp_path: Path) -> None:
    path = tmp_path / "secretspec.toml"
    ensure_manifest(path)
    assert stat.S_IMODE(path.stat().st_mode) == 0o600


def test_upgraded_manifest_has_0600_mode(tmp_path: Path) -> None:
    path = tmp_path / "secretspec.toml"
    path.write_text('[project]\nname = "aiuse"\n\n[profiles.default]\nOPENCODE_ZEN_COOKIE = { required = false }\n')
    path.chmod(0o644)
    ensure_manifest(path)
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert "ANTHROPIC_ADMIN_KEY =" in path.read_text(encoding="utf-8")


def test_upgrade_preserves_original_and_cleans_temp_on_replace_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "secretspec.toml"
    original = '[project]\nname = "aiuse"\n\n[profiles.default]\nOPENCODE_ZEN_COOKIE = { required = false }\n'
    path.write_text(original, encoding="utf-8")

    def fail_replace(src: str | os.PathLike[str], dst: str | os.PathLike[str]) -> None:
        raise OSError("replace failed")

    monkeypatch.setattr(os, "replace", fail_replace)
    with pytest.raises(OSError, match="replace failed"):
        ensure_manifest(path)

    assert path.read_text(encoding="utf-8") == original
    assert [entry.name for entry in tmp_path.iterdir()] == ["secretspec.toml"]


@pytest.mark.parametrize("fail_step", ["fchmod", "fdopen"])
def test_upgrade_failure_closes_fd_and_unlinks_temp(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fail_step: str
) -> None:
    path = tmp_path / "secretspec.toml"
    original = '[project]\nname = "aiuse"\n\n[profiles.default]\nOPENCODE_ZEN_COOKIE = { required = false }\n'
    path.write_text(original, encoding="utf-8")
    seen_fds: list[int] = []
    closed_fds: list[int] = []
    real_close = os.close

    def track_close(fd: int) -> None:
        closed_fds.append(fd)
        real_close(fd)

    def fail_step_fn(fd: int, *args: object, **kwargs: object) -> object:
        seen_fds.append(fd)
        raise OSError(f"{fail_step} failed")

    monkeypatch.setattr(os, "close", track_close)
    monkeypatch.setattr(os, fail_step, fail_step_fn)

    with pytest.raises(OSError, match=f"{fail_step} failed"):
        ensure_manifest(path)

    assert len(seen_fds) == 1
    assert seen_fds[0] in closed_fds
    assert path.read_text(encoding="utf-8") == original
    assert [entry.name for entry in tmp_path.iterdir()] == ["secretspec.toml"]


@pytest.mark.parametrize("fail_step", ["fchmod", "fdopen"])
def test_create_failure_closes_fd_and_unlinks_partial_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fail_step: str
) -> None:
    path = tmp_path / "secretspec.toml"
    seen_fds: list[int] = []
    closed_fds: list[int] = []
    real_close = os.close

    def track_close(fd: int) -> None:
        closed_fds.append(fd)
        real_close(fd)

    def fail_step_fn(fd: int, *args: object, **kwargs: object) -> object:
        seen_fds.append(fd)
        raise OSError(f"{fail_step} failed")

    monkeypatch.setattr(os, "close", track_close)
    monkeypatch.setattr(os, fail_step, fail_step_fn)

    with pytest.raises(OSError, match=f"{fail_step} failed"):
        ensure_manifest(path)

    assert len(seen_fds) == 1
    assert seen_fds[0] in closed_fds
    assert not path.exists()
    assert not path.is_symlink()
    assert list(tmp_path.iterdir()) == []


@pytest.mark.parametrize("live", [True, False])
def test_ensure_manifest_rejects_symlinks(tmp_path: Path, live: bool) -> None:
    target = tmp_path / "target.toml"
    if live:
        target.write_text("original\n", encoding="utf-8")
    link = tmp_path / "secretspec.toml"
    link.symlink_to(target)

    with pytest.raises(OSError, match="symlink"):
        ensure_manifest(link)

    assert link.is_symlink()
    if live:
        assert target.read_text(encoding="utf-8") == "original\n"


def test_ensure_manifest_rejects_directory(tmp_path: Path) -> None:
    path = tmp_path / "secretspec.toml"
    path.mkdir()

    with pytest.raises(OSError, match="not a file"):
        ensure_manifest(path)


def test_ensure_manifest_concurrent_file_exists_preserves_existing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "secretspec.toml"

    def race_open(file: str | bytes | os.PathLike[str] | os.PathLike[bytes], flags: int, mode: int = 0o777) -> int:
        path.write_text("created by concurrent writer\n", encoding="utf-8")
        raise FileExistsError(file)

    monkeypatch.setattr(os, "open", race_open)
    ensure_manifest(path)
    assert path.read_text(encoding="utf-8") == "created by concurrent writer\n"


@pytest.mark.parametrize("exc", [OSError("unreadable"), ValueError("bad path")])
def test_resolve_manifest_path_handles_is_file_errors(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, exc: Exception
) -> None:
    user_path = tmp_path / "user" / "secretspec.toml"
    monkeypatch.setattr("aiuse.secretspec.default_manifest_path", lambda: user_path)

    def fail_is_file(self: Path) -> bool:
        raise exc

    monkeypatch.setattr(Path, "is_file", fail_is_file)
    assert resolve_manifest_path({}) == user_path


def test_resolve_manifest_path_handles_user_is_file_error_falling_back_to_source(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    user_path = tmp_path / "user" / "secretspec.toml"
    source_path = ROOT / "secretspec.toml"
    monkeypatch.setattr("aiuse.secretspec.default_manifest_path", lambda: user_path)
    real_is_file = Path.is_file

    def selective_is_file(self: Path) -> bool:
        if self == user_path:
            raise OSError("permission denied")
        return real_is_file(self)

    monkeypatch.setattr(Path, "is_file", selective_is_file)
    expected = source_path if source_path.is_file() else user_path
    assert resolve_manifest_path({}) == expected


def test_resolve_manifest_path_handles_expanduser_runtime_error(monkeypatch: pytest.MonkeyPatch) -> None:
    def fail_expanduser(self: Path) -> Path:
        raise RuntimeError("Could not determine home directory")

    monkeypatch.setattr(Path, "expanduser", fail_expanduser)
    assert resolve_manifest_path({"SECRETSPEC_FILE": "~/custom/secretspec.toml"}) == Path("~/custom/secretspec.toml")
