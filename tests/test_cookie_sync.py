from __future__ import annotations

import base64
import json
import math
import os
import subprocess
import sys
import time
from http.cookiejar import Cookie, CookieJar
from pathlib import Path
from types import SimpleNamespace

import pytest

from aiuse import cookie_sync as cs


def _jwt(claims: dict) -> str:
    def enc(obj: dict) -> str:
        return base64.urlsafe_b64encode(json.dumps(obj).encode()).decode().rstrip("=")

    return f"{enc({'alg': 'none'})}.{enc(claims)}.sig"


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


def test_cursor_cookie_wraps_user_id_and_token():
    token = _jwt({"sub": "auth0|user_01ABC", "exp": time.time() + 86400})
    header, exp = cs.cursor_cookie_from_token(token + "\n")
    assert header == f"WorkosCursorSessionToken=user_01ABC%3A%3A{token}"
    assert exp > time.time()


def test_cursor_cookie_rejects_expired_and_odd_ids():
    with pytest.raises(cs.CookieSyncError, match="expired"):
        cs.cursor_cookie_from_token(_jwt({"sub": "auth0|user_1", "exp": time.time() - 5}))
    with pytest.raises(cs.CookieSyncError, match="user id"):
        cs.cursor_cookie_from_token(_jwt({"sub": "auth0|bad/../id", "exp": time.time() + 999}))
    with pytest.raises(cs.CookieSyncError):
        cs.cursor_cookie_from_token("not-a-jwt")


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
        {**good, "schema": True},
        {**good, "provider": "claude"},
        {**good, "provider": []},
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
    cmd = cs.remote_write_command("/var/lib/my drop", "cursor")
    assert "'/var/lib/my drop/cursor.json'" in cmd
    assert cmd.startswith("umask 007 && cat > ")
    assert "rm -f '/var/lib/my drop/.cursor.tmp'" in cmd
    with pytest.raises(cs.CookieSyncError):
        cs.remote_write_command("/x", "../etc")
    with pytest.raises(cs.CookieSyncError):
        cs.remote_write_command("", "cursor")
    with pytest.raises(cs.CookieSyncError):
        cs.remote_write_command("/x\n/y", "cursor")
    with pytest.raises(cs.CookieSyncError):
        cs.remote_write_command("   ", "cursor")
    bad_provider: object = []
    with pytest.raises(cs.CookieSyncError):
        cs.remote_write_command("/x", bad_provider)  # runtime type guard


def test_macos_platform_guards(monkeypatch):
    monkeypatch.setattr(cs, "_is_macos", lambda: False)
    with pytest.raises(cs.CookieSyncError, match="macOS Keychain"):
        cs.extract_cursor()
    with pytest.raises(cs.CookieSyncError, match="Chrome on the Mac"):
        cs.extract_grok()


def test_ingest_rejects_symlink_and_oversized_drop(tmp_path: Path, monkeypatch):
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    drop = tmp_path / "drop"
    drop.mkdir()
    victim = tmp_path / "victim.txt"
    victim.write_text("keep me intact")
    (drop / "grok.json").symlink_to(victim)
    (drop / "cursor.json").write_text("x" * (cs._MAX_DROP_BYTES + 1))

    results = cs.ingest(drop)

    assert "symlink" in results["grok"]
    assert victim.read_text() == "keep me intact"
    assert not (drop / "grok.json").is_symlink()
    assert "maximum allowed size" in results["cursor"]
    assert not (drop / "cursor.json").exists()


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
    assert "cursor: never synced" in out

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
    (drop / "cursor.json").write_text("{not json")
    fake = tmp_path / "codexbar"
    out = tmp_path / "stdin.txt"
    fake.write_text(f'#!/bin/sh\necho "$@" > {tmp_path}/argv.txt\ncat > {out}\n')
    fake.chmod(0o755)

    results = cs.ingest(drop, codexbar=str(fake))

    assert results["grok"] == "applied"
    assert results["cursor"].startswith("failed")
    assert out.read_text() == secret
    assert "SECRETVALUE" not in (tmp_path / "argv.txt").read_text()
    assert not (drop / "grok.json").exists() and not (drop / "cursor.json").exists()
    status = json.loads(cs.status_path().read_text())
    assert status["grok"]["expires_at"] == "2027-01-01T00:00:00Z"
    assert "SECRETVALUE" not in cs.status_path().read_text()
    assert oct(cs.status_path().stat().st_mode & 0o777) == "0o600"


