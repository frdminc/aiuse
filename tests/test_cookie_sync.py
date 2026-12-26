from __future__ import annotations

import json
from http.cookiejar import Cookie, CookieJar
from pathlib import Path

import pytest

from aiuse import cookie_sync as cs


def _cookie(name: str, value: str, domain: str, expires: int | None = None) -> Cookie:
    return Cookie(
        0,
        name,
        value,
        None,
        False,
        domain,
        True,
        domain.startswith("."),
        "/",
        True,
        True,
        expires,
        expires is None,
        None,
        None,
        {},
        False,
    )


def test_grok_header_needs_sso_and_scopes_to_grok_domain():
    jar = CookieJar()
    jar.set_cookie(_cookie("sso", "aaa", ".grok.com", 2000000000))
    jar.set_cookie(_cookie("sso-rw", "bbb", ".grok.com", 1900000000))
    jar.set_cookie(_cookie("other", "x", ".example.com"))
    header, exp = cs.grok_header_from_jar(jar)
    assert header == "sso=aaa; sso-rw=bbb"
    assert exp == 1900000000
    empty = CookieJar()
    empty.set_cookie(_cookie("_ga", "1", ".grok.com"))
    assert cs.grok_header_from_jar(empty) is None


def test_validate_payload_rejects_bad_input():
    good = {"schema": 1, "provider": "grok", "cookie_header": "sso=a; sso-rw=b"}
    assert cs.validate_payload(good) is good
    for bad in (
        {**good, "schema": 2},
        {**good, "provider": "claude"},
        {**good, "cookie_header": "sso=a\r\nX: y"},
        {**good, "cookie_header": ""},
        {**good, "provider": "cursor"},
        {**good, "provider": "cursor", "cookie_header": "WorkosCursorSessionToken="},
        {**good, "cookie_header": "foo=bar"},
        {**good, "cookie_header": "my_sso=1"},
        {**good, "cookie_header": "foo=sso"},
    ):
        with pytest.raises(cs.CookieSyncError):
            cs.validate_payload(bad)


def test_grok_header_skips_expired_and_control_char_cookies():
    jar = CookieJar()
    jar.set_cookie(_cookie("sso", "expired", ".grok.com", 1000))
    jar.set_cookie(_cookie("sso-rw", "tab\tbad", ".grok.com", 2000000000))
    assert cs.grok_header_from_jar(jar, now=2000.0) is None


def test_remote_command_is_quoted_and_provider_restricted():
    cmd = cs.remote_write_command("/var/lib/my drop", "grok")
    assert "'/var/lib/my drop/grok.json'" in cmd
    assert cmd.startswith("umask 007 && cat > ")
    assert "rm -f '/var/lib/my drop/.grok.tmp'" in cmd
    with pytest.raises(cs.CookieSyncError):
        cs.remote_write_command("/x", "../etc")
    with pytest.raises(cs.CookieSyncError):
        cs.remote_write_command("/x", "cursor")
    with pytest.raises(cs.CookieSyncError):
        cs.remote_write_command("", "grok")
    with pytest.raises(cs.CookieSyncError):
        cs.remote_write_command("/x\n/y", "grok")


def test_macos_platform_guards(monkeypatch):
    monkeypatch.setattr(cs, "_is_macos", lambda: False)
    with pytest.raises(cs.CookieSyncError, match="Chrome on the Mac"):
        cs.extract_grok()


def test_ingest_rejects_symlink_and_oversized_drop(tmp_path: Path, monkeypatch):
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    drop = tmp_path / "drop"
    drop.mkdir()
    victim = tmp_path / "victim.txt"
    victim.write_text("keep me intact")
    (drop / "grok.json").symlink_to(victim)
    (drop / "cursor.json").symlink_to(victim)

    results = cs.ingest(drop)

    assert "symlink" in results["grok"]
    assert results["cursor"] == "retired: shredded without applying"
    assert victim.read_text() == "keep me intact"
    assert not (drop / "grok.json").is_symlink()
    assert not (drop / "cursor.json").is_symlink()

    (drop / "grok.json").write_text("x" * (cs._MAX_DROP_BYTES + 1))
    results = cs.ingest(drop)
    assert "maximum allowed size" in results["grok"]
    assert not (drop / "grok.json").exists()


