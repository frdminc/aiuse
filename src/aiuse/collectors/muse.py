"""Collect Muse billing via Meta Model API (Bearer) and dev.meta.ai cookie (GraphQL).

Muse Code bills pay-as-you-go through https://dev.meta.ai / https://api.meta.ai/v1 .
There are two live transports with mutual failover:

  1. Bearer (AIUSE_MUSE_API_KEY / META_API_KEY / secretspec / ~/.config/muse/auth.json
     from `muse login`) → https://api.meta.ai/v1/*
  2. Cookie (AIUSE_MUSE_COOKIE / secretspec MUSE_COOKIE from `aiuse credential refresh muse --from chrome`)
     → GET https://dev.meta.ai/api/auth/me + /api/portal/teams/{id}/billing-banner and /usage.
       The pre-2026-10 Relay page (LSD + fb_dtsg on /usage) is only a fallback when the portal
       routes are absent. https://dev.meta.ai/usage now redirects to the public marketing page.

If one transport is absent or fails, the other is tried. Absent both → [] . 401/403 with a
credential present surfaces as AccountUsage(error=…) only after both transports fail.

As of 2026-08, api.meta.ai exposes /models and /status for the LLM| key but no billing
path (all candidates 404). Cookie path uses the portal billing banner plus
month-to-date USAGE_BILLABLE_COST: Muse's UI "balance" is MTD PAYG spend (counts up),
not prepaid remaining.

A monthly Muse Code plan does not publish a monthly used-percent. The plan meter is
``subs_usage`` on ``POST https://api.meta.ai/muse-code/key`` (Muse CLI keychain access
token): a rolling window (``window_duration_mins``, 300 for the 5-hour clock) and a
weekly window. No active subscription omits ``subs_usage``; the row stays spend-only.
"""

from __future__ import annotations

import json
import math
import os
import re
import shutil
import stat
import subprocess
import threading
import time
from collections.abc import Mapping
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any
from urllib.parse import quote, urlencode, urlsplit

import requests

from aiuse.models import AccountUsage, BillingKind, QuotaWindow, UsageCredits, parse_dt
from aiuse.secretspec import resolve_manifest_path

from .base import CollectorError

_API_BASE = "https://api.meta.ai/v1"
_CANDIDATE_PATHS: tuple[str, ...] = (
    "/usage",
    "/billing/usage",
    "/me/usage",
    "/credits",
    "/billing",
)
_KEY_ENV_PRIMARY = "AIUSE_MUSE_API_KEY"
_KEY_ENV_FALLBACK = "META_API_KEY"
_KEY_SECRET_PRIMARY = "MUSE_API_KEY"
_KEY_SECRET_FALLBACK = "META_API_KEY"
_SECRETSPEC_TIMEOUT = 5.0
_USER_AGENT = "aiuse Muse collector"
_URL_ENV = "AIUSE_MUSE_API_URL"
_AUTH_PATH_ENV = "MUSE_AUTH_PATH"
_MODELS_URL = f"{_API_BASE}/models"

# Device-login access token and Keychain opt-in
_ACCESS_TOKEN_ENV_PRIMARY = "AIUSE_MUSE_ACCESS_TOKEN"
_ACCESS_TOKEN_ENV_FALLBACK = "MUSE_ACCESS_TOKEN"
_KEYCHAIN_OPT_IN_ENV = "AIUSE_MUSE_KEYCHAIN"

# Cookie transport
_COOKIE_ENV = "AIUSE_MUSE_COOKIE"
_COOKIE_SECRET = "MUSE_COOKIE"
_TEAM_ENV = "AIUSE_MUSE_TEAM_ID"
_DEV_HOME_URL = "https://dev.meta.ai/"
_DEV_USAGE_URL = "https://dev.meta.ai/usage"
_GRAPHQL_URL = "https://dev.meta.ai/api/graphql/"
_PORTAL_ORIGIN = "https://dev.meta.ai"
_SIGN_IN_URL = "https://dev.meta.ai/api/auth/login"
# Shown when Chrome still holds a dead llm_sess. /usage is a marketing redirect and
# no longer embeds fb_dtsg; muse.ai is the separate Muse chat app.
_SESSION_REJECTED = (
    "Muse cookie: dev.meta.ai rejected this Chrome session. "
    f"Open {_SIGN_IN_URL} in this Chrome profile and wait until the Model API "
    "dashboard loads, then re-run `aiuse credential refresh muse --from chrome`. "
    "Signing in at https://muse.ai does not create this session, and "
    "https://dev.meta.ai/usage no longer embeds fb_dtsg."
)
# Live Relay persisted query (LLMDCBillingBannerContainerQuery). Meta rotates these;
# free_money_* amounts use PECurrency DEFAULT_AMOUNT_OFFSET=100 (cents for USD).
_BILLING_DOC_ID = "28281552291474266"
_BILLING_FRIENDLY = "LLMDCBillingBannerContainerQuery"
# Home usage summary (LAST_90_DAYS spend_cost_metrics) — Muse UI "balance" is spend that counts up.
_SPEND_DOC_ID = "28692949813640152"
_SPEND_FRIENDLY = "LLMDCHomeContentUsageSummaryQuery"
_PE_AMOUNT_OFFSET = 100.0
# Muse Code plan meter. The API key cannot read it; the device-login access token can.
_MUSE_CODE_KEY_URL = "https://api.meta.ai/muse-code/key"
_KEYCHAIN_SERVICE = "ai.meta.dev.credentials"
_KEYCHAIN_ACCOUNT = "meta"
_SUBS_CACHE_TTL_S = 300.0
_subs_cache_lock = threading.Lock()
# ``payload`` None means "no cached read". A dict (possibly without subs_usage)
# is a fresh key response and is reused for five minutes.
_subs_cache: dict[str, Any] = {"at": 0.0, "payload": None}

_O_NOFOLLOW: int = int(getattr(os, "O_NOFOLLOW", 0))
_O_NONBLOCK: int = int(getattr(os, "O_NONBLOCK", 0))
_O_CLOEXEC: int = int(getattr(os, "O_CLOEXEC", 0))
_MAX_AUTH_BYTES = 1_048_576
_MAX_KEYCHAIN_BYTES = 65_536
_DEFAULT_TIMEOUT = 45.0
_TEAM_ID_BAD_CHARS = frozenset("/?#&@")


def _has_ctrl(value: str) -> bool:
    return any(ord(ch) < 0x20 or 0x7F <= ord(ch) <= 0x9F for ch in value)


def _sanitize_text(value: object, *, limit: int = 300) -> str:
    cleaned = "".join(" " if (ord(ch) < 0x20 or 0x7F <= ord(ch) <= 0x9F) else ch for ch in str(value))
    collapsed = " ".join(cleaned.split())
    if limit <= 0:
        return ""
    if len(collapsed) > limit:
        return collapsed[: limit - 1] + "…"
    return collapsed


def _finite_float(raw: object) -> float | None:
    if isinstance(raw, bool) or raw is None:
        return None
    if isinstance(raw, (int, float)):
        try:
            val = float(raw)
        except (ValueError, OverflowError):
            return None
    elif isinstance(raw, str):
        try:
            val = float(raw.strip())
        except ValueError:
            return None
    else:
        return None
    if not math.isfinite(val):
        return None
    return 0.0 if val == 0.0 else val


def _finite_number(raw: object) -> float | None:
    if isinstance(raw, str):
        return None
    return _finite_float(raw)


def _finite_int(raw: object) -> int | None:
    if isinstance(raw, bool) or raw is None:
        return None
    if isinstance(raw, int):
        try:
            if not math.isfinite(float(raw)):
                return None
        except OverflowError:
            return None
        return raw
    if isinstance(raw, float):
        if not math.isfinite(raw):
            return None
        try:
            return int(raw)
        except (ValueError, OverflowError):
            return None
    return None


def _safe_timeout(timeout: object) -> float:
    if isinstance(timeout, bool) or not isinstance(timeout, (int, float)):
        return _DEFAULT_TIMEOUT
    try:
        value = float(timeout)
    except (ValueError, OverflowError):
        return _DEFAULT_TIMEOUT
    if not math.isfinite(value) or value <= 0:
        return _DEFAULT_TIMEOUT
    return value


