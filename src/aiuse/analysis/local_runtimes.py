"""Optional loopback probes for local LLM runtimes (advisory only)."""

from __future__ import annotations

import math
import socket
from collections.abc import Mapping, Sequence
from typing import Any

from aiuse.models import BillingKind, Snapshot, Urgency, UseOrLoseAlert

# Safe loopback defaults — never remote hosts unless the operator configures them.
_DEFAULT_ENDPOINTS: list[dict[str, Any]] = [
    {"name": "Ollama", "host": "127.0.0.1", "port": 11434},
    {"name": "LM Studio", "host": "127.0.0.1", "port": 1234},
]


def _as_mapping(value: object) -> Mapping[str, Any] | None:
    return value if isinstance(value, Mapping) else None


def _clean_text(value: object, default: str) -> str:
    if not isinstance(value, str):
        return default
    cleaned = " ".join("".join(" " if ord(c) < 32 or ord(c) == 127 else c for c in value).split())
    return cleaned or default


# Cap probe timeouts so loopback probes cannot hang indefinitely or overflow C time_t.
_MAX_TIMEOUT_SECONDS = 60.0


def _valid_timeout(value: object, default: float = 0.35) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float, str)):
        return default
    try:
        val = float(value)
    except (TypeError, ValueError, OverflowError):
        return default
    if not (math.isfinite(val) and 0 < val <= _MAX_TIMEOUT_SECONDS):
        return default
    return val


def _valid_port(value: object) -> int | None:
    if isinstance(value, (bool, float)):
        return None
    if isinstance(value, int):
        port = value
    elif isinstance(value, str):
        if not (len(value) <= 5 and value.isascii() and value.isdigit()):
            return None
        port = int(value)
    else:
        return None
    if not (1 <= port <= 65535):
        return None
    return port


def _valid_host(value: object) -> str | None:
    if not isinstance(value, str) or not value:
        return None
    if any(ord(c) < 32 or ord(c) == 127 or c.isspace() for c in value):
        return None
    return value


def _is_loopback_host(host: str) -> bool:
    return host.casefold() in ("127.0.0.1", "localhost", "::1")


def _finite_number(value: object) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    try:
        num = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    if not math.isfinite(num):
        return None
    return num


def maybe_local_runtime_alerts(
    snapshot: Snapshot,
    *,
    config: Mapping[str, Any] | None = None,
) -> list[UseOrLoseAlert]:
    """Return INFO alerts when local runtimes are up and cloud quotas look empty.

    Never ranks local models as burn/conserve. Default config has probing **off**.
    """
    root = _as_mapping(config) or {}
    analysis = _as_mapping(root.get("analysis")) or {}
    cfg = _as_mapping(analysis.get("local_runtimes")) or {}
    if cfg.get("enabled") is not True:
        return []

    raw_when = cfg.get("when")
    when = raw_when.strip().lower() if isinstance(raw_when, str) else "empty"
    if when not in ("empty", "always", "always_if_empty"):
        when = "empty"
    if when in ("empty", "always_if_empty") and not _subscriptions_look_empty(snapshot):
        return []

    raw_endpoints = cfg.get("endpoints")
    if (
        isinstance(raw_endpoints, Sequence)
        and not isinstance(raw_endpoints, (str, bytes, bytearray, memoryview))
        and raw_endpoints
    ):
        endpoints: Sequence[Any] = raw_endpoints
    else:
        endpoints = list(_DEFAULT_ENDPOINTS)

    timeout = _valid_timeout(cfg.get("probe_timeout_seconds"), 0.35)
    allow_non_loopback = cfg.get("allow_non_loopback") is True
    alerts: list[UseOrLoseAlert] = []
    for entry in endpoints:
        entry_map = _as_mapping(entry)
        if entry_map is None:
            continue
        name = _clean_text(entry_map.get("name"), "local")
        raw_host = entry_map.get("host")
        if raw_host is None:
            host = "127.0.0.1"
        else:
            parsed_host = _valid_host(raw_host)
            if parsed_host is None:
                continue
            host = parsed_host
        # Refuse non-loopback unless explicitly allowed (safety).
        if not _is_loopback_host(host) and not allow_non_loopback:
            continue
        port = _valid_port(entry_map.get("port"))
        if port is None:
            continue
        if not _tcp_open(host, port, timeout=timeout):
            continue
        where = f"{host}:{port}"
        alerts.append(
            UseOrLoseAlert(
                urgency=Urgency.INFO,
                provider="local",
                account=None,
                window_label=f"{name} @ {where}",
                remaining_percent=0.0,
                days_until_reset=None,
                plan=None,
                message=(f"local: {name} reachable at {where} (not ranked — use when cloud subscriptions are empty)."),
                source="probe",
                score=0.0,
                kind="prepaid",  # inventory-style; n/a band, never burn urgency
            )
        )
    return alerts


def _subscriptions_look_empty(snapshot: Snapshot) -> bool:
    """True when every measured subscription window is at/near 0% remaining."""
    rems: list[float] = []
    for account in snapshot.accounts:
        if account.error and not account.windows:
            continue
        if account.billing_kind in (BillingKind.PREPAID_BALANCE, BillingKind.PAYG_API):
            continue
        for window in account.windows:
            rem = _finite_number(window.remaining())
            if rem is not None:
                rems.append(rem)
    if not rems:
        return False
    return all(r <= 1.0 for r in rems)


def _tcp_open(host: str, port: int, *, timeout: float) -> bool:
    safe_timeout = _valid_timeout(timeout, 0.35)
    valid_port = _valid_port(port)
    valid_host = _valid_host(host)
    if valid_port is None or valid_host is None:
        return False
    try:
        with socket.create_connection((valid_host, valid_port), timeout=safe_timeout):
            return True
    except (OSError, ValueError, OverflowError):
        return False
