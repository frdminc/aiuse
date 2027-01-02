"""Interactive credential refresh helpers.

These commands are intentionally separate from normal collection.  They read a
single, user-selected browser profile only when explicitly requested, validate
the credential in memory, and then hand it to SecretSpec without printing it.
"""

from __future__ import annotations

import argparse
import errno
import math
import numbers
import os
import pty
import select
import shutil
import stat
import subprocess
import sys
import time
from http.cookiejar import CookieJar
from pathlib import Path

from aiuse.collectors.opencode_zen import (
    _BILLING_STATUS_PATH,
    _SESSION_COOKIE,
    _balance_usd,
    _fetch_console,
    list_workspaces,
)
from aiuse.secretspec import default_manifest_path, ensure_manifest

_OPENCODE_ZEN = "opencode-zen"
_OPENCODE_HOST = "opencode.ai"
_OPENCODE_COOKIE_SECRET = "OPENCODE_ZEN_COOKIE"
_MUSE = "muse"
_MUSE_HOSTS = ("dev.meta.ai", "meta.ai", "facebook.com", "auth.meta.com")
_MUSE_COOKIE_SECRET = "MUSE_COOKIE"
# llama_dev_sess is the current Model API dashboard cookie (host dev.meta.ai).
# llm_sess and dh_sess are older names. Facebook c_user/xs and muse.ai hatch_sess
# do not authorize https://dev.meta.ai.
_MUSE_SESSION_COOKIES = frozenset({"llama_dev_sess", "llm_sess", "dh_sess"})
_DEFAULT_TIMEOUT_S = 10.0
_MAX_TIMEOUT_S = 300.0


def _default_chrome_root() -> Path | None:
    try:
        return Path.home() / "Library/Application Support/Google/Chrome"
    except RuntimeError:
        return None


_CHROME_ROOT: Path | None = _default_chrome_root()


class CredentialError(Exception):
    """An expected credential-refresh failure that is safe to display."""


def _has_control_chars(value: str) -> bool:
    return any(ord(char) < 32 or 0x7F <= ord(char) <= 0x9F for char in value)


def _clean_text(value: object) -> str:
    cleaned = "".join(" " if char in "\t\n\r\v\f" else "" if _has_control_chars(char) else char for char in str(value))
    return " ".join(cleaned.split())


def _validate_timeout(timeout: object) -> float:
    if isinstance(timeout, bool) or not isinstance(timeout, numbers.Real):
        raise CredentialError("timeout must be positive and finite (<= 300s)")
    try:
        value = float(timeout.__float__())
    except OverflowError as exc:
        raise CredentialError("timeout must be positive and finite (<= 300s)") from exc
    if not math.isfinite(value) or value <= 0 or value > _MAX_TIMEOUT_S:
        raise CredentialError("timeout must be positive and finite (<= 300s)")
    return value


def _validate_profile(profile: object) -> str:
    if (
        not isinstance(profile, str)
        or not profile
        or profile != profile.strip()
        or Path(profile).name != profile
        or profile in {".", ".."}
        or "/" in profile
        or "\\" in profile
        or _has_control_chars(profile)
        or profile.startswith("-")
    ):
        raise CredentialError("Chrome profile must be a profile directory name, such as Default or Profile 1")
    return profile


def _validate_manifest_path(raw: object) -> Path:
    if isinstance(raw, (bytes, bytearray)) or not isinstance(raw, (str, os.PathLike)):
        raise CredentialError("SecretSpec manifest path is invalid")
    try:
        fspath = os.fspath(raw)
    except (TypeError, ValueError) as exc:
        raise CredentialError("SecretSpec manifest path is invalid") from exc
    if not isinstance(fspath, str) or not fspath or not fspath.strip() or "\x00" in fspath:
        raise CredentialError("SecretSpec manifest path is invalid")
    if fspath.lstrip().startswith("~") and not fspath.startswith("~"):
        raise CredentialError("SecretSpec manifest path is invalid")
    home = os.environ.get("HOME")
    if (fspath == "~" or fspath.startswith(("~/", "~\\"))) and home is not None and not home.strip():
        raise CredentialError("SecretSpec manifest path is invalid")
    try:
        expanded = Path(fspath).expanduser()
    except RuntimeError as exc:
        raise CredentialError("SecretSpec manifest path is invalid") from exc
    expanded_str = str(expanded)
    if (
        expanded_str == "~"
        or expanded_str.startswith("~/")
        or (fspath.startswith("~") and expanded_str.startswith("~"))
    ):
        raise CredentialError("SecretSpec manifest path is invalid")
    return expanded


