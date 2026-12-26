"""Tests for macOS codesign / trust helpers (no real codesign --sign in CI)."""

from __future__ import annotations

import os
import plistlib
import subprocess
import xml.parsers.expat
from pathlib import Path
from types import SimpleNamespace

import pytest

from aiuse import cli
from aiuse.config import validate_config
from aiuse.macos_trust import (
    _MAX_PLIST_BYTES,
    CODEXBAR_KEYCHAIN_PREF_KEYS,
    DEFAULT_CODESIGN_IDENTITY,
    CodesignInfo,
    _run_cmd,
    _safe_home,
    codexbar_keychain_prefs,
    collect_status,
    configured_identity,
    doctor_caut_codesign_lines,
    fix_codexbar_cache_account,
    fix_codexbar_cache_all,
    format_codesign_summary,
    identity_available,
    list_codexbar_cache_accounts,
    login_keychain_path,
    parse_codesign_output,
    resolve_caut_binary,
    resolve_codexbar_app,
    resolve_codexbar_cli,
    run_trust_command,
    sign_caut,
)

ADHOC_DUMP = """\
Executable=/Users/me/.cargo/bin/caut
Identifier=caut-719d6558e209b6e9
Format=Mach-O thin (arm64)
CodeDirectory v=20400 size=39352 flags=0x20002(adhoc,linker-signed) hashes=1226+0 location=embedded
Signature=adhoc
TeamIdentifier=not set
"""

STABLE_DUMP = """\
Executable=/Users/me/.cargo/bin/caut
Identifier=caut
Authority=aiuse-local-codesign
TeamIdentifier=not set
Signature=local
"""


def test_parse_codesign_adhoc():
    fields = parse_codesign_output(ADHOC_DUMP)
    assert fields["adhoc"] is True
    assert fields["signed"] is True
    assert fields["authority"] is None
    assert "adhoc" in (fields["flags"] or "")


def test_parse_codesign_stable():
    fields = parse_codesign_output(STABLE_DUMP)
    assert fields["adhoc"] is False
    assert fields["signed"] is True
    assert fields["authority"] == "aiuse-local-codesign"


def test_configured_identity_precedence():
    assert configured_identity({}, env={}) == DEFAULT_CODESIGN_IDENTITY
    assert configured_identity({"macos": {"codesign_identity": "from-toml"}}, env={}) == "from-toml"
    assert (
        configured_identity(
            {"macos": {"codesign_identity": "from-toml"}},
            env={"AIUSE_CODESIGN_IDENTITY": "from-env"},
        )
        == "from-env"
    )


def test_validate_config_accepts_macos_codesign_identity():
    assert validate_config({"macos": {"codesign_identity": "aiuse-local-codesign"}}) == []
    issues = validate_config({"macos": {"nope": 1, "codesign_identity": "  "}})
    text = "\n".join(issues)
    assert "unknown macos key" in text
    assert "codesign_identity must be a non-empty" in text


def test_resolve_caut_binary_follows_symlink(tmp_path):
    real = tmp_path / "real-caut"
    real.write_text("#!/bin/sh\n", encoding="utf-8")
    real.chmod(0o755)
    link = tmp_path / "caut"
    link.symlink_to(real)

    def which(cmd: str) -> str | None:
        return str(link) if cmd == "caut" else None

    resolved = resolve_caut_binary(which_fn=which)
    assert resolved == real.resolve()


def test_format_codesign_summary_adhoc():
    info = CodesignInfo(
        path=Path("/tmp/caut"),
        exists=True,
        adhoc=True,
        signed=True,
        flags="adhoc,linker-signed",
    )
    lines = format_codesign_summary(info, label="caut")
    assert any("adhoc" in line for line in lines)


def test_doctor_lines_warn_when_adhoc(monkeypatch, tmp_path):
    binary = tmp_path / "caut"
    binary.write_text("x", encoding="utf-8")
    binary.chmod(0o755)

    monkeypatch.setattr("aiuse.macos_trust.is_darwin", lambda: True)
    monkeypatch.setattr(
        "aiuse.macos_trust.resolve_caut_binary",
        lambda **_k: binary,
    )

    def fake_codesign(path, **_k):
        return CodesignInfo(path=path, exists=True, adhoc=True, signed=True)

    monkeypatch.setattr("aiuse.macos_trust.codesign_display", fake_codesign)
    lines = doctor_caut_codesign_lines({"collectors": {"caut": {"enabled": True}}})
    text = "\n".join(lines)
    assert "WARN" in text
    assert "aiuse trust setup" in text


