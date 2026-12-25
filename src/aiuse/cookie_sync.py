"""Sync CodexBar web-session cookies from a Mac to a headless box.

CodexBar on Linux cannot read browser or Keychain sessions, so ``cursor`` and
``grok`` fail there with "needs a Cookie header" / "No available fetch
strategy".  CodexBar has no command that exports a resolved cookie, but it does
accept one with ``codexbar config set-cookie --provider P --stdin``.

Two halves, both secret-safe (cookie values are never printed, logged, put in
argv, or left in files after ingest):

``aiuse sync-cookies push``   (Mac)
    cursor  <- ``cursor-access-token`` from the login Keychain (written by
               ``cursor-agent``), wrapped as ``WorkosCursorSessionToken``.
    grok    <- grok.com cookies (``sso``/``sso-rw``) from a Chrome profile.
    Each payload is piped over ssh into a drop directory on the box.

``aiuse sync-cookies ingest``   (box)
    Applies every pending drop file with ``codexbar config set-cookie --stdin``
    and shreds it.  The CodexBar collector calls the same ingest first, so a
    pushed cookie lands on the next ``aiuse`` run without a daemon.
"""

from __future__ import annotations

import argparse
import base64
import errno
import json
import math
import os
import re
import shlex
import shutil
import stat
import subprocess
import sys
import tempfile
import time
from collections.abc import Iterable, Mapping
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, TypeGuard

PROVIDERS = ("cursor", "grok")
SCHEMA = 1
DEFAULT_DROP_DIR = "/var/lib/aiuse-cookie-drop"
_CURSOR_KEYCHAIN_SERVICE = "cursor-access-token"
_HEADER_RE = re.compile(r"^[\x21-\x7e ]+$")  # printable ASCII, no CR/LF/tab
_MAX_HEADER = 16384
_MAX_DROP_BYTES = 65536
_MAX_TOKEN_BYTES = 64 * 1024
_MAX_STATUS_BYTES = 1 * 1024 * 1024
_MAX_TIMEOUT_S = 300.0
_SHRED_TIMEOUT_S = 10.0
_SSH_TIMEOUT_S = 60.0

_O_NOFOLLOW = getattr(os, "O_NOFOLLOW", 0)
_O_NONBLOCK = getattr(os, "O_NONBLOCK", 0)
_O_CLOEXEC = getattr(os, "O_CLOEXEC", 0)
_O_DIRECTORY = getattr(os, "O_DIRECTORY", 0)


def _is_macos() -> bool:
    return sys.platform == "darwin"


class CookieSyncError(Exception):
    """An expected failure whose text never contains a cookie value."""


# --------------------------------------------------------------------------- validation & paths


def _is_finite_number(v: object) -> TypeGuard[int | float]:
    if not isinstance(v, (int, float)) or isinstance(v, bool):
        return False
    try:
        return math.isfinite(v)
    except OverflowError:
        return False


def _has_control_chars(text: str) -> bool:
    return any(ord(c) < 32 or 0x7F <= ord(c) <= 0x9F for c in text)


def _sanitize_line(text: str, max_len: int = 240) -> str:
    cleaned = "".join(
        " " if c in "\r\n\t" else c for c in text if c in "\r\n\t" or not (ord(c) < 32 or 0x7F <= ord(c) <= 0x9F)
    )
    return cleaned[:max_len]


def _redact_secret(text: str, secret: str) -> str:
    if not secret:
        return text
    result = text.replace(secret, "[redacted]")
    for part in secret.split(";"):
        if "=" not in part:
            continue
        val = part.split("=", 1)[1].strip()
        if len(val) >= 4:
            result = result.replace(val, "[redacted]")
        if "%3A%3A" in val:
            tail = val.split("%3A%3A", 1)[1]
            if len(tail) >= 4:
                result = result.replace(tail, "[redacted]")
    return result


def _safe_home() -> Path:
    home_env = os.environ.get("HOME")
    if home_env is not None and not home_env.strip():
        raise CookieSyncError("HOME is not set")
    try:
        home = Path.home()
    except (RuntimeError, ValueError, OSError) as exc:
        raise CookieSyncError("HOME is not set") from exc
    if not str(home) or str(home).startswith("~"):
        raise CookieSyncError("HOME is not set")
    return home


