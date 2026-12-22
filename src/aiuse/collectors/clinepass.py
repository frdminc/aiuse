"""Collect usage quota directly from ClinePass API.

With no ``[[collectors.clinepass.accounts]]`` configured this reads one
unlabelled key (``AIUSE_CLINE_API_KEY``, else ``sudo-secretspec get
CLINE_API_KEY``). Each configured account is fetched separately and reported
as its own row labelled with the account's ``label``; one account's failure
becomes an error row for that label instead of aborting the others.

A key whose Cline user has no ClinePass plan gets HTTP 404 ("no plan history
found for user"). That row says so instead of a bare 404, and when two
configured labels turn out to be the same Cline user the row names the other
label, since one of those keys then belongs to the wrong account.
"""

from __future__ import annotations

import math
import os
import shutil
import subprocess
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Any

import requests

from aiuse.models import AccountUsage, BillingKind, QuotaWindow, parse_dt
from aiuse.secretspec import resolve_manifest_path

from .base import CollectorError

_API_URL = "https://api.cline.bot/api/v1/users/me/plan/usage-limits"
_USER_URL = "https://api.cline.bot/api/v1/users/me"
_NO_PLAN = "ClinePass: no active plan on this account (HTTP 404)"
_ENV_VAR = "AIUSE_CLINE_API_KEY"
_SECRET_NAME = "CLINE_API_KEY"
_TIMEOUT = 10.0
_HTTP_TIMEOUT = 45.0
_MAX_TIMEOUT = 3600.0
_REASON = "aiuse live quota collection"


def _finite_float(value: Any) -> float | None:
    """Return a finite float with ``-0.0`` normalized to ``+0.0``, else None."""
    if value is None or isinstance(value, bool):
        return None
    try:
        num = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    if not math.isfinite(num):
        return None
    return 0.0 if num == 0.0 else num


def _safe_timeout(
    timeout: object,
    default: float = _TIMEOUT,
    *,
    max_timeout: float | None = None,
) -> float:
    """Return a positive finite timeout clamped to ``[0.1, limit]``.

    ``limit`` defaults to ``default`` when ``max_timeout`` is omitted.
    """
    limit = default if max_timeout is None else max_timeout
    if isinstance(timeout, bool) or not isinstance(timeout, (int, float)):
        return default
    try:
        val = float(timeout)
    except OverflowError:
        return default
    if not math.isfinite(val) or val <= 0:
        return default
    return min(max(val, 0.1), limit)


def _safe_parse_dt(value: Any) -> datetime | None:
    """Parse an ISO timestamp without letting out-of-range offsets raise."""
    try:
        return parse_dt(value)
    except (OverflowError, ValueError):
        return None


@dataclass(frozen=True)
class ClinePassAccount:
    """One ``[[collectors.clinepass.accounts]]`` entry."""

    label: str
    env: tuple[str, ...] = ()
    secret: str | None = None


def parse_accounts(raw: Any) -> list[ClinePassAccount]:
    """Labelled accounts from config; entries without a label are skipped."""
    if not isinstance(raw, (list, tuple)):
        return []
    accounts: list[ClinePassAccount] = []
    for entry in raw:
        if not isinstance(entry, Mapping):
            continue
        label = str(entry.get("label") or "").strip()
        if not label:
            continue
        env_raw = entry.get("env")
        env_items = [env_raw] if isinstance(env_raw, str) else env_raw if isinstance(env_raw, (list, tuple)) else []
        env = tuple(str(name).strip() for name in env_items if str(name).strip())
        secret = str(entry.get("secret") or "").strip() or None
        accounts.append(ClinePassAccount(label=label, env=env, secret=secret))
    return accounts


def collect_clinepass(
    *,
    timeout: float = 45.0,
    environ: Mapping[str, str] | None = None,
    accounts: Any = None,
) -> list[AccountUsage]:
    """Fetch usage limits from the ClinePass API, one row per configured account."""
    env = os.environ if environ is None else environ
    configured = parse_accounts(accounts)
    if configured:
        results = [_collect_account(spec, env, timeout) for spec in configured]
        return _name_shared_users(results, timeout)

    if not str(env.get(_ENV_VAR) or "").strip() and shutil.which("sudo-secretspec") is None:
        # Unconfigured: neither AIUSE_CLINE_API_KEY nor sudo-secretspec is
        # available, so return [] quietly like other optional collectors.
        return []

    api_key, key_error = _resolve_api_key(env, timeout)
    if not api_key:
        # A key source was configured/reachable (sudo-secretspec on PATH) but
        # failed; surface the failure as an error row rather than hiding it.
        return [
            AccountUsage(
                source="clinepass",
                provider="clinepass",
                error=key_error or "ClinePass API key unavailable",
                billing_kind=BillingKind.SUBSCRIPTION_WINDOW,
            )
        ]

    windows = _fetch_windows(api_key, timeout)
    if not windows:
        return [
            AccountUsage(
                source="clinepass",
                provider="clinepass",
                error="ClinePass API returned no valid limits",
                billing_kind=BillingKind.SUBSCRIPTION_WINDOW,
            )
        ]

    return [
        AccountUsage(
            source="clinepass",
            provider="clinepass",
            billing_kind=BillingKind.SUBSCRIPTION_WINDOW,
            windows=windows,
            notes=["Live data fetched directly from ClinePass API."],
        )
    ]