def _unique_json_pairs(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    obj: dict[str, Any] = {}
    for key, value in pairs:
        if key in obj:
            raise ValueError(f"Duplicate JSON key: {key!r}")
        obj[key] = value
    return obj


def _reject_nonfinite(token: str) -> Any:
    raise ValueError(f"Non-finite JSON constant: {token!r}")


def _parse_finite_float(token: str) -> float:
    value = float(token)
    if not math.isfinite(value):
        raise ValueError(f"Non-finite JSON float: {token!r}")
    return value


def _strict_json_loads(text: str) -> Any:
    try:
        return json.loads(
            text,
            object_pairs_hook=_unique_json_pairs,
            parse_constant=_reject_nonfinite,
            parse_float=_parse_finite_float,
        )
    except (ValueError, RecursionError) as exc:
        raise ValueError(f"Invalid JSON: {exc}") from exc


_MAX_JSON_DEPTH = 200


def _validate_json_tree(value: object) -> None:
    stack: list[tuple[object, int]] = [(value, 0)]
    while stack:
        current, depth = stack.pop()
        if depth > _MAX_JSON_DEPTH:
            raise ValueError("JSON nesting depth exceeded")
        if isinstance(current, float):
            if not math.isfinite(current):
                raise ValueError("Non-finite float in JSON payload")
        elif isinstance(current, dict):
            for key, child in current.items():
                if not isinstance(key, str):
                    raise ValueError("Non-string key in JSON object")
                stack.append((child, depth + 1))
        elif isinstance(current, (list, tuple)):
            for child in current:
                stack.append((child, depth + 1))


def _decode_response_json(response: Any) -> Any:
    raw_text = getattr(response, "text", None)
    if isinstance(raw_text, str):
        return _strict_json_loads(raw_text)
    payload = response.json()
    _validate_json_tree(payload)
    return payload


def _read_regular_file_utf8(path: Path, *, max_bytes: int = _MAX_AUTH_BYTES) -> str:
    raw_path = os.fspath(path)
    if not raw_path or _has_ctrl(raw_path):
        raise ValueError("Invalid file path")
    flags = os.O_RDONLY | _O_NOFOLLOW | _O_NONBLOCK | _O_CLOEXEC
    fd = os.open(raw_path, flags)
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise ValueError("Path is not a regular file")
        if st.st_size > max_bytes:
            raise ValueError("File exceeds maximum allowed size")
        chunks: list[bytes] = []
        total = 0
        limit = max_bytes + 1
        while total < limit:
            chunk = os.read(fd, min(65_536, limit - total))
            if not chunk:
                break
            chunks.append(chunk)
            total += len(chunk)
            if total > max_bytes:
                raise ValueError("File exceeds maximum allowed size")
    finally:
        os.close(fd)
    return b"".join(chunks).decode("utf-8")


def _scrub_secrets(text: str, *secrets: str | None) -> str:
    result = text
    unique = sorted(
        {s.strip() for s in secrets if isinstance(s, str) and s.strip()},
        key=len,
        reverse=True,
    )
    for secret in unique:
        if len(secret) >= 6:
            result = result.replace(secret, "[REDACTED]")
        elif result.strip() == secret:
            result = "[REDACTED]"
    return result


def _safe_display_url(url: str, *secrets: str | None) -> str:
    display = url
    try:
        parsed = urlsplit(url)
        if parsed.query or parsed.fragment:
            display = parsed._replace(query="", fragment="").geturl()
    except ValueError:
        display = url
    return _sanitize_text(_scrub_secrets(display, *secrets), limit=600)


def _clean_header_secret(value: object) -> str | None:
    if not isinstance(value, str):
        return None
    if _has_ctrl(value):
        return None
    cleaned = value.strip()
    return cleaned or None


def _clean_override_url(url: str) -> str:
    if not isinstance(url, str):
        raise CollectorError("Muse API: invalid AIUSE_MUSE_API_URL")
    if not url:
        raise CollectorError("Muse API: empty AIUSE_MUSE_API_URL")
    if _has_ctrl(url) or any(ch.isspace() for ch in url):
        raise CollectorError("Muse API: AIUSE_MUSE_API_URL must not contain whitespace or control characters")
    try:
        parsed = urlsplit(url)
        _ = parsed.port
    except ValueError as exc:
        raise CollectorError("Muse API: malformed AIUSE_MUSE_API_URL") from exc
    if parsed.scheme.lower() != "https":
        raise CollectorError("Muse API: AIUSE_MUSE_API_URL must use https://")
    if not parsed.hostname:
        raise CollectorError("Muse API: AIUSE_MUSE_API_URL must include a hostname")
    if parsed.username is not None or parsed.password is not None:
        raise CollectorError("Muse API: AIUSE_MUSE_API_URL must not contain embedded credentials")
    return url


def _clean_team_id(team_id: object) -> str | None:
    if not isinstance(team_id, str):
        return None
    if _has_ctrl(team_id):
        return None
    cleaned = team_id.strip()
    if not cleaned or any(ch.isspace() or ch in _TEAM_ID_BAD_CHARS for ch in cleaned):
        return None
    return cleaned


def _expand_user_path(raw: str, env: Mapping[str, str]) -> Path | None:
    if raw == "~":
        return None
    if raw.startswith("~/"):
        home_raw = env.get("HOME")
        if not isinstance(home_raw, str) or _has_ctrl(home_raw):
            return None
        home = home_raw.strip()
        if not home:
            return None
        return Path(home) / raw[2:]
    if raw.startswith("~"):
        return None
    return Path(raw)


def _safe_resolve_manifest_path(env: Mapping[str, str]) -> str | None:
    try:
        manifest = str(resolve_manifest_path(env))
    except (OSError, RuntimeError, ValueError):
        return None
    if not manifest or _has_ctrl(manifest):
        return None
    return manifest


def collect_muse(
    *,
    timeout: float = _DEFAULT_TIMEOUT,
    environ: Mapping[str, str] | None = None,
) -> list[AccountUsage]:
    """Return the native Muse source via Bearer or cookie, with mutual failover."""
    safe_timeout = _safe_timeout(timeout)
    env = os.environ if environ is None else environ
    allow_local = environ is None
    key, account = _resolve_key_and_account(env, safe_timeout, allow_local=allow_local)
    cookie = _resolve_cookie(env, safe_timeout, allow_secretspec=allow_local)

    if not key and not cookie:
        return []

    errors: list[str] = []
    soft_from_key: list[AccountUsage] | None = None
    # Try Bearer first (stable, no JS scrape)
    if key:
        try:
            accounts = _collect_via_api_key(key, env, safe_timeout, account=account)
            if accounts:
                # Soft inventory (key OK, no billing JSON) yields to cookie when present.
                if cookie and _is_soft_inventory_row(accounts[0]):
                    soft_from_key = accounts
                else:
                    return _merge_subscription_windows(accounts, safe_timeout, allow_local=allow_local, env=env)
        except CollectorError as exc:
            msg = _sanitize_text(_scrub_secrets(str(exc), key, cookie), limit=600)
            errors.append(msg)
            # If cookie absent, surface the Bearer error appropriately
            if not cookie:
                if "401" in msg or "403" in msg:
                    # Surface as error row (like original behavior)
                    return [
                        AccountUsage(
                            source="muse",
                            provider="muse",
                            account=account,
                            error=msg,
                            billing_kind=BillingKind.PAYG_API,
                            notes=[msg],
                        )
                    ]
                raise CollectorError(msg) from exc

    if cookie:
        try:
            cookie_accounts = _collect_via_cookie(cookie, env, safe_timeout, account=account)
            if cookie_accounts:
                return _merge_subscription_windows(
                    cookie_accounts,
                    safe_timeout,
                    allow_local=allow_local,
                    env=env,
                )
        except CollectorError as exc:
            msg = _sanitize_text(_scrub_secrets(str(exc), key, cookie), limit=600)
            errors.append(msg)
            if soft_from_key is not None:
                # Prefer visible key-authenticated inventory over a cookie scrape failure.
                row = soft_from_key[0]
                row.notes = [
                    *row.notes,
                    f"Cookie balance unavailable: {msg}",
                ]
                return _merge_subscription_windows(soft_from_key, safe_timeout, allow_local=allow_local, env=env)
            if key:
                # Both failed
                raise CollectorError(
                    _sanitize_text(_scrub_secrets("; ".join(errors), key, cookie), limit=1200)
                ) from exc
            # No key, only cookie failed
            if "401" in msg or "403" in msg or "team_id" in msg.lower() or "fb_dtsg" in msg.lower():
                return [
                    AccountUsage(
                        source="muse",
                        provider="muse",
                        account=account,
                        error=msg,
                        billing_kind=BillingKind.PAYG_API,
                        notes=[msg],
                    )
                ]
            raise CollectorError(msg) from exc

    if soft_from_key is not None:
        return _merge_subscription_windows(soft_from_key, safe_timeout, allow_local=allow_local, env=env)

    # One transport was tried and failed with non-401 without fallback
    if errors:
        raise CollectorError(_sanitize_text(_scrub_secrets(errors[-1], key, cookie), limit=600))
    return []


def _is_soft_inventory_row(account: AccountUsage) -> bool:
    return (
        account.balance_usd is None
        and account.credits_remaining is None
        and not account.windows
        and account.usage_credits is None
        and not account.error
    )


def _collect_via_api_key(
    key: str,
    env: Mapping[str, str],
    timeout: float,
    *,
    account: str | None = None,
) -> list[AccountUsage]:
    safe_timeout = _safe_timeout(timeout)
    raw_override = env.get(_URL_ENV)
    if raw_override is not None:
        if not isinstance(raw_override, str):
            raise CollectorError("Muse API: invalid AIUSE_MUSE_API_URL")
        if raw_override.strip() or _has_ctrl(raw_override):
            override_url = _clean_override_url(raw_override)
            data = _fetch_json(override_url, key, safe_timeout)
            safe_override_url = _safe_display_url(override_url, key)
            return _account_from_payload(data, safe_override_url, account=account)
    last_error: CollectorError | None = None
    saw_only_404 = True
    for path in _CANDIDATE_PATHS:
        url = _API_BASE + path
        try:
            data = _fetch_json(url, key, safe_timeout)
        except CollectorError as exc:
            if "401" in str(exc) or "403" in str(exc):
                raise
            last_error = exc
            if "404" not in str(exc):
                saw_only_404 = False
            continue
        try:
            return _account_from_payload(data, _safe_display_url(url, key), account=account)
        except CollectorError as exc:
            last_error = exc
            saw_only_404 = False
            continue
    if saw_only_404 and _api_key_validates(key, safe_timeout):
        return [_soft_inventory_account(account=account)]
    if last_error is not None:
        raise last_error
    raise CollectorError("Muse API: no candidate endpoint returned usable JSON")


def _api_key_validates(key: str, timeout: float) -> bool:
    """True when /models accepts the Bearer key (billing may still be unavailable)."""
    clean_key = _clean_header_secret(key)
    if clean_key is None:
        return False
    req_timeout = _safe_timeout(timeout)
    try:
        response = requests.get(
            _MODELS_URL,
            timeout=req_timeout,
            headers={
                "Authorization": f"Bearer {clean_key}",
                "User-Agent": _USER_AGENT,
                "Accept": "application/json",
                "x-api-version": "1.0.0",
            },
        )
    except requests.RequestException:
        return False
    return response.status_code == 200


def _soft_inventory_account(*, account: str | None) -> AccountUsage:
    return AccountUsage(
        source="muse",
        provider="muse",
        account=account,
        billing_kind=BillingKind.PAYG_API,
        notes=[
            "Muse API key accepted (/models); Meta does not expose a billing endpoint on api.meta.ai yet.",
            "For live balance: sign into https://dev.meta.ai/api/auth/login in Chrome, then run "
            "`aiuse credential refresh muse --from chrome`.",
        ],
    )


class _PortalUnavailable(Exception):
    """Portal routes are missing, so the legacy HTML scrape may still work."""


def _collect_via_cookie(
    cookie: str,
    env: Mapping[str, str],
    timeout: float,
    *,
    account: str | None = None,
) -> list[AccountUsage]:
    """Read Model API billing. Portal JSON first; Relay HTML only if those routes are gone."""
    try:
        return _collect_via_portal(cookie, env, timeout, account=account)
    except _PortalUnavailable:
        return _collect_via_legacy_cookie(cookie, env, timeout, account=account)


def _collect_via_legacy_cookie(
    cookie: str,
    env: Mapping[str, str],
    timeout: float,
    *,
    account: str | None = None,
) -> list[AccountUsage]:
    safe_timeout = _safe_timeout(timeout)
    # Prefer explicit team_id (env / operator URL). Bare /usage without team_id redirects to auth.
    raw_team = env.get(_TEAM_ENV)
    team_id = ""
    if raw_team is not None:
        if not isinstance(raw_team, str):
            raise CollectorError("Muse cookie: invalid AIUSE_MUSE_TEAM_ID")
        if raw_team.strip() or _has_ctrl(raw_team):
            clean_team = _clean_team_id(raw_team)
            if clean_team is None:
                raise CollectorError("Muse cookie: invalid AIUSE_MUSE_TEAM_ID")
            team_id = clean_team
    html = _fetch_dev_session_html(cookie, safe_timeout, team_id=team_id or None)
    if not team_id:
        team_id = _clean_team_id(_extract_team_id(html)) or ""
    lsd = _clean_header_secret(_extract_lsd(html))
    dtsg = _clean_header_secret(_extract_dtsg(html))
    if not team_id:
        raise CollectorError(
            "Muse cookie: team_id not found in dev.meta.ai HTML; set AIUSE_MUSE_TEAM_ID "
            "(from the team_id= query param on https://dev.meta.ai/usage) or re-run "
            "`aiuse credential refresh muse --from chrome`"
        )
    if not dtsg:
        dtsg = lsd or ""
    if not dtsg:
        raise CollectorError(
            "Muse cookie: fb_dtsg not found in dev.meta.ai HTML; sign in to "
            "https://dev.meta.ai/usage in Chrome and re-run `aiuse credential refresh muse --from chrome`"
        )
    data = _post_muse_graphql(
        cookie,
        lsd or "",
        dtsg,
        team_id,
        safe_timeout,
        doc_id=_BILLING_DOC_ID,
        friendly=_BILLING_FRIENDLY,
        variables={"team_id": team_id},
    )
    spend_usd: float | None = None
    spend_raw: Any = None
    try:
        spend_raw = _post_muse_graphql(
            cookie,
            lsd or "",
            dtsg,
            team_id,
            safe_timeout,
            doc_id=_SPEND_DOC_ID,
            friendly=_SPEND_FRIENDLY,
            variables={
                "team_id": team_id,
                "team_id_is_null": False,
                "__relay_internal__pv__Usage_ShouldIncludeCostMetricsrelayprovider": True,
                "__relay_internal__pv__Usage_ShouldIncludeBatchMetricsrelayprovider": False,
            },
        )
        spend_usd = _mtd_total_spend_usd(spend_raw)
    except CollectorError:
        spend_usd = None
    accounts = _accounts_from_muse_cookie_payloads(
        data,
        spend_usd=spend_usd,
        spend_raw=spend_raw,
        url=_GRAPHQL_URL,
    )
    if account:
        for row in accounts:
            if not row.account:
                row.account = account
    return accounts


def _portal_headers(cookie: str) -> dict[str, str]:
    clean_cookie = _clean_header_secret(cookie)
    if clean_cookie is None:
        raise CollectorError("Muse cookie: invalid cookie header")
    return {
        "Cookie": clean_cookie,
        "User-Agent": _USER_AGENT,
        "Accept": "application/json",
        "Referer": f"{_PORTAL_ORIGIN}/",
    }


def _portal_get(cookie: str, path: str, timeout: float, *, missing_ok: bool = False) -> Any | None:
    """GET a Model API portal route.

    401/403 and a login redirect are a dead Chrome session. 404 or a non-JSON
    body means this deployment has no portal (legacy Relay scrape may apply),
    unless ``missing_ok`` treats 404 as an absent optional route.
    """
    headers = _portal_headers(cookie)
    url = f"{_PORTAL_ORIGIN}{path}"
    req_timeout = _safe_timeout(timeout)
    try:
        resp = requests.get(
            url,
            timeout=req_timeout,
            allow_redirects=True,
            headers=headers,
        )
    except requests.RequestException as exc:
        raise CollectorError(f"Muse cookie: failed to fetch {path}: {exc.__class__.__name__}") from exc
    final = resp.url or ""
    if resp.status_code in (401, 403) or "auth.meta.com" in final:
        raise CollectorError(_SESSION_REJECTED)
    if resp.status_code == 404:
        if missing_ok:
            return None
        raise _PortalUnavailable()
    try:
        resp.raise_for_status()
    except requests.HTTPError as exc:
        raise CollectorError(f"Muse cookie: dev.meta.ai portal returned HTTP {resp.status_code} for {path}") from exc
    try:
        payload = _decode_response_json(resp)
    except (ValueError, AttributeError, RecursionError) as exc:
        if missing_ok:
            return None
        raise _PortalUnavailable() from exc
    if not isinstance(payload, (dict, list)):
        if missing_ok:
            return None
        raise _PortalUnavailable()
    return payload


def _team_id_of(team: Any) -> str | None:
    if not isinstance(team, dict):
        return None
    for key in ("id", "team_id", "teamId"):
        value = team.get(key)
        if isinstance(value, bool) or value is None:
            continue
        if isinstance(value, int):
            candidate = _clean_team_id(str(value))
        elif isinstance(value, str):
            candidate = _clean_team_id(value)
        else:
            continue
        if candidate is not None:
            return candidate
    return None


def _pick_team_id(teams: list[Any], wanted: str) -> str:
    ids = [team_id for team in teams if (team_id := _team_id_of(team))]
    if wanted:
        clean_wanted = _clean_team_id(wanted)
        if clean_wanted is None:
            raise CollectorError("Muse cookie: invalid AIUSE_MUSE_TEAM_ID")
        return clean_wanted
    if not ids:
        raise CollectorError(
            "Muse cookie: Model API session has no team id. "
            f"Open {_SIGN_IN_URL} and finish signing in, or set AIUSE_MUSE_TEAM_ID."
        )
    return ids[0]


def _iana_timezone() -> str:
    try:
        parts = Path("/etc/localtime").resolve().parts
    except OSError:
        return "UTC"
    if "zoneinfo" not in parts:
        return "UTC"
    name = "/".join(parts[parts.index("zoneinfo") + 1 :])
    return name or "UTC"


def _minor_to_usd(raw: Any, *, offset: float = 100.0) -> float | None:
    clean_offset = _finite_float(offset)
    if clean_offset is None or clean_offset <= 0:
        return None
    val = _finite_float(raw)
    if val is None:
        return None
    try:
        result = val / clean_offset
    except (OverflowError, ZeroDivisionError):
        return None
    if not math.isfinite(result):
        return None
    return 0.0 if result == 0.0 else result


def _free_remaining_usd(banner: Any) -> float | None:
    """Free-credit remaining from the portal billing banner, in dollars."""
    if not isinstance(banner, dict):
        return None
    kind = banner.get("kind")
    if kind == "free_untouched":
        return _minor_to_usd(banner.get("grant_minor_units"))
    if kind == "free_partial":
        return _minor_to_usd(banner.get("remaining_minor_units"))
    return None


def _usage_point_usd(point: dict[str, Any], offset: float) -> float | None:
    # Dashboard formula for USAGE_BILLABLE_COST: amount is minor units
    # (currency.offset, default 100). Missing amount falls back to value/1e8.
    clean_offset = _finite_float(offset)
    if clean_offset is None or clean_offset <= 0:
        return None
    if point.get("amount") is not None:
        return _minor_to_usd(point.get("amount"), offset=clean_offset)
    if point.get("value") is not None:
        scaled = _minor_to_usd(point.get("value"), offset=1e8)
        if scaled is None:
            return None
        try:
            result = scaled / clean_offset
        except (OverflowError, ZeroDivisionError):
            return None
        if not math.isfinite(result):
            return None
        return 0.0 if result == 0.0 else result
    return None


def _mtd_from_portal_usage(payload: Any) -> float | None:
    """Sum TOTAL billable cost for the current calendar month, in dollars."""
    if not isinstance(payload, dict):
        return None
    series = payload.get("series")
    if not isinstance(series, list):
        return None
    currency = payload.get("currency") if isinstance(payload.get("currency"), dict) else {}
    raw_offset = currency.get("offset") if isinstance(currency, dict) else None
    offset = _finite_float(raw_offset)
    if offset is None or offset < 1:
        offset = 100.0
    prefix = date.today().strftime("%Y-%m")
    totals = [row for row in series if isinstance(row, dict) and row.get("type") == "TOTAL"]
    rows = totals or [row for row in series if isinstance(row, dict)]
    saw_point = False
    found = False
    mtd = 0.0
    for row in rows:
        points = row.get("data_points")
        if not isinstance(points, list):
            continue
        for point in points:
            if not isinstance(point, dict):
                continue
            saw_point = True
            day = str(point.get("date") or "")
            if not day.startswith(prefix):
                continue
            amount = _usage_point_usd(point, offset)
            if amount is None:
                continue
            new_mtd = mtd + amount
            if not math.isfinite(new_mtd):
                continue
            mtd = new_mtd
            found = True
    if not saw_point:
        return None
    if not found:
        return 0.0
    return 0.0 if mtd == 0.0 else mtd


def _account_label_from_me(me: Any, account: str | None) -> str | None:
    if account:
        return account
    if not isinstance(me, dict):
        return None
    candidates: list[Any] = [me, me.get("user") if isinstance(me.get("user"), dict) else None]
    for obj in candidates:
        if not isinstance(obj, dict):
            continue
        for key in ("email", "user_email", "name"):
            value = obj.get(key)
            if isinstance(value, str) and value.strip():
                cleaned = _sanitize_text(value, limit=254)
                if cleaned:
                    return cleaned
    return None


def _accounts_from_portal(
    banner: Any,
    spend_usd: float | None,
    *,
    team_id: str,
    usage_raw: Any,
) -> list[AccountUsage]:
    free_remaining = _free_remaining_usd(banner)
    notes = [
        "Live data fetched directly from Muse (dev.meta.ai portal).",
        f"Endpoint: {_PORTAL_ORIGIN}/api/portal/teams/{team_id}/usage",
        "Muse dashboard balance is ↑ PAYG spend (counts up from $0), "
        "not ↓ prepaid (DeepSeek / oc-zen count down to $0).",
    ]
    raw: dict[str, Any] = {"team_id": team_id, "banner": banner}
    if usage_raw is not None:
        raw["usage"] = usage_raw
    if isinstance(banner, dict) and banner.get("kind"):
        notes.append(f"Muse billing banner: {_sanitize_text(banner.get('kind'), limit=100)}.")
    if spend_usd is not None:
        notes.append(f"Muse spend this month: ↑ ${spend_usd:.2f} PAYG.")
        return [
            AccountUsage(
                source="muse",
                provider="muse",
                billing_kind=BillingKind.PAYG_API,
                balance_usd=None,
                usage_credits=UsageCredits(used=spend_usd, currency="USD"),
                notes=notes,
                raw=raw,
            )
        ]
    if free_remaining is not None and free_remaining > 0:
        notes.append(f"Muse free credits remaining: ↓ ${free_remaining:.2f} prepaid.")
        return [
            AccountUsage(
                source="muse",
                provider="muse",
                billing_kind=BillingKind.PREPAID_BALANCE,
                balance_usd=free_remaining,
                notes=notes,
                raw=raw,
            )
        ]
    raise CollectorError(
        "Muse cookie: could not read MTD spend and free credits are empty; "
        "re-run `aiuse credential refresh muse --from chrome`"
    )


def _collect_via_portal(
    cookie: str,
    env: Mapping[str, str],
    timeout: float,
    *,
    account: str | None = None,
) -> list[AccountUsage]:
    safe_timeout = _safe_timeout(timeout)
    me = _portal_get(cookie, "/api/auth/me", safe_timeout)
    teams_payload = _portal_get(cookie, "/api/portal/teams", safe_timeout)
    if isinstance(teams_payload, dict):
        teams = teams_payload.get("teams")
    elif isinstance(teams_payload, list):
        teams = teams_payload
    else:
        teams = None
    if not isinstance(teams, list) or not teams:
        raise CollectorError(
            "Muse cookie: Model API session returned no teams. "
            f"Open {_SIGN_IN_URL} until the dashboard loads, then re-run "
            "`aiuse credential refresh muse --from chrome`."
        )
    raw_wanted = env.get(_TEAM_ENV)
    wanted = ""
    if raw_wanted is not None:
        if not isinstance(raw_wanted, str):
            raise CollectorError("Muse cookie: invalid AIUSE_MUSE_TEAM_ID")
        if raw_wanted.strip() or _has_ctrl(raw_wanted):
            clean_wanted = _clean_team_id(raw_wanted)
            if clean_wanted is None:
                raise CollectorError("Muse cookie: invalid AIUSE_MUSE_TEAM_ID")
            wanted = clean_wanted
    team_id = _pick_team_id(teams, wanted)
    team_path = quote(team_id, safe="")
    try:
        banner = _portal_get(
            cookie,
            f"/api/portal/teams/{team_path}/billing-banner",
            safe_timeout,
            missing_ok=True,
        )
    except CollectorError as exc:
        if str(exc) == _SESSION_REJECTED:
            raise
        banner = None
    today = date.today()
    query = urlencode(
        {
            "metric": "USAGE_BILLABLE_COST",
            "start_date": today.replace(day=1).isoformat(),
            "end_date": today.isoformat(),
            "timezone": _iana_timezone(),
        }
    )
    usage_raw: Any = None
    spend_usd: float | None = None
    try:
        usage_raw = _portal_get(
            cookie,
            f"/api/portal/teams/{team_path}/usage?{query}",
            safe_timeout,
            missing_ok=True,
        )
        spend_usd = _mtd_from_portal_usage(usage_raw)
    except CollectorError as exc:
        if str(exc) == _SESSION_REJECTED:
            raise
        spend_usd = None
    label = _account_label_from_me(me, account)
    accounts = _accounts_from_portal(banner, spend_usd, team_id=team_id, usage_raw=usage_raw)
    if label:
        for row in accounts:
            if not row.account:
                row.account = label
    return accounts


def _fetch_dev_session_html(cookie: str, timeout: float, *, team_id: str | None = None) -> str:
    """Load a logged-in Model API HTML shell (LSD/DTSG + optional team_id scrape)."""
    clean_cookie = _clean_header_secret(cookie)
    if clean_cookie is None:
        raise CollectorError("Muse cookie: invalid cookie header")
    safe_timeout = _safe_timeout(timeout)
    urls: list[str] = []
    if team_id is not None:
        clean_team = _clean_team_id(team_id)
        if clean_team is None:
            raise CollectorError("Muse cookie: invalid team_id")
        team_param = quote(clean_team, safe="")
        urls.append(f"{_DEV_USAGE_URL}/?team_id={team_param}")
        urls.append(f"{_DEV_HOME_URL}?team_id={team_param}")
    urls.extend([_DEV_HOME_URL, f"{_DEV_USAGE_URL}/"])
    last_error: CollectorError | None = None
    for url in urls:
        try:
            resp = requests.get(
                url,
                timeout=safe_timeout,
                allow_redirects=True,
                headers={
                    "Cookie": clean_cookie,
                    "User-Agent": _USER_AGENT,
                    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
                },
            )
            if resp.status_code in (401, 403):
                raise CollectorError(_SESSION_REJECTED)
            resp.raise_for_status()
            text = resp.text
            # auth.meta.com login waterfall is not usable
            if "auth.meta.com" in (resp.url or ""):
                last_error = CollectorError(_SESSION_REJECTED)
                continue
            if _extract_dtsg(text) or _extract_lsd(text):
                return text
            # Tiny Error shells without tokens are not usable
            if len(text) < 5000:
                last_error = CollectorError(_SESSION_REJECTED)
                continue
            last_error = CollectorError(_SESSION_REJECTED)
        except CollectorError as exc:
            last_error = exc
        except requests.RequestException as exc:
            last_error = CollectorError(f"Muse cookie: failed to fetch {url}: {exc.__class__.__name__}")
    if last_error is not None:
        raise last_error
    raise CollectorError("Muse cookie: failed to fetch a usable dev.meta.ai session page")


def _post_muse_graphql(
    cookie: str,
    lsd: str,
    dtsg: str,
    team_id: str,
    timeout: float,
    *,
    doc_id: str,
    friendly: str,
    variables: dict[str, Any],
) -> Any:
    clean_cookie = _clean_header_secret(cookie)
    if clean_cookie is None:
        raise CollectorError("Muse cookie: invalid cookie header")
    clean_team = _clean_team_id(team_id)
    if clean_team is None:
        raise CollectorError("Muse cookie: invalid team_id")
    clean_lsd = ""
    if lsd:
        validated_lsd = _clean_header_secret(lsd)
        if validated_lsd is None:
            raise CollectorError("Muse cookie: invalid lsd token")
        clean_lsd = validated_lsd
    clean_dtsg = _clean_header_secret(dtsg)
    if clean_dtsg is None:
        raise CollectorError("Muse cookie: invalid fb_dtsg token")
    clean_friendly = _clean_header_secret(friendly)
    if clean_friendly is None:
        raise CollectorError("Muse cookie: invalid GraphQL friendly name")
    try:
        encoded_vars = json.dumps(variables, allow_nan=False)
    except (ValueError, TypeError) as exc:
        raise CollectorError("Muse cookie: invalid GraphQL variables") from exc
    headers = {
        "Cookie": clean_cookie,
        "User-Agent": _USER_AGENT,
        "Content-Type": "application/x-www-form-urlencoded",
        "Accept": "*/*",
        "Origin": "https://dev.meta.ai",
        "Referer": f"https://dev.meta.ai/usage/?team_id={quote(clean_team, safe='')}",
        "X-FB-Friendly-Name": clean_friendly,
        "X-ASBD-ID": "359341",
    }
    if clean_lsd:
        headers["X-FB-LSD"] = clean_lsd
    data = {
        "fb_dtsg": clean_dtsg,
        "lsd": clean_lsd,
        "doc_id": doc_id,
        "variables": encoded_vars,
    }
    req_timeout = _safe_timeout(timeout)
    try:
        resp = requests.post(_GRAPHQL_URL, headers=headers, data=data, timeout=req_timeout)
        if resp.status_code in (401, 403):
            raise CollectorError(
                f"Muse cookie rejected by dev.meta.ai GraphQL (HTTP {resp.status_code}); "
                "re-run `aiuse credential refresh muse --from chrome`"
            )
        resp.raise_for_status()
        try:
            payload = _decode_response_json(resp)
        except (ValueError, RecursionError) as exc:
            raw_text = getattr(resp, "text", None)
            text = raw_text if isinstance(raw_text, str) else ""
            if "<!DOCTYPE html" in text or text.lstrip().startswith("<"):
                raise CollectorError(
                    "Muse cookie: dev.meta.ai returned HTML (session expired); "
                    "re-run `aiuse credential refresh muse --from chrome`"
                ) from exc
            raise CollectorError("Muse cookie: dev.meta.ai GraphQL returned invalid JSON") from exc
        if isinstance(payload, dict) and payload.get("errors"):
            errs = payload["errors"]
            if isinstance(errs, list):
                err0 = errs[0] if errs else {}
                raw_msg = err0.get("message") if isinstance(err0, dict) else err0
            elif isinstance(errs, dict):
                raw_msg = errs.get("message", errs)
            else:
                raw_msg = errs
            msg = _sanitize_text(_scrub_secrets(str(raw_msg), clean_cookie, clean_dtsg, clean_lsd))
            raise CollectorError(f"Muse cookie: dev.meta.ai GraphQL error: {msg}")
        return payload
    except requests.RequestException as exc:
        raise CollectorError(f"Muse cookie: dev.meta.ai GraphQL request failed: {exc.__class__.__name__}") from exc


def _pe_currency_usd(obj: Any) -> float | None:
    """Convert Meta CurrencyAmount / amount_with_offset (cents) to USD dollars."""
    if obj is None:
        return None
    raw: Any = obj
    if isinstance(obj, dict):
        raw = obj.get("amount_with_offset", obj.get("amount"))
    return _minor_to_usd(raw, offset=_PE_AMOUNT_OFFSET)


def _mtd_total_spend_usd(payload: Any) -> float | None:
    """Sum TOTAL spend_cost_metrics for the current calendar month (USD)."""
    if not isinstance(payload, dict):
        return None
    team = payload.get("data", {}).get("team") if isinstance(payload.get("data"), dict) else None
    if not isinstance(team, dict):
        return None
    metrics = team.get("spend_cost_metrics")
    if not isinstance(metrics, list):
        return None
    total_series: dict[str, Any] | None = None
    for series in metrics:
        if isinstance(series, dict) and series.get("type") == "TOTAL":
            total_series = series
            break
    if total_series is None:
        points: list[Any] = []
        for series in metrics:
            if isinstance(series, dict):
                cat_data = series.get("categorical_data")
                if isinstance(cat_data, list):
                    points.extend(cat_data)
    else:
        cat_data = total_series.get("categorical_data")
        points = list(cat_data) if isinstance(cat_data, list) else []
    if not points:
        return None
    prefix = date.today().strftime("%Y-%m")
    mtd = 0.0
    found = False
    for pt in points:
        if not isinstance(pt, dict):
            continue
        cat = str(pt.get("category") or "")
        if not cat.startswith(prefix):
            continue
        amt = _pe_currency_usd(pt.get("value"))
        if amt is None:
            continue
        new_mtd = mtd + amt
        if not math.isfinite(new_mtd):
            continue
        mtd = new_mtd
        found = True
    if not found:
        return 0.0
    return 0.0 if mtd == 0.0 else mtd


def _accounts_from_muse_cookie_payloads(
    data: Any,
    *,
    spend_usd: float | None,
    spend_raw: Any,
    url: str,
) -> list[AccountUsage]:
    """Map banner (+ optional MTD spend) into Muse row.

    Muse's dashboard "balance" is cumulative PAYG spend (counts up from $0).
    DeepSeek / oc-zen ``balance_usd`` is prepaid remaining (counts down to $0).
    Prefer spend as ``usage_credits.used`` with no ``balance_usd`` so the report
    can label it ``↑ $X PAYG`` instead of ``↓ $X prepaid``.
    """
    safe_url = _safe_display_url(url)
    if not isinstance(data, dict):
        raise CollectorError(f"Muse cookie: unexpected GraphQL response at {safe_url}")
    team = data.get("data", {}).get("team") if isinstance(data.get("data"), dict) else None
    if not isinstance(team, dict):
        team = data.get("team") if isinstance(data.get("team"), dict) else None
    if not isinstance(team, dict):
        raise CollectorError(f"Muse cookie: GraphQL response missing data.team at {safe_url}")

    remaining = _pe_currency_usd(team.get("free_money_remaining_currency_amount"))
    granted = _pe_currency_usd(team.get("free_money_granted_currency_amount"))
    has_card = team.get("has_usable_payment_method") is True

    billing = team.get("billing_info")
    if not isinstance(billing, dict):
        for k in ("billingInfo", "billing", "balance_info"):
            if isinstance(team.get(k), dict):
                billing = team[k]
                break
    if isinstance(billing, dict) and "free_money_remaining_currency_amount" not in team:
        return _accounts_from_legacy_billing_info(billing, data, safe_url)

    if remaining is None and "free_money_remaining_currency_amount" not in team and not isinstance(billing, dict):
        raise CollectorError(f"Muse cookie: GraphQL team missing free_money_remaining_currency_amount at {safe_url}")

    free_remaining = 0.0 if remaining is None else remaining
    notes = [
        "Live data fetched directly from Muse (dev.meta.ai GraphQL).",
        f"Endpoint: {safe_url} banner={_BILLING_DOC_ID} spend={_SPEND_DOC_ID}.",
        "Muse dashboard balance is ↑ PAYG spend (counts up from $0), "
        "not ↓ prepaid (DeepSeek / oc-zen count down to $0).",
    ]
    if granted is not None:
        notes.append(f"Muse free credits granted: ${granted:.2f}.")
    if free_remaining > 0:
        notes.append(f"Muse free credits remaining: ${free_remaining:.2f}.")
    if has_card:
        notes.append("Payment method on file (pay-as-you-go).")

    raw: dict[str, Any] = {"banner": data}
    if spend_raw is not None:
        raw["spend"] = spend_raw

    if spend_usd is not None:
        notes.append(f"Muse spend this month: ↑ ${spend_usd:.2f} PAYG.")
        return [
            AccountUsage(
                source="muse",
                provider="muse",
                billing_kind=BillingKind.PAYG_API,
                balance_usd=None,
                usage_credits=UsageCredits(used=spend_usd, currency="USD"),
                notes=notes,
                raw=raw,
            )
        ]

    if free_remaining > 0:
        notes.append(f"Muse free credits remaining: ↓ ${free_remaining:.2f} prepaid.")
        return [
            AccountUsage(
                source="muse",
                provider="muse",
                billing_kind=BillingKind.PREPAID_BALANCE,
                balance_usd=free_remaining,
                notes=notes,
                raw=raw,
            )
        ]

    raise CollectorError(
        "Muse cookie: could not read MTD spend and free credits are empty; "
        "re-run `aiuse credential refresh muse --from chrome`"
    )


def _accounts_from_legacy_billing_info(billing: dict[str, Any], data: Any, url: str) -> list[AccountUsage]:
    safe_url = _safe_display_url(url)

    def amt(obj: Any) -> float | None:
        if isinstance(obj, dict):
            v = obj.get("amount", obj.get("amount_with_offset"))
            if "amount_with_offset" in obj and "amount" not in obj:
                return _minor_to_usd(v, offset=_PE_AMOUNT_OFFSET)
            return _finite_float(v)
        return _finite_float(obj)

    balance = amt(billing.get("balance"))
    credit_limit = amt(billing.get("credit_limit"))
    if credit_limit is None:
        credit_limit = amt(billing.get("creditLimit"))
    if credit_limit is None:
        credit_limit = amt(billing.get("limit"))
    rem = amt(billing.get("remaining_budget"))
    if rem is None:
        rem = amt(billing.get("remainingBudget"))
    if rem is None:
        rem = amt(billing.get("remaining"))
    balance_usd = rem if rem is not None else balance
    if balance_usd is None and credit_limit is not None:
        balance_usd = credit_limit
    if balance_usd is None and credit_limit is None and rem is None:
        raise CollectorError(
            f"Muse cookie: billing_info had no recognizable amount at {safe_url}: {_sanitize_text(billing)}"
        )
    notes = [
        "Live data fetched directly from Muse (dev.meta.ai GraphQL).",
        f"Endpoint: {safe_url} doc_id {_BILLING_DOC_ID}",
    ]
    if credit_limit is not None and rem is not None:
        diff = credit_limit - rem
        used = max(0.0, diff) if math.isfinite(diff) else 0.0
        notes.append(f"Muse spend: ↑ ${used:.2f} of ${credit_limit:.2f} PAYG (↓ ${rem:.2f} prepaid left).")
        pct: float | None = None
        if credit_limit != 0:
            try:
                raw_pct = used / credit_limit * 100.0
            except OverflowError:
                raw_pct = math.inf
            if math.isfinite(raw_pct):
                pct = 0.0 if raw_pct == 0.0 else raw_pct
        credits = UsageCredits(
            used=used,
            limit=credit_limit,
            remaining=rem,
            currency="USD",
            used_percent=pct,
        )
        return [
            AccountUsage(
                source="muse",
                provider="muse",
                billing_kind=BillingKind.PAYG_API,
                balance_usd=None,
                usage_credits=credits,
                notes=notes,
                raw=data,
            )
        ]
    if balance_usd is None:
        raise CollectorError(
            f"Muse cookie: billing_info had no recognizable amount at {safe_url}: {_sanitize_text(billing)}"
        )
    safe_balance = _finite_float(balance_usd)
    if safe_balance is None:
        raise CollectorError(
            f"Muse cookie: billing_info had no recognizable amount at {safe_url}: {_sanitize_text(billing)}"
        )
    notes.append(f"Muse balance: ↓ ${safe_balance:.2f} prepaid.")
    return [
        AccountUsage(
            source="muse",
            provider="muse",
            billing_kind=BillingKind.PREPAID_BALANCE if credit_limit is None else BillingKind.PAYG_API,
            balance_usd=safe_balance,
            notes=notes,
            raw=data,
        )
    ]


def _accounts_from_billing_graphql(data: Any, url: str) -> list[AccountUsage]:
    """Back-compat wrapper; prefer ``_accounts_from_muse_cookie_payloads``."""
    return _accounts_from_muse_cookie_payloads(data, spend_usd=None, spend_raw=None, url=url)


def _extract_lsd(html: str) -> str | None:
    m = re.search(r'"LSD",\[[^\]]*\],\{"token":"([^"]+)"\}', html)
    if m:
        return m.group(1)
    m = re.search(r'"LSD"\s*:\s*\{"token"\s*:\s*"([^"]+)"', html)
    if m:
        return m.group(1)
    return None


def _extract_dtsg(html: str) -> str | None:
    # Preferred: DTSGInitialData or DTSGInitData
    for pat in [
        r'"DTSGInitialData",\[[^\]]*\],\{"token":"([^"]+)"',
        r'"DTSGInitData",\[[^\]]*\],\{"token":"([^"]+)"',
        r'"DTSG",\[[^\]]*\],\{"token":"([^"]+)"',
        r'"async_get_token"\s*:\s*"([^"]+)"',
        r'"fb_dtsg"\s*:\s*"([^"]+)"',
        r'fb_dtsg["\']?\s*:\s*["\']([^"\']+)["\']',
    ]:
        m = re.search(pat, html)
        if m and m.group(1):
            return m.group(1)
    # Fallback: NATh token anywhere (76-char)
    m = re.search(r"NATh[A-Za-z0-9_\-:]+", html)
    if m:
        return m.group(0)
    return None


def _extract_team_id(html: str) -> str | None:
    for pat in [
        r'active_team_id["\']?\s*[:=]\s*["\']([^"\']+)["\']',
        r'"team_id"\s*:\s*"([^"]+)"',
        r"'team_id'\s*:\s*'([^']+)'",
        r'team_id=([^&"\'\s]+)',
        r'window\.__Config[^;]*team_id[^"\']*["\']([^"\']+)["\']',
    ]:
        m = re.search(pat, html)
        if m and m.group(1) and len(m.group(1)) > 2:
            return m.group(1)
    return None


# --- existing Bearer helpers ---


def _fetch_json(url: str, key: str, timeout: float) -> object:
    clean_key = _clean_header_secret(key)
    if clean_key is None:
        raise CollectorError("Muse API: invalid API key header")
    safe_url = _safe_display_url(url, clean_key)
    req_timeout = _safe_timeout(timeout)
    try:
        response = requests.get(
            url,
            timeout=req_timeout,
            headers={
                "Authorization": f"Bearer {clean_key}",
                "User-Agent": _USER_AGENT,
                "Accept": "application/json",
                "x-api-version": "1.0.0",
            },
        )
        if response.status_code in (401, 403):
            raise CollectorError(
                f"Muse API rejected the key (HTTP {response.status_code}) at {safe_url}. "
                "Check META_API_KEY / AIUSE_MUSE_API_KEY or run `muse login` / `muse auth set`."
            )
        if response.status_code == 404:
            raise CollectorError(f"Muse API returned HTTP 404 at {safe_url}")
        response.raise_for_status()
        try:
            return _decode_response_json(response)
        except (ValueError, RecursionError) as exc:
            raise CollectorError(f"Muse API returned invalid JSON at {safe_url}") from exc
    except requests.HTTPError as exc:
        status = exc.response.status_code if exc.response is not None else "unknown"
        raise CollectorError(f"Muse API returned HTTP {status} at {safe_url}") from exc
    except requests.RequestException as exc:
        raise CollectorError(f"Muse API request failed at {safe_url}: {exc.__class__.__name__}") from exc


def _account_from_payload(data: object, url: str, *, account: str | None = None) -> list[AccountUsage]:
    safe_url = _safe_display_url(url)
    if not isinstance(data, dict):
        raise CollectorError(f"Muse API response is not an object at {safe_url}")

    # ClinePass-like limits array (subscription windows) — handle first so a
    # prepaid fallback does not swallow a real window pool.
    windows = _windows_from_payload(data)
    if windows:
        return [
            AccountUsage(
                source="muse",
                provider="muse",
                account=account,
                billing_kind=BillingKind.SUBSCRIPTION_WINDOW,
                windows=windows,
                notes=[
                    "Live data fetched directly from Muse (Meta Model API).",
                    f"Endpoint: {safe_url}",
                ],
                raw=data if isinstance(data, dict) else {},
            )
        ]

    # OpenRouter-like prepaid balance
    prepaid = _balance_from_payload(data)
    if prepaid is not None:
        balance, total, used, raw = prepaid
        notes = [
            "Live data fetched directly from Muse (Meta Model API).",
            f"Endpoint: {safe_url}",
        ]
        if total is not None and used is not None:
            notes.append(f"Muse credits: ${total:.2f} funded, ${used:.2f} spent, ${balance:.2f} remaining.")
        elif balance is not None:
            notes.append(f"Muse balance: ${balance:.2f} remaining.")
        return [
            AccountUsage(
                source="muse",
                provider="muse",
                account=account,
                billing_kind=BillingKind.PREPAID_BALANCE
                if windows == [] and balance is not None
                else BillingKind.PAYG_API,
                balance_usd=balance,
                notes=notes,
                raw=data,
            )
        ]

    # Generic PAYG spend/limit (e.g. monthly spend vs $ cap)
    credits = _usage_credits_from_payload(data)
    if credits is not None:
        notes = [
            "Live data fetched directly from Muse (Meta Model API).",
            f"Endpoint: {safe_url}",
        ]
        if credits.used is not None and credits.limit is not None and credits.remaining is not None:
            notes.append(
                f"Muse spend: ${credits.used:.2f} of ${credits.limit:.2f} (remaining ${credits.remaining:.2f})."
            )
        # Surface as PAYG with usage_credits (like Claude spend)
        balance = credits.remaining
        return [
            AccountUsage(
                source="muse",
                provider="muse",
                account=account,
                billing_kind=BillingKind.PAYG_API,
                balance_usd=balance,
                usage_credits=credits,
                notes=notes,
                raw=data,
            )
        ]

    raise CollectorError(f"Muse API response at {safe_url} had no recognizable balance or limits field")


def _balance_from_payload(data: dict) -> tuple[float, float | None, float | None, dict] | None:
    """Try OpenRouter-shaped and generic balance shapes. Returns (balance, total, used, raw) or None."""
    # OpenRouter: {"data":{"total_credits":100,"total_usage":42}}
    for container in (data.get("data"), data):
        if not isinstance(container, dict):
            continue
        total = _finite_number(container.get("total_credits"))
        used = _finite_number(container.get("total_usage"))
        if total is not None and used is not None:
            diff = total - used
            if math.isfinite(diff):
                balance = max(0.0, diff)
                return balance, total, used, container
        # Generic: {"balance":..} / {"credits":..} / {"remaining":..}
        for bal_key in ("balance", "remaining", "available", "credits_remaining"):
            bal = _finite_number(container.get(bal_key))
            if bal is not None:
                tot_raw = container.get("total_credits")
                if tot_raw is None:
                    tot_raw = container.get("limit")
                if tot_raw is None:
                    tot_raw = container.get("total")
                tot_f = _finite_number(tot_raw)
                used_f = None
                if tot_f is not None:
                    raw_used = tot_f - bal
                    if math.isfinite(raw_used):
                        used_f = 0.0 if raw_used == 0.0 else raw_used
                return bal, tot_f, used_f, container
    return None


def _usage_credits_from_payload(data: dict) -> UsageCredits | None:
    for container in (data.get("data"), data):
        if not isinstance(container, dict):
            continue
        # Look for spend/limit shapes
        used: float | None = None
        limit: float | None = None
        for u_key in ("spend", "used", "total_usage", "current_spend", "month_spend", "spend_usd"):
            parsed_used = _finite_number(container.get(u_key))
            if parsed_used is not None:
                used = parsed_used
                break
        for l_key in ("limit", "monthly_limit", "quota", "budget", "spend_limit", "cap"):
            parsed_limit = _finite_number(container.get(l_key))
            if parsed_limit is not None:
                limit = parsed_limit
                break
        if used is not None or limit is not None:
            remaining: float | None = None
            if used is not None and limit is not None:
                diff = limit - used
                if math.isfinite(diff):
                    remaining = max(0.0, diff)
            else:
                remaining = _finite_number(container.get("remaining"))
            # Only return if at least one of used/limit/remaining is present and numeric
            if used is not None or limit is not None or remaining is not None:
                resets = None
                for r_key in ("resetsAt", "resets_at", "resetAt", "reset_at", "period_end", "billing_period_end"):
                    if isinstance(container.get(r_key), str):
                        resets = parse_dt(container[r_key])
                        if resets is not None:
                            break
                pct: float | None = None
                if used is not None and limit is not None and limit != 0:
                    try:
                        raw_pct = (used / limit) * 100.0
                    except OverflowError:
                        raw_pct = math.inf
                    if math.isfinite(raw_pct):
                        pct = 0.0 if raw_pct == 0.0 else raw_pct
                return UsageCredits(
                    used=used,
                    limit=limit,
                    remaining=remaining,
                    currency=str(container.get("currency") or "USD"),
                    used_percent=pct,
                    resets_at=resets,
                )
    return None


_WINDOW_KEYS: dict[str, tuple[str, int]] = {
    "five_hour": ("Muse 5-hour", 300),
    "5h": ("Muse 5-hour", 300),
    "weekly": ("Muse weekly", 10080),
    "monthly": ("Muse monthly", 43200),
    "daily": ("Muse daily", 1440),
}


def _windows_from_payload(data: dict) -> list[QuotaWindow]:
    candidates: list[object] = []
    if isinstance(data.get("limits"), list):
        candidates = data["limits"]
    elif isinstance(data.get("data"), dict) and isinstance(data["data"].get("limits"), list):
        candidates = data["data"]["limits"]
    elif isinstance(data.get("windows"), list):
        candidates = data["windows"]
    else:
        return []

    windows: list[QuotaWindow] = []
    for item in candidates:
        if not isinstance(item, dict):
            continue
        # ClinePass shape: percentUsed + type + resetsAt
        raw_percent = item.get("percentUsed")
        if raw_percent is None:
            raw_percent = item.get("percent_used")
        if raw_percent is None:
            raw_percent = item.get("usedPercent")
        used_pct: float | None
        if raw_percent is None:
            # Try used/remaining pair
            used = _finite_number(item.get("used"))
            remain = _finite_number(item.get("remaining"))
            lim = _finite_number(item.get("limit"))
            computed: float | None = None
            if remain is not None and lim is not None and lim > 0:
                try:
                    computed = (1.0 - remain / lim) * 100.0
                except OverflowError:
                    computed = None
            elif used is not None and lim is not None and lim > 0:
                try:
                    computed = (used / lim) * 100.0
                except OverflowError:
                    computed = None
            if computed is None or not math.isfinite(computed):
                continue
            used_pct = 0.0 if computed == 0.0 else computed
        else:
            used_pct = _finite_float(raw_percent)
            if used_pct is None:
                continue
        rem_raw = 100.0 - used_pct
        if not math.isfinite(rem_raw):
            continue
        label_key = _sanitize_text(
            item.get("type") or item.get("kind") or item.get("window") or "unknown",
            limit=80,
        ).lower()
        label, minutes = _WINDOW_KEYS.get(label_key, (f"Muse {label_key}", None))
        # Allow per-item override
        win_mins = _finite_int(item.get("window_minutes"))
        if win_mins is not None:
            minutes = win_mins
        windows.append(
            QuotaWindow(
                label=label,
                used_percent=used_pct,
                remaining_percent=max(0.0, rem_raw),
                resets_at=parse_dt(
                    item.get("resetsAt") or item.get("resets_at") or item.get("resetAt") or item.get("reset_at")
                ),
                window_minutes=minutes,
                raw=item,
            )
        )
    return windows


def _epoch_to_utc(value: Any) -> datetime | None:
    """Muse sends ``resets_at`` as unix seconds (or an ISO string)."""
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, (int, float)):
        seconds = _finite_float(value)
        if seconds is None:
            return None
        if seconds > 10_000_000_000:
            seconds /= 1000.0
        if not math.isfinite(seconds) or seconds <= 0:
            return None
        try:
            return datetime.fromtimestamp(seconds, timezone.utc)
        except (OverflowError, OSError, ValueError):
            return None
    if isinstance(value, str):
        return parse_dt(value)
    return None


