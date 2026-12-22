"""The installed SecretSpec manifest declares the admin keys and upgrades older ones."""

from __future__ import annotations

import re
import shlex
import shutil
import subprocess
import sys
from pathlib import Path

from aiuse.secretspec import ensure_manifest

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
    bash = shutil.which("bash")
    assert bash is not None, "bash not found on PATH"
    sh = shutil.which("sh")
    assert sh is not None, "sh not found on PATH"
    wrapper = ROOT / "packaging/launchd/aiuse-credits-refresh"
    log = tmp_path / "calls.log"
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    sudo_py = tmp_path / "sudo_secretspec.py"
    sudo_py.write_text(
        "import os, sys\n"
        "args = sys.argv[1:]\n"
        "with open(os.environ['CALL_LOG'], 'a', encoding='utf-8') as f:\n"
        "    f.write(' '.join(args) + '\\n')\n"
        "if os.environ.get('FAIL_POOL') and os.environ['FAIL_POOL'] in args:\n"
        "    sys.exit(2)\n",
        encoding="utf-8",
    )
    sudo_stub = bin_dir / "sudo-secretspec"
    sudo_stub.write_text(
        f'#!{sh}\nexec {shlex.quote(sys.executable)} {shlex.quote(str(sudo_py))} "$@"\n',
        encoding="utf-8",
    )
    sudo_stub.chmod(0o755)
    env = {"PATH": str(bin_dir), "AIUSE_BIN": "/a/aiuse", "CALL_LOG": str(log)}

    res_ok = subprocess.run(  # noqa: S603
        [bash, str(wrapper)],
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
    )
    assert res_ok.returncode == 0
    lines = log.read_text(encoding="utf-8").splitlines()
    assert lines == [
        "run --reason aiuse cost report -- /a/aiuse refresh-credits claude-api",
        "run --reason aiuse cost report -- /a/aiuse refresh-credits openai-api",
    ]

    log.unlink()
    res_fail = subprocess.run(  # noqa: S603
        [bash, str(wrapper)],
        env={**env, "FAIL_POOL": "claude-api"},
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
    )
    assert res_fail.returncode == 2
    assert len(log.read_text(encoding="utf-8").splitlines()) == 2
