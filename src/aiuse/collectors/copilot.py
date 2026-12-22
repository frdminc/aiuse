"""Read GitHub Copilot quota using the active GitHub CLI login."""

from __future__ import annotations

import math
import re
from datetime import datetime
from fractions import Fraction
from typing import Any

from aiuse.models import (
    COPILOT_COMPLETIONS_WINDOW_ID,
    COPILOT_FREE_CHAT_WINDOW_ID,
    AccountUsage,
    BillingKind,
    QuotaWindow,
    parse_dt,
    utcnow,
)

from .base import CollectorError, run_json, which

_ENDPOINT = "copilot_internal/user"
_DEFAULT_TIMEOUT = 15.0
_MAX_TIMEOUT = 3600.0
_CONTROL_AND_SURROGATE_RE = re.compile(r"[\x00-\x1f\x7f-\x9f\u2028\u2029\ud800-\udfff]")


def _safe_timeout(timeout: object, default: float = _DEFAULT_TIMEOUT, maximum: float = _MAX_TIMEOUT) -> float:
    """Sanitize a subprocess timeout to a finite positive float capped at ``maximum``."""
    parsed = _finite_float(timeout)
    if parsed is None or parsed <= 0.0:
        return default
    return min(parsed, maximum)


def _finite_float(value: object) -> float | None:
    """Return a finite float (rejecting bool, non-numeric, OverflowError, NaN/inf) with -0.0 normalized to +0.0."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    try:
        number = float(value)
    except OverflowError:
        return None
    if not math.isfinite(number):
        return None
    return 0.0 if number == 0.0 else number


def _ratio_percent(count: object, entitlement: object) -> float | None:
    """Compute ``count / entitlement * 100`` without overflowing inf into a clamped percent."""
    num = _finite_float(count)
    den = _finite_float(entitlement)
    if num is None or den is None or den <= 0.0:
        return None
    try:
        percent = float((Fraction(num) / Fraction(den)) * 100)
    except (OverflowError, ZeroDivisionError):
        return None
    if not math.isfinite(percent):
        return None
    return 0.0 if percent == 0.0 else percent


def _safe_parse_dt(value: str | None) -> datetime | None:
    """Parse an ISO timestamp string, returning None on ValueError or OverflowError."""
    if value is None:
        return None
    try:
        return parse_dt(value)
    except (ValueError, OverflowError):
        return None


def collect_copilot(*, timeout: float = _DEFAULT_TIMEOUT) -> list[AccountUsage]:
    gh = which("gh")
    if not gh:
        return []
    safe_timeout = _safe_timeout(timeout)
    try:
        payload = run_json([gh, "api", "--hostname", "github.com", _ENDPOINT], timeout=safe_timeout)
    except CollectorError as exc:
        if any(instruction in str(exc) for instruction in ("gh auth login", "set the GH_TOKEN environment variable")):
            return []
        raise
    if not isinstance(payload, dict):
        raise CollectorError("GitHub Copilot quota response is not an object")

    snapshots = payload.get("quota_snapshots")
    if not isinstance(snapshots, dict):
        return []
    plan = _text(payload.get("copilot_plan"))
    is_free = payload.get("access_type_sku") == "free_limited_copilot" or (plan or "").casefold() == "free"
    reset_text = _text(payload.get("quota_reset_date_utc")) or _text(payload.get("quota_reset_date"))
    if not is_free:
        return []
    chat = snapshots.get("chat")
    credits = isinstance(chat, dict) and chat.get("token_based_billing") is True
    metrics = (
        (
            "chat",
            "GitHub Copilot Free chat credits" if credits else "GitHub Copilot Free chat messages",
            "credits" if credits else "requests",
        ),
        ("completions", "GitHub Copilot Free completions", "completions"),
    )
    windows = [
        window
        for key, label, unit in metrics
        if (window := _quota_window(key, label, unit, snapshots.get(key), reset_text)) is not None
    ]
    if not windows:
        return []
    return [
        AccountUsage(
            source="copilot",
            provider="copilot",
            account=_text(payload.get("login")),
            plan="Free",
            billing_kind=BillingKind.SUBSCRIPTION_WINDOW,
            windows=windows,
            collected_at=utcnow(),
        )
    ]


def _text(value: object) -> str | None:
    if not isinstance(value, str):
        return None
    return _CONTROL_AND_SURROGATE_RE.sub("", value).strip() or None


def _quota_window(key: str, label: str, unit: str, snapshot: Any, reset_text: str | None) -> QuotaWindow | None:
    if not isinstance(snapshot, dict) or snapshot.get("unlimited") is True or snapshot.get("has_quota") is False:
        return None

    entitlement = _finite_float(snapshot.get("entitlement"))
    if entitlement is not None and entitlement <= 0.0:
        return None
    remaining = _finite_float(snapshot.get("percent_remaining"))
    if remaining is None:
        count = _finite_float(snapshot.get("quota_remaining"))
        if count is None:
            count = _finite_float(snapshot.get("remaining"))
        if entitlement is None or count is None:
            return None
        remaining = _ratio_percent(count, entitlement)
        if remaining is None:
            return None
    remaining = max(0.0, min(100.0, remaining))
    if remaining == 0.0:
        remaining = 0.0
    used = 100.0 - remaining
    if used == 0.0:
        used = 0.0
    return QuotaWindow(
        label=label,
        used_percent=used,
        remaining_percent=remaining,
        window_minutes=43200,
        window_id=COPILOT_COMPLETIONS_WINDOW_ID if key == "completions" else COPILOT_FREE_CHAT_WINDOW_ID,
        resets_at=_safe_parse_dt(reset_text),
        refill_capacity=entitlement,
        refill_capacity_unit=unit if entitlement is not None else None,
        raw={"resets_at": reset_text},
    )