def test_run_status_handles_unknown_expiry_and_corrupt_file(tmp_path: Path, monkeypatch, capsys):
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    path = cs.status_path()
    path.parent.mkdir(parents=True)
    path.write_text(
        json.dumps({"grok": {"applied_at": "2026-11-28T00:00:00Z", "expires_at": None, "source": "chrome"}})
    )
    assert cs.run_sync_cookies_command(["status"]) == 0
    out = capsys.readouterr().out
    assert "grok: applied 2026-11-28T00:00:00Z from chrome, expires unknown" in out
    assert "cursor:" not in out

    path.write_text("{corrupt")
    assert cs.run_sync_cookies_command(["status"]) == 1
    assert "could not read cookie sync status" in capsys.readouterr().err


def test_ingest_applies_via_stdin_shreds_and_records_status(tmp_path: Path, monkeypatch):
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    drop = tmp_path / "drop"
    drop.mkdir()
    secret = "sso=SECRETVALUE; sso-rw=SECRETVALUE2"
    (drop / "grok.json").write_text(
        json.dumps(
            {
                "schema": 1,
                "provider": "grok",
                "cookie_header": secret,
                "expires_at": "2027-01-01T00:00:00Z",
                "source": "chrome:Default",
            }
        )
    )
    (drop / "cursor.json").write_text("{legacy")
    fake = tmp_path / "codexbar"
    out = tmp_path / "stdin.txt"
    fake.write_text(f'#!/bin/sh\necho "$@" > {tmp_path}/argv.txt\ncat > {out}\n')
    fake.chmod(0o755)

    results = cs.ingest(drop, codexbar=str(fake))

    assert results["grok"] == "applied"
    assert results["cursor"] == "retired: shredded without applying"
    assert out.read_text() == secret
    assert "SECRETVALUE" not in (tmp_path / "argv.txt").read_text()
    assert not (drop / "grok.json").exists()
    assert not (drop / "cursor.json").exists()
    status = json.loads(cs.status_path().read_text())
    assert status["grok"]["expires_at"] == "2027-01-01T00:00:00Z"
    assert "cursor" not in status
    assert "SECRETVALUE" not in cs.status_path().read_text()
    assert oct(cs.status_path().stat().st_mode & 0o777) == "0o600"


def test_run_ingest_shreds_retired_cursor_drop_with_zero_exit(tmp_path: Path, capsys):
    drop = tmp_path / "drop"
    drop.mkdir()
    (drop / "cursor.json").write_text('{"provider": "cursor", "cookie_header": "WorkosCursorSessionToken=secret"}')
    rc = cs.run_sync_cookies_command(["ingest", "--drop-dir", str(drop)])
    out = capsys.readouterr().out
    assert rc == 0
    assert "cursor: retired: shredded without applying" in out
    assert not (drop / "cursor.json").exists()


def test_ingest_missing_dir_is_noop(tmp_path: Path):
    assert cs.ingest(tmp_path / "nope") == {}


def test_push_dry_run_sends_nothing(monkeypatch, capsys):
    monkeypatch.setattr(
        cs,
        "extract_grok",
        lambda profile=None: {
            "provider": "grok",
            "cookie_header": "sso=SECRETVALUE; sso-rw=SECRETVALUE2",
            "expires_at": "2027-01-01T00:00:00Z",
            "source": "chrome:Default",
        },
    )
    monkeypatch.setattr(cs, "push_payload", lambda *a, **k: pytest.fail("must not push"))
    rc = cs.run_sync_cookies_command(["push", "--to", "h", "--dry-run"])
    captured = capsys.readouterr()
    assert rc == 0
    assert "grok: extracted from chrome:Default" in captured.out
    assert "SECRETVALUE" not in captured.out + captured.err
    assert "cursor" not in captured.out + captured.err

    monkeypatch.setattr(
        cs, "extract_grok", lambda profile=None: (_ for _ in ()).throw(cs.CookieSyncError("no session"))
    )
    rc_fail = cs.run_sync_cookies_command(["push", "--to", "h", "--dry-run"])
    captured_fail = capsys.readouterr()
    assert rc_fail == 1
    assert "grok: skipped - no session" in captured_fail.err
