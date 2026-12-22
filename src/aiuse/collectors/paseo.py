"""Collect account quotas from the Paseo agent daemon.

``paseo usage ls --json`` (Paseo 0.12+) lists per-account quota windows and
balances for every provider the daemon has logins for, served from the
daemon's five-minute host cache — one cheap local call, no vendor API
traffic. A reading is as of the daemon's last successful refresh
(``successfulAt``), which drives source arbitration like any other
collector. A missing ``paseo`` binary returns no rows (the collector is optional).
Daemon-down (often a restart) surfaces as a one-line collector error, so a
report missing paseo's rows says why;
per-account login problems (``status: unavailable``) are paseo's to fix and
emit no row here.

Only providers aiuse already tracks through a direct collector are mapped
(``_PROVIDER_BY_SOURCE_ID``); everything else the daemon reports is skipped:

- ``cursor``: aiuse's Cursor rows are CodexBar pool families; an
  account-level balance from paseo would fork the pool world
  (docs/cursor-quota.md).
- ``omp``: omp rows need the operator-gate annotations and override
  calibration wired into the CodexBar/admin-api paths
  (docs/omp-cloud-credits.md).
- ``opencode``: OpenCode Go has a native collector with lapsed-plan
  detection (docs/opencode-go-quota.md).
- source ids with no aiuse provider (``pi``, ``muse``, …) cannot be reported;
  ``muse`` specifically stays native-only so its own collector keeps priority.
"""

from __future__ import annotations

import json
import math
from datetime import datetime, timezone
from typing import Any

from aiuse.models import (
    WINDOW_NOMINAL_MINUTES,
    AccountUsage,
    BillingKind,
    QuotaWindow,
    keep_copilot_report_window,
    safe_model_scope,
)

from .base import CollectorError, run_json, which

_PROVIDER_BY_SOURCE_ID: dict[str, str] = {
    "claude": "claude",
    "codex": "codex",
    "copilot": "copilot",
    "grok": "grok",
    "antigravity": "antigravity",
}

_WINDOW_KIND_BY_ID = {"five_hour": "5h", "weekly": "weekly", "monthly": "monthly"}

# Providers whose >= 1-day subscription windows are rolling timers (start on first use).
_ROLLING_WINDOW_PROVIDERS = {"antigravity", "clinepass", "codex"}