def _collect_account(spec: ClinePassAccount, env: Mapping[str, str], timeout: float) -> tuple[AccountUsage, str | None]:
    """One labelled account and the key it used; every failure is an error row for that label."""

    def error_row(message: str) -> AccountUsage:
        return AccountUsage(
            source="clinepass",
            provider="clinepass",
            account=spec.label,
            error=message,
            billing_kind=BillingKind.SUBSCRIPTION_WINDOW,
        )

    if not spec.env and not spec.secret:
        return error_row(f"ClinePass account {spec.label} has no env or secret configured"), None
    api_key, key_error = _resolve_api_key(env, timeout, env_vars=spec.env, secret=spec.secret, plain_secretspec=True)
    if not api_key:
        return error_row(key_error or "ClinePass API key unavailable"), None
    try:
        windows = _fetch_windows(api_key, timeout)
    except CollectorError as exc:
        return error_row(str(exc)), api_key
    except (ValueError, TypeError, AttributeError) as exc:
        # A malformed limit (e.g. percentUsed "N/A") must not abort the other accounts.
        return error_row(f"ClinePass API returned unparsable limits ({exc.__class__.__name__})"), api_key
    if not windows:
        return error_row("ClinePass API returned no valid limits"), api_key
    row = AccountUsage(
        source="clinepass",
        provider="clinepass",
        account=spec.label,
        billing_kind=BillingKind.SUBSCRIPTION_WINDOW,
        windows=windows,
        notes=["Live data fetched directly from ClinePass API."],
    )
    return row, api_key


def _name_shared_users(results: list[tuple[AccountUsage, str | None]], timeout: float) -> list[AccountUsage]:
    """Rows, with each no-plan row naming any other label that is the same Cline user.

    Costs one ``/users/me`` request per keyed account, and only when some
    account has no plan. A failed lookup leaves the rows as they were.
    """
    rows = [row for row, _key in results]
    if not any(row.error == _NO_PLAN for row in rows):
        return rows
    user_ids = {row.account: _user_id(key, timeout) for row, key in results if key}
    for row in rows:
        own = user_ids.get(row.account)
        if row.error != _NO_PLAN or own is None:
            continue
        same = [label for label, uid in user_ids.items() if uid == own and label != row.account]
        if same:
            others = ", ".join(str(label) for label in same)
            row.error = f"{_NO_PLAN}; same Cline user as {others} (one of these keys is wrong)"
    return rows


def _user_id(api_key: str, timeout: float) -> str | None:
    """The Cline user id behind a key, or None. Never raises, never logs the key."""
    try:
        response = requests.get(
            _USER_URL,
            timeout=timeout,
            headers={"Authorization": f"Bearer {api_key}", "Accept": "application/json"},
        )
        response.raise_for_status()
        data = response.json().get("data")
    except (requests.RequestException, ValueError, AttributeError):
        return None
    uid = data.get("id") if isinstance(data, dict) else None
    return str(uid) if uid else None


def _fetch_windows(api_key: str, timeout: float) -> list[QuotaWindow]:
    """Quota windows for one key. Errors name the failure, never the key."""
    http_timeout = _safe_timeout(timeout, default=_HTTP_TIMEOUT, max_timeout=_MAX_TIMEOUT)
    try:
        response = requests.get(
            _API_URL,
            timeout=http_timeout,
            headers={
                "Authorization": f"Bearer {api_key}",
                "Accept": "application/json",
            },
        )
        response.raise_for_status()
        data = response.json()
    except requests.HTTPError as exc:
        status = exc.response.status_code if exc.response is not None else "unknown"
        if status == 404 and _says_no_plan(exc.response):
            raise CollectorError(_NO_PLAN) from exc
        raise CollectorError(f"ClinePass API returned HTTP {status}") from exc
    except requests.RequestException as exc:
        raise CollectorError(f"ClinePass API request failed: {exc.__class__.__name__}") from exc
    except (ValueError, RecursionError) as exc:
        raise CollectorError("ClinePass API returned invalid JSON") from exc

    if not isinstance(data, dict):
        raise CollectorError("ClinePass API returned invalid JSON")

    if not data.get("success"):
        raise CollectorError("ClinePass API returned success=false")

    payload_data = data.get("data", {})
    if not isinstance(payload_data, dict):
        raise CollectorError("ClinePass API limits missing or invalid type")

    limits_data = payload_data.get("limits", [])
    if not isinstance(limits_data, list):
        raise CollectorError("ClinePass API limits missing or invalid type")

    windows: list[QuotaWindow] = []
    for item in limits_data:
        if not isinstance(item, dict):
            continue
        # Cline returns 'percentUsed'
        percent_used = item.get("percentUsed")
        if percent_used is None:
            continue
        used = _finite_float(percent_used)
        if used is None:
            raise ValueError("invalid percentUsed")
        raw_remaining = 100.0 - used
        if not math.isfinite(raw_remaining):
            raise ValueError("non-finite remaining percent")
        remaining = max(0.0, raw_remaining)
        if remaining == 0.0:
            remaining = 0.0
        label, minutes = _clinepass_window(str(item.get("type") or "unknown"))
        windows.append(
            QuotaWindow(
                label=label,
                used_percent=used,
                remaining_percent=remaining,
                resets_at=_safe_parse_dt(item.get("resetsAt")),
                window_minutes=minutes,
                rolling=True,
            )
        )
    return windows