def _coerce_path(value: object, label: str) -> Path:
    if isinstance(value, (bytes, bytearray, bool)) or not isinstance(value, (str, os.PathLike)):
        raise CookieSyncError(f"invalid {label}")
    try:
        raw = os.fspath(value)
    except (TypeError, ValueError) as exc:
        raise CookieSyncError(f"invalid {label}") from exc
    if not isinstance(raw, str) or not raw or not raw.strip() or _has_control_chars(raw):
        raise CookieSyncError(f"invalid {label}")
    if raw.lstrip().startswith("~") and not raw.startswith("~"):
        raise CookieSyncError(f"invalid {label}")
    if (raw == "~" or raw.startswith("~/")) and not os.environ.get("HOME", "").strip():
        raise CookieSyncError(f"HOME is not set for {label}")
    if raw.startswith("~"):
        try:
            expanded = str(Path(raw).expanduser())
        except (RuntimeError, ValueError, OSError) as exc:
            raise CookieSyncError(f"could not expand {label}") from exc
        if not expanded or expanded.startswith("~") or _has_control_chars(expanded):
            raise CookieSyncError(f"invalid {label}")
        return Path(expanded)
    return Path(raw)


def _validate_host(host: object) -> str:
    if not isinstance(host, str):
        raise CookieSyncError("invalid ssh host")
    cleaned = host.strip()
    if (
        not cleaned
        or host != cleaned
        or cleaned.startswith("-")
        or "://" in cleaned
        or _has_control_chars(cleaned)
        or any(c.isspace() for c in cleaned)
    ):
        raise CookieSyncError("invalid ssh host")
    return cleaned


def _validate_executable(bin_name: object, label: str) -> str:
    if (
        not isinstance(bin_name, str)
        or not bin_name
        or not bin_name.strip()
        or bin_name.startswith("-")
        or _has_control_chars(bin_name)
    ):
        raise CookieSyncError(f"invalid {label} executable")
    return bin_name


def _validate_timeout(timeout: object) -> float:
    if not _is_finite_number(timeout):
        raise CookieSyncError("invalid timeout")
    val = float(timeout)
    if not (0 < val <= _MAX_TIMEOUT_S):
        raise CookieSyncError("invalid timeout")
    return val


def _chrome_root() -> Path:
    return _safe_home() / "Library/Application Support/Google/Chrome"


def drop_dir() -> Path:
    raw = os.environ.get("AIUSE_COOKIE_DROP")
    return _coerce_path(raw, "AIUSE_COOKIE_DROP") if raw else Path(DEFAULT_DROP_DIR)


def status_path() -> Path:
    xdg = os.environ.get("XDG_STATE_HOME")
    base = _coerce_path(xdg, "XDG_STATE_HOME") if xdg else _safe_home() / ".local/state"
    return base / "aiuse" / "cookie-sync-status.json"


# --------------------------------------------------------------------------- helpers