def test_ingest_missing_dir_is_noop(tmp_path: Path):
    assert cs.ingest(tmp_path / "nope") == {}


def test_push_dry_run_sends_nothing(monkeypatch, capsys):
    monkeypatch.setattr(
        cs,
        "extract_cursor",
        lambda: {
            "provider": "cursor",
            "cookie_header": "WorkosCursorSessionToken=x",
            "expires_at": "2027-01-01T00:00:00Z",
            "source": "keychain",
        },
    )
    monkeypatch.setattr(
        cs, "extract_grok", lambda profile=None: (_ for _ in ()).throw(cs.CookieSyncError("no session"))
    )
    monkeypatch.setattr(cs, "push_payload", lambda *a, **k: pytest.fail("must not push"))
    rc = cs.run_sync_cookies_command(["push", "--to", "h", "--dry-run"])
    captured = capsys.readouterr()
    assert rc == 1
    assert "cursor: extracted" in captured.out and "grok: skipped - no session" in captured.err
    assert "WorkosCursorSessionToken" not in captured.out + captured.err


def test_import_and_helpers_survive_unset_and_empty_home(tmp_path: Path, monkeypatch):
    env = {k: v for k, v in os.environ.items() if k not in {"HOME", "XDG_STATE_HOME"}}
    proc = subprocess.run(
        [sys.executable, "-c", "import aiuse.cookie_sync"],
        env=env,
        capture_output=True,
        text=True,
        timeout=15,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr

    monkeypatch.delenv("XDG_STATE_HOME", raising=False)
    monkeypatch.setenv("HOME", "")
    with pytest.raises(cs.CookieSyncError, match="HOME"):
        cs._chrome_root()
    with pytest.raises(cs.CookieSyncError, match="HOME"):
        cs.status_path()
    monkeypatch.setattr(cs.shutil, "which", lambda _name: None)
    with pytest.raises(cs.CookieSyncError, match="HOME"):
        cs._codexbar_bin()

    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    assert cs.status_path() == tmp_path / "state" / "aiuse" / "cookie-sync-status.json"

    monkeypatch.delenv("HOME", raising=False)
    monkeypatch.delenv("XDG_STATE_HOME", raising=False)

    def _no_home() -> Path:
        raise RuntimeError("Could not determine home directory.")

    monkeypatch.setattr(Path, "home", _no_home)
    with pytest.raises(cs.CookieSyncError, match="HOME"):
        cs._chrome_root()
    with pytest.raises(cs.CookieSyncError, match="HOME"):
        cs.status_path()


def test_coerce_path_rejects_bad_types_control_chars_and_bad_tilde(monkeypatch):
    class BadPathLike:
        def __fspath__(self) -> str:
            raise ValueError("bad fspath")

    class BytesPathLike:
        def __fspath__(self) -> bytes:
            return b"grok.json"

    for bad in (
        b"grok.json",
        bytearray(b"x"),
        True,
        "",
        "   ",
        "a\x00b",
        "a\nb",
        "  ~/drop",
        BadPathLike(),
        BytesPathLike(),
    ):
        with pytest.raises(cs.CookieSyncError):
            cs._coerce_path(bad, "drop directory")

    monkeypatch.setenv("HOME", "")
    with pytest.raises(cs.CookieSyncError, match="HOME"):
        cs._coerce_path("~/drop", "drop directory")
    with pytest.raises(cs.CookieSyncError, match="HOME"):
        cs._coerce_path("~", "drop directory")

    monkeypatch.delenv("HOME", raising=False)
    with pytest.raises(cs.CookieSyncError, match="HOME"):
        cs._coerce_path("~/drop", "drop directory")

    monkeypatch.setenv("HOME", str(Path.cwd()))
    with pytest.raises(cs.CookieSyncError):
        cs._coerce_path("~definitely_no_such_user_xyz/drop", "drop directory")

    def _boom_expand(_self: Path) -> Path:
        raise RuntimeError("cannot expand")

    monkeypatch.setattr(Path, "expanduser", _boom_expand)
    with pytest.raises(cs.CookieSyncError):
        cs._coerce_path("~/drop", "drop directory")


def test_cursor_cookie_rejects_non_finite_bool_huge_and_nested_jwt():
    secret = "SUPERSECRETTOKENVALUE"
    for bad_exp in (True, False, math.nan, math.inf, -math.inf, 1e20, 10**400):
        if isinstance(bad_exp, float) and not math.isfinite(bad_exp):
            payload = f'{{"sub":"auth0|u1","exp":{bad_exp}}}'
            seg = base64.urlsafe_b64encode(payload.encode()).decode().rstrip("=")
            tok = f"hdr.{seg}.{secret}"
        else:
            tok = _jwt({"sub": "auth0|u1", "exp": bad_exp})
        with pytest.raises(cs.CookieSyncError) as exc_info:
            cs.cursor_cookie_from_token(tok)
        assert secret not in str(exc_info.value)

    huge = f"hdr.{secret}" + ("a" * (cs._MAX_TOKEN_BYTES + 10))
    with pytest.raises(cs.CookieSyncError, match="maximum allowed size") as exc_info:
        cs.cursor_cookie_from_token(huge)
    assert secret not in str(exc_info.value)

    good = _jwt({"sub": "auth0|u1", "exp": time.time() + 3600})
    bad_nows: tuple[object, ...] = (math.nan, math.inf, True, "bad")
    for bad_now in bad_nows:
        with pytest.raises(cs.CookieSyncError):
            cs.cursor_cookie_from_token(good, now=bad_now)  # runtime type guard

    deep_json = ("[" * 2000) + ("0") + ("]" * 2000)
    deep_seg = base64.urlsafe_b64encode(deep_json.encode()).decode().rstrip("=")
    with pytest.raises(cs.CookieSyncError) as exc_info:
        cs.cursor_cookie_from_token(f"hdr.{deep_seg}.{secret}")
    assert secret not in str(exc_info.value)

    bad_tok: object = 123
    with pytest.raises(cs.CookieSyncError):
        cs.cursor_cookie_from_token(bad_tok)  # runtime type guard


def test_grok_header_rejects_bad_jars_and_skips_malformed_items():
    for bad_jar in ({"sso": "x"}, "sso=x", b"sso=x", bytearray(b"x"), 42):
        with pytest.raises(cs.CookieSyncError):
            cs.grok_header_from_jar(bad_jar)

    with pytest.raises(cs.CookieSyncError):
        cs.grok_header_from_jar([], now=math.nan)

    items = [
        SimpleNamespace(domain=123, name="sso", value="bad", expires=2000000000),
        SimpleNamespace(domain=".grok.com", name=123, value="bad", expires=2000000000),
        SimpleNamespace(domain=".grok.com", name="sso", value=123, expires=2000000000),
        SimpleNamespace(domain=".grok.com", name="sso", value="bool_exp", expires=True),
        SimpleNamespace(domain=".grok.com", name="sso", value="nan_exp", expires=math.nan),
        SimpleNamespace(domain=".grok.com", name="sso", value="inf_exp", expires=math.inf),
        SimpleNamespace(domain=".grok.com", name="sso", value="ninf_exp", expires=-math.inf),
        SimpleNamespace(domain=".grok.com", name="sso", value="good", expires=2000000000),
    ]
    got = cs.grok_header_from_jar(items, now=1000.0)
    assert got == ("sso=good", 2000000000.0)


def test_chrome_cookie_file_rejects_traversal_and_symlinks(tmp_path: Path, monkeypatch):
    monkeypatch.setattr(cs, "_chrome_root", lambda: tmp_path)
    for bad_profile in ("", ".", "..", "a/b", "a\\b", "foo..bar", "-profile", "Default\n"):
        with pytest.raises(cs.CookieSyncError):
            cs._chrome_cookie_file(bad_profile)

    prof = tmp_path / "Default"
    prof.mkdir()
    target = tmp_path / "outside"
    target.write_text("x")
    (prof / "Cookies").symlink_to(target)
    assert cs._chrome_cookie_file("Default") is None

    (prof / "Network").mkdir()
    real = prof / "Network" / "Cookies"
    real.write_text("ok")
    assert cs._chrome_cookie_file("Default") == real


def test_push_payload_hardening_and_secret_redaction(monkeypatch):
    captured_cmd: list[str] = []
    captured_kwargs: dict[str, object] = {}

    def _fake_run(cmd, **kwargs):
        captured_cmd.extend(cmd)
        captured_kwargs.update(kwargs)
        return subprocess.CompletedProcess(cmd, 0, b"", b"")

    monkeypatch.setattr(cs.subprocess, "run", _fake_run)
    payload = {"schema": 1, "provider": "grok", "cookie_header": "sso=SECRET_ABC; sso-rw=SECRET_DEF"}
    cs.push_payload(payload, host="box.example", directory="/var/lib/drop", ssh="ssh", timeout=12.5)
    assert "--" in captured_cmd
    dash_idx = captured_cmd.index("--")
    assert captured_cmd[dash_idx + 1] == "box.example"
    assert captured_kwargs["timeout"] == 12.5

    for bad_host in ("", "   ", "-oProxyCommand=id", "box name", " box", "ssh://box", "box\n"):
        with pytest.raises(cs.CookieSyncError):
            cs.push_payload(payload, host=bad_host, directory="/var/lib/drop")

    for bad_ssh in ("", "   ", "-e", "ssh\n"):
        with pytest.raises(cs.CookieSyncError):
            cs.push_payload(payload, host="box.example", directory="/var/lib/drop", ssh=bad_ssh)

    for bad_timeout in (0, -1, math.nan, math.inf, True, cs._MAX_TIMEOUT_S + 1):
        with pytest.raises(cs.CookieSyncError):
            cs.push_payload(payload, host="box.example", directory="/var/lib/drop", timeout=bad_timeout)

    with pytest.raises(cs.CookieSyncError, match="serialized"):
        cs.push_payload(
            {"schema": 1, "provider": "grok", "cookie_header": "sso=SECRET_ABC", "bad": math.nan},
            host="box.example",
            directory="/var/lib/drop",
        )

    def _raise_os(*_args, **_kwargs):
        raise OSError("SECRET_ABC")

    monkeypatch.setattr(cs.subprocess, "run", _raise_os)
    with pytest.raises(cs.CookieSyncError) as exc_info:
        cs.push_payload(payload, host="box.example", directory="/var/lib/drop")
    assert "SECRET_ABC" not in str(exc_info.value)

    def _raise_timeout(cmd_arg, *_args, **_kwargs):
        raise subprocess.TimeoutExpired(cmd_arg, 1.0)

    monkeypatch.setattr(cs.subprocess, "run", _raise_timeout)
    with pytest.raises(cs.CookieSyncError, match="timed out"):
        cs.push_payload(payload, host="box.example", directory="/var/lib/drop")

    def _fail_echo_secret(cmd_arg, **_kwargs):
        return subprocess.CompletedProcess(cmd_arg, 1, b"", b"remote err: sso=SECRET_ABC\x07\nsecond SECRET_DEF")

    monkeypatch.setattr(cs.subprocess, "run", _fail_echo_secret)
    with pytest.raises(cs.CookieSyncError) as exc_info:
        cs.push_payload(payload, host="box.example", directory="/var/lib/drop")
    msg = str(exc_info.value)
    assert "SECRET_ABC" not in msg and "SECRET_DEF" not in msg
    assert "[redacted]" in msg


def test_apply_cookie_hardening_and_no_secret_leak(monkeypatch):
    secret = "sso=COOKIE_SECRET_99"
    for bad_provider in ("claude", 123, []):
        with pytest.raises(cs.CookieSyncError):
            cs.apply_cookie(bad_provider, secret, codexbar="codexbar")

    for bad_header in ("", "sso=a\nb", "sso=a\x00b"):
        with pytest.raises(cs.CookieSyncError):
            cs.apply_cookie("grok", bad_header, codexbar="codexbar")

    for bad_timeout in (0, -5, math.nan, math.inf, True, cs._MAX_TIMEOUT_S + 10):
        with pytest.raises(cs.CookieSyncError):
            cs.apply_cookie("grok", secret, codexbar="codexbar", timeout=bad_timeout)

    with pytest.raises(cs.CookieSyncError):
        cs.apply_cookie("grok", secret, codexbar="-bad")

    def _raise_os(*_args, **_kwargs):
        raise OSError(secret)

    monkeypatch.setattr(cs.subprocess, "run", _raise_os)
    with pytest.raises(cs.CookieSyncError) as exc_info:
        cs.apply_cookie("grok", secret, codexbar="codexbar")
    assert "COOKIE_SECRET_99" not in str(exc_info.value)

    def _raise_timeout(cmd_arg, *_args, **_kwargs):
        raise subprocess.TimeoutExpired(cmd_arg, 1.0)

    monkeypatch.setattr(cs.subprocess, "run", _raise_timeout)
    with pytest.raises(cs.CookieSyncError, match="timed out") as exc_info:
        cs.apply_cookie("grok", secret, codexbar="codexbar")
    assert "COOKIE_SECRET_99" not in str(exc_info.value)


def test_shred_passes_double_dash_refuses_symlink_and_caps_overwrite(tmp_path: Path, monkeypatch):
    victim = tmp_path / "victim.txt"
    victim.write_text("keep")
    link = tmp_path / "link.json"
    link.symlink_to(victim)
    calls: list[tuple[list[str], dict[str, object]]] = []

    def _spy_run(cmd, **kwargs):
        calls.append((cmd, kwargs))
        return subprocess.CompletedProcess(cmd, 0, b"", b"")

    monkeypatch.setattr(cs.subprocess, "run", _spy_run)
    monkeypatch.setattr(cs.shutil, "which", lambda _name: "shred")
    cs._shred(link)
    assert not link.is_symlink()
    assert victim.read_text() == "keep"
    assert calls == []

    reg = tmp_path / "-weird.json"
    reg.write_bytes(b"data")
    cs._shred(reg)
    assert len(calls) == 1
    cmd, kwargs = calls[0]
    assert cmd[:3] == ["shred", "-u", "--"]
    assert cmd[3] == str(reg)
    assert kwargs["stdin"] == subprocess.DEVNULL
    assert kwargs["timeout"] == cs._SHRED_TIMEOUT_S

    big = tmp_path / "big.json"
    big.write_bytes(b"A" * (cs._MAX_DROP_BYTES + 1024))
    monkeypatch.setattr(cs.shutil, "which", lambda _name: None)
    written_total = 0
    real_write = os.write

    def _count_write(fd: int, data: bytes) -> int:
        nonlocal written_total
        n = real_write(fd, data)
        written_total += n
        return n

    monkeypatch.setattr(cs.os, "write", _count_write)
    cs._shred(big)
    assert not big.exists()
    assert written_total == cs._MAX_DROP_BYTES


def test_ingest_handles_fifo_non_utf8_and_nested_json(tmp_path: Path, monkeypatch):
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    drop = tmp_path / "drop"
    drop.mkdir()

    fifo = drop / "grok.json"
    if hasattr(os, "mkfifo"):
        os.mkfifo(fifo)
    else:
        pytest.skip("mkfifo unavailable")
    (drop / "cursor.json").write_bytes(b"\xff\xfeSECRET_BYTES")

    results = cs.ingest(drop)
    assert "not a regular file" in results["grok"]
    assert fifo.exists()
    assert "UTF-8" in results["cursor"]
    assert "SECRET_BYTES" not in results["cursor"]
    assert not (drop / "cursor.json").exists()

    fifo.unlink()
    secret = "SECRET_DEEP_COOKIE"
    deep = ('{"a":' * 2000) + f'"{secret}"' + ("}" * 2000)
    (drop / "grok.json").write_text(deep)
    results2 = cs.ingest(drop)
    assert results2["grok"].startswith("failed:")
    assert secret not in results2["grok"]
    assert not (drop / "grok.json").exists()

    (drop / "grok.json").write_text('{"schema":1}')

    def _raise_recursion(_raw: str, **_kwargs: object):
        raise RecursionError(secret)

    monkeypatch.setattr(cs.json, "loads", _raise_recursion)
    results3 = cs.ingest(drop)
    assert results3["grok"] == "failed: RecursionError"
    assert secret not in results3["grok"]
    assert not (drop / "grok.json").exists()


def test_record_status_refuses_symlink(tmp_path: Path, monkeypatch):
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    path = cs.status_path()
    path.parent.mkdir(parents=True)
    victim = tmp_path / "victim.json"
    victim.write_text('{"keep": true}')
    path.symlink_to(victim)

    with pytest.raises(cs.CookieSyncError, match="symlink"):
        cs._record_status("grok", {"applied_at": "2026-12-01T00:00:00Z"})
    assert victim.read_text() == '{"keep": true}'


def test_run_status_hardening(tmp_path: Path, monkeypatch, capsys):
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    path = cs.status_path()
    path.parent.mkdir(parents=True)

    path.write_text(
        json.dumps(
            {
                "grok": {
                    "applied_at": "2026-12-01T00:00:00Z\nINJECT",
                    "expires_at": 12345,
                    "source": ["bad"],
                }
            }
        )
    )
    assert cs.run_sync_cookies_command(["status"]) == 0
    out = capsys.readouterr().out
    assert "applied 2026-12-01T00:00:00Z INJECT from unknown, expires unknown" in out

    path.write_text("[]")
    assert cs.run_sync_cookies_command(["status"]) == 1
    assert "malformed" in capsys.readouterr().err

    path.write_text("x" * (cs._MAX_STATUS_BYTES + 1))
    assert cs.run_sync_cookies_command(["status"]) == 1
    assert "could not read cookie sync status" in capsys.readouterr().err

    path.unlink()
    victim = tmp_path / "secret.txt"
    victim.write_text("{}")
    path.symlink_to(victim)
    assert cs.run_sync_cookies_command(["status"]) == 1
    assert "could not read cookie sync status" in capsys.readouterr().err


def test_run_sync_cookies_command_keyboard_interrupt_and_bad_drop_dir(monkeypatch, capsys):
    def _interrupt(_args):
        raise KeyboardInterrupt

    monkeypatch.setattr(cs, "run_status", _interrupt)
    assert cs.run_sync_cookies_command(["status"]) == 130

    assert cs.run_sync_cookies_command(["ingest", "--drop-dir", "  ~/bad"]) == 1
    assert "could not ingest cookie drops" in capsys.readouterr().err


def test_cursor_cookie_rejects_pipe_only_and_empty_sub():
    for bad_sub in ("", "|", "|||"):
        with pytest.raises(cs.CookieSyncError, match="user id"):
            cs.cursor_cookie_from_token(_jwt({"sub": bad_sub, "exp": time.time() + 3600}))


def test_extract_grok_rejects_non_string_and_invalid_profile(monkeypatch):
    monkeypatch.setattr(cs, "_is_macos", lambda: True)
    monkeypatch.setitem(sys.modules, "browser_cookie3", SimpleNamespace(chrome=lambda **_k: []))
    for bad_profile in (123, "", "a/b", "..", "-Default"):
        with pytest.raises(cs.CookieSyncError, match="Chrome profile"):
            cs.extract_grok(profile=bad_profile)

    monkeypatch.setattr(cs, "_chrome_profiles", lambda: [123])
    with pytest.raises(cs.CookieSyncError, match="Chrome profile"):
        cs.extract_grok(profile=None)


def test_chrome_profiles_and_cookie_file_reject_parent_symlinks_and_oserror(tmp_path: Path, monkeypatch):
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "Cookies").write_text("outside")
    (outside / "Network").mkdir()
    (outside / "Network" / "Cookies").write_text("outside-net")

    root = tmp_path / "chrome"
    root.mkdir()
    monkeypatch.setattr(cs, "_chrome_root", lambda: root)

    # Symlinked profile directory must be skipped and rejected.
    (root / "Default").symlink_to(outside)
    assert cs._chrome_cookie_file("Default") is None
    assert cs._chrome_profiles() == []

    # Real profile directory with symlinked Network subdirectory must skip Network/Cookies.
    prof1 = root / "Profile 1"
    prof1.mkdir()
    (prof1 / "Network").symlink_to(outside / "Network")
    assert cs._chrome_profiles() == ["Profile 1"]
    assert cs._chrome_cookie_file("Profile 1") is None

    # Real Cookies file inside real profile directory succeeds.
    real_cookies = prof1 / "Cookies"
    real_cookies.write_text("ok")
    assert cs._chrome_cookie_file("Profile 1") == real_cookies

    # Symlinked Chrome root must be rejected.
    root_link = tmp_path / "chrome-link"
    root_link.symlink_to(root)
    monkeypatch.setattr(cs, "_chrome_root", lambda: root_link)
    assert cs._chrome_profiles() == []
    assert cs._chrome_cookie_file("Profile 1") is None

    # OSError from iterdir returns [] cleanly.
    monkeypatch.setattr(cs, "_chrome_root", lambda: root)

    def _boom_iterdir(_self: Path):
        raise PermissionError("denied")

    monkeypatch.setattr(Path, "iterdir", _boom_iterdir)
    assert cs._chrome_profiles() == []


