"""Collect live quotas via ``caut`` (Coding Agent Usage Tracker).

``caut`` is a cross-platform CLI port of CodexBar-style usage probes. JSON
schema is ``caut.v1`` (envelope with ``data`` rows per provider).
"""

from __future__ import annotations

import math
import re
from typing import Any

from aiuse.models import (
    AccountUsage,
    BillingKind,
    QuotaWindow,
    keep_copilot_report_window,
)

from .base import CollectorError, CollectorNotInstalled, run_json, which
from .codexbar import PREPAID_HINTS, _billing_kind, _slot_label, _window

# Providers caut can actually fetch rate-limit windows for on a typical Mac
# (as of caut 0.1.0 / 2026-07). Others return "unsupported source … Auto".
# See docs/collectors-caut-openusage.md.
_DEFAULT_CAUT_PROVIDERS = "both"  # claude + codex only
_DEFAULT_CAUT_TIMEOUT = 90.0
_MAX_CAUT_TIMEOUT = 3600.0
_CONTROL_CHAR_RE = re.compile(r"[\x00-\x1f\x7f-\x9f\u2028\u2029\ud800-\udfff]")


def _finite_float(value: Any) -> float | None:
    """Convert numeric values to a finite float, rejecting bool/NaN/Inf/overflow."""
    if isinstance(value, bool) or not isinstance(value, (int, float, str)):
        return None
    try:
        number = float(value)
    except (OverflowError, TypeError, ValueError):
        return None
    if not math.isfinite(number):
        return None
    return 0.0 if number == 0.0 else number


def _safe_timeout(
    timeout: Any,
    default: float = _DEFAULT_CAUT_TIMEOUT,
    maximum: float = _MAX_CAUT_TIMEOUT,
) -> float:
    """Return a finite positive timeout bounded by ``maximum`` (else ``default``)."""
    value = _finite_float(timeout)
    if value is None or value <= 0.0:
        return default
    return min(value, maximum)


def _clean_text(value: Any) -> str | None:
    """Return a stripped non-empty string with control chars and lone surrogates removed."""
    if not isinstance(value, str):
        return None
    cleaned = _CONTROL_CHAR_RE.sub("", value).strip()
    return cleaned or None


def _validate_providers(providers: Any) -> str:
    """Validate and normalize the ``providers`` CLI selector."""
    if not isinstance(providers, str):
        return _DEFAULT_CAUT_PROVIDERS
    if _CONTROL_CHAR_RE.search(providers):
        raise CollectorError("caut providers contains invalid control characters")
    cleaned = providers.strip()
    if cleaned.startswith("-"):
        raise CollectorError("caut providers must not start with '-'")
    return cleaned or _DEFAULT_CAUT_PROVIDERS


def collect_caut(
    *,
    providers: str = _DEFAULT_CAUT_PROVIDERS,
    timeout: float = _DEFAULT_CAUT_TIMEOUT,
) -> list[AccountUsage]:
    """Shell out to ``caut usage --json``.

    Default ``providers=both`` (claude + codex). Passing ``all`` still works but
    most providers error with unsupported Auto strategies on caut 0.1.0.

    Claude windows are flaky upstream (oauth succeeds intermittently while
    doctor still says "Auth missing"). We retry once when no live windows.
    """
    if not which("caut"):
        raise CollectorNotInstalled(
            "caut not found on PATH (install: cargo install --locked "
            "--git https://github.com/Dicklesworthstone/coding_agent_usage_tracker "
            "and ensure ~/.cargo/bin is on PATH, or symlink into ~/.local/bin)"
        )

    accounts = _fetch_caut_accounts(providers=providers, timeout=timeout)
    # Upstream flake: claude-oauth sometimes returns identity-only; one retry
    # often recovers rate-limit windows without forcing claude auth login.
    if not any(_row_has_live_quota(a) for a in accounts):
        accounts = _fetch_caut_accounts(providers=providers, timeout=timeout)
        if accounts and not any(_row_has_live_quota(a) for a in accounts):
            for acc in accounts:
                acc.notes = list(acc.notes) + [
                    "caut returned no quota windows after retry — see "
                    "docs/collectors-caut-openusage.md (claude auth / codex "
                    "identity-only / unsupported providers)."
                ]
                break

    return accounts