def _windows_from_subs_usage(payload: Any) -> list[QuotaWindow]:
    """Map ``subs_usage`` from ``POST /muse-code/key`` into clock windows.

    ``used_percent`` is the share consumed. The rolling window's
    ``window_duration_mins`` picks the clock (300 is the 5-hour plan window).
    The weekly object has no duration of its own.
    """
    if not isinstance(payload, dict):
        return []
    usage = payload.get("subs_usage")
    if not isinstance(usage, dict):
        return []
    windows: list[QuotaWindow] = []
    rolling = usage.get("window")
    if isinstance(rolling, dict):
        window = _quota_window_from_subs_spec(
            rolling,
            label="Muse 5-hour",
            minutes=300,
        )
        if window is not None:
            windows.append(window)
    weekly = usage.get("weekly")
    if isinstance(weekly, dict):
        window = _quota_window_from_subs_spec(
            weekly,
            label="Muse weekly",
            minutes=10080,
        )
        if window is not None:
            windows.append(window)
    return windows


def _quota_window_from_subs_spec(
    spec: dict[str, Any],
    *,
    label: str,
    minutes: int,
) -> QuotaWindow | None:
    used = _finite_number(spec.get("used_percent"))
    if used is None:
        return None
    rem_raw = 100.0 - used
    if not math.isfinite(rem_raw):
        return None
    duration = _finite_int(spec.get("window_duration_mins"))
    if duration is not None and duration > 0:
        minutes = duration
        if minutes == 300:
            label = "Muse 5-hour"
        elif minutes == 10080:
            label = "Muse weekly"
        else:
            label = f"Muse {minutes}m"
    resets = _epoch_to_utc(spec.get("resets_at"))
    raw = {
        "used_percent": used,
        "resets_at": spec.get("resets_at"),
        "window_duration_mins": spec.get("window_duration_mins"),
    }
    return QuotaWindow(
        label=label,
        used_percent=used,
        remaining_percent=max(0.0, rem_raw),
        resets_at=resets,
        window_minutes=minutes,
        raw={key: value for key, value in raw.items() if value is not None},
    )