def test_doctor_lines_quiet_when_disabled(monkeypatch, tmp_path):
    monkeypatch.setattr("aiuse.macos_trust.is_darwin", lambda: True)
    lines = doctor_caut_codesign_lines({}, collector_enabled=False)
    assert lines == []


def test_doctor_lines_ok_when_stable(monkeypatch, tmp_path):
    binary = tmp_path / "caut"
    binary.write_text("x", encoding="utf-8")
    binary.chmod(0o755)
    monkeypatch.setattr("aiuse.macos_trust.is_darwin", lambda: True)
    monkeypatch.setattr("aiuse.macos_trust.resolve_caut_binary", lambda **_k: binary)
    monkeypatch.setattr(
        "aiuse.macos_trust.codesign_display",
        lambda path, **_k: CodesignInfo(
            path=path,
            exists=True,
            adhoc=False,
            signed=True,
            authority="aiuse-local-codesign",
        ),
    )
    lines = doctor_caut_codesign_lines({}, collector_enabled=True)
    assert any("ok" in line and "stable" in line for line in lines)


def test_collect_status_non_darwin(monkeypatch):
    monkeypatch.setattr("aiuse.macos_trust.is_darwin", lambda: False)
    st = collect_status({})
    assert any("not macOS" in line for line in st.lines)


def test_caut_next_steps_footer_adhoc():
    from aiuse.macos_trust import caut_next_steps_footer

    lines = caut_next_steps_footer(
        identity="aiuse-local-codesign",
        identity_present=True,
        caut_path=Path("/tmp/caut"),
        caut_adhoc=True,
    )
    text = "\n".join(lines)
    assert "sign-caut" in text
    assert "probe" in text


def test_ensure_identity_opens_keychain_when_missing(monkeypatch, capsys):
    monkeypatch.setattr("aiuse.macos_trust.is_darwin", lambda: True)
    monkeypatch.setattr("aiuse.macos_trust.identity_available", lambda *_a, **_k: False)
    opened: list[str] = []

    def fake_open(**_k):
        opened.append("yes")
        return 'Opened "Keychain Access"'

    monkeypatch.setattr("aiuse.macos_trust.try_open_keychain_access", fake_open)
    assert run_trust_command(["ensure-identity"], config={}) == 0
    assert opened
    assert "Create a stable Code Signing" in capsys.readouterr().out


def test_run_trust_status_and_help(capsys, monkeypatch):
    monkeypatch.setattr("aiuse.macos_trust.is_darwin", lambda: False)
    assert run_trust_command(["status"], config={}) == 0
    assert run_trust_command(["help"], config={}) == 0
    out = capsys.readouterr().out
    assert "aiuse trust" in out or "Always Allow" in out or "status" in out


def test_run_trust_unknown_command(capsys, monkeypatch):
    monkeypatch.setattr("aiuse.macos_trust.is_darwin", lambda: False)
    assert run_trust_command(["nope"], config={}) == 2
    assert "unknown trust command" in capsys.readouterr().out


def test_cli_trust_subcommand(monkeypatch, capsys):
    monkeypatch.setattr("aiuse.macos_trust.is_darwin", lambda: False)
    assert cli.main(["trust", "status"]) == 0
    out = capsys.readouterr().out
    assert "not macOS" in out or "aiuse trust" in out


def test_cli_trust_help(monkeypatch, capsys):
    assert cli.main(["trust", "--help"]) == 0
    out = capsys.readouterr().out
    assert "sign-caut" in out
    assert "Always Allow" in out or "codesign" in out


def test_sign_caut_non_darwin(monkeypatch):
    monkeypatch.setattr("aiuse.macos_trust.is_darwin", lambda: False)
    ok, msg = sign_caut("id")
    assert ok is False
    assert "macOS" in msg


def test_sign_caut_invokes_codesign(monkeypatch, tmp_path):
    binary = tmp_path / "caut"
    binary.write_text("#!/bin/sh\n", encoding="utf-8")
    binary.chmod(0o755)
    monkeypatch.setattr("aiuse.macos_trust.is_darwin", lambda: True)

    calls: list[list[str]] = []

    def run(argv, **_kwargs):
        calls.append(list(argv))
        return subprocess.CompletedProcess(argv, 0, stdout="", stderr="")

    ok, msg = sign_caut("aiuse-local-codesign", binary, run_fn=run)
    assert ok is True
    assert "signed" in msg
    assert calls
    assert calls[0][0] == "codesign"
    assert "--force" in calls[0]
    assert str(binary.resolve()) in calls[0]


