from __future__ import annotations

from http.cookiejar import Cookie, CookieJar
from pathlib import Path

from aiuse import cli
from aiuse.collectors.opencode_zen import _SESSION_COOKIE
from aiuse.credentials import CredentialError, _cookie_header_for_opencode, _require_muse_session_cookie


def _cookie(name: str, value: str, domain: str) -> Cookie:
    return Cookie(
        version=0,
        name=name,
        value=value,
        port=None,
        port_specified=False,
        domain=domain,
        domain_specified=True,
        domain_initial_dot=domain.startswith("."),
        path="/",
        path_specified=True,
        secure=True,
        expires=None,
        discard=True,
        comment=None,
        comment_url=None,
        rest={},
        rfc2109=False,
    )


def test_cookie_header_is_scoped_to_opencode():
    jar = CookieJar()
    jar.set_cookie(_cookie(_SESSION_COOKIE, "good", ".opencode.ai"))
    jar.set_cookie(_cookie("unrelated", "nope", ".example.com"))

    assert _cookie_header_for_opencode(jar) == f"{_SESSION_COOKIE}=good"


def test_cookie_header_requires_the_console_session_cookie():
    jar = CookieJar()
    jar.set_cookie(_cookie("auth", "legacy", ".opencode.ai"))

    try:
        _cookie_header_for_opencode(jar)
    except CredentialError as exc:
        assert _SESSION_COOKIE in str(exc)
        assert "https://opencode.ai/console/" in str(exc)
    else:
        raise AssertionError("the legacy site cookie alone must not be accepted")


def test_cookie_header_rejects_missing_opencode_cookie():
    jar = CookieJar()
    jar.set_cookie(_cookie("unrelated", "nope", ".example.com"))

    try:
        _cookie_header_for_opencode(jar)
    except CredentialError as exc:
        assert "no OpenCode cookies" in str(exc)
    else:
        raise AssertionError("unrelated browser cookies must never be accepted")


def test_muse_session_accepts_the_current_dashboard_cookie():
    _require_muse_session_cookie({"llama_dev_sess"})


def test_muse_session_still_accepts_older_cookie_names():
    _require_muse_session_cookie({"llm_sess"})
    _require_muse_session_cookie({"dh_sess"})


def test_muse_chat_and_facebook_cookies_are_not_a_model_api_session():
    try:
        _require_muse_session_cookie({"hatch_sess", "c_user", "xs"})
    except CredentialError as exc:
        assert "llama_dev_sess" in str(exc)
        assert "https://muse.ai" in str(exc)
    else:
        raise AssertionError("muse.ai and Facebook cookies must not pass the Model API gate")


def test_credential_refresh_dry_run_validates_without_writing(monkeypatch, capsys):
    validated: list[str] = []
    monkeypatch.setattr("aiuse.credentials._chrome_cookie_header", lambda _profile: "session=secret")
    monkeypatch.setattr(
        "aiuse.credentials._validate_opencode_zen_cookie",
        lambda cookie, *, timeout: validated.append(f"{cookie}:{timeout}"),
    )
    monkeypatch.setattr(
        "aiuse.credentials._save_with_secretspec",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(AssertionError("must not save in dry run")),
    )

    code = cli.main(["credential", "refresh", "opencode-zen", "--dry-run", "--timeout", "7"])

    assert code == 0
    assert validated == ["session=secret:7.0"]
    output = capsys.readouterr().out
    assert "Validated" in output
    assert "secret" not in output


def test_credential_refresh_confirms_before_replacing(monkeypatch, capsys):
    monkeypatch.setattr("aiuse.credentials._chrome_cookie_header", lambda _profile: "session=secret")
    monkeypatch.setattr("aiuse.credentials._validate_opencode_zen_cookie", lambda *_args, **_kwargs: None)
    monkeypatch.setattr("builtins.input", lambda _prompt: "no")
    monkeypatch.setattr(
        "aiuse.credentials._save_with_secretspec",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(AssertionError("must not save without confirmation")),
    )

    assert cli.main(["credential", "refresh", "opencode-zen"]) == 0
    assert "not changed" in capsys.readouterr().out