def _plan_note_from_key_payload(payload: Any, windows: list[QuotaWindow]) -> str | None:
    if not isinstance(payload, dict):
        return None
    tier = payload.get("subs_tier_name")
    if isinstance(tier, str) and tier.strip():
        return f"Muse Code plan: {_sanitize_text(tier, limit=100)}."
    if payload.get("is_subs_active") is False and not windows:
        return (
            "Muse Code subscription is inactive, so Meta reports no plan usage percent. "
            "The row is pay-as-you-go spend only."
        )
    return None


def _muse_cli_auth_path(env: Mapping[str, str]) -> Path | None:
    raw_override = env.get(_AUTH_PATH_ENV)
    if raw_override is not None:
        if not isinstance(raw_override, str) or _has_ctrl(raw_override):
            return None
        override = raw_override.strip()
        if override:
            if override.endswith("/") or (os.sep and override.endswith(os.sep)):
                return None
            if os.altsep and override.endswith(os.altsep):
                return None
            return _expand_user_path(override, env)
    raw_xdg = env.get("XDG_CONFIG_HOME")
    if raw_xdg is not None:
        if not isinstance(raw_xdg, str) or _has_ctrl(raw_xdg):
            return None
        xdg = raw_xdg.strip()
        if xdg:
            base = _expand_user_path(xdg, env)
            if base is None:
                return None
            return base / "muse" / "auth.json"
    raw_home = env.get("HOME")
    if not isinstance(raw_home, str) or _has_ctrl(raw_home):
        return None
    home = raw_home.strip()
    if not home:
        return None
    return Path(home) / ".config" / "muse" / "auth.json"