def _extract_cookie_pair(item: object) -> tuple[str, str, str] | None:
    raw_domain = getattr(item, "domain", None)
    name = getattr(item, "name", None)
    raw_value = getattr(item, "value", None)
    if not isinstance(raw_domain, str) or not isinstance(name, str) or not name:
        return None
    if raw_value is None:
        value = ""
    elif isinstance(raw_value, str):
        value = raw_value
    else:
        return None
    if ";" in name or "=" in name or _has_control_chars(name):
        return None
    if ";" in value or _has_control_chars(value):
        return None
    return raw_domain.lstrip(".").lower(), name, value


def _is_regular_file(path: Path) -> bool:
    try:
        return stat.S_ISREG(path.lstat().st_mode)
    except OSError:
        return False


def run_credential_command(argv: list[str]) -> int:
    """Dispatch ``aiuse credential`` without mixing it into collection flags."""
    parser = argparse.ArgumentParser(
        prog="aiuse credential",
        description="Interactively validate and refresh a provider credential.",
    )
    subparsers = parser.add_subparsers(dest="action", required=True)
    refresh = subparsers.add_parser("refresh", help="read and validate a browser credential before saving it")
    refresh.add_argument("provider", choices=(_OPENCODE_ZEN, _MUSE))
    refresh.add_argument("--from", dest="source", choices=("chrome",), default="chrome")
    refresh.add_argument("--profile", default="Default", help="Chrome profile directory (default: Default)")
    refresh.add_argument("--dry-run", action="store_true", help="validate only; do not replace SecretSpec")
    refresh.add_argument("--yes", action="store_true", help="replace SecretSpec without confirmation")
    refresh.add_argument(
        "--secretspec-file",
        type=str,
        default=None,
        metavar="PATH",
        help="SecretSpec manifest to update (default: ~/.config/aiuse/secretspec.toml)",
    )
    refresh.add_argument("--timeout", type=float, default=_DEFAULT_TIMEOUT_S, metavar="SECONDS")
    args = parser.parse_args(argv)
    if args.action != "refresh":  # pragma: no cover - argparse makes this unreachable
        return 2
    try:
        if args.provider == _MUSE:
            return _refresh_muse(args)
        return _refresh_opencode_zen(args)
    except KeyboardInterrupt:
        return 130


def _refresh_opencode_zen(args: argparse.Namespace) -> int:
    try:
        timeout = _validate_timeout(args.timeout)
        cookie = _chrome_cookie_header(str(args.profile))
        _validate_opencode_zen_cookie(cookie, timeout=timeout)
    except CredentialError as exc:
        print(f"credential refresh failed: {_clean_text(exc)}", file=sys.stderr)
        return 1

    if args.dry_run:
        print("Validated OpenCode Zen browser session; SecretSpec was not changed.")
        return 0
    if not args.yes:
        try:
            answer = input("Validated OpenCode Zen session. Replace OPENCODE_ZEN_COOKIE in SecretSpec? [y/N] ")
        except EOFError:
            print("SecretSpec was not changed.")
            return 0
        if answer.strip().lower() not in {"y", "yes"}:
            print("SecretSpec was not changed.")
            return 0
    try:
        raw_manifest = default_manifest_path() if args.secretspec_file is None else args.secretspec_file
        manifest = _validate_manifest_path(raw_manifest)
        ensure_manifest(manifest)
        _save_with_secretspec(cookie, manifest=manifest, timeout=timeout)
    except (CredentialError, OSError, ValueError, RuntimeError) as exc:
        print(f"credential refresh failed: {_clean_text(exc)}", file=sys.stderr)
        return 1
    print("Validated OpenCode Zen browser session and saved it to SecretSpec.")
    return 0