def test_credential_refresh_saves_only_after_validation(monkeypatch, capsys, tmp_path):
    events: list[object] = []
    manifest = tmp_path / "secretspec.toml"
    manifest.write_text("[project]\nname = 'test'\n")
    monkeypatch.setattr("aiuse.credentials._chrome_cookie_header", lambda _profile: "session=secret")
    monkeypatch.setattr(
        "aiuse.credentials._validate_opencode_zen_cookie",
        lambda cookie, *, timeout: events.append(("validate", cookie, timeout)),
    )
    monkeypatch.setattr(
        "aiuse.credentials._save_with_secretspec",
        lambda secret, *, manifest, timeout: events.append(("save", secret, manifest, timeout)),
    )

    code = cli.main(
        [
            "credential",
            "refresh",
            "opencode-zen",
            "--yes",
            "--secretspec-file",
            str(manifest),
        ]
    )

    assert code == 0
    assert events == [
        ("validate", "session=secret", 10.0),
        ("save", "session=secret", Path(manifest), 10.0),
    ]
    output = capsys.readouterr().out
    assert "saved it to SecretSpec" in output
    assert "secret" not in output


def test_credential_refresh_creates_default_manifest_after_validation(monkeypatch, tmp_path):
    manifest = tmp_path / "aiuse" / "secretspec.toml"
    seen: list[Path] = []
    monkeypatch.setattr("aiuse.credentials.default_manifest_path", lambda: manifest)
    monkeypatch.setattr("aiuse.credentials._chrome_cookie_header", lambda _profile: "session=secret")
    monkeypatch.setattr("aiuse.credentials._validate_opencode_zen_cookie", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(
        "aiuse.credentials._save_with_secretspec",
        lambda _secret, *, manifest, timeout: seen.append(manifest),
    )

    assert cli.main(["credential", "refresh", "opencode-zen", "--yes"]) == 0
    assert seen == [manifest]
    text = manifest.read_text()
    assert "OPENCODE_ZEN_COOKIE" in text
    assert "session=secret" not in text


def test_credential_refresh_does_not_save_after_validation_failure(monkeypatch, capsys):
    monkeypatch.setattr("aiuse.credentials._chrome_cookie_header", lambda _profile: "session=secret")
    monkeypatch.setattr(
        "aiuse.credentials._validate_opencode_zen_cookie",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(CredentialError("not authenticated")),
    )
    monkeypatch.setattr(
        "aiuse.credentials._save_with_secretspec",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(AssertionError("must not save invalid cookie")),
    )

    assert cli.main(["credential", "refresh", "opencode-zen", "--yes"]) == 1
    captured = capsys.readouterr()
    assert "not authenticated" in captured.err
    assert "secret" not in captured.err


import errno
import math
import subprocess
import sys
import types
from fractions import Fraction

import pytest

from aiuse import credentials as creds


def test_clean_text_strips_controls_and_folds_whitespace():
    assert creds._clean_text("  bad\x00\x1b[31m\tline1\r\n  line2\x7f\x85\x9f!  ") == "bad[31m line1 line2!"


@pytest.mark.parametrize(
    "bad_timeout",
    [
        0,
        0.0,
        -1,
        -0.5,
        300.01,
        301,
        math.nan,
        math.inf,
        -math.inf,
        True,
        False,
        "10",
        None,
        10**400,
    ],
)
def test_validate_timeout_rejects_invalid_values(bad_timeout):
    with pytest.raises(CredentialError, match="positive and finite"):
        creds._validate_timeout(bad_timeout)


def test_validate_timeout_accepts_valid_reals():
    assert creds._validate_timeout(10) == 10.0
    assert creds._validate_timeout(300.0) == 300.0
    assert creds._validate_timeout(Fraction(1, 2)) == 0.5


@pytest.mark.parametrize("raw_timeout", ["nan", "inf", "-inf", "0", "-1", "301"])
def test_cli_rejects_invalid_timeout_for_both_providers(monkeypatch, capsys, raw_timeout):
    monkeypatch.setattr(
        "aiuse.credentials._chrome_cookie_header",
        lambda _profile: (_ for _ in ()).throw(AssertionError("should fail before reading cookies")),
    )
    monkeypatch.setattr(
        "aiuse.credentials._chrome_cookie_header_for_muse",
        lambda _profile: (_ for _ in ()).throw(AssertionError("should fail before reading cookies")),
    )
    for provider in ("opencode-zen", "muse"):
        assert cli.main(["credential", "refresh", provider, "--dry-run", f"--timeout={raw_timeout}"]) == 1
        assert "positive and finite" in capsys.readouterr().err


@pytest.mark.parametrize(
    "bad_profile",
    [
        "",
        "   ",
        " Default",
        "Default ",
        ".",
        "..",
        "../Default",
        "Profile/1",
        "Profile\\1",
        "Default\x00",
        "Default\n",
        "Default\x1b",
        "Default\x7f",
        "Default\x85",
        "-Default",
        "--profile",
        123,
        None,
    ],
)
def test_validate_profile_rejects_invalid_names(bad_profile):
    with pytest.raises(CredentialError, match="profile directory name"):
        creds._validate_profile(bad_profile)


def test_validate_profile_accepts_valid_names():
    assert creds._validate_profile("Default") == "Default"
    assert creds._validate_profile("Profile 1") == "Profile 1"


def test_validate_manifest_path_guards(monkeypatch, tmp_path):
    valid = tmp_path / "secretspec.toml"
    assert creds._validate_manifest_path(valid) == valid
    assert creds._validate_manifest_path(str(valid)) == valid

    for bad in (b"secretspec.toml", bytearray(b"secretspec.toml"), "", "   ", "bad\x00path", 123, None):
        with pytest.raises(CredentialError, match="manifest path is invalid"):
            creds._validate_manifest_path(bad)

    def _raise_runtime(_self: Path) -> Path:
        raise RuntimeError("no home")

    monkeypatch.setattr(Path, "expanduser", _raise_runtime)
    with pytest.raises(CredentialError, match="manifest path is invalid"):
        creds._validate_manifest_path("~/secretspec.toml")

    monkeypatch.setattr(Path, "expanduser", lambda self: self)
    for unexpanded in ("~", "~/secretspec.toml"):
        with pytest.raises(CredentialError, match="manifest path is invalid"):
            creds._validate_manifest_path(unexpanded)


def test_extract_cookie_pair_and_opencode_filtering():
    good_none = types.SimpleNamespace(domain=".opencode.ai", name=_SESSION_COOKIE, value=None)
    assert creds._extract_cookie_pair(good_none) == ("opencode.ai", _SESSION_COOKIE, "")

    bad_items = [
        types.SimpleNamespace(domain=None, name="a", value="b"),
        types.SimpleNamespace(domain=".opencode.ai", name="", value="b"),
        types.SimpleNamespace(domain=".opencode.ai", name=123, value="b"),
        types.SimpleNamespace(domain=".opencode.ai", name="a", value=123),
        types.SimpleNamespace(domain=".opencode.ai", name="a;b", value="v"),
        types.SimpleNamespace(domain=".opencode.ai", name="a=b", value="v"),
        types.SimpleNamespace(domain=".opencode.ai", name="a\x00b", value="v"),
        types.SimpleNamespace(domain=".opencode.ai", name="a\x1b", value="v"),
        types.SimpleNamespace(domain=".opencode.ai", name="a\x7f", value="v"),
        types.SimpleNamespace(domain=".opencode.ai", name="a\x85", value="v"),
        types.SimpleNamespace(domain=".opencode.ai", name="a", value="v;x"),
        types.SimpleNamespace(domain=".opencode.ai", name="a", value="v\r\n"),
        types.SimpleNamespace(domain=".opencode.ai", name="a", value="v\x00"),
        types.SimpleNamespace(domain=".opencode.ai", name="a", value="v\x9f"),
    ]
    for item in bad_items:
        assert creds._extract_cookie_pair(item) is None

    jar = CookieJar()
    jar.set_cookie(_cookie(_SESSION_COOKIE, "valid-token", ".opencode.ai"))
    jar.set_cookie(_cookie("bad_ctrl", "val\x07x", ".opencode.ai"))
    jar.set_cookie(_cookie("bad_semi", "val;x", ".opencode.ai"))
    jar.set_cookie(_cookie("bad\nname", "val", ".opencode.ai"))
    assert _cookie_header_for_opencode(jar) == f"{_SESSION_COOKIE}=valid-token"


def test_muse_cookie_header_skips_invalid_items_and_symlinks(monkeypatch, tmp_path):
    chrome_root = tmp_path / "chrome"
    cookies_file = chrome_root / "Default" / "Network" / "Cookies"
    cookies_file.parent.mkdir(parents=True)
    cookies_file.write_text("sqlite")
    monkeypatch.setattr(creds, "_CHROME_ROOT", chrome_root)

    fake_module = types.ModuleType("browser_cookie3")

    def _fake_chrome(*, cookie_file: str, domain_name: str):
        assert cookie_file == str(cookies_file)
        if domain_name == "dev.meta.ai":
            return [
                types.SimpleNamespace(domain=".dev.meta.ai", name="", value="skip"),
                types.SimpleNamespace(domain=".dev.meta.ai", name="bad", value=42),
                types.SimpleNamespace(domain=".dev.meta.ai", name="ctrl", value="a\x1bx"),
                types.SimpleNamespace(domain=".dev.meta.ai", name="llama_dev_sess", value="muse-ok"),
            ]
        return []

    setattr(fake_module, "chrome", _fake_chrome)
    monkeypatch.setitem(sys.modules, "browser_cookie3", fake_module)

    assert creds._chrome_cookie_header_for_muse("Default") == "llama_dev_sess=muse-ok"

    # Symlink cookie DB must be rejected.
    target = tmp_path / "real_cookies"
    target.write_text("real")
    symlink_dir = chrome_root / "Profile 2" / "Network"
    symlink_dir.mkdir(parents=True)
    (symlink_dir / "Cookies").symlink_to(target)
    with pytest.raises(CredentialError, match="not found"):
        creds._chrome_cookie_header_for_muse("Profile 2")


def test_is_regular_file_handles_symlink_dir_and_oserror(monkeypatch, tmp_path):
    regular = tmp_path / "file.toml"
    regular.write_text("ok")
    assert creds._is_regular_file(regular) is True

    link = tmp_path / "link.toml"
    link.symlink_to(regular)
    assert creds._is_regular_file(link) is False

    assert creds._is_regular_file(tmp_path) is False
    assert creds._is_regular_file(tmp_path / "missing.toml") is False

    def _boom(*_args: object, **_kwargs: object):
        raise OSError("permission denied")

    monkeypatch.setattr(Path, "lstat", _boom)
    assert creds._is_regular_file(regular) is False


def test_chrome_root_none_raises_credential_error(monkeypatch):
    def _no_home() -> Path:
        raise RuntimeError("HOME unset")

    monkeypatch.setattr(Path, "home", _no_home)
    assert creds._default_chrome_root() is None

    monkeypatch.setattr(creds, "_CHROME_ROOT", None)
    with pytest.raises(CredentialError, match="could not resolve home directory"):
        creds._chrome_cookie_file("Default")


def test_cli_dry_run_skips_default_manifest_resolution(monkeypatch, capsys):
    def _no_home() -> Path:
        raise RuntimeError("HOME unset")

    monkeypatch.setattr("aiuse.credentials.default_manifest_path", _no_home)
    monkeypatch.setattr("aiuse.credentials._chrome_cookie_header", lambda _profile: "session=tok")
    monkeypatch.setattr("aiuse.credentials._validate_opencode_zen_cookie", lambda *_a, **_kw: None)
    assert cli.main(["credential", "refresh", "opencode-zen", "--dry-run"]) == 0
    assert "not changed" in capsys.readouterr().out


@pytest.mark.parametrize(
    ("provider", "cookie_fn", "validate_fn", "save_fn"),
    [
        (
            "opencode-zen",
            "aiuse.credentials._chrome_cookie_header",
            "aiuse.credentials._validate_opencode_zen_cookie",
            "aiuse.credentials._save_with_secretspec",
        ),
        (
            "muse",
            "aiuse.credentials._chrome_cookie_header_for_muse",
            "aiuse.credentials._validate_muse_cookie",
            "aiuse.credentials._save_with_secretspec_for_muse",
        ),
    ],
)
def test_cli_eof_on_prompt_leaves_secretspec_unchanged(monkeypatch, capsys, provider, cookie_fn, validate_fn, save_fn):
    monkeypatch.setattr(cookie_fn, lambda _profile: "session=tok")
    monkeypatch.setattr(validate_fn, lambda *_a, **_kw: None)
    monkeypatch.setattr("builtins.input", lambda _prompt: (_ for _ in ()).throw(EOFError()))
    monkeypatch.setattr(
        save_fn,
        lambda *_a, **_kw: (_ for _ in ()).throw(AssertionError("must not save on EOF")),
    )
    assert cli.main(["credential", "refresh", provider]) == 0
    assert "not changed" in capsys.readouterr().out


def test_cli_keyboard_interrupt_returns_130(monkeypatch):
    monkeypatch.setattr(
        "aiuse.credentials._chrome_cookie_header",
        lambda _profile: (_ for _ in ()).throw(KeyboardInterrupt()),
    )
    assert cli.main(["credential", "refresh", "opencode-zen", "--yes"]) == 130


@pytest.mark.parametrize(
    ("provider", "cookie_fn", "validate_fn", "save_fn"),
    [
        (
            "opencode-zen",
            "aiuse.credentials._chrome_cookie_header",
            "aiuse.credentials._validate_opencode_zen_cookie",
            "aiuse.credentials._save_with_secretspec",
        ),
        (
            "muse",
            "aiuse.credentials._chrome_cookie_header_for_muse",
            "aiuse.credentials._validate_muse_cookie",
            "aiuse.credentials._save_with_secretspec_for_muse",
        ),
    ],
)
def test_cli_ensure_manifest_oserror_returns_1_sanitized(
    monkeypatch, capsys, tmp_path, provider, cookie_fn, validate_fn, save_fn
):
    manifest = tmp_path / "secretspec.toml"
    monkeypatch.setattr(cookie_fn, lambda _profile: "session=tok-value")
    monkeypatch.setattr(validate_fn, lambda *_a, **_kw: None)
    monkeypatch.setattr(
        "aiuse.credentials.ensure_manifest",
        lambda _path: (_ for _ in ()).throw(OSError("disk full\x1b[31m\nretry")),
    )
    monkeypatch.setattr(
        save_fn,
        lambda *_a, **_kw: (_ for _ in ()).throw(AssertionError("must not save after ensure_manifest error")),
    )
    assert cli.main(["credential", "refresh", provider, "--yes", "--secretspec-file", str(manifest)]) == 1
    err = capsys.readouterr().err
    assert "credential refresh failed: disk full[31m retry" in err
    assert "\x1b" not in err
    assert "tok-value" not in err


def test_pty_rejects_control_char_secret_without_opening_pty(monkeypatch, tmp_path):
    manifest = tmp_path / "secretspec.toml"
    manifest.write_text("[project]\nname = 'test'\n")
    sentinel = "cookie-sentinel\x00value"
    monkeypatch.setattr(creds.shutil, "which", lambda _name: "/usr/bin/secretspec")
    monkeypatch.setattr(
        creds.pty,
        "openpty",
        lambda: (_ for _ in ()).throw(AssertionError("openpty must not be called")),
    )
    with pytest.raises(CredentialError, match="unsupported control characters") as exc_info:
        creds._save_with_secretspec(sentinel, manifest=manifest, timeout=5.0)
    assert sentinel not in str(exc_info.value)
    assert "cookie-sentinel" not in str(exc_info.value)


@pytest.mark.parametrize("exc_factory", [lambda: OSError("spawn failed"), lambda: ValueError("bad arg")])
def test_pty_closes_master_and_slave_when_popen_fails(monkeypatch, tmp_path, exc_factory):
    manifest = tmp_path / "secretspec.toml"
    manifest.write_text("[project]\nname = 'test'\n")
    closed: list[int] = []
    monkeypatch.setattr(creds.shutil, "which", lambda _name: "/usr/bin/secretspec")
    monkeypatch.setattr(creds.pty, "openpty", lambda: (101, 202))
    monkeypatch.setattr(creds.os, "close", lambda fd: closed.append(fd))
    monkeypatch.setattr(
        creds.subprocess,
        "Popen",
        lambda *_a, **_kw: (_ for _ in ()).throw(exc_factory()),
    )

    with pytest.raises(CredentialError, match="could not start SecretSpec"):
        creds._save_with_secretspec_for_muse("session=ok", manifest=manifest, timeout=5.0)

    assert sorted(closed) == [101, 202]


def test_pty_timeout_terminates_kills_and_reaps_process(monkeypatch, tmp_path):
    manifest = tmp_path / "secretspec.toml"
    manifest.write_text("[project]\nname = 'test'\n")
    closed: list[int] = []
    actions: list[str] = []
    wait_calls = 0

    class _HungProcess:
        returncode: int | None = None

        def poll(self) -> int | None:
            return None

        def terminate(self) -> None:
            actions.append("terminate")

        def kill(self) -> None:
            actions.append("kill")

        def wait(self, *, timeout: float) -> int:
            nonlocal wait_calls
            wait_calls += 1
            actions.append(f"wait:{timeout}")
            if wait_calls == 1:
                raise subprocess.TimeoutExpired(cmd="secretspec", timeout=timeout)
            self.returncode = -9
            return -9

    monkeypatch.setattr(creds.shutil, "which", lambda _name: "/usr/bin/secretspec")
    monkeypatch.setattr(creds.pty, "openpty", lambda: (11, 22))
    monkeypatch.setattr(creds.os, "close", lambda fd: closed.append(fd))
    monkeypatch.setattr(creds.subprocess, "Popen", lambda *_a, **_kw: _HungProcess())
    monkeypatch.setattr(creds.select, "select", lambda *_a, **_kw: ([], [], []))
    times = iter([0.0, 10.0])
    monkeypatch.setattr(creds.time, "monotonic", lambda: next(times))

    with pytest.raises(CredentialError, match="before the timeout"):
        creds._save_with_secretspec("session=ok", manifest=manifest, timeout=1.0)

    assert actions == ["terminate", "wait:1", "kill", "wait:1"]
    assert sorted(closed) == [11, 22]


def test_pty_write_oserror_does_not_leak_secret(monkeypatch, capsys, tmp_path):
    manifest = tmp_path / "secretspec.toml"
    manifest.write_text("[project]\nname = 'test'\n")
    secret_val = "session=super-private-cookie-xyz"
    closed: list[int] = []

    class _PromptProcess:
        returncode: int | None = None

        def poll(self) -> int | None:
            return self.returncode

        def terminate(self) -> None:
            self.returncode = -15

        def kill(self) -> None:
            self.returncode = -9

        def wait(self, *, timeout: float) -> int:
            return -15

    monkeypatch.setattr(creds.shutil, "which", lambda _name: "/usr/bin/secretspec")
    monkeypatch.setattr(creds.pty, "openpty", lambda: (31, 42))
    monkeypatch.setattr(creds.os, "close", lambda fd: closed.append(fd))
    monkeypatch.setattr(creds.subprocess, "Popen", lambda *_a, **_kw: _PromptProcess())
    monkeypatch.setattr(creds.select, "select", lambda *_a, **_kw: ([31], [], []))
    monkeypatch.setattr(creds.os, "read", lambda _fd, _n: b"Enter value: ")

    def _fail_write(_fd: int, data: bytes) -> int:
        raise OSError(errno.EPIPE, f"broken pipe while writing {data!r}")

    monkeypatch.setattr(creds.os, "write", _fail_write)
    monkeypatch.setattr("aiuse.credentials._chrome_cookie_header", lambda _profile: secret_val)
    monkeypatch.setattr("aiuse.credentials._validate_opencode_zen_cookie", lambda *_a, **_kw: None)

    code = cli.main(["credential", "refresh", "opencode-zen", "--yes", "--secretspec-file", str(manifest)])
    captured = capsys.readouterr()
    assert code == 1
    assert "could not communicate with SecretSpec (BrokenPipeError)" in captured.err
    assert secret_val not in captured.err
    assert "super-private-cookie-xyz" not in captured.err
    assert secret_val not in captured.out
    assert sorted(closed) == [31, 42]


def test_pty_handles_short_writes_and_select_error(monkeypatch, tmp_path):
    manifest = tmp_path / "secretspec.toml"
    manifest.write_text("[project]\nname = 'test'\n")
    secret_val = "session=short-write-test"
    written_chunks: list[bytes] = []
    closed: list[int] = []

    class _DoneProcess:
        def __init__(self) -> None:
            self.returncode: int | None = None
            self.polls = 0

        def poll(self) -> int | None:
            self.polls += 1
            if self.polls >= 2:
                self.returncode = 0
            return self.returncode

        def terminate(self) -> None:
            self.returncode = -15

        def kill(self) -> None:
            self.returncode = -9

        def wait(self, *, timeout: float) -> int:
            return 0

    def _short_write(_fd: int, data: bytes) -> int:
        part = data[:5]
        written_chunks.append(part)
        return len(part)

    monkeypatch.setattr(creds.shutil, "which", lambda _name: "/usr/bin/secretspec")
    monkeypatch.setattr(creds.pty, "openpty", lambda: (51, 62))
    monkeypatch.setattr(creds.os, "close", lambda fd: closed.append(fd))
    monkeypatch.setattr(creds.subprocess, "Popen", lambda *_a, **_kw: _DoneProcess())
    monkeypatch.setattr(creds.select, "select", lambda *_a, **_kw: ([51], [], []))
    monkeypatch.setattr(creds.os, "read", lambda _fd, _n: b"Enter value: ")
    monkeypatch.setattr(creds.os, "write", _short_write)

    creds._save_with_secretspec(secret_val, manifest=manifest, timeout=5.0)
    assert b"".join(written_chunks) == secret_val.encode("utf-8") + b"\n"
    assert len(written_chunks) > 1
    assert sorted(closed) == [51, 62]

    closed.clear()
    monkeypatch.setattr(creds.subprocess, "Popen", lambda *_a, **_kw: _DoneProcess())
    monkeypatch.setattr(
        creds.select,
        "select",
        lambda *_a, **_kw: (_ for _ in ()).throw(ValueError("bad fd")),
    )
    with pytest.raises(CredentialError, match="could not communicate with SecretSpec"):
        creds._save_with_secretspec(secret_val, manifest=manifest, timeout=5.0)
    assert sorted(closed) == [51, 62]


@pytest.mark.parametrize("exc_factory", [lambda: TypeError("bad fspath"), lambda: ValueError("invalid fspath")])
def test_validate_manifest_path_rejects_bad_fspath(exc_factory):
    class _BadFspath:
        def __fspath__(self) -> str:
            raise exc_factory()

    with pytest.raises(CredentialError, match="manifest path is invalid"):
        creds._validate_manifest_path(_BadFspath())


def test_validate_manifest_path_rejects_leading_ws_empty_home_and_unexpanded_tilde(monkeypatch, tmp_path: Path):
    for raw in (" ~/secretspec.toml", "\t~", " ~user/secretspec.toml"):
        with pytest.raises(CredentialError, match="manifest path is invalid"):
            creds._validate_manifest_path(raw)

    monkeypatch.setenv("HOME", "")
    for raw in ("~", "~/secretspec.toml"):
        with pytest.raises(CredentialError, match="manifest path is invalid"):
            creds._validate_manifest_path(raw)

    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setattr(Path, "expanduser", lambda self: self)
    for raw in ("~nonexistent/secretspec.toml", "~other"):
        with pytest.raises(CredentialError, match="manifest path is invalid"):
            creds._validate_manifest_path(raw)

    monkeypatch.setattr(Path, "expanduser", lambda _self: Path("~still/unexpanded"))
    with pytest.raises(CredentialError, match="manifest path is invalid"):
        creds._validate_manifest_path("~/secretspec.toml")


def test_cli_rejects_empty_secretspec_file_without_saving(monkeypatch, capsys):
    monkeypatch.setattr("aiuse.credentials._chrome_cookie_header", lambda _profile: "session=tok")
    monkeypatch.setattr("aiuse.credentials._validate_opencode_zen_cookie", lambda *_a, **_kw: None)
    monkeypatch.setattr(
        "aiuse.credentials.ensure_manifest",
        lambda _path: (_ for _ in ()).throw(AssertionError("ensure_manifest must not be called")),
    )
    monkeypatch.setattr(
        "aiuse.credentials._save_with_secretspec",
        lambda *_a, **_kw: (_ for _ in ()).throw(AssertionError("_save_with_secretspec must not be called")),
    )
    assert cli.main(["credential", "refresh", "opencode-zen", "--yes", "--secretspec-file", ""]) == 1
    assert "manifest path is invalid" in capsys.readouterr().err
