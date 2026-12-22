"""OpenCode API keys shared by the Go and Zen collectors.

``oc-go-key use`` switches which key the local OpenCode servers spend. That
key is a bearer token for ``GET /zen/go/v1/usage`` and
``GET /console/api/billing/status``. The console session cookie is a separate
browser login and goes stale when the active key changes.

Keys are read from the process environment or sudo-secretspec. They are never
written to config, snapshots, logs, or error text.
"""

from __future__ import annotations

import math
import re
import shutil
import subprocess
import threading
import time
from collections.abc import Mapping

from .base import CollectorError

_REASON = "aiuse OpenCode Go and Zen collection"
_KEY_PREFIX = "OPENCODE_GO_API_KEY"
# Vault name -> the label `oc-go-key list` prints for that credential.
_KEY_LABELS = {
    "OPENCODE_GO_API_KEY": "go",
    "OPENCODE_GO_API_KEY_DJBCLARK": "djbclark",
    "OPENCODE_GO_API_KEY_DCLARKUS": "dclark",
    "OPENCODE_GO_API_KEY_TECHNOEUPHORA": "t-e",
}
_VAULT_KEY_NAMES = (
    "OPENCODE_GO_API_KEY_DJBCLARK",
    "OPENCODE_GO_API_KEY_DCLARKUS",
    "OPENCODE_GO_API_KEY_TECHNOEUPHORA",
    "OPENCODE_GO_API_KEY",
)
_SECRETSPEC_TIMEOUT = 15.0
_MAX_VAULT_TIMEOUT = _SECRETSPEC_TIMEOUT * len(_VAULT_KEY_NAMES)
_ACTIVE_LINE = re.compile(r"^\*\s+opencode\s+'([^']+)'")
# Go and Zen collect in parallel. Each would otherwise start the same
# sudo-secretspec get, and the two clients stall each other past this cap.
_vault_lock = threading.Lock()
_vault_flight: _VaultFlight | None = None


class _VaultFlight:
    """One in-flight vault read shared by every collector that arrives during it."""

    def __init__(self) -> None:
        self.done = threading.Event()
        self.waiters = 0
        self.result: list[tuple[str, str]] | None = None
        self.error: BaseException | None = None


def resolve_opencode_api_keys(
    env: Mapping[str, str],
    timeout: float,
    *,
    allow_vault: bool,
) -> list[tuple[str, str]] | None:
    """Return ``(account label, api key)`` for every configured key.

    ``None`` when no key is configured, so the caller can fall back to the
    console cookie. The active ``oc-go-key`` credential is marked with a
    leading ``*`` on its label. The key itself must not be logged.
    """
    specs = _keys_from_mapping(env)
    if not specs and allow_vault:
        specs = _keys_from_vault(timeout)
    if not specs:
        return None
    active = _active_credential_label() if allow_vault else None
    return [(display_label(name, active), key) for name, key in specs]


def display_label(secret_name: str, active: str | None) -> str:
    """Board label for one vault secret, starred when it is the active credential."""
    raw_name: object = secret_name
    name = raw_name if isinstance(raw_name, str) else str(raw_name)
    label = _KEY_LABELS.get(name)
    if label is None and name.startswith(f"{_KEY_PREFIX}_"):
        label = name.removeprefix(f"{_KEY_PREFIX}_").lower()
    label = label or name
    raw_active: object = active
    if isinstance(raw_active, str) and raw_active and label == raw_active:
        return f"*{label}"
    return label


def active_label_from_list_output(text: str) -> str | None:
    """Parse the active Console credential label from ``oc-go-key list``."""
    for line in text.splitlines():
        match = _ACTIVE_LINE.match(line)
        if match:
            return match.group(1)
    return None


def _safe_timeout(timeout: object, *, default: float = _SECRETSPEC_TIMEOUT) -> float:
    """Return a finite timeout of at least 0.1s, falling back to ``default``."""
    if isinstance(timeout, bool) or not isinstance(timeout, (int, float)):
        return max(default, 0.1)
    try:
        value = float(timeout)
    except (OverflowError, ValueError):
        return max(default, 0.1)
    if not math.isfinite(value) or value <= 0:
        return max(default, 0.1)
    return max(value, 0.1)