def _chrome_cookie_header(profile: str) -> str:
    """Load only cookies that apply to OpenCode from one Chrome profile."""
    profile = _validate_profile(profile)
    try:
        import browser_cookie3
    except ImportError as exc:
        raise CredentialError(
            "browser-cookie3 is not installed; install the optional chrome-refresh extra first"
        ) from exc
    cookie_file = _chrome_cookie_file(profile)
    if not _is_regular_file(cookie_file):
        raise CredentialError(f"Chrome cookie database not found for profile {profile!r}")
    try:
        jar = browser_cookie3.chrome(cookie_file=str(cookie_file), domain_name=_OPENCODE_HOST)
    except Exception as exc:  # library/provider error; its text can include local paths but no cookie values
        raise CredentialError(f"could not read the selected Chrome profile ({exc.__class__.__name__})") from exc
    return _cookie_header_for_opencode(jar)


def _chrome_cookie_file(profile: str) -> Path:
    profile = _validate_profile(profile)
    if _CHROME_ROOT is None:
        raise CredentialError("could not resolve home directory for Chrome profile")
    profile_dir = _CHROME_ROOT / profile
    for candidate in (profile_dir / "Network/Cookies", profile_dir / "Cookies"):
        if _is_regular_file(candidate):
            return candidate
    return profile_dir / "Network/Cookies"


def _cookie_header_for_opencode(jar: CookieJar) -> str:
    pairs: list[str] = []
    seen: set[tuple[str, str]] = set()
    names: set[str] = set()
    for item in jar:
        extracted = _extract_cookie_pair(item)
        if extracted is None:
            continue
        domain, name, value = extracted
        if domain != _OPENCODE_HOST and not domain.endswith(f".{_OPENCODE_HOST}"):
            continue
        pair = (name, value)
        if pair not in seen:
            seen.add(pair)
            names.add(name)
            pairs.append(f"{name}={value}")
    if not pairs:
        raise CredentialError("no OpenCode cookies were found; sign in to OpenCode in the selected Chrome profile")
    # The console SPA authenticates with its own session cookie; the older
    # site-wide `auth` cookie alone no longer reaches /console/api.
    if _SESSION_COOKIE not in names:
        raise CredentialError(
            f"Chrome is missing the OpenCode console session cookie ({_SESSION_COOKIE}). "
            "In this Chrome profile open https://opencode.ai/console/ until the console "
            "loads, then re-run `aiuse credential refresh opencode-zen --from chrome`."
        )
    return "; ".join(pairs)


def _validate_opencode_zen_cookie(cookie: str, *, timeout: float) -> None:
    """Prove the session reaches the same live billing route that collection uses."""
    workspaces = list_workspaces(cookie, timeout, label="OpenCode Zen billing")
    if not workspaces:
        raise CredentialError("OpenCode did not return an authenticated workspace")
    status = _fetch_console(
        _BILLING_STATUS_PATH,
        cookie,
        timeout,
        org=workspaces[0],
        label="OpenCode Zen billing",
    )
    if _balance_usd(status) is None:
        raise CredentialError("OpenCode did not return a Zen balance for this session")


def _refresh_muse(args: argparse.Namespace) -> int:
    try:
        timeout = _validate_timeout(args.timeout)
        cookie = _chrome_cookie_header_for_muse(str(args.profile))
        _validate_muse_cookie(cookie, timeout=timeout)
    except CredentialError as exc:
        print(f"credential refresh failed: {_clean_text(exc)}", file=sys.stderr)
        return 1

    if args.dry_run:
        print("Validated Muse browser session; SecretSpec was not changed.")
        return 0
    if not args.yes:
        try:
            answer = input("Validated Muse session. Replace MUSE_COOKIE in SecretSpec? [y/N] ")
        except EOFError:
            print("SecretSpec was not changed.")
            return 0
        if answer.strip().lower() not in {"y", "yes"}:
            print("SecretSpec was not changed.")
            return 0
    try:
        raw_manifest = default_manifest_path() if args.secretspec_file is None else args.secretspec_file
        manifest = _validate_manifest_path(raw_manifest)
        ensure_manifest(manifest)
        _save_with_secretspec_for_muse(cookie, manifest=manifest, timeout=timeout)
    except (CredentialError, OSError, ValueError, RuntimeError) as exc:
        print(f"credential refresh failed: {_clean_text(exc)}", file=sys.stderr)
        return 1
    print("Validated Muse browser session and saved it to SecretSpec.")
    return 0