def _finite_float(value: Any) -> float | None:
    """Return a finite float for non-bool numeric inputs, normalizing ``-0.0`` to ``+0.0``."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    try:
        num = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    if not math.isfinite(num):
        return None
    return 0.0 if num == 0.0 else num


def _safe_parse_dt(value: Any) -> datetime | None:
    """Parse an ISO timestamp string to UTC, matching ``models.parse_dt`` semantics."""
    if not isinstance(value, str):
        return None
    text = value.strip()
    if not text:
        return None
    # Common variants: ...Z, +00:00, space separator
    text = text.replace("Z", "+00:00")
    try:
        dt = datetime.fromisoformat(text)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc)
    except (ValueError, OverflowError):
        return None


def _clean_text(value: Any, *, max_len: int | None = None) -> str:
    """Strip non-printable characters and outer whitespace from a ``str`` value, else ``""``."""
    if not isinstance(value, str):
        return ""
    cleaned = "".join(c for c in value if c.isprintable()).strip()
    return cleaned[:max_len] if max_len is not None else cleaned


def collect_paseo(*, timeout: float = 30.0) -> list[AccountUsage]:
    if not which("paseo"):
        # Optional, like qwencloud: machines without the daemon stay quiet.
        return []

    try:
        payload = run_json(["paseo", "usage", "ls", "--json"], timeout=timeout)
    except CollectorError as exc:
        raise CollectorError(_short_error(str(exc))) from exc
    entries = payload if isinstance(payload, list) else [payload]
    accounts: list[AccountUsage] = []
    for entry in entries:
        if isinstance(entry, dict):
            account = _from_entry(entry)
            if account is not None:
                accounts.append(account)
    return accounts


def _short_error(message: str) -> str:
    """One line from paseo's JSON error envelope, else the message unchanged.

    A stopped daemon (often a restart in progress) prints a multi-line
    ``{"error": {"code", "message", "details"}}`` object; the report shows it
    as ``daemon not running (DAEMON_NOT_RUNNING)`` instead.
    """
    start = message.find("{")
    if start < 0:
        return message
    try:
        body = json.loads(message[start:])
    except (ValueError, RecursionError):
        return message
    error = body.get("error") if isinstance(body, dict) else None
    if not isinstance(error, dict):
        return message
    code = str(error.get("code") or "").strip()
    if code == "DAEMON_NOT_RUNNING":
        return "paseo daemon not running (DAEMON_NOT_RUNNING); paseo rows skipped this run"
    text = " ".join(str(error.get("message") or "").split())
    return f"paseo usage ls failed ({code}): {text}" if code else text or message


def _from_entry(entry: dict[str, Any]) -> AccountUsage | None:
    raw_source_id = entry.get("sourceId")
    provider = _PROVIDER_BY_SOURCE_ID.get(raw_source_id) if isinstance(raw_source_id, str) else None
    report = entry.get("report")
    if provider is None or not isinstance(report, dict) or report.get("status") != "available":
        return None

    raw_windows = report.get("windows")
    windows = (
        [window for raw in raw_windows if isinstance(raw, dict) and (window := _window(provider, raw)) is not None]
        if isinstance(raw_windows, list)
        else []
    )

    notes = ["Paseo daemon usage report (five-minute host cache; `paseo usage ls`)."]
    raw_balances = report.get("balances")
    if isinstance(raw_balances, list):
        for balance in raw_balances:
            if isinstance(balance, dict):
                note = _balance_note(balance)
                if note:
                    notes.append(note)

    account_field = entry.get("account")
    account_label = _clean_text(account_field.get("label")) or None if isinstance(account_field, dict) else None
    plan_label = _clean_text(report.get("planLabel")) or None
    return AccountUsage(
        source="paseo",
        provider=provider,
        account=account_label,
        plan=plan_label,
        billing_kind=BillingKind.SUBSCRIPTION_WINDOW if windows else BillingKind.UNKNOWN,
        windows=windows,
        notes=notes,
        collected_at=_safe_parse_dt(entry.get("successfulAt")) or _safe_parse_dt(entry.get("fetchedAt")),
        raw={key: value for key, value in entry.items() if key != "icon"},  # icon is a large SVG
    )


def _window(provider: str, raw: dict[str, Any]) -> QuotaWindow | None:
    used = _finite_float(raw.get("usedPct"))
    remaining = _finite_float(raw.get("remainingPct"))
    if remaining is None and used is not None:
        try:
            computed = 100.0 - used
        except (TypeError, ValueError, OverflowError):
            computed = math.nan
        if math.isfinite(computed):
            remaining = _finite_float(min(100.0, max(0.0, computed)))
    if used is None and remaining is None:
        return None

    # Keep raw str window_id intact for _window_kind / safe_model_scope so control chars fail closed.
    raw_window_id = raw.get("id")
    window_id = raw_window_id if isinstance(raw_window_id, str) else ""
    fallback_label = _clean_text(raw.get("label"), max_len=64) or _clean_text(window_id, max_len=64) or "quota"
    label = _label(provider, window_id, fallback_label)
    if provider == "copilot" and not keep_copilot_report_window(label):
        return None
    return QuotaWindow(
        label=label,
        used_percent=used,
        remaining_percent=remaining,
        window_minutes=WINDOW_NOMINAL_MINUTES.get(_window_kind(window_id)),
        resets_at=_safe_parse_dt(raw.get("resetsAt")),
        rolling=provider in _ROLLING_WINDOW_PROVIDERS,
        raw=raw,
    )


def _window_kind(window_id: str) -> str | None:
    if window_id in _WINDOW_KIND_BY_ID:
        return _WINDOW_KIND_BY_ID[window_id]
    # weekly_model_fable & co. are model sublimits of the weekly window.
    if window_id.startswith("weekly_model_"):
        return "weekly"
    return None


def _label(provider: str, window_id: str, label: str) -> str:
    clean_label = _clean_text(label, max_len=64)
    clean_id = _clean_text(window_id, max_len=64)
    if provider == "claude":
        model = window_id.removeprefix("weekly_model_")
        if model != window_id:
            # Not a plain model name: keep the cap under a generic name, never upstream text.
            return f"Claude Code weekly — {safe_model_scope(model.replace('_', ' ').title())}"
        kind = _window_kind(window_id)
        if kind == "5h":
            return "Claude Code 5-hour"
        if kind == "weekly":
            return "Claude Code weekly"
        if kind == "monthly":
            return "Claude Code monthly"
        # Upstream text reaches the terminal: drop control characters, cap the length.
        return f"Claude Code {clean_label}"
    if provider == "copilot":
        return f"GitHub Copilot {clean_label}"
    return f"{provider.replace('-', ' ').title()} {clean_label or clean_id}"


def _balance_note(balance: dict[str, Any]) -> str | None:
    balance_id = _clean_text(balance.get("id"), max_len=64) or "unknown"
    unit = _clean_text(balance.get("unit"), max_len=32)
    suffix = f" {unit}" if unit else ""
    remaining = _finite_float(balance.get("remaining"))
    if remaining is not None:
        return f"paseo balance {balance_id}: {remaining:g}{suffix} left"
    used = _finite_float(balance.get("used"))
    if used is not None:
        return f"paseo balance {balance_id}: {used:g}{suffix} used"
    return None