def test_list_codexbar_cache_accounts_parses_dump(monkeypatch):
    dump = """
keychain: "/Users/me/Library/Keychains/login.keychain-db"
class: "genp"
attributes:
    "acct"<blob>="cookie.codex"
    "svce"<blob>="com.steipete.codexbar.cache"
keychain: "/Users/me/Library/Keychains/login.keychain-db"
class: "genp"
attributes:
    "acct"<blob>="oauth.claude"
    "svce"<blob>="com.steipete.codexbar.cache"
"""
    monkeypatch.setattr("aiuse.macos_trust.is_darwin", lambda: True)

    def run(argv, **_k):
        return subprocess.CompletedProcess(argv, 0, stdout=dump, stderr="")

    accts = list_codexbar_cache_accounts(run_fn=run)
    assert accts == ["cookie.codex", "oauth.claude"]


def test_fix_codexbar_cache_account_dry_run(monkeypatch, tmp_path):
    monkeypatch.setattr("aiuse.macos_trust.is_darwin", lambda: True)
    app = tmp_path / "CodexBar.app"
    (app / "Contents" / "MacOS").mkdir(parents=True)
    (app / "Contents" / "MacOS" / "CodexBar").write_text("x", encoding="utf-8")
    cli = tmp_path / "CodexBarCLI"
    cli.write_text("x", encoding="utf-8")
    cli.chmod(0o755)
    kc = tmp_path / "login.keychain-db"
    kc.write_text("fake", encoding="utf-8")
    ok, msg = fix_codexbar_cache_account(
        "cookie.codex",
        dry_run=True,
        app_path=app,
        cli_path=cli,
        keychain=kc,
    )
    assert ok
    assert "dry-run" in msg
    assert "cookie.codex" in msg


def test_fix_codexbar_cache_account_rewrites(monkeypatch, tmp_path):
    monkeypatch.setattr("aiuse.macos_trust.is_darwin", lambda: True)
    app = tmp_path / "CodexBar.app"
    (app / "Contents" / "MacOS").mkdir(parents=True)
    cli = tmp_path / "CodexBarCLI"
    cli.write_text("x", encoding="utf-8")
    cli.chmod(0o755)
    kc = tmp_path / "login.keychain-db"
    kc.write_text("fake", encoding="utf-8")
    calls: list[list[str]] = []

    def run(argv, **_k):
        calls.append(list(argv))
        if argv[:2] == ["security", "find-generic-password"] and "-w" in argv:
            return subprocess.CompletedProcess(argv, 0, stdout="sekrit-cookie\n", stderr="")
        return subprocess.CompletedProcess(argv, 0, stdout="", stderr="")

    ok, msg = fix_codexbar_cache_account(
        "cookie.codex",
        dry_run=False,
        keychain_password="pw",
        app_path=app,
        cli_path=cli,
        team_id="Y5PE65HELJ",
        keychain=kc,
        run_fn=run,
    )
    assert ok
    assert "rewrote" in msg
    # Secret must not appear in user-facing message
    assert "sekrit" not in msg
    # security calls: find -w, delete, add, partition-list
    assert any("find-generic-password" in c for c in calls)
    assert any("delete-generic-password" in c for c in calls)
    assert any("add-generic-password" in c for c in calls)
    add = next(c for c in calls if "add-generic-password" in c)
    assert str(app) in add
    assert str(cli) in add
    assert "/usr/bin/security" in add
    assert any("set-generic-password-partition-list" in c for c in calls)


def test_fix_codexbar_cache_all_dry_run(monkeypatch, tmp_path):
    monkeypatch.setattr("aiuse.macos_trust.is_darwin", lambda: True)
    monkeypatch.setattr(
        "aiuse.macos_trust.resolve_codexbar_app",
        lambda: tmp_path / "CodexBar.app",
    )
    app = tmp_path / "CodexBar.app"
    (app / "Contents" / "MacOS").mkdir(parents=True)
    cli = tmp_path / "cli"
    cli.write_text("x", encoding="utf-8")
    cli.chmod(0o755)
    monkeypatch.setattr("aiuse.macos_trust.resolve_codexbar_cli", lambda **_k: cli)
    # Dry-run describes its prospective change without needing a host keychain.
    monkeypatch.setattr("aiuse.macos_trust.login_keychain_path", lambda: tmp_path / "missing.keychain-db")
    monkeypatch.setattr("aiuse.macos_trust.list_codexbar_cache_accounts", lambda **_k: ["cookie.codex"])
    monkeypatch.setattr("aiuse.macos_trust.codexbar_team_id", lambda **_k: "Y5PE65HELJ")
    fails, lines = fix_codexbar_cache_all(dry_run=True)
    assert fails == 0
    text = "\n".join(lines)
    assert "dry-run" in text
    assert "cookie.codex" in text