def test_grok_header_caps_length_and_skips_out_of_range_finite_expiry():
    secret = "S" * (cs._MAX_HEADER + 100)
    with pytest.raises(cs.CookieSyncError, match="maximum allowed size") as exc_info:
        cs.grok_header_from_jar(
            [SimpleNamespace(domain=".grok.com", name="sso", value=secret, expires=2000000000)],
            now=1000.0,
        )
    assert secret not in str(exc_info.value)

    half = "A" * (cs._MAX_HEADER // 2 + 50)
    with pytest.raises(cs.CookieSyncError, match="maximum allowed size"):
        cs.grok_header_from_jar(
            [
                SimpleNamespace(domain=".grok.com", name="sso", value=half, expires=2000000000),
                SimpleNamespace(domain=".grok.com", name="sso-rw", value=half, expires=2000000000),
            ],
            now=1000.0,
        )

    assert (
        cs.grok_header_from_jar(
            [SimpleNamespace(domain=".grok.com", name="sso", value="v", expires=1e308)],
            now=1000.0,
        )
        is None
    )
    assert cs.grok_header_from_jar(
        [
            SimpleNamespace(domain=".grok.com", name="sso", value="bad", expires=1e308),
            SimpleNamespace(domain=".grok.com", name="sso-rw", value="good", expires=2000000000),
        ],
        now=1000.0,
    ) == ("sso-rw=good", 2000000000.0)


def test_strict_json_rejects_duplicate_keys_and_nonfinite_everywhere(tmp_path: Path, monkeypatch, capsys):
    secret = "SUPERSECRETVALUE123"
    # 1. _jwt_payload / cursor_cookie_from_token
    for raw_payload in (
        f'{{"sub":"auth0|u1","exp":2000000000,"exp":1,"note":"{secret}"}}',
        f'{{"sub":"auth0|u1","exp":NaN,"note":"{secret}"}}',
        f'{{"sub":"auth0|u1","exp":Infinity,"note":"{secret}"}}',
    ):
        seg = base64.urlsafe_b64encode(raw_payload.encode()).decode().rstrip("=")
        with pytest.raises(cs.CookieSyncError, match="JSON contains") as exc_info:
            cs.cursor_cookie_from_token(f"hdr.{seg}.{secret}")
        assert secret not in str(exc_info.value)

    # 2. _record_status preserves existing file on duplicate keys / non-finite constants
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    status = cs.status_path()
    status.parent.mkdir(parents=True)
    for bad_json in (
        '{"cursor":{"applied_at":"a"},"cursor":{"applied_at":"b"}}',
        '{"cursor":{"applied_at":"a","extra":NaN}}',
    ):
        status.write_text(bad_json)
        with pytest.raises(cs.CookieSyncError, match="JSON contains"):
            cs._record_status("grok", {"applied_at": "2026-12-01T00:00:00Z"})
        assert status.read_text() == bad_json

    # 3. ingest rejects duplicate keys / non-finite drop files without leaking secrets
    drop = tmp_path / "drop"
    drop.mkdir()
    dup_drop = f'{{"schema":1,"provider":"grok","provider":"grok","cookie_header":"sso={secret}"}}'
    nan_drop = f'{{"schema":1,"provider":"grok","cookie_header":"sso={secret}","extra":NaN}}'
    for bad_drop in (dup_drop, nan_drop):
        (drop / "grok.json").write_text(bad_drop)
        results = cs.ingest(drop)
        assert results["grok"].startswith("failed: CookieSyncError: JSON contains")
        assert secret not in results["grok"]
        assert not (drop / "grok.json").exists()

    # 4. run_status rejects duplicate keys / non-finite status files
    for bad_json in (
        '{"grok":{"applied_at":"a"},"grok":{"applied_at":"b"}}',
        '{"grok":{"applied_at":"a","extra":Infinity}}',
    ):
        status.write_text(bad_json)
        assert cs.run_sync_cookies_command(["status"]) == 1
        assert "could not read cookie sync status (CookieSyncError)" in capsys.readouterr().err


def test_record_status_preserves_existing_on_oversized_nonregular_oserror_and_recovers_corrupt(
    tmp_path: Path, monkeypatch
):
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    status = cs.status_path()
    status.parent.mkdir(parents=True)

    # Oversized status file must raise CookieSyncError without overwriting.
    oversized = "x" * (cs._MAX_STATUS_BYTES + 1)
    status.write_text(oversized)
    with pytest.raises(cs.CookieSyncError, match="maximum allowed size"):
        cs._record_status("grok", {"applied_at": "2026-12-01T00:00:00Z"})
    assert status.read_text() == oversized

    # Non-UTF-8 status file must raise CookieSyncError without overwriting.
    status.write_bytes(b"\xff\xfe")
    with pytest.raises(cs.CookieSyncError, match="UTF-8"):
        cs._record_status("grok", {"applied_at": "2026-12-01T00:00:00Z"})
    assert status.read_bytes() == b"\xff\xfe"

    # Non-regular status file (FIFO) must raise CookieSyncError.
    status.unlink()
    if hasattr(os, "mkfifo"):
        os.mkfifo(status)
        with pytest.raises(cs.CookieSyncError, match="not a regular file"):
            cs._record_status("grok", {"applied_at": "2026-12-01T00:00:00Z"})
        status.unlink()

    # Corrupt JSON still recovers cleanly.
    status.write_text("{corrupt")
    cs._record_status("grok", {"applied_at": "2026-12-01T00:00:00Z"})
    assert json.loads(status.read_text()) == {"grok": {"applied_at": "2026-12-01T00:00:00Z"}}

    # OSError while reading existing status file raises CookieSyncError without overwriting.
    original = status.read_text()

    def _raise_perm(_path: Path, _max_bytes: int) -> str:
        raise PermissionError("denied")

    monkeypatch.setattr(cs, "_read_bounded_regular", _raise_perm)
    with pytest.raises(cs.CookieSyncError, match="PermissionError"):
        cs._record_status("cursor", {"applied_at": "2026-12-02T00:00:00Z"})
    assert status.read_text() == original


def test_run_ingest_fails_closed_on_explicit_empty_drop_dir(tmp_path: Path, monkeypatch, capsys):
    env_drop = tmp_path / "env-drop"
    env_drop.mkdir()
    monkeypatch.setenv("AIUSE_COOKIE_DROP", str(env_drop))

    assert cs.run_sync_cookies_command(["ingest", "--drop-dir", ""]) == 1
    assert "could not ingest cookie drops" in capsys.readouterr().err

    assert cs.run_sync_cookies_command(["ingest"]) == 0
    assert "no pending cookie drops" in capsys.readouterr().out