def _keys_from_mapping(env: Mapping[str, str]) -> list[tuple[str, str]]:
    found: list[tuple[str, str]] = []
    seen: set[str] = set()
    for name in _VAULT_KEY_NAMES:
        raw: object = env.get(name)
        if not isinstance(raw, str):
            continue
        value = raw.strip()
        if value:
            found.append((name, value))
            seen.add(name)
    extras: list[tuple[str, str]] = []
    for raw_key, raw_value in env.items():
        key_obj: object = raw_key
        val_obj: object = raw_value
        if not isinstance(key_obj, str) or not key_obj.startswith(f"{_KEY_PREFIX}_") or key_obj in seen:
            continue
        if not isinstance(val_obj, str):
            continue
        value = val_obj.strip()
        if value:
            extras.append((key_obj, value))
    found.extend(sorted(extras, key=lambda item: item[0]))
    return found


def _keys_from_vault(timeout: float) -> list[tuple[str, str]]:
    """Read the vault once. A second caller waits for that read and reuses it.

    The flight is cleared when the read finishes, so a later collect reads
    again. Nothing is cached across calls.
    """
    global _vault_flight
    with _vault_lock:
        flight = _vault_flight
        if flight is None:
            flight = _VaultFlight()
            _vault_flight = flight
            leader = True
        else:
            flight.waiters += 1
            leader = False
    if not leader:
        wait_s = min(_safe_timeout(timeout), _MAX_VAULT_TIMEOUT) + 1.0
        if not flight.done.wait(wait_s):
            raise CollectorError(f"sudo-secretspec timed out reading {_VAULT_KEY_NAMES[0]}")
        if flight.error is not None:
            raise flight.error
        return list(flight.result or [])
    try:
        flight.result = _read_vault_keys(timeout)
        return list(flight.result)
    except BaseException as exc:
        flight.error = exc
        raise
    finally:
        flight.done.set()
        with _vault_lock:
            if _vault_flight is flight:
                _vault_flight = None


def _read_vault_keys(timeout: float) -> list[tuple[str, str]]:
    executable = shutil.which("sudo-secretspec")
    if executable is None:
        return []
    deadline = time.monotonic() + min(_safe_timeout(timeout), _MAX_VAULT_TIMEOUT)
    found: list[tuple[str, str]] = []
    for name in _VAULT_KEY_NAMES:
        remaining = max(0.1, deadline - time.monotonic())
        key = _vault_get(executable, name, remaining)
        if key:
            found.append((name, key))
    return found


def _vault_get(executable: str, name: str, timeout: float) -> str | None:
    try:
        result = subprocess.run(
            [executable, "get", name, "--reason", _REASON],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            text=True,
            errors="replace",
            timeout=min(_safe_timeout(timeout), _SECRETSPEC_TIMEOUT),
            check=False,
        )
    except subprocess.TimeoutExpired as exc:
        raise CollectorError(f"sudo-secretspec timed out reading {name}") from exc
    except (OSError, subprocess.SubprocessError, ValueError):
        return None
    if result.returncode != 0:
        return None
    stdout: object = result.stdout
    if not isinstance(stdout, str):
        return None
    key = stdout.strip()
    if not key.startswith("oc_"):
        return None
    return key


def _active_credential_label() -> str | None:
    executable = shutil.which("oc-go-key")
    if executable is None:
        return None
    try:
        result = subprocess.run(
            [executable, "list"],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            text=True,
            errors="replace",
            timeout=2.0,
            check=False,
        )
    except (OSError, subprocess.SubprocessError, ValueError):
        return None
    if result.returncode != 0:
        return None
    stdout: object = result.stdout
    if not isinstance(stdout, str):
        return None
    return active_label_from_list_output(stdout)