def test_cli_fix_codexbar_cache_dry(monkeypatch, capsys):
    monkeypatch.setattr("aiuse.macos_trust.is_darwin", lambda: True)
    monkeypatch.setattr(
        "aiuse.macos_trust.fix_codexbar_cache_all",
        lambda **_k: (0, ["dry-run ok"]),
    )
    assert run_trust_command(["fix-codexbar-cache", "--dry-run"], config={}) == 0
    assert "dry-run ok" in capsys.readouterr().out


def test_diagnose_includes_trust_hint_on_darwin(monkeypatch, tmp_path):
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))
    monkeypatch.setattr(cli.sys, "platform", "darwin", raising=False)
    # Force platform check inside diagnose via sys.platform
    monkeypatch.setattr("sys.platform", "darwin")

    binary = tmp_path / "caut"
    binary.write_text("x", encoding="utf-8")
    binary.chmod(0o755)

    monkeypatch.setattr(cli, "which", lambda cmd: str(binary) if cmd == "caut" else "/usr/bin/fake")
    monkeypatch.setattr(
        cli,
        "probe_tool_version",
        lambda cmd, _va, **_k: (True, f"{cmd}-probe"),
    )
    monkeypatch.setattr(cli, "_http_probe_ok", lambda *_a, **_k: True)
    monkeypatch.setattr(cli, "_openusage_http_ok", lambda **_k: True)

    monkeypatch.setattr("aiuse.macos_trust.is_darwin", lambda: True)
    monkeypatch.setattr("aiuse.macos_trust.resolve_caut_binary", lambda **_k: binary)
    monkeypatch.setattr(
        "aiuse.macos_trust.codesign_display",
        lambda path, **_k: CodesignInfo(path=path, exists=True, adhoc=True, signed=True),
    )

    code, lines = cli.diagnose(
        {
            "collectors": {
                "cswap": {"enabled": True},
                "codexbar": {"enabled": True},
                "caut": {"enabled": True},
                "openusage": {"enabled": True},
                "tokscale": {"enabled": True},
            }
        },
        which_fn=lambda cmd: str(binary) if cmd == "caut" else "/usr/bin/fake",
        probe=False,
    )
    text = "\n".join(lines)
    assert code == 0  # soft warn, not hard failure
    assert "WARN" in text or "ad-hoc" in text or "adhoc" in text
    assert "aiuse trust setup" in text


@pytest.mark.parametrize("bad_identity", ["", "   ", "\n", "id\x1b[31m", None, 123])
def test_identity_available_rejects_empty_and_non_str(monkeypatch, bad_identity):
    monkeypatch.setattr("aiuse.macos_trust.is_darwin", lambda: True)
    monkeypatch.setattr(
        "aiuse.macos_trust.list_codesigning_identities",
        lambda **_k: ["aiuse-local-codesign"],
    )
    assert identity_available(bad_identity) is False


def test_identity_available_matches_valid_identity(monkeypatch):
    monkeypatch.setattr("aiuse.macos_trust.is_darwin", lambda: True)
    monkeypatch.setattr(
        "aiuse.macos_trust.list_codesigning_identities",
        lambda **_k: ["aiuse-local-codesign"],
    )
    assert identity_available("aiuse-local-codesign") is True


def test_parse_codesign_output_non_str_returns_unsigned():
    for bad in (None, 42, ["Authority=fake"]):
        parsed = parse_codesign_output(bad)
        assert parsed == {
            "adhoc": False,
            "signed": False,
            "authority": None,
            "team_identifier": None,
            "identifier": None,
            "flags": None,
        }