def _says_no_plan(response: Any) -> bool:
    """True when a 404 body is Cline's "no plan history found for user"."""
    try:
        body = response.json()
    except (ValueError, AttributeError):
        return False
    error = body.get("error") if isinstance(body, dict) else None
    return isinstance(error, str) and "no plan" in error.casefold()


_CLINEPASS_WINDOWS: dict[str, tuple[str, int]] = {
    "five_hour": ("ClinePass 5-hour", 300),
    "weekly": ("ClinePass weekly", 10080),
    "monthly": ("ClinePass monthly", 43200),
}


def _clinepass_window(limit_type: str) -> tuple[str, int | None]:
    mapped = _CLINEPASS_WINDOWS.get(limit_type)
    if mapped:
        return mapped
    return f"ClinePass {limit_type.replace('_', ' ')}", None


def _resolve_api_key(
    env: Mapping[str, str],
    timeout: float,
    *,
    env_vars: Sequence[str] = (_ENV_VAR,),
    secret: str | None = _SECRET_NAME,
    plain_secretspec: bool = False,
) -> tuple[str | None, str | None]:
    """Return (api_key, error). Exactly one is non-None.

    Every failure carries a distinct reason. They used to collapse into a bare
    None, so a broker timeout, a missing binary and an empty secret were
    indistinguishable downstream — and all three silently dropped the provider
    from the snapshot.

    Order: ``env_vars``, then (labelled accounts only) plain ``secretspec get``
    against the aiuse manifest, then ``sudo-secretspec get``.
    """
    for name in env_vars:
        explicit = str(env.get(name) or "").strip()
        if explicit:
            return explicit, None

    env_label = "/".join(env_vars) if env_vars else "no env var"
    if secret is None:
        return None, f"{env_label} unset and no SecretSpec name configured"

    plain_error: str | None = None
    if plain_secretspec:
        api_key, plain_error = _secretspec_get(env, secret, timeout)
        if api_key:
            return api_key, None

    executable = shutil.which("sudo-secretspec")
    if executable is None:
        reason = f"{env_label} unset and sudo-secretspec not on PATH, so {secret} could not be read"
        return None, f"{reason} ({plain_error})" if plain_error else reason

    try:
        result = subprocess.run(
            [
                executable,
                "get",
                secret,
                "--reason",
                _REASON,
            ],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            text=True,
            errors="replace",
            timeout=_safe_timeout(timeout, _TIMEOUT),
            check=False,
        )
    except subprocess.TimeoutExpired:
        # The likeliest intermittent cause: the privilege-separated broker is
        # busy, so the lookup exceeds its window even though the secret exists.
        return None, (f"sudo-secretspec timed out reading {secret} (broker busy?)")
    except (OSError, subprocess.SubprocessError, ValueError) as exc:
        return None, f"sudo-secretspec failed: {exc.__class__.__name__}"

    if result.returncode != 0:
        return None, (f"sudo-secretspec exited {result.returncode} reading {secret}")

    api_key = result.stdout.strip()
    if not api_key:
        return None, f"sudo-secretspec returned an empty {secret}"
    return api_key, None


def _secretspec_get(env: Mapping[str, str], secret: str, timeout: float) -> tuple[str | None, str | None]:
    """Plain ``secretspec get`` against the aiuse manifest (same call as deepseek)."""
    executable = shutil.which("secretspec")
    if executable is None:
        return None, "secretspec not on PATH"
    manifest = str(resolve_manifest_path(env))
    try:
        result = subprocess.run(
            [executable, "get", "--file", manifest, "--reason", _REASON, secret],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            text=True,
            errors="replace",
            timeout=_safe_timeout(timeout, _TIMEOUT),
            check=False,
        )
    except subprocess.TimeoutExpired:
        return None, f"secretspec timed out reading {secret}"
    except (OSError, subprocess.SubprocessError, ValueError) as exc:
        return None, f"secretspec failed: {exc.__class__.__name__}"
    if result.returncode != 0:
        return None, f"secretspec exited {result.returncode} reading {secret}"
    api_key = result.stdout.strip()
    if not api_key:
        return None, f"secretspec returned an empty {secret}"
    return api_key, None
