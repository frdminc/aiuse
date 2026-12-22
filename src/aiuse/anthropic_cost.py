"""The omp credit balance from the Anthropic Admin API cost report.

``GET https://api.anthropic.com/v1/organizations/cost_report`` returns cost-to-date, not a
balance (https://platform.claude.com/docs/en/api/beta/organization/cost_report/retrieve).
The balance is derived: the grant's total (from the operator override, which keeps supplying
the grant parameters: ``total_usd``, ``granted_at``, ``expires_at``) minus the spend since the
grant date, clamped to ``[0, total]``. The result is stored beside the override as a reading
with ``source: admin-api`` and read back by ``credits_override.load_overrides``.

The admin key comes only from ``$ANTHROPIC_ADMIN_KEY``, supplied by
``sudo-secretspec run --reason "aiuse cost report" -- aiuse refresh-credits claude-api``. It is never
printed, logged or stored, and nothing runs without it. Any failure prints one stderr line (no
headers, no body) and leaves the previous reading in place, where it simply ages.
"""

from __future__ import annotations

import json
import math
import os
import re
import sys
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable, Mapping
from datetime import datetime
from pathlib import Path
from typing import Any

from aiuse import credits_override as co
from aiuse.models import utcnow

COST_REPORT_URL = "https://api.anthropic.com/v1/organizations/cost_report"
KEY_ENV = "ANTHROPIC_ADMIN_KEY"
TIMEOUT_SECONDS = 20.0
MAX_PAGES = 20
_KEY_RE = re.compile(r"[A-Za-z0-9_-]+")
_MAX_BODY = 4 * 1024 * 1024

# fetch(url, headers, timeout) -> (status, body bytes); injected by tests.
Fetch = Callable[[str, Mapping[str, str], float], tuple[int, bytes]]


class CostReportError(Exception):
    """A failed fetch; the message never carries headers, the body or the key."""