@pytest.mark.parametrize("bad_identity", ["", "   ", "-s", "--force", "bad\nid", "bad\x00id", None, 99])
def test_sign_caut_rejects_invalid_identity(monkeypatch, tmp_path, bad_identity):
    binary = tmp_path / "caut"
    binary.write_text("#!/bin/sh\n", encoding="utf-8")
    binary.chmod(0o755)
    monkeypatch.setattr("aiuse.macos_trust.is_darwin", lambda: True)
    called = False

    def run(argv, **_k):
        nonlocal called
        called = True
        return subprocess.CompletedProcess(argv, 0, stdout="", stderr="")

    ok, msg = sign_caut(bad_identity, binary, run_fn=run)
    assert ok is False
    assert msg == "invalid codesigning identity"
    assert not called


def test_sign_caut_rejects_non_regular_target(monkeypatch, tmp_path):
    monkeypatch.setattr("aiuse.macos_trust.is_darwin", lambda: True)
    directory = tmp_path / "not-a-file"
    directory.mkdir()
    ok, msg = sign_caut("aiuse-local-codesign", directory)
    assert ok is False
    assert "not a regular file" in msg

    fifo = tmp_path / "caut.fifo"
    os.mkfifo(fifo)
    ok_fifo, msg_fifo = sign_caut("aiuse-local-codesign", fifo)
    assert ok_fifo is False
    assert "not a regular file" in msg_fifo


def test_sign_caut_handles_resolve_oserror_and_double_dash(monkeypatch, tmp_path):
    monkeypatch.setattr("aiuse.macos_trust.is_darwin", lambda: True)
    binary = tmp_path / "caut"
    binary.write_text("#!/bin/sh\n", encoding="utf-8")
    captured: list[list[str]] = []

    def run(argv, **_k):
        captured.append(list(argv))
        return subprocess.CompletedProcess(argv, 0, stdout="", stderr="")

    ok, _msg = sign_caut("aiuse-local-codesign", binary, run_fn=run)
    assert ok is True
    assert captured[0][-2:] == ["--", str(binary.resolve())]

    def bad_resolve(self, strict=False):
        raise RuntimeError("symlink loop")

    monkeypatch.setattr(Path, "resolve", bad_resolve)
    ok_err, msg_err = sign_caut("aiuse-local-codesign", binary, run_fn=run)
    assert ok_err is False
    assert "invalid caut path" in msg_err


def _make_codexbar_fixture(tmp_path: Path) -> tuple[Path, Path, Path]:
    app = tmp_path / "CodexBar.app"
    (app / "Contents" / "MacOS").mkdir(parents=True)
    cli_bin = tmp_path / "CodexBarCLI"
    cli_bin.write_text("x", encoding="utf-8")
    cli_bin.chmod(0o755)
    kc = tmp_path / "login.keychain-db"
    kc.write_text("fake", encoding="utf-8")
    return app, cli_bin, kc


@pytest.mark.parametrize("bad_account", ["", "   ", "-a", "--evil", "acct\nline", "acct\x00", None, 7])
def test_fix_codexbar_cache_account_rejects_invalid_account(monkeypatch, tmp_path, bad_account):
    monkeypatch.setattr("aiuse.macos_trust.is_darwin", lambda: True)
    app, cli_bin, kc = _make_codexbar_fixture(tmp_path)
    ok, msg = fix_codexbar_cache_account(
        bad_account,
        app_path=app,
        cli_path=cli_bin,
        team_id="Y5PE65HELJ",
        keychain=kc,
    )
    assert ok is False
    assert "invalid keychain account" in msg


def test_fix_codexbar_cache_account_refuses_symlinked_keychain(monkeypatch, tmp_path):
    monkeypatch.setattr("aiuse.macos_trust.is_darwin", lambda: True)
    app, cli_bin, kc = _make_codexbar_fixture(tmp_path)
    link = tmp_path / "link.keychain-db"
    link.symlink_to(kc)
    ok, msg = fix_codexbar_cache_account(
        "cookie.codex",
        app_path=app,
        cli_path=cli_bin,
        team_id="Y5PE65HELJ",
        keychain=link,
    )
    assert ok is False
    assert "not a regular file" in msg