def _unique_json_pairs(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    obj: dict[str, Any] = {}
    for key, value in pairs:
        if key in obj:
            raise CookieSyncError("JSON contains duplicate keys")
        obj[key] = value
    return obj


def _reject_nonfinite(_value: str) -> Any:
    raise CookieSyncError("JSON contains non-finite number")


def _jwt_payload(token: str) -> dict[str, Any]:
    if not isinstance(token, str):
        raise CookieSyncError("token is not a JWT")
    if len(token) > _MAX_TOKEN_BYTES or len(token.encode("utf-8", "replace")) > _MAX_TOKEN_BYTES:
        raise CookieSyncError("token exceeds maximum allowed size")
    parts = token.split(".")
    if len(parts) < 2:
        raise CookieSyncError("token is not a JWT")
    seg = parts[1] + "=" * (-len(parts[1]) % 4)
    try:
        data = json.loads(
            base64.urlsafe_b64decode(seg),
            object_pairs_hook=_unique_json_pairs,
            parse_constant=_reject_nonfinite,
        )
    except CookieSyncError:
        raise
    except (ValueError, TypeError, RecursionError) as exc:
        raise CookieSyncError("token payload is not valid JSON") from exc
    if not isinstance(data, dict):
        raise CookieSyncError("token payload is not an object")
    return data


def _iso(epoch: float | None) -> str | None:
    if epoch is None:
        return None
    if not _is_finite_number(epoch):
        raise CookieSyncError("invalid timestamp")
    try:
        return datetime.fromtimestamp(float(epoch), UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    except (ValueError, OverflowError, OSError) as exc:
        raise CookieSyncError("invalid timestamp") from exc


def cursor_cookie_from_token(token: str, *, now: float | None = None) -> tuple[str, float]:
    """Return ``(Cookie header, exp epoch)`` for a Cursor access-token JWT."""
    if not isinstance(token, str):
        raise CookieSyncError("token is not a JWT")
    if len(token) > _MAX_TOKEN_BYTES:
        raise CookieSyncError("token exceeds maximum allowed size")
    token = token.strip()
    if now is not None and not _is_finite_number(now):
        raise CookieSyncError("invalid current timestamp")
    claims = _jwt_payload(token)
    sub = claims.get("sub")
    exp = claims.get("exp")
    if not isinstance(sub, str) or not _is_finite_number(exp):
        raise CookieSyncError("Cursor token lacks sub/exp claims")
    exp_f = float(exp)
    _iso(exp_f)
    sub_parts = [p for p in sub.split("|") if p]
    user_id = sub_parts[-1] if sub_parts else ""
    if not re.fullmatch(r"[A-Za-z0-9._-]+", user_id):
        raise CookieSyncError("Cursor token has an unexpected user id")
    current = float(now) if now is not None else time.time()
    if exp_f - current < 60:
        raise CookieSyncError("Cursor access token is expired; open cursor-agent or Cursor on the Mac to refresh it")
    header = f"WorkosCursorSessionToken={user_id}%3A%3A{token}"
    if len(header) > _MAX_HEADER or not _HEADER_RE.match(header):
        raise CookieSyncError("Cursor token produced an invalid cookie header")
    return header, exp_f


def extract_cursor() -> dict[str, Any]:
    if not _is_macos():
        raise CookieSyncError("cursor extraction needs the macOS Keychain (run this on the Mac)")
    try:
        proc = subprocess.run(  # noqa: S603 - fixed argv
            ["/usr/bin/security", "find-generic-password", "-s", _CURSOR_KEYCHAIN_SERVICE, "-w"],
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
    except subprocess.TimeoutExpired as exc:
        raise CookieSyncError("Keychain read timed out (an access prompt may be waiting on the Mac)") from exc
    except (OSError, ValueError) as exc:
        raise CookieSyncError(f"Keychain read failed ({exc.__class__.__name__})") from exc
    token = proc.stdout.strip()
    if proc.returncode != 0 or not token:
        raise CookieSyncError("no cursor-access-token in the login Keychain; run `cursor-agent login` on the Mac")
    header, exp = cursor_cookie_from_token(token)
    return {"provider": "cursor", "cookie_header": header, "expires_at": _iso(exp), "source": "keychain:cursor-agent"}


def _is_real_dir(path: Path) -> bool:
    try:
        return stat.S_ISDIR(path.lstat().st_mode)
    except OSError:
        return False


def _validate_chrome_profile(profile: object) -> str:
    if (
        not isinstance(profile, str)
        or not profile
        or "/" in profile
        or "\\" in profile
        or ".." in profile
        or profile == "."
        or profile.startswith("-")
        or _has_control_chars(profile)
        or Path(profile).name != profile
    ):
        raise CookieSyncError("Chrome profile must be a directory name such as Default or 'Profile 1'")
    return profile


def _chrome_profiles() -> list[str]:
    root = _chrome_root()
    if not _is_real_dir(root):
        return []
    try:
        entries = list(root.iterdir())
    except OSError:
        return []
    names = [p.name for p in entries if (p.name == "Default" or p.name.startswith("Profile ")) and _is_real_dir(p)]
    return sorted(names)


def _chrome_cookie_file(profile: str) -> Path | None:
    safe_profile = _validate_chrome_profile(profile)
    root = _chrome_root()
    if not _is_real_dir(root):
        return None
    profile_dir = root / safe_profile
    if not _is_real_dir(profile_dir):
        return None
    for rel in (("Network", "Cookies"), ("Cookies",)):
        cur = profile_dir
        ok = True
        for part in rel[:-1]:
            cur = cur / part
            if not _is_real_dir(cur):
                ok = False
                break
        if not ok:
            continue
        f = cur / rel[-1]
        try:
            st = f.lstat()
        except OSError:
            continue
        if stat.S_ISREG(st.st_mode):
            return f
    return None


def grok_header_from_jar(jar: Any, *, now: float | None = None) -> tuple[str, float | None] | None:
    """Join grok.com cookies; require ``sso``/``sso-rw``.  Returns (header, earliest sso expiry)."""
    if isinstance(jar, (Mapping, str, bytes, bytearray, memoryview)) or not isinstance(jar, Iterable):
        raise CookieSyncError("cookie jar is not iterable")
    if now is not None and not _is_finite_number(now):
        raise CookieSyncError("invalid current timestamp")
    cutoff = (float(now) if now is not None else time.time()) + 60
    pairs: list[str] = []
    seen: set[str] = set()
    names: set[str] = set()
    sso_exp: list[float] = []
    for item in jar:
        raw_domain = getattr(item, "domain", None)
        raw_name = getattr(item, "name", None)
        raw_value = getattr(item, "value", None)
        raw_expires = getattr(item, "expires", None)
        if not isinstance(raw_domain, str) or not isinstance(raw_name, str) or not isinstance(raw_value, str):
            continue
        domain = raw_domain.lstrip(".").lower()
        if domain != "grok.com" and not domain.endswith(".grok.com"):
            continue
        exp_val: float | None = None
        if raw_expires is not None:
            if not _is_finite_number(raw_expires):
                continue
            exp_val = float(raw_expires)
            try:
                _iso(exp_val)
            except CookieSyncError:
                continue
            if exp_val > 0 and exp_val < cutoff:
                continue
        if (
            not raw_value
            or not raw_name
            or any(c in raw_value for c in "\r\n;")
            or any(c in raw_name for c in "\r\n;=")
        ):
            continue
        pair = f"{raw_name}={raw_value}"
        if not _HEADER_RE.match(pair):
            continue
        if raw_name in seen:
            continue
        seen.add(raw_name)
        names.add(raw_name)
        pairs.append(pair)
        if raw_name in ("sso", "sso-rw") and exp_val is not None and exp_val > 0:
            sso_exp.append(exp_val)
    if not ({"sso", "sso-rw"} & names):
        return None
    header = "; ".join(pairs)
    if len(header) > _MAX_HEADER:
        raise CookieSyncError("Grok cookie header exceeds maximum allowed size")
    return header, (min(sso_exp) if sso_exp else None)


def extract_grok(profile: str | None = None) -> dict[str, Any]:
    if not _is_macos():
        raise CookieSyncError("grok extraction reads Chrome on the Mac (run this on the Mac)")
    try:
        import browser_cookie3
    except ImportError as exc:
        raise CookieSyncError("browser-cookie3 is not installed; install the chrome-refresh extra") from exc
    candidates = [_validate_chrome_profile(profile)] if profile is not None else _chrome_profiles()
    found: list[tuple[float, str, str, float | None]] = []
    for name in candidates:
        safe_name = _validate_chrome_profile(name)
        cookie_file = _chrome_cookie_file(safe_name)
        if cookie_file is None:
            continue
        try:
            jar = browser_cookie3.chrome(cookie_file=str(cookie_file), domain_name="grok.com")
        except Exception as exc:  # noqa: BLE001 - library error text can include paths, never values
            raise CookieSyncError(f"could not read Chrome profile {safe_name!r} ({exc.__class__.__name__})") from exc
        got = grok_header_from_jar(jar)
        if got:
            header, exp = got
            found.append((exp or 0.0, safe_name, header, exp))
    if not found:
        raise CookieSyncError("no grok.com session in Chrome; sign in at https://grok.com in the intended profile")
    # Prefer an explicit profile; otherwise the longest-lived session.  Several
    # distinct sessions may be different accounts: pin one with --grok-profile.
    found.sort(key=lambda t: t[0], reverse=True)
    _, name, header, exp = found[0]
    return {"provider": "grok", "cookie_header": header, "expires_at": _iso(exp), "source": f"chrome:{name}"}


def validate_payload(data: Any) -> dict[str, Any]:
    if not isinstance(data, dict) or type(data.get("schema")) is not int or data.get("schema") != SCHEMA:
        raise CookieSyncError("unsupported payload schema")
    provider = data.get("provider")
    if not isinstance(provider, str) or provider not in PROVIDERS:
        raise CookieSyncError("unsupported provider")
    header = data.get("cookie_header")
    if not isinstance(header, str) or not header or len(header) > _MAX_HEADER or not _HEADER_RE.match(header):
        raise CookieSyncError("invalid cookie header")
    if provider == "cursor" and not (
        header.startswith("WorkosCursorSessionToken=") and len(header) > len("WorkosCursorSessionToken=")
    ):
        raise CookieSyncError("cursor payload is not a WorkosCursorSessionToken cookie")
    if provider == "grok" and not any(part.strip().startswith(("sso=", "sso-rw=")) for part in header.split(";")):
        raise CookieSyncError("grok payload has no sso cookie")
    return data


# --------------------------------------------------------------------------- push (Mac)


def build_payloads(providers: list[str], grok_profile: str | None) -> tuple[list[dict[str, Any]], dict[str, str]]:
    payloads: list[dict[str, Any]] = []
    errors: dict[str, str] = {}
    for provider in providers:
        try:
            body = extract_cursor() if provider == "cursor" else extract_grok(grok_profile)
        except CookieSyncError as exc:
            errors[provider] = str(exc)
            continue
        payloads.append({"schema": SCHEMA, "pushed_at": _iso(time.time()), **body})
    return payloads, errors


def remote_write_command(directory: str, provider: str) -> str:
    """Shell snippet run on the box: stdin -> atomic 0660 file in the drop dir."""
    if not isinstance(provider, str) or provider not in PROVIDERS:
        raise CookieSyncError("unsupported provider")
    if not isinstance(directory, str) or not directory or not directory.strip() or _has_control_chars(directory):
        raise CookieSyncError("invalid remote drop directory")
    tmp = shlex.quote(f"{directory}/.{provider}.tmp")
    final = shlex.quote(f"{directory}/{provider}.json")
    return f"umask 007 && cat > {tmp} && mv -f {tmp} {final} || {{ rm -f {tmp}; exit 1; }}"


def push_payload(
    payload: dict[str, Any],
    *,
    host: str,
    directory: str,
    ssh: str = "ssh",
    timeout: float = _SSH_TIMEOUT_S,
) -> None:
    if not isinstance(payload, dict):
        raise CookieSyncError("invalid payload")
    provider = payload.get("provider")
    safe_host = _validate_host(host)
    safe_ssh = _validate_executable(ssh, "ssh")
    timeout_s = _validate_timeout(timeout)
    if not isinstance(provider, str):
        raise CookieSyncError("unsupported provider")
    remote_cmd = remote_write_command(directory, provider)
    try:
        wire = json.dumps(payload, allow_nan=False).encode("utf-8")
    except (ValueError, TypeError, RecursionError) as exc:
        raise CookieSyncError("payload could not be serialized") from exc
    cmd = [
        safe_ssh,
        "-o",
        "BatchMode=yes",
        "-o",
        "ConnectTimeout=15",
        "--",
        safe_host,
        remote_cmd,
    ]
    try:
        proc = subprocess.run(  # noqa: S603 - argv list, no shell on this side
            cmd,
            input=wire,
            capture_output=True,
            timeout=timeout_s,
            check=False,
        )
    except subprocess.TimeoutExpired as exc:
        raise CookieSyncError("ssh to the box timed out") from exc
    except (OSError, ValueError) as exc:
        raise CookieSyncError(f"ssh push failed ({exc.__class__.__name__})") from exc
    if proc.returncode != 0:
        stderr_text = proc.stderr.decode("utf-8", "replace") if isinstance(proc.stderr, (bytes, bytearray)) else ""
        lines = [line for line in stderr_text.splitlines() if line.strip()]
        raw_err = lines[-1] if lines else "unknown error"
        cookie = payload.get("cookie_header")
        if isinstance(cookie, str) and cookie:
            raw_err = _redact_secret(raw_err, cookie)
        err_line = _sanitize_line(raw_err, max_len=200)
        raise CookieSyncError(f"ssh push failed (rc={proc.returncode}): {err_line}")


def run_push(args: argparse.Namespace) -> int:
    providers = list(PROVIDERS) if args.provider == "all" else [args.provider]
    payloads, errors = build_payloads(providers, args.grok_profile)
    rc = 0
    for provider in providers:
        if provider in errors:
            print(f"{provider}: skipped - {errors[provider]}", file=sys.stderr)
            rc = 1
    for payload in payloads:
        provider = payload["provider"]
        exp = payload["expires_at"] or "unknown"
        if args.dry_run:
            print(f"{provider}: extracted from {payload['source']} (expires {exp}); dry run, nothing sent")
            continue
        try:
            push_payload(payload, host=args.to, directory=args.remote_dir, ssh=args.ssh)
        except CookieSyncError as exc:
            print(f"{provider}: {exc}", file=sys.stderr)
            rc = 1
            continue
        print(f"{provider}: pushed from {payload['source']} (expires {exp})")
    return rc


# --------------------------------------------------------------------------- ingest (box)


def _codexbar_bin() -> str:
    found = shutil.which("codexbar")
    if not found:
        found = str(_safe_home() / ".local/bin/codexbar")
    if not Path(found).exists():
        raise CookieSyncError("codexbar not found on this host")
    return found


def _read_bounded_regular(path: Path, max_bytes: int) -> str:
    try:
        fd = os.open(path, os.O_RDONLY | _O_NOFOLLOW | _O_NONBLOCK | _O_CLOEXEC)
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            raise CookieSyncError("refusing to read symlink") from exc
        raise
    chunks: list[bytes] = []
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise CookieSyncError("not a regular file")
        if st.st_size > max_bytes:
            raise CookieSyncError(f"file exceeds maximum allowed size ({max_bytes} bytes)")
        total = 0
        limit = max_bytes + 1
        while total < limit:
            chunk = os.read(fd, min(65536, limit - total))
            if not chunk:
                break
            chunks.append(chunk)
            total += len(chunk)
        if total > max_bytes:
            raise CookieSyncError(f"file exceeds maximum allowed size ({max_bytes} bytes)")
    finally:
        try:
            os.close(fd)
        except OSError:
            pass
    try:
        return b"".join(chunks).decode("utf-8", errors="strict")
    except UnicodeDecodeError as exc:
        raise CookieSyncError("file is not valid UTF-8") from exc


def _fsync_dir(directory: Path) -> None:
    if not _O_DIRECTORY:
        return
    try:
        dir_fd = os.open(directory, os.O_RDONLY | _O_DIRECTORY | _O_CLOEXEC)
    except OSError:
        return
    try:
        os.fsync(dir_fd)
    except OSError:
        pass
    finally:
        try:
            os.close(dir_fd)
        except OSError:
            pass


def _safe_status_field(value: object) -> str | None:
    if not isinstance(value, str):
        return None
    return _sanitize_line(value, max_len=240)


def _shred(path: Path) -> None:
    try:
        st = path.lstat()
    except OSError:
        return
    if stat.S_ISLNK(st.st_mode):
        try:
            path.unlink(missing_ok=True)
        except OSError:
            pass
        return
    if not stat.S_ISREG(st.st_mode):
        return
    shred_bin = shutil.which("shred")
    if shred_bin:
        try:
            subprocess.run(  # noqa: S603 - fixed flags with --
                [shred_bin, "-u", "--", str(path)],
                stdin=subprocess.DEVNULL,
                capture_output=True,
                timeout=_SHRED_TIMEOUT_S,
                check=False,
            )
        except (OSError, subprocess.TimeoutExpired):
            pass
    try:
        post_st = path.lstat()
    except OSError:
        return
    if stat.S_ISLNK(post_st.st_mode):
        try:
            path.unlink(missing_ok=True)
        except OSError:
            pass
        return
    if not stat.S_ISREG(post_st.st_mode):
        return
    try:
        fd = os.open(path, os.O_WRONLY | _O_NOFOLLOW | _O_NONBLOCK | _O_CLOEXEC)
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            try:
                path.unlink(missing_ok=True)
            except OSError:
                pass
        elif exc.errno in (errno.EACCES, errno.EPERM):
            try:
                if stat.S_ISREG(path.lstat().st_mode):
                    path.unlink(missing_ok=True)
            except OSError:
                pass
        return
    is_reg = False
    try:
        fst = os.fstat(fd)
        is_reg = stat.S_ISREG(fst.st_mode)
        if is_reg:
            remaining = min(max(1, fst.st_size), _MAX_DROP_BYTES)
            chunk = b"\x00" * min(remaining, 8192)
            while remaining > 0:
                written = os.write(fd, chunk[: min(remaining, len(chunk))])
                if written <= 0:
                    break
                remaining -= written
            os.fsync(fd)
    except OSError:
        pass
    finally:
        try:
            os.close(fd)
        except OSError:
            pass
    if is_reg:
        try:
            path.unlink(missing_ok=True)
        except OSError:
            pass


def _record_status(provider: str, entry: dict[str, Any]) -> None:
    path = status_path()
    try:
        raw: str | None = _read_bounded_regular(path, _MAX_STATUS_BYTES)
    except FileNotFoundError:
        raw = None
    except OSError as exc:
        raise CookieSyncError(f"could not read status file ({exc.__class__.__name__})") from exc
    if raw is None:
        loaded: Any = {}
    else:
        try:
            loaded = json.loads(
                raw,
                object_pairs_hook=_unique_json_pairs,
                parse_constant=_reject_nonfinite,
            )
        except (ValueError, RecursionError):
            loaded = {}
    current = loaded if isinstance(loaded, dict) else {}
    current[provider] = entry
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f"{path.name}.", dir=path.parent)
    tmp = Path(tmp_name)
    try:
        try:
            os.fchmod(fd, 0o600)
            fh = os.fdopen(fd, "w", encoding="utf-8")
        except BaseException:
            try:
                os.close(fd)
            except OSError:
                pass
            raise
        with fh:
            json.dump(current, fh, indent=2, allow_nan=False)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, path)
    except BaseException:
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass
        raise
    _fsync_dir(path.parent)


def apply_cookie(provider: str, header: str, *, codexbar: str | None = None, timeout: float = 30.0) -> None:
    """Hand a cookie to CodexBar on stdin (never argv)."""
    if not isinstance(provider, str) or provider not in PROVIDERS:
        raise CookieSyncError("unsupported provider")
    if not isinstance(header, str) or not header or _has_control_chars(header):
        raise CookieSyncError("invalid cookie header")
    timeout_s = _validate_timeout(timeout)
    cmd_bin = _validate_executable(codexbar if codexbar is not None else _codexbar_bin(), "codexbar")
    try:
        wire = header.encode("utf-8")
        proc = subprocess.run(  # noqa: S603 - argv list, no shell
            [cmd_bin, "config", "set-cookie", "--provider", provider, "--stdin"],
            input=wire,
            capture_output=True,
            timeout=timeout_s,
            check=False,
        )
    except subprocess.TimeoutExpired as exc:
        raise CookieSyncError(f"codexbar set-cookie timed out for {provider}") from exc
    except (OSError, ValueError) as exc:
        raise CookieSyncError(f"codexbar set-cookie failed for {provider} ({exc.__class__.__name__})") from exc
    if proc.returncode != 0:
        raise CookieSyncError(f"codexbar set-cookie failed for {provider} (rc={proc.returncode})")


def ingest(directory: Path | str | os.PathLike[str] | None = None, *, codexbar: str | None = None) -> dict[str, str]:
    """Apply and shred pending drop files.  Returns ``{provider: outcome}``."""
    d = _coerce_path(directory, "drop directory") if directory is not None else drop_dir()
    results: dict[str, str] = {}
    if not d.is_dir():
        return results
    for provider in PROVIDERS:
        path = d / f"{provider}.json"
        try:
            raw = _read_bounded_regular(path, _MAX_DROP_BYTES)
        except FileNotFoundError:
            continue
        except CookieSyncError as exc:
            results[provider] = f"failed: {exc.__class__.__name__}: {_sanitize_line(str(exc), max_len=160)}"[:200]
            _shred(path)
            continue
        except OSError as exc:
            detail = _sanitize_line(exc.strerror or exc.__class__.__name__, max_len=160)
            results[provider] = f"failed: {exc.__class__.__name__}: {detail}"[:200]
            _shred(path)
            continue
        try:
            payload = validate_payload(
                json.loads(
                    raw,
                    object_pairs_hook=_unique_json_pairs,
                    parse_constant=_reject_nonfinite,
                )
            )
            if payload["provider"] != provider:
                raise CookieSyncError("payload provider does not match file name")
            apply_cookie(provider, payload["cookie_header"], codexbar=codexbar)
            _record_status(
                provider,
                {
                    "applied_at": _iso(time.time()),
                    "pushed_at": _safe_status_field(payload.get("pushed_at")),
                    "expires_at": _safe_status_field(payload.get("expires_at")),
                    "source": _safe_status_field(payload.get("source")),
                },
            )
            results[provider] = "applied"
        except (CookieSyncError, OSError, ValueError, TypeError, RecursionError, subprocess.TimeoutExpired) as exc:
            if isinstance(exc, CookieSyncError):
                results[provider] = f"failed: {exc.__class__.__name__}: {_sanitize_line(str(exc), max_len=160)}"[:200]
            else:
                results[provider] = f"failed: {exc.__class__.__name__}"[:200]
        finally:
            _shred(path)
    return results


def ingest_quietly() -> None:
    """Best-effort hook for collectors: never raises, never prints."""
    if "PYTEST_CURRENT_TEST" in os.environ:
        return
    try:
        ingest()
    except Exception:  # noqa: BLE001
        return


def run_ingest(args: argparse.Namespace) -> int:
    try:
        results = ingest(args.drop_dir)
    except CookieSyncError as exc:
        print(f"could not ingest cookie drops ({_sanitize_line(str(exc))})", file=sys.stderr)
        return 1
    if not results:
        print("no pending cookie drops")
        return 0
    rc = 0
    for provider, outcome in results.items():
        print(f"{provider}: {outcome}")
        if outcome != "applied":
            rc = 1
    return rc


def run_status(_args: argparse.Namespace) -> int:
    try:
        path = status_path()
        raw = _read_bounded_regular(path, _MAX_STATUS_BYTES)
    except FileNotFoundError:
        print("no cookie sync recorded yet")
        return 0
    except (OSError, UnicodeDecodeError, ValueError, TypeError, RecursionError, CookieSyncError) as exc:
        print(f"could not read cookie sync status ({exc.__class__.__name__})", file=sys.stderr)
        return 1
    try:
        data = json.loads(
            raw,
            object_pairs_hook=_unique_json_pairs,
            parse_constant=_reject_nonfinite,
        )
    except (OSError, UnicodeDecodeError, ValueError, TypeError, RecursionError, CookieSyncError) as exc:
        print(f"could not read cookie sync status ({exc.__class__.__name__})", file=sys.stderr)
        return 1
    if not isinstance(data, dict):
        print("cookie sync status file is malformed", file=sys.stderr)
        return 1
    now = time.time()
    for provider in PROVIDERS:
        entry = data.get(provider)
        if not isinstance(entry, dict):
            print(f"{provider}: never synced")
            continue
        exp = entry.get("expires_at")
        left = ""
        if isinstance(exp, str) and exp:
            try:
                secs = datetime.strptime(exp, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=UTC).timestamp() - now
                left = f", {secs / 86400:.1f} days left" if secs > 0 else ", EXPIRED"
            except (ValueError, OverflowError, OSError):
                pass
        applied_raw = entry.get("applied_at")
        source_raw = entry.get("source")
        applied_disp = _sanitize_line(applied_raw) if isinstance(applied_raw, str) and applied_raw else "unknown"
        source_disp = _sanitize_line(source_raw) if isinstance(source_raw, str) and source_raw else "unknown"
        exp_disp = _sanitize_line(exp) if isinstance(exp, str) and exp else "unknown"
        print(f"{provider}: applied {applied_disp} from {source_disp}, expires {exp_disp}{left}")
    return 0


# --------------------------------------------------------------------------- CLI


def run_sync_cookies_command(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(
        prog="aiuse sync-cookies",
        description="Copy CodexBar web-session cookies (cursor, grok) from a Mac to a headless box.",
    )
    sub = parser.add_subparsers(dest="action", required=True)
    push = sub.add_parser("push", help="(Mac) extract cookies and send them to the box over ssh")
    push.add_argument("--to", required=True, metavar="SSH_HOST", help="ssh host/alias of the box drop user")
    push.add_argument("--provider", choices=(*PROVIDERS, "all"), default="all")
    push.add_argument(
        "--grok-profile", metavar="DIR", help="Chrome profile holding the grok.com login (default: longest-lived)"
    )
    push.add_argument(
        "--remote-dir",
        default=DEFAULT_DROP_DIR,
        metavar="DIR",
        help=f"drop directory on the box (default: {DEFAULT_DROP_DIR})",
    )
    push.add_argument("--ssh", default="ssh", metavar="CMD")
    push.add_argument("--dry-run", action="store_true", help="extract and validate only; send nothing")
    ing = sub.add_parser("ingest", help="(box) apply pending drops with `codexbar config set-cookie`")
    ing.add_argument("--drop-dir", metavar="DIR", help="override drop directory ($AIUSE_COOKIE_DROP)")
    sub.add_parser("status", help="show when each cookie was applied and when it expires")
    try:
        args = parser.parse_args(argv)
        if args.action == "push":
            return run_push(args)
        if args.action == "ingest":
            return run_ingest(args)
        return run_status(args)
    except KeyboardInterrupt:
        return 130