def readings_path() -> Path:
    return co.overrides_path().with_name("credit-readings.json")


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """Never follow a redirect: urllib can forward credential headers to the new origin."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        raise CostReportError("redirect refused")


def _safe_timeout(timeout: object, default: float = TIMEOUT_SECONDS, maximum: float = 3600.0) -> float:
    """Return a finite positive timeout clamped to ``maximum`` seconds."""
    if isinstance(timeout, bool) or not isinstance(timeout, (int, float)):
        return default
    try:
        value = float(timeout)
    except OverflowError:
        return default
    if not math.isfinite(value) or value <= 0:
        return default
    return min(value, maximum)


def _http_get(url: str, headers: Mapping[str, str], timeout: float) -> tuple[int, bytes]:
    try:
        parsed = urllib.parse.urlparse(url)
        scheme = parsed.scheme
        hostname = parsed.hostname
    except ValueError:
        raise CostReportError("unsupported URL") from None
    if scheme not in ("http", "https") or not hostname:
        raise CostReportError("unsupported URL")
    http_timeout = _safe_timeout(timeout, default=TIMEOUT_SECONDS, maximum=3600.0)
    try:
        request = urllib.request.Request(url, headers=dict(headers), method="GET")
        opener = urllib.request.build_opener(_NoRedirect)
        with opener.open(request, timeout=http_timeout) as response:  # nosec B310  # nosemgrep
            body = response.read(_MAX_BODY + 1)
            if len(body) > _MAX_BODY:
                raise CostReportError("cost report response exceeds 4 MiB limit")
            return response.status, body
    except urllib.error.HTTPError as exc:
        return exc.code, b""
    except CostReportError:
        raise
    except Exception as exc:  # never let exception text (it can echo a header) reach output
        raise CostReportError(f"request failed ({exc.__class__.__name__})") from None


def fetch_spend_usd(
    api_key: str,
    starting_at: datetime,
    *,
    fetch: Fetch | None = None,
    after: datetime | None = None,
) -> float | tuple[float, float, float]:
    """Dollars spent from ``starting_at`` to now, summed over every page of the cost report.

    With ``after`` set (the operator override's ``observed_at``), returns
    ``(total_usd, pre_after_usd, post_after_usd)`` where ``pre_after_usd`` sums
    buckets whose ``ending_at <= after`` (spend already reflected in the
    operator's console reading, including any non-promotional / purchased-credit
    spend during those days).
    """
    fetch = fetch or _http_get
    buckets = 0
    headers = {"x-api-key": api_key, "anthropic-version": "2023-06-01", "accept": "application/json"}
    try:
        start = starting_at.astimezone(co.UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    except (OverflowError, ValueError):
        raise CostReportError("invalid starting_at timestamp") from None
    cents = 0.0
    pre_cents = 0.0
    post_cents = 0.0
    page: str | None = None
    seen_pages: set[str] = set()
    for _ in range(MAX_PAGES):
        params = {"starting_at": start, "bucket_width": "1d", "limit": "31"}
        if page:
            params["page"] = page
        status, body = fetch(f"{COST_REPORT_URL}?{urllib.parse.urlencode(params)}", headers, TIMEOUT_SECONDS)
        if status != 200:
            raise CostReportError(f"cost_report returned HTTP {status}")
        try:
            doc = json.loads(body.decode("utf-8"))
            if not isinstance(doc, dict):
                raise ValueError("expected object")
            data = doc.get("data")
            if not isinstance(data, list):
                raise ValueError("expected data list")
            for bucket in data:
                if not isinstance(bucket, dict):
                    raise ValueError("expected bucket object")
                results = bucket.get("results")
                if not isinstance(results, list):
                    raise ValueError("expected results list")
                buckets += 1
                bucket_end = co.parse_dt(bucket.get("ending_at")) if after is not None else None
                is_pre = after is not None and bucket_end is not None and bucket_end <= after
                for result in results:
                    if not isinstance(result, dict):
                        raise ValueError("expected result object")
                    raw_amount = result["amount"]
                    if isinstance(raw_amount, bool):
                        raise ValueError("bad amount")
                    amount = float(raw_amount)
                    if not math.isfinite(amount) or amount < 0:
                        raise ValueError("bad amount")
                    cents += amount
                    if is_pre:
                        pre_cents += amount
                    else:
                        post_cents += amount
                    if not (math.isfinite(cents) and math.isfinite(pre_cents) and math.isfinite(post_cents)):
                        raise ValueError("amount overflow")
            has_more = doc.get("has_more")
            if type(has_more) is not bool:
                raise ValueError("bad has_more")
            if has_more:
                next_page = doc.get("next_page")
                if not isinstance(next_page, str) or not next_page.strip() or next_page in seen_pages:
                    raise CostReportError("cost_report returned invalid or repeated pagination cursor")
                seen_pages.add(next_page)
                page = next_page
            else:
                page = None
        except (ValueError, KeyError, TypeError, AttributeError, OverflowError, RecursionError):
            raise CostReportError("cost_report response was not the documented shape") from None
        if not page:
            if buckets == 0:
                raise CostReportError("cost_report returned no buckets since the grant date")
            if after is not None:
                return cents / 100.0, pre_cents / 100.0, post_cents / 100.0
            return cents / 100.0
    raise CostReportError(f"cost_report has more than {MAX_PAGES} pages")


def compute_remaining(total: float, spent: float) -> float:
    if not math.isfinite(total) or not math.isfinite(spent):
        return 0.0
    remaining = max(0.0, min(total, total - spent))
    if not math.isfinite(remaining) or remaining == 0.0:
        return 0.0
    return remaining


def refresh(
    *,
    env: Mapping[str, str] | None = None,
    fetch: Fetch | None = None,
    now: datetime | None = None,
    config: Mapping[str, Any] | None = None,
) -> tuple[int, str]:
    """One refresh. Returns ``(exit code, one status line)``: 0 ok, 1 failed, 2 not run."""
    fetch = fetch or _http_get
    key = ((env if env is not None else os.environ).get(KEY_ENV) or "").strip()
    if key and not _KEY_RE.fullmatch(key):
        return 2, f"{KEY_ENV} has characters outside [A-Za-z0-9_-]; not used (value not shown)"
    if not key:
        return (
            2,
            f"{KEY_ENV} is not set; run under: sudo-secretspec run --reason 'aiuse cost report' -- aiuse refresh-credits claude-api",
        )
    now = now or utcnow()
    if config is None:
        from aiuse.config import load_config

        config = load_config()
    grant = co.load_grant_params(config=config)
    if grant is None:
        return (
            2,
            "no grant parameters: set [credits.omp] grant_total_usd/granted_at/expires_at in config, "
            "or run `aiuse set-credits claude-api --remaining N --total N --granted DATE --expires DATE` once",
        )
    total, granted_at, expires_at = grant
    if expires_at is not None and now >= expires_at:
        return (
            2,
            f"the grant expired {expires_at.date().isoformat()}: no Admin API request made; record a new grant with `aiuse set-credits claude-api`",
        )
    override_ref = co.load_file_entry(co.overrides_path(), co.OVERRIDE_SOURCE)
    override_observed: datetime | None = None
    override_remaining: float | None = None
    if (
        override_ref is not None
        and abs(float(override_ref["total_usd"]) - total) <= 0.005
        and co.parse_dt(override_ref.get("granted_at")) == granted_at
    ):
        override_observed = co.parse_dt(override_ref.get("observed_at"))
        override_remaining = float(override_ref["remaining_usd"])
    try:
        result = fetch_spend_usd(key, granted_at, fetch=fetch, after=override_observed)
    except CostReportError as exc:
        return 1, f"aiuse: credits refresh failed, keeping the previous reading: {exc}"
    except Exception as exc:  # noqa: BLE001 - only the class name may reach output
        return 1, f"aiuse: credits refresh failed, keeping the previous reading ({exc.__class__.__name__})"
    if isinstance(result, tuple):
        spent, pre_spent, post_spent = result
    else:
        spent, pre_spent, post_spent = result, 0.0, result
    if pre_spent > 0.0 and override_remaining is not None:
        # Daily buckets that ended before the operator's console reading are
        # already accounted for in override_remaining (which excludes any
        # pre-override spend that was billed to purchased credits rather than
        # the promotional grant).
        remaining = compute_remaining(override_remaining, post_spent)
    else:
        remaining = compute_remaining(total, spent)
    # Spend since the grant only grows, so for the same grant a reading can only fall: cap it at
    # the operator's figure and at the previous reading (an empty or short report must not refill it).
    # However, if a previous reading was computed before pre-override purchased-credit calibration
    # (so it sat below override_remaining despite zero post-override spend), do not let that uncalibrated
    # reading pull the balance below the calibrated figure.
    prev_reading = co.load_file_entry(readings_path(), "admin-api")
    if prev_reading is not None and pre_spent > 0.0 and override_remaining is not None and post_spent == 0.0:
        prev_remaining = float(prev_reading.get("remaining_usd") or 0.0)
        if prev_remaining < override_remaining - 0.005:
            prev_reading = None
    capped_by = None
    for label, ref in (
        ("operator override", override_ref),
        ("previous reading", prev_reading),
    ):
        if ref is None or abs(float(ref["total_usd"]) - total) > 0.005:
            continue
        granted = co.parse_dt(ref.get("granted_at"))
        if granted is None or granted != granted_at:
            continue
        if remaining > float(ref["remaining_usd"]) + 0.005:
            remaining, capped_by = float(ref["remaining_usd"]), label
    entry: dict[str, Any] = {
        "remaining_usd": round(remaining, 6),
        "total_usd": total,
        "granted_at": granted_at.isoformat(),
        "expires_at": expires_at.isoformat() if expires_at else None,
        "note": (
            f"admin api cost_report (all org API spend since {granted_at.date().isoformat()}, "
            f"not promotional-only; ignores tier spend caps): ${spent:.2f}"
        )
        + (f"; reading rose, capped at the {capped_by}'s figure" if capped_by else ""),
        "observed_at": now.isoformat(),
        "source": "admin-api",
    }
    try:
        saved = co.save_credit_entry(
            readings_path(),
            co.OVERRIDE_PROVIDER,
            entry,
            "admin-api",
            allow_calibration=pre_spent > 0.0 and override_remaining is not None and post_spent == 0.0,
        )
    except (OSError, ValueError) as exc:
        return 1, f"aiuse: credits refresh failed, keeping the previous reading ({exc.__class__.__name__})"
    remaining = float(saved["remaining_usd"])
    suffix = f"; rose above the {capped_by}, capped" if capped_by else ""
    return (
        0,
        f"refreshed: claude-api ${remaining:.2f} of ${total:.2f} left (${spent:.2f} spent since {granted_at.date()}){suffix}",
    )


def run_refresh_credits(argv: list[str]) -> int:
    import argparse

    parser = argparse.ArgumentParser(
        prog="aiuse refresh-credits",
        description=(
            "Refresh an API grant estimate: claude-api needs ANTHROPIC_ADMIN_KEY; "
            "openai-api needs OPENAI_ADMIN_KEY and a verified grant (legacy omp/pi also accepted)."
        ),
    )
    parser.add_argument("provider", choices=co.CREDIT_PROVIDER_CHOICES, metavar="{claude-api,openai-api}")
    args = parser.parse_args(argv)
    if co.CREDIT_PROVIDER_ALIASES[args.provider] == "pi":
        from aiuse.openai_cost import run_refresh_credits as refresh_pi

        return refresh_pi()
    from aiuse.config import load_config

    code, line = refresh(config=load_config())
    print(line, file=sys.stdout if code == 0 else sys.stderr)
    return code