@pytest.mark.parametrize(
    "fail_step", ["delete-generic-password", "add-generic-password", "set-generic-password-partition-list"]
)
def test_fix_codexbar_cache_account_scrubs_secret_from_errors(monkeypatch, tmp_path, fail_step):
    monkeypatch.setattr("aiuse.macos_trust.is_darwin", lambda: True)
    app, cli_bin, kc = _make_codexbar_fixture(tmp_path)
    secret = "super-sekrit-token-9876"
    kc_pw = "super-sekrit-kc-pw-4321"

    def run(argv, **_k):
        if argv[1] == "find-generic-password":
            return subprocess.CompletedProcess(argv, 0, stdout=f"{secret}\n", stderr="")
        if argv[1] == fail_step:
            return subprocess.CompletedProcess(
                argv,
                1,
                stdout="",
                stderr=f"boom {secret} and {kc_pw}\x1b[31m\nnext",
            )
        return subprocess.CompletedProcess(argv, 0, stdout="", stderr="")

    ok, msg = fix_codexbar_cache_account(
        "cookie.codex",
        keychain_password=kc_pw,
        app_path=app,
        cli_path=cli_bin,
        team_id="Y5PE65HELJ",
        keychain=kc,
        run_fn=run,
    )
    expected_ok = fail_step == "set-generic-password-partition-list"
    assert ok is expected_ok
    assert secret not in msg
    if fail_step == "set-generic-password-partition-list":
        assert kc_pw not in msg
    assert "<redacted>" in msg
    assert "\x1b" not in msg
    assert "\n" not in msg


@pytest.mark.parametrize("exc_kind", ["oserror", "timeout"])
def test_fix_codexbar_cache_account_handles_exceptions_without_leaking_secret(monkeypatch, tmp_path, exc_kind):
    monkeypatch.setattr("aiuse.macos_trust.is_darwin", lambda: True)
    app, cli_bin, kc = _make_codexbar_fixture(tmp_path)
    secret = "top-secret-value-555"

    def run(argv, **_k):
        if argv[1] == "find-generic-password":
            return subprocess.CompletedProcess(argv, 0, stdout=f"{secret}\n", stderr="")
        if argv[1] == "add-generic-password":
            if exc_kind == "timeout":
                raise subprocess.TimeoutExpired(argv, 30)
            raise OSError(f"io error mentioning {secret}")
        return subprocess.CompletedProcess(argv, 0, stdout="", stderr="")

    ok, msg = fix_codexbar_cache_account(
        "cookie.codex",
        app_path=app,
        cli_path=cli_bin,
        team_id="Y5PE65HELJ",
        keychain=kc,
        run_fn=run,
    )
    assert ok is False
    assert secret not in msg
    assert "add" in msg


def test_codexbar_keychain_prefs_rejects_symlink_fifo_and_oversized(tmp_path):
    target = tmp_path / "real.plist"
    key = CODEXBAR_KEYCHAIN_PREF_KEYS[0]
    target.write_bytes(plistlib.dumps({key: "ok"}))

    link = tmp_path / "link.plist"
    link.symlink_to(target)
    assert codexbar_keychain_prefs(prefs_path=link) is None

    fifo = tmp_path / "prefs.fifo"
    os.mkfifo(fifo)
    assert codexbar_keychain_prefs(prefs_path=fifo) is None

    huge = tmp_path / "huge.plist"
    huge.write_bytes(b"a" * (_MAX_PLIST_BYTES + 1))
    assert codexbar_keychain_prefs(prefs_path=huge) is None


def test_codexbar_keychain_prefs_handles_malformed_and_recursion_error(monkeypatch, tmp_path):
    key = CODEXBAR_KEYCHAIN_PREF_KEYS[0]
    bad = tmp_path / "bad.plist"
    bad.write_bytes(b"<plist><unclosed>")
    assert codexbar_keychain_prefs(prefs_path=bad) is None

    def raise_expat(_data):
        raise xml.parsers.expat.ExpatError("malformed xml")

    good = tmp_path / "good.plist"
    good.write_bytes(plistlib.dumps({key: "ok"}))
    monkeypatch.setattr(plistlib, "loads", raise_expat)
    assert codexbar_keychain_prefs(prefs_path=good) is None

    def raise_recursion(_data):
        raise RecursionError("too deep")

    monkeypatch.setattr(plistlib, "loads", raise_recursion)
    assert codexbar_keychain_prefs(prefs_path=good) is None


def test_codexbar_keychain_prefs_sanitizes_strings(tmp_path):
    key = CODEXBAR_KEYCHAIN_PREF_KEYS[0]
    second = CODEXBAR_KEYCHAIN_PREF_KEYS[1]
    plist_file = tmp_path / "prefs.plist"
    plist_file.write_bytes(
        plistlib.dumps(
            {
                key: "\x1b[31malert\x1b[0m\nline2\t\x07ok",
                second: "x" * 150,
            },
            fmt=plistlib.FMT_BINARY,
        )
    )
    prefs = codexbar_keychain_prefs(prefs_path=plist_file)
    assert prefs is not None
    assert prefs[key] == "alert line2 ok"
    assert len(prefs[second]) == 120
    assert prefs[second].endswith("...")