def _chrome_cookie_header_for_muse(profile: str) -> str:
    profile = _validate_profile(profile)
    try:
        import browser_cookie3
    except ImportError as exc:
        raise CredentialError(
            "browser-cookie3 is not installed; install the optional chrome-refresh extra first"
        ) from exc
    cookie_file = _chrome_cookie_file(profile)
    if not _is_regular_file(cookie_file):
        raise CredentialError(f"Chrome cookie database not found for profile {profile!r}")
    # Read all muse-related hosts and merge, like the collector does
    pairs: list[str] = []
    seen: set[tuple[str, str]] = set()
    names: set[str] = set()
    for host in _MUSE_HOSTS:
        try:
            jar = browser_cookie3.chrome(cookie_file=str(cookie_file), domain_name=host)
        except Exception as exc:
            raise CredentialError(f"could not read the selected Chrome profile ({exc.__class__.__name__})") from exc
        for item in jar:
            extracted = _extract_cookie_pair(item)
            if extracted is None:
                continue
            domain, name, value = extracted
            # Keep only muse/meta/facebook cookies that the collector would send
            if not any(domain == h or domain.endswith(f".{h}") for h in _MUSE_HOSTS):
                continue
            pair = (name, value)
            if pair not in seen:
                seen.add(pair)
                names.add(name)
                pairs.append(f"{name}={value}")
    if not pairs:
        raise CredentialError("no Muse cookies were found; sign in to dev.meta.ai in the selected Chrome profile")
    _require_muse_session_cookie(names)
    return "; ".join(pairs)


def _require_muse_session_cookie(names: set[str]) -> None:
    """Reject a Chrome jar that has no Model API session cookie."""
    if _MUSE_SESSION_COOKIES.isdisjoint(names):
        raise CredentialError(
            "Chrome is missing a Model API session cookie (llama_dev_sess, llm_sess, or dh_sess). "
            "Open https://dev.meta.ai/api/auth/login in this Chrome profile and wait "
            "until the dashboard loads, then re-run `aiuse credential refresh muse --from chrome`. "
            "https://muse.ai is the Muse chat app and does not sign in the Model API."
        )


def _validate_muse_cookie(cookie: str, *, timeout: float) -> None:
    """Prove the Muse cookie reaches the billing GraphQL route."""
    # Import lazily to avoid circular import at module load
    from aiuse.collectors.muse import _TEAM_ENV, _collect_via_cookie

    env: dict[str, str] = {}
    team = str(os.environ.get(_TEAM_ENV) or "").strip()
    if team:
        env[_TEAM_ENV] = team
    try:
        accounts = _collect_via_cookie(cookie, env, timeout)
    except Exception as exc:
        raise CredentialError(str(exc)) from exc
    if not accounts:
        raise CredentialError("Muse did not return billing info for this session")
    # Basic sanity: must have balance (including $0.00 free credits)
    if accounts[0].balance_usd is None and accounts[0].usage_credits is None:
        raise CredentialError("Muse did not return a balance for this session")


