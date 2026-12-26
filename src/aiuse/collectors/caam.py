"""Collect vault-profile quotas via ``caam`` (Coding Agent Account Manager).

``caam`` is an account vault beside the live login, not a replacement for
``caut``. ``caam limits --format json`` (never with ``--source``, ``--profile``,
``--best``, ``--rank`` or ``--cached``) reads the **vault profiles** for the
providers that have a usage API — claude, codex, grok, cursor — and returns an
array of ``usage.ProfileUsage`` rows (caam v0.1.23). ``used_percent`` is the
share **consumed** (100 = exhausted) and maps straight through, never inverted.
An empty vault returns ``[]``, which is success. Gemini, opencode and agy have
no limits API in caam, so rows for them do not appear. See docs/caam.md.
"""

from __future__ import annotations

import math
import re
from datetime import datetime
from typing import Any

from aiuse.models import (
    AccountUsage,
    QuotaWindow,
    canonical_provider,
    coerce_float,
    parse_dt,
)
from aiuse.timefmt import format_clock

from .base import CollectorError, CollectorNotInstalled, run_json, which

# caam tool ids -> aiuse canonical provider ids (docs/provider-identity.md;
# do not invent ids). "gemini" and "opencode" also canonicalize through
# models.PROVIDER_ID_ALIASES — spelled out here so every caam id resolves in
# one place; "agy" has no models.py alias, so this is the only place it maps.
_CAAM_PROVIDERS: dict[str, str] = {
    "claude": "claude",
    "codex": "codex",
    "gemini": "antigravity",
    "grok": "grok",
    "opencode": "opencode-go",
    "cursor": "cursor",
    "agy": "antigravity",
}

# Key fragments / value prefixes that must never reach AccountUsage.raw.
_SECRET_KEY_FRAGMENTS = (
    "token",
    "secret",
    "authorization",
    "cookie",
    "refresh",
    "access_token",
    "id_token",
    "api_key",
)
# Match token prefixes not preceded by word/hyphen characters (e.g. start of
# string, "caam health: ", "Bearer ", "token=", punctuation) without flagging
# ordinary words.
_SECRET_TOKEN_RE = re.compile(r"(?<![A-Za-z0-9_-])(?:eyJ|sk-|ghp_|github_pat_)")
_MAX_REDACT_DEPTH = 64

# `caam status` is a local, no-network vault read; a short budget is plenty.
_STATUS_TIMEOUT = 30.0


def collect_caam(*, timeout: float = 90.0) -> list[AccountUsage]:
    """Shell out to ``caam limits --format json``.

    caam's own deadline is 60s; aiuse gives the sweep the same 90s budget as
    openusage_sh. A profile row without a measured window is skipped entirely
    (never a fake 0% row): higher-priority collectors already cover vendors
    whose login is live but whose vault has no quota row.
    """
    if not which("caam"):
        raise CollectorNotInstalled(
            "caam not found on PATH (install: upstream install script or "
            "release tarball from https://github.com/Dicklesworthstone/"
            "coding_agent_account_manager, and ensure ~/.local/bin is on PATH)"
        )

    payload = run_json(["caam", "limits", "--format", "json"], timeout=timeout)
    if not isinstance(payload, list):
        raise CollectorError("caam limits returned non-array JSON")

    status_tools = _status_tools(timeout=_STATUS_TIMEOUT)
    accounts: list[AccountUsage] = []
    for row in payload:
        if not isinstance(row, dict):
            continue
        tool = str(row.get("provider") or "").strip().lower()
        account = _from_row(row, status_tool=status_tools.get(tool))
        if account is not None:
            accounts.append(account)
    return accounts


def _status_tools(*, timeout: float) -> dict[str, dict[str, Any]]:
    """``caam status --json`` tool rows, keyed by caam tool id.

    Best effort only: status is a local read whose failure must never fail
    the collector — its health lines are notes, not data.
    """
    try:
        payload = run_json(["caam", "status", "--json"], timeout=timeout)
    except CollectorError:
        return {}
    if not isinstance(payload, dict):
        return {}
    raw_tools = payload.get("tools")
    if not isinstance(raw_tools, list):
        return {}
    tools: dict[str, dict[str, Any]] = {}
    for entry in raw_tools:
        if isinstance(entry, dict) and entry.get("tool"):
            tools[str(entry["tool"]).strip().lower()] = entry
    return tools


def _from_row(row: dict[str, Any], *, status_tool: dict[str, Any] | None) -> AccountUsage | None:
    """Map one ProfileUsage row onto AccountUsage, or None when unmeasured."""
    caam_id = str(row.get("provider") or "").strip().lower()
    provider = _CAAM_PROVIDERS.get(caam_id, canonical_provider(caam_id))
    usage_value = row.get("usage")
    usage: dict[str, Any] = usage_value if isinstance(usage_value, dict) else {}

    windows = _windows(usage)
    if not windows:
        return None

    raw_source = usage.get("source")
    source_label = str(raw_source) if raw_source else "vault"
    if _looks_secret(source_label):
        source_label = "[redacted]"
    notes = [f"caam vault profile limits via {source_label}."]
    notes.extend(_usage_notes(usage))
    plan = usage.get("plan_type")
    if status_tool is not None:
        notes.extend(_status_notes(status_tool))
        if not plan:
            plan = _identity_plan(status_tool)

    account_text = str(row["profile_name"]) if row.get("profile_name") else None
    plan_text = str(plan) if plan else None

    return AccountUsage(
        source="caam",
        provider=provider,
        account=None if account_text is None or _looks_secret(account_text) else account_text,
        plan=None if plan_text is None or _looks_secret(plan_text) else plan_text,
        windows=windows,
        notes=notes,
        collected_at=_safe_parse_dt(usage.get("fetched_at")),
        raw=_redact(row),
    )