@pytest.mark.parametrize("home_val", [None, "", "   "])
def test_home_guards_in_resolvers_and_prefs(monkeypatch, home_val):
    if home_val is None:
        monkeypatch.delenv("HOME", raising=False)

        def fail_home():
            raise RuntimeError("Could not determine home directory.")

        monkeypatch.setattr(Path, "home", staticmethod(fail_home))
    else:
        monkeypatch.setenv("HOME", home_val)

    assert resolve_caut_binary(which_fn=lambda _cmd: None) is None
    monkeypatch.setattr("aiuse.macos_trust.shutil.which", lambda _cmd: None)
    assert resolve_codexbar_app() is None
    assert resolve_codexbar_cli(which_fn=lambda _cmd: None) is None
    assert login_keychain_path() is None
    assert codexbar_keychain_prefs() is None


def test_run_cmd_sets_devnull_and_utf8_for_real_subprocess(monkeypatch):
    seen: dict[str, object] = {}

    def fake_run(cmd, **kwargs):
        seen["cmd"] = cmd
        seen["kwargs"] = kwargs
        return subprocess.CompletedProcess(cmd, 0, stdout="ok", stderr="")

    monkeypatch.setattr(subprocess, "run", fake_run)
    _run_cmd(None, ["echo", "hi"], timeout=5)
    kwargs = seen["kwargs"]
    assert isinstance(kwargs, dict)
    assert kwargs["stdin"] is subprocess.DEVNULL
    assert kwargs["encoding"] == "utf-8"
    assert kwargs["errors"] == "replace"
    assert kwargs["capture_output"] is True
    assert kwargs["text"] is True
    assert kwargs["check"] is False
    assert kwargs["timeout"] == 5


def test_run_cmd_preserves_narrow_custom_stub_kwargs():
    def narrow_stub(cmd, *, capture_output, text, check, timeout):
        assert capture_output is True
        assert text is True
        assert check is False
        assert timeout == 7
        return subprocess.CompletedProcess(cmd, 0, stdout="ok", stderr="")

    proc = _run_cmd(narrow_stub, ["tool"], timeout=7)
    assert proc.returncode == 0


def test_run_trust_command_keyboard_interrupt_returns_130(monkeypatch):
    def boom(*_args, **_kwargs):
        raise KeyboardInterrupt

    monkeypatch.setattr("aiuse.macos_trust.collect_status", boom)
    lines: list[str] = []
    rc = run_trust_command(["status"], config={}, stdout_print=lines.append)
    assert rc == 130
    assert lines == ["aborted"]


@pytest.mark.parametrize(
    "bad_args",
    [
        ["sign-caut", "--identity", ""],
        ["sign-caut", "--identity", "a\nb"],
        ["sign-caut", "--identity"],
        ["ensure-identity", "--identity=-bad"],
    ],
)
def test_run_trust_command_rejects_invalid_identity_flag(bad_args):
    lines: list[str] = []
    rc = run_trust_command(bad_args, config={}, stdout_print=lines.append)
    assert rc == 2
    assert any("identity" in line for line in lines)


def test_run_trust_command_probe_sanitizes_output(monkeypatch, tmp_path):
    binary = tmp_path / "caut"
    binary.write_text("#!/bin/sh\n", encoding="utf-8")
    monkeypatch.setattr("aiuse.macos_trust.is_darwin", lambda: True)
    monkeypatch.setattr("aiuse.macos_trust.resolve_caut_binary", lambda **_k: binary)
    monkeypatch.setattr(
        "aiuse.macos_trust.codesign_display",
        lambda path, **_k: CodesignInfo(path=path, exists=True, signed=True, adhoc=False, authority="me"),
    )

    def run(argv, **_k):
        return subprocess.CompletedProcess(argv, 0, stdout="\x1b[32mhello\x1b[0m\x07\nworld", stderr="")

    lines: list[str] = []
    rc = run_trust_command(
        ["probe"],
        config={},
        which_fn=lambda _cmd: None,
        run_fn=run,
        stdout_print=lines.append,
    )
    assert rc == 0
    combined = "\n".join(lines)
    assert "\x1b" not in combined
    assert "\x07" not in combined
    assert "hello" in combined
    assert "world" in combined