def _fetch_caut_accounts(*, providers: str, timeout: float) -> list[AccountUsage]:
    safe_providers = _validate_providers(providers)
    safe_timeout = _safe_timeout(timeout)
    argv = ["caut", "usage", "--json"]
    # caut default is already "both"; only pass --provider when non-default.
    if safe_providers != _DEFAULT_CAUT_PROVIDERS:
        argv.extend(["--provider", safe_providers])

    payload = run_json(argv, timeout=safe_timeout)
    if not isinstance(payload, dict):
        raise CollectorError("caut returned non-object JSON")

    errors_raw = payload.get("errors")
    if isinstance(errors_raw, list):
        error_items: list[Any] = errors_raw
    elif isinstance(errors_raw, (str, dict)):
        error_items = [errors_raw]
    else:
        error_items = []
    global_errors = [formatted for e in error_items if e and (formatted := _format_caut_error(e))]
    # Drop expected "unsupported source … Auto" noise when probing many providers.
    useful_errors = [e for e in global_errors if "unsupported source" not in e.lower()]

    data = payload.get("data")
    if not isinstance(data, list):
        raise CollectorError("caut JSON missing data[] array")

    accounts: list[AccountUsage] = []
    for row in data:
        if isinstance(row, dict):
            accounts.append(_from_row(row))

    if not accounts and useful_errors:
        raise CollectorError("caut: " + "; ".join(useful_errors[:5]))
    if not accounts and global_errors:
        raise CollectorError("caut: " + "; ".join(global_errors[:5]))

    if useful_errors and accounts:
        note = "caut provider errors: " + "; ".join(useful_errors[:8])
        accounts[0].notes = list(accounts[0].notes) + [note]

    return accounts


def _format_caut_error(err: Any) -> str:
    if isinstance(err, dict):
        msg = _clean_text(err.get("message"))
        if msg is not None:
            return msg
        if not err or ("message" in err and len(err) == 1):
            return ""
        return _clean_text(str(err)) or ""
    return _clean_text(err) or ""


def _row_has_live_quota(account: AccountUsage) -> bool:
    if account.error:
        return False
    if account.balance_usd is not None or account.credits_remaining is not None:
        return True
    return any(w.remaining() is not None or w.used_percent is not None for w in account.windows)


def _from_row(row: dict[str, Any]) -> AccountUsage:
    """Map one caut.v1 provider row into AccountUsage (CodexBar-shaped usage)."""
    provider = (_clean_text(row.get("provider")) or "unknown").lower()
    source_tag = _clean_text(row.get("source")) or "unknown"
    err = _format_caut_error(row.get("error"))
    if err:
        return AccountUsage(
            source="caut",
            provider=provider,
            account=_account_from_row(row),
            error=err,
            billing_kind=_billing_kind(provider, None),
            raw=row,
        )

    usage_value = row.get("usage")
    usage: dict[str, Any] = usage_value if isinstance(usage_value, dict) else {}

    windows: list[QuotaWindow] = []
    for index, key in enumerate(("primary", "secondary", "tertiary"), start=1):
        block = usage.get(key)
        if not isinstance(block, dict):
            continue
        label = _slot_label(provider, index, block)
        window = _window(label, block)
        if window:
            windows.append(window)

    if provider == "copilot":
        windows = [window for window in windows if keep_copilot_report_window(window.label)]

    balance_usd = None
    credits_remaining = None
    credits = row.get("credits")
    if isinstance(credits, dict):
        credits_remaining = _finite_float(credits.get("remaining"))
        if credits_remaining is not None and provider in PREPAID_HINTS:
            balance_usd = credits_remaining

    notes: list[str] = [f"Live data fetched by caut via {source_tag}."]
    warning = _clean_text(row.get("authWarning"))
    if warning:
        notes.append(warning)
        # caut 0.1.0 often prints this even when oauth filled rate-limit windows.
        if "auth missing" in warning.lower() and windows:
            notes.append(
                "caut authWarning present but quota windows were returned "
                "(upstream credential-path quirk; ignore if remaining % looks sane)."
            )
        elif "auth missing" in warning.lower() and not windows:
            notes.append(
                "caut has no Claude credential file it understands — try "
                "`claude auth login`, or rely on cswap/OpenUsage for Claude."
            )

    identity_value = usage.get("identity")
    identity = identity_value if isinstance(identity_value, dict) else {}
    plan = (
        _clean_text(usage.get("loginMethod"))
        or _clean_text(identity.get("loginMethod"))
        or _clean_text(row.get("plan"))
    )

    billing = _billing_kind(provider, usage, windows)
    if billing == BillingKind.PREPAID_BALANCE and balance_usd is None and credits_remaining is not None:
        balance_usd = credits_remaining

    # No usable windows/balance — still emit the row so identity is visible.
    if not windows and balance_usd is None and credits_remaining is None:
        if not any(usage.get(k) for k in ("primary", "secondary", "tertiary")):
            notes.append("caut returned identity/auth only (no quota windows this run).")

    return AccountUsage(
        source="caut",
        provider=provider,
        account=_account_from_row(row),
        plan=plan,
        billing_kind=billing,
        windows=windows,
        balance_usd=balance_usd,
        credits_remaining=credits_remaining,
        notes=notes,
        raw=row,
    )


def _account_from_row(row: dict[str, Any]) -> str | None:
    account = _clean_text(row.get("account"))
    if account:
        return account
    usage = row.get("usage")
    if isinstance(usage, dict):
        identity = usage.get("identity")
        if isinstance(identity, dict):
            email = _clean_text(identity.get("accountEmail"))
            if email:
                return email
        email = _clean_text(usage.get("accountEmail"))
        if email:
            return email
    return None