def _read_muse_cli_meta(env: Mapping[str, str]) -> dict[str, Any]:
    """Load providers.meta mapping from the Muse CLI auth file."""
    path = _muse_cli_auth_path(env)
    if path is None:
        return {}
    try:
        raw = _read_regular_file_utf8(path, max_bytes=_MAX_AUTH_BYTES)
        data = _strict_json_loads(raw)
    except (OSError, UnicodeError, ValueError, RecursionError):
        return {}
    if not isinstance(data, dict):
        return {}
    providers = data.get("providers")
    if not isinstance(providers, dict):
        return {}
    meta = providers.get("meta")
    return meta if isinstance(meta, dict) else {}


def _read_muse_keychain_access_token(env: Mapping[str, str] | None = None) -> str | None:
    """OAuth access token from the Muse CLI login. Never the API key.

    macOS Keychain prompts the user if the security CLI lacks an ACL grant.
    To avoid unexpected UI dialogs during unattended or periodic runs,
    keychain access is opt-in via ``AIUSE_MUSE_KEYCHAIN=1``.
    """
    effective_env = os.environ if env is None else env
    opt_in = str(effective_env.get(_KEYCHAIN_OPT_IN_ENV) or "").strip().lower()
    if opt_in not in ("1", "true", "yes", "on"):
        return None
    try:
        result = subprocess.run(
            [
                "security",
                "find-generic-password",
                "-s",
                _KEYCHAIN_SERVICE,
                "-a",
                _KEYCHAIN_ACCOUNT,
                "-w",
            ],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=5.0,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    if type(result.returncode) is not int or result.returncode != 0 or not isinstance(result.stdout, str):
        return None
    if len(result.stdout.encode("utf-8")) > _MAX_KEYCHAIN_BYTES:
        return None
    try:
        payload = _strict_json_loads(result.stdout.strip())
    except (ValueError, RecursionError):
        return None
    if not isinstance(payload, dict):
        return None
    return _clean_header_secret(payload.get("access_token"))


def _resolve_muse_access_token(
    env: Mapping[str, str],
    *,
    allow_keychain: bool = True,
) -> tuple[str | None, bool]:
    """Resolve Muse Code device-login access token.

    Returns ``(token, is_subscription_active)``.
    Precedence:
    1. AIUSE_MUSE_ACCESS_TOKEN / MUSE_ACCESS_TOKEN environment variables
    2. ~/.config/muse/auth.json (providers.meta.access_token)
    3. macOS Keychain item (opt-in only via AIUSE_MUSE_KEYCHAIN=1)

    If auth.json explicitly marks subs_active as False, returns (None, False)
    to skip probing quota for an inactive plan.
    """
    for env_var in (_ACCESS_TOKEN_ENV_PRIMARY, _ACCESS_TOKEN_ENV_FALLBACK):
        raw_explicit: object = env.get(env_var)
        if raw_explicit is not None:
            if not isinstance(raw_explicit, str):
                return None, True
            if raw_explicit.strip() or _has_ctrl(raw_explicit):
                return _clean_header_secret(raw_explicit), True

    meta = _read_muse_cli_meta(env)
    if meta.get("subs_active") is False or meta.get("is_subs_active") is False:
        return None, False

    raw_inline = meta.get("access_token")
    if isinstance(raw_inline, str) and (raw_inline.strip() or _has_ctrl(raw_inline)):
        return _clean_header_secret(raw_inline), True

    if not allow_keychain:
        return None, True

    return _read_muse_keychain_access_token(env), True


def _fetch_muse_code_key(token: str, timeout: float) -> dict[str, Any] | None:
    clean_token = _clean_header_secret(token)
    if clean_token is None:
        return None
    req_timeout = _safe_timeout(timeout)
    try:
        response = requests.post(
            _MUSE_CODE_KEY_URL,
            json={},
            timeout=req_timeout,
            headers={
                "Authorization": f"Bearer {clean_token}",
                "Accept": "application/json",
                "Content-Type": "application/json",
                "x-api-version": "1.0.0",
                "User-Agent": _USER_AGENT,
            },
        )
    except requests.RequestException:
        return None
    if response.status_code != 200:
        return None
    try:
        payload = _decode_response_json(response)
    except (ValueError, RecursionError):
        return None
    if not isinstance(payload, dict):
        return None
    # The response repeats the API key. Do not keep it on the account.
    payload.pop("api_key", None)
    payload.pop("user_email", None)
    payload.pop("user_avatar_url", None)
    return payload


def _subscription_windows_for_local_login(
    timeout: float,
    *,
    env: Mapping[str, str] | None = None,
) -> tuple[list[QuotaWindow], str | None]:
    """Plan windows from the local Muse CLI login.

    The key endpoint is rate-limited, and ``aiuse watch`` collects on a short
    interval, so a hit is reused for five minutes. Unit tests must not read
    the operator keychain or call Meta.
    """
    effective_env = os.environ if env is None else env
    if os.environ.get("PYTEST_CURRENT_TEST") and not effective_env.get("AIUSE_TEST_MUSE_SUBS"):
        return [], None
    safe_timeout = _safe_timeout(timeout)
    now = time.monotonic()
    with _subs_cache_lock:
        cached_at = _finite_float(_subs_cache.get("at"))
        cached = _subs_cache.get("payload")
        if (
            cached_at is not None
            and isinstance(cached, dict)
            and math.isfinite(now - cached_at)
            and now - cached_at < _SUBS_CACHE_TTL_S
        ):
            payload = cached
        else:
            payload = None
    if payload is None:
        token, subs_active = _resolve_muse_access_token(effective_env)
        if not subs_active:
            payload = {"is_subs_active": False}
        elif token:
            payload = _fetch_muse_code_key(token, safe_timeout)
        else:
            payload = None
        # Cache a miss too, so a locked keychain or an inactive plan does not
        # hit the rate-limited key endpoint on every watch tick.
        stored = payload if isinstance(payload, dict) else {}
        with _subs_cache_lock:
            _subs_cache["at"] = time.monotonic()
            _subs_cache["payload"] = stored
        payload = stored
    windows = _windows_from_subs_usage(payload)
    return windows, _plan_note_from_key_payload(payload, windows)


def _merge_subscription_windows(
    accounts: list[AccountUsage],
    timeout: float,
    *,
    allow_local: bool,
    env: Mapping[str, str] | None = None,
) -> list[AccountUsage]:
    """Attach Muse Code plan windows when the local login reports them."""
    if not accounts or not allow_local:
        return accounts
    safe_timeout = _safe_timeout(timeout)
    try:
        windows, note = _subscription_windows_for_local_login(safe_timeout, env=env)
    except TypeError:
        windows, note = _subscription_windows_for_local_login(safe_timeout)
    if not windows and not note:
        return accounts
    for row in accounts:
        if row.error:
            continue
        if windows:
            present = {window.label for window in row.windows}
            row.windows.extend(window for window in windows if window.label not in present)
            if row.billing_kind == BillingKind.PAYG_API:
                row.billing_kind = BillingKind.SUBSCRIPTION_WINDOW
        if note and note not in row.notes:
            row.notes.append(note)
    return accounts


def _resolve_key_and_account(
    env: Mapping[str, str],
    timeout: float,
    *,
    allow_local: bool = True,
) -> tuple[str | None, str | None]:
    """Return (api_key, account_email) without exposing the key.

    Precedence: AIUSE_MUSE_API_KEY → META_API_KEY → SecretSpec → ~/.config/muse/auth.json
    (from `muse login` / `muse auth set`). Local file/SecretSpec reads are skipped when
    ``allow_local`` is False (tests that pass an explicit environ).
    """
    for env_var in (_KEY_ENV_PRIMARY, _KEY_ENV_FALLBACK):
        raw_val: object = env.get(env_var)
        if raw_val is not None:
            if not isinstance(raw_val, str):
                return None, None
            if raw_val.strip() or _has_ctrl(raw_val):
                return _clean_header_secret(raw_val), None
    if not allow_local:
        return None, None

    from_spec = _resolve_key_via_secretspec(env, _safe_timeout(timeout))
    if from_spec:
        return from_spec, None

    return _read_muse_cli_auth(env)


def _resolve_key_via_secretspec(env: Mapping[str, str], timeout: float) -> str | None:
    safe_timeout = min(max(_safe_timeout(timeout), 0.1), _SECRETSPEC_TIMEOUT)
    executable = shutil.which("secretspec")
    if executable is None:
        # Also try sudo-secretspec (used by clinepass on some hosts)
        executable = shutil.which("sudo-secretspec")
        if executable is None:
            return None
        return _resolve_via_sudo_secretspec(executable, safe_timeout)
    manifest = _safe_resolve_manifest_path(env)
    if manifest is None:
        return None
    for secret_name in (_KEY_SECRET_PRIMARY, _KEY_SECRET_FALLBACK):
        try:
            result = subprocess.run(
                [
                    executable,
                    "get",
                    "--file",
                    manifest,
                    "--reason",
                    "aiuse Muse balance collection",
                    secret_name,
                ],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=safe_timeout,
                check=False,
            )
        except (OSError, subprocess.SubprocessError):
            continue
        if type(result.returncode) is int and result.returncode == 0 and isinstance(result.stdout, str):
            key = _clean_header_secret(result.stdout.removesuffix("\n").removesuffix("\r"))
            if key:
                return key
    return None


def _read_muse_cli_auth(env: Mapping[str, str]) -> tuple[str | None, str | None]:
    """Load providers.meta.api_key (+ email) from the Muse CLI auth file."""
    meta = _read_muse_cli_meta(env)
    key = _clean_header_secret(meta.get("api_key"))
    raw_email = meta.get("user_email")
    email = _sanitize_text(raw_email, limit=254) if isinstance(raw_email, str) and raw_email.strip() else None
    return key, (email or None)


def _resolve_via_sudo_secretspec(executable: str, timeout: float) -> str | None:
    safe_timeout = min(max(_safe_timeout(timeout), 0.1), _SECRETSPEC_TIMEOUT)
    for secret_name in (_KEY_SECRET_PRIMARY, _KEY_SECRET_FALLBACK):
        try:
            result = subprocess.run(
                [executable, "get", secret_name, "--reason", "aiuse live quota collection"],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=safe_timeout,
                check=False,
            )
        except (OSError, subprocess.SubprocessError):
            continue
        if type(result.returncode) is int and result.returncode == 0 and isinstance(result.stdout, str):
            key = _clean_header_secret(result.stdout.removesuffix("\n").removesuffix("\r"))
            if key:
                return key
    return None


def _resolve_cookie(env: Mapping[str, str], timeout: float, *, allow_secretspec: bool = True) -> str | None:
    raw_explicit: object = env.get(_COOKIE_ENV)
    if raw_explicit is not None:
        if not isinstance(raw_explicit, str):
            return None
        if raw_explicit.strip() or _has_ctrl(raw_explicit):
            return _clean_header_secret(raw_explicit)
    if not allow_secretspec:
        return None
    safe_timeout = min(max(_safe_timeout(timeout), 0.1), _SECRETSPEC_TIMEOUT)
    executable = shutil.which("secretspec")
    if executable is None:
        executable = shutil.which("sudo-secretspec")
        if executable is None:
            return None
        # sudo-secretspec path
        try:
            result = subprocess.run(
                [executable, "get", _COOKIE_SECRET, "--reason", "aiuse Muse cookie collection"],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=safe_timeout,
                check=False,
            )
            if type(result.returncode) is int and result.returncode == 0 and isinstance(result.stdout, str):
                return _clean_header_secret(result.stdout.removesuffix("\n").removesuffix("\r"))
        except (OSError, subprocess.SubprocessError):
            return None
        return None
    manifest = _safe_resolve_manifest_path(env)
    if manifest is None:
        return None
    try:
        result = subprocess.run(
            [
                executable,
                "get",
                "--file",
                manifest,
                "--reason",
                "aiuse Muse cookie collection",
                _COOKIE_SECRET,
            ],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=safe_timeout,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if type(result.returncode) is not int or result.returncode != 0 or not isinstance(result.stdout, str):
        return None
    return _clean_header_secret(result.stdout.removesuffix("\n").removesuffix("\r"))