def test_safe_home_rejects_unset_home_without_pwd_fallback(monkeypatch):
    monkeypatch.delenv("HOME", raising=False)

    def fail_if_called():
        raise AssertionError("Path.home() must not be called when HOME is unset")

    monkeypatch.setattr(Path, "home", staticmethod(fail_if_called))
    assert _safe_home() is None
    assert login_keychain_path() is None


@pytest.mark.parametrize("bad_home", ["", "   ", "/bad\x1bdir", "/bad\ndir", "/bad\x07dir"])
def test_safe_home_rejects_blank_and_control_chars(monkeypatch, bad_home):
    monkeypatch.setenv("HOME", bad_home)
    assert _safe_home() is None
    assert login_keychain_path() is None


def test_safe_home_rejects_control_chars_from_path_home(monkeypatch):
    monkeypatch.setenv("HOME", "/valid/home")
    monkeypatch.setattr(Path, "home", staticmethod(lambda: Path("/bad\x1bdir")))
    assert _safe_home() is None
    assert login_keychain_path() is None


@pytest.mark.parametrize(
    "bad_team_id",
    ["", "   ", "-bad", ".bad", "bad\n-x", "bad,x", "bad x", "bad\x00x", "Y5PE65HELJ\n", 7],
)
def test_fix_codexbar_cache_account_rejects_invalid_team_id(monkeypatch, tmp_path, bad_team_id):
    monkeypatch.setattr("aiuse.macos_trust.is_darwin", lambda: True)
    app, cli_bin, kc = _make_codexbar_fixture(tmp_path)
    calls: list[list[str]] = []

    def run(argv, **_k):
        calls.append(list(argv))
        return subprocess.CompletedProcess(argv, 0, stdout="", stderr="")

    ok, msg = fix_codexbar_cache_account(
        "cookie.codex",
        keychain_password="pw",
        app_path=app,
        cli_path=cli_bin,
        team_id=bad_team_id,
        keychain=kc,
        run_fn=run,
    )
    assert ok is False
    assert msg == "invalid team id"
    assert calls == []


def test_fix_codexbar_cache_account_rejects_invalid_resolved_team_id(monkeypatch, tmp_path):
    monkeypatch.setattr("aiuse.macos_trust.is_darwin", lambda: True)
    monkeypatch.setattr("aiuse.macos_trust.codexbar_team_id", lambda **_k: "bad,x")
    app, cli_bin, kc = _make_codexbar_fixture(tmp_path)
    calls: list[list[str]] = []

    def run(argv, **_k):
        calls.append(list(argv))
        return subprocess.CompletedProcess(argv, 0, stdout="", stderr="")

    ok, msg = fix_codexbar_cache_account(
        "cookie.codex",
        keychain_password="pw",
        app_path=app,
        cli_path=cli_bin,
        keychain=kc,
        run_fn=run,
    )
    assert ok is False
    assert msg == "invalid team id"
    assert calls == []


@pytest.mark.parametrize(
    "fail_step",
    [
        "find-generic-password",
        "delete-generic-password",
        "add-generic-password",
        "set-generic-password-partition-list",
    ],
)
@pytest.mark.parametrize("bad_rc", [False, None])
def test_fix_codexbar_cache_account_rejects_non_int_zero_returncode(monkeypatch, tmp_path, fail_step, bad_rc):
    monkeypatch.setattr("aiuse.macos_trust.is_darwin", lambda: True)
    app, cli_bin, kc = _make_codexbar_fixture(tmp_path)

    def run(argv, **_k):
        if argv[1] == fail_step:
            return SimpleNamespace(returncode=bad_rc, stdout="", stderr="")
        if argv[1] == "find-generic-password":
            return subprocess.CompletedProcess(argv, 0, stdout="secret-val\n", stderr="")
        return subprocess.CompletedProcess(argv, 0, stdout="", stderr="")

    ok, msg = fix_codexbar_cache_account(
        "cookie.codex",
        keychain_password="pw",
        app_path=app,
        cli_path=cli_bin,
        team_id="Y5PE65HELJ",
        keychain=kc,
        run_fn=run,
    )
    if fail_step == "set-generic-password-partition-list":
        assert ok is True
        assert "partition-list failed" in msg
        assert f"exit {bad_rc}" in msg
        assert "rewrote ACL + partition list" not in msg
    else:
        assert ok is False
        assert "failed" in msg
        assert f"exit {bad_rc}" in msg