def _save_secret_with_secretspec(
    secret: str,
    *,
    secret_name: str,
    reason: str,
    manifest: Path,
    timeout: float,
) -> None:
    """Use SecretSpec's hidden prompt so ``secret`` is never an argv value."""
    timeout = _validate_timeout(timeout)
    if not isinstance(secret, str) or not secret or _has_control_chars(secret):
        raise CredentialError("validated browser session contains unsupported control characters")
    try:
        payload = secret.encode("utf-8") + b"\n"
    except UnicodeEncodeError as exc:
        raise CredentialError("validated browser session contains unsupported control characters") from exc
    manifest = _validate_manifest_path(manifest)
    if not _is_regular_file(manifest):
        raise CredentialError("SecretSpec manifest does not exist or is not a regular file")
    if os.name == "nt":  # pty is unavailable there; this feature currently targets Chrome on macOS/POSIX.
        raise CredentialError("interactive SecretSpec saving is not supported on Windows")
    executable = shutil.which("secretspec")
    if executable is None:
        raise CredentialError("secretspec is not on PATH")

    master: int | None = None
    slave: int | None = None
    master_open = False
    slave_open = False
    process: subprocess.Popen[bytes] | None = None
    try:
        try:
            master, slave = pty.openpty()
        except OSError as exc:
            raise CredentialError(f"could not start SecretSpec ({exc.__class__.__name__})") from exc
        master_open = True
        slave_open = True
        try:
            process = subprocess.Popen(
                [
                    executable,
                    "set",
                    "--file",
                    str(manifest),
                    "--reason",
                    reason,
                    secret_name,
                ],
                stdin=slave,
                stdout=slave,
                stderr=slave,
                close_fds=True,
                start_new_session=True,
            )
        except (OSError, ValueError) as exc:
            raise CredentialError(f"could not start SecretSpec ({exc.__class__.__name__})") from exc
        finally:
            if slave_open and slave is not None:
                slave_open = False
                try:
                    os.close(slave)
                except OSError:
                    pass

        sent = False
        prompt = b""
        deadline = time.monotonic() + timeout
        while process.poll() is None:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise CredentialError("SecretSpec did not finish before the timeout")
            try:
                ready, _, _ = select.select([master], [], [], min(remaining, 0.25))
            except (OSError, ValueError) as exc:
                raise CredentialError(f"could not communicate with SecretSpec ({exc.__class__.__name__})") from exc
            if not ready:
                continue
            try:
                chunk = os.read(master, 1024)
            except OSError as exc:
                if exc.errno == errno.EIO:
                    continue
                raise CredentialError(f"could not communicate with SecretSpec ({exc.__class__.__name__})") from exc
            if not chunk:
                continue
            prompt = (prompt + chunk)[-4096:]
            if not sent and b"Enter value" in prompt:
                offset = 0
                while offset < len(payload):
                    try:
                        written = os.write(master, payload[offset:])
                    except OSError as exc:
                        raise CredentialError(
                            f"could not communicate with SecretSpec ({exc.__class__.__name__})"
                        ) from exc
                    if written <= 0:
                        raise CredentialError("could not communicate with SecretSpec (short write)")
                    offset += written
                sent = True
                prompt = b""
        if process.returncode != 0 or not sent:
            raise CredentialError("SecretSpec did not save the validated browser session")
    finally:
        if process is not None and process.poll() is None:
            try:
                process.terminate()
            except OSError:
                pass
            try:
                process.wait(timeout=1)
            except subprocess.TimeoutExpired:
                try:
                    process.kill()
                except OSError:
                    pass
                try:
                    process.wait(timeout=1)
                except (subprocess.TimeoutExpired, OSError):
                    pass
            except OSError:
                pass
        if slave_open and slave is not None:
            slave_open = False
            try:
                os.close(slave)
            except OSError:
                pass
        if master_open and master is not None:
            master_open = False
            try:
                os.close(master)
            except OSError:
                pass


def _save_with_secretspec_for_muse(secret: str, *, manifest: Path, timeout: float) -> None:
    _save_secret_with_secretspec(
        secret,
        secret_name=_MUSE_COOKIE_SECRET,
        reason="aiuse validated Muse browser session",
        manifest=manifest,
        timeout=timeout,
    )


def _save_with_secretspec(secret: str, *, manifest: Path, timeout: float) -> None:
    """Use SecretSpec's hidden prompt so ``secret`` is never an argv value."""
    _save_secret_with_secretspec(
        secret,
        secret_name=_OPENCODE_COOKIE_SECRET,
        reason="aiuse validated OpenCode Zen browser session",
        manifest=manifest,
        timeout=timeout,
    )