def _windows(usage: dict[str, Any]) -> list[QuotaWindow]:
    """Measured windows; empty when the row errored or quota is unavailable."""
    if str(usage.get("error") or "").strip():
        return []
    if str(usage.get("quota_status") or "").strip().lower() == "unavailable":
        return []
    windows: list[QuotaWindow] = []
    for key, fallback_label in (
        ("primary_window", "primary"),
        ("secondary_window", "secondary"),
        ("tertiary_window", "tertiary"),
    ):
        block = usage.get(key)
        if not isinstance(block, dict):
            continue
        window = _window(block, fallback_label)
        if window is not None:
            windows.append(window)
    return windows


def _window(block: dict[str, Any], fallback_label: str) -> QuotaWindow | None:
    """One UsageWindow; None when missing, unmeasured, or without a used share."""
    if block.get("unmeasured"):
        return None
    used = _finite_float(block.get("used_percent"))
    if used is None:
        return None
    resets = _safe_parse_dt(block.get("resets_at"))
    if resets is not None and resets.year <= 1:
        resets = None  # Go zero time, not a real timestamp
    raw_label = str(block.get("label") or fallback_label)
    return QuotaWindow(
        label=fallback_label if _looks_secret(raw_label) else raw_label,
        used_percent=used,
        remaining_percent=(0.0 if (rem := 100.0 - used) == 0.0 else rem) if 0.0 <= used <= 100.0 else None,
        resets_at=resets,
        reset_description="rolled over — fresh window" if block.get("rolled") else None,
        raw=_redact(block),
    )


def _usage_notes(usage: dict[str, Any]) -> list[str]:
    """Short health lines from the limits payload itself."""
    notes: list[str] = []
    quota_status = str(usage.get("quota_status") or "").strip()
    if quota_status and quota_status != "ok" and not _looks_secret(quota_status):
        notes.append(f"caam quota_status: {quota_status}")
    burn = usage.get("burn_rate")
    if isinstance(burn, dict):
        rate = _finite_float(burn.get("percent_per_hour"))
        if rate is not None:
            notes.append(f"caam burn {rate:g}%/h")
    depletion = _safe_parse_dt(usage.get("estimated_depletion"))
    if depletion is not None and depletion.year > 1:
        notes.append(f"caam estimates depletion at {format_clock(depletion, date=True)}")
    return notes


def _status_notes(status_tool: dict[str, Any]) -> list[str]:
    """Non-secret ``caam status`` health lines for this tool."""
    health_value = status_tool.get("health")
    health = health_value if isinstance(health_value, dict) else {}
    status = str(health.get("status") or "").strip()
    reason = str(health.get("reason") or "").strip()
    notes: list[str] = []
    if status and status != "ok":
        notes.append(f"caam health: {status}" + (f" — {reason}" if reason else ""))
    elif reason:
        notes.append(f"caam health: {reason}")
    if health.get("refresh_due") is True:
        notes.append("caam: refresh_due")
    if health.get("login_required") is True:
        notes.append("caam: login_required")
    expires = str(health.get("expires_at") or "").strip()
    if expires:
        notes.append(f"caam credential expires_at {expires}")
    return [note for note in notes if not _looks_secret(note)]


def _identity_plan(status_tool: dict[str, Any]) -> Any:
    identity = status_tool.get("identity")
    if isinstance(identity, dict):
        return identity.get("plan_type")
    return None


def _finite_float(value: Any) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        val = coerce_float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    if val is None or not math.isfinite(val):
        return None
    return 0.0 if val == 0.0 else val


def _safe_parse_dt(value: Any) -> datetime | None:
    try:
        return parse_dt(value)
    except (OverflowError, ValueError):
        return None


def _looks_secret(value: str) -> bool:
    return bool(_SECRET_TOKEN_RE.search(value))


def _redact(value: Any, *, _depth: int = 0) -> Any:
    """Deep copy with secret keys dropped and token-shaped values redacted."""
    if _depth >= _MAX_REDACT_DEPTH:
        return "[truncated]"
    if isinstance(value, dict):
        out: dict[str, Any] = {}
        for key, item in value.items():
            raw_key = str(key)
            name = raw_key.lower()
            if _looks_secret(raw_key) or any(fragment in name for fragment in _SECRET_KEY_FRAGMENTS):
                continue
            out[raw_key] = _redact(item, _depth=_depth + 1)
        return out
    if isinstance(value, list):
        return [_redact(item, _depth=_depth + 1) for item in value]
    if isinstance(value, str) and _looks_secret(value):
        return "[redacted]"
    return value
