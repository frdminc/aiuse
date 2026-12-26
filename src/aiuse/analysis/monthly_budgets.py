"""UTC monthly budget evidence supplied by a caller's billing counter."""

from __future__ import annotations

import json
import math
import os
import stat
from collections import Counter
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Mapping, Sequence

from aiuse.analysis.pool_keys import parse_pool_rule_key
from aiuse.models import canonical_provider, parse_dt

COUNTER_MAX_AGE = timedelta(minutes=5)
_COUNTER_LIMIT = 16 * 1024
BUDGET_FIELDS = (
    "budget_usd",
    "consumed_usd",
    "budget_remaining_usd",
    "budget_basis",
    "budget_period_start",
    "budget_observed_at",
)


def budget_selector(key: str) -> tuple[str, str]:
    provider, family = parse_pool_rule_key(key.replace(":", "/"))
    return provider, family or "default"


def amount(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    try:
        number = float(value)
    except OverflowError:
        return None
    if not math.isfinite(number) or number < 0:
        return None
    return 0.0 if number == 0 else number


def counter_path(value: Any) -> Path | None:
    if not isinstance(value, str) or not value.strip() or "\0" in value:
        return None
    try:
        path = Path(value).expanduser()
    except RuntimeError:
        return None
    return path if path.is_absolute() else None


def _read_counter(value: Any) -> dict[str, Any]:
    path = counter_path(value)
    if path is None:
        return {}
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK | os.O_NOCTTY)
        try:
            if not stat.S_ISREG(os.fstat(fd).st_mode):
                return {}
            with os.fdopen(fd, "rb", closefd=False) as stream:
                raw = stream.read(_COUNTER_LIMIT + 1)
        finally:
            os.close(fd)
        data = json.loads(raw) if len(raw) <= _COUNTER_LIMIT else None
    except (OSError, ValueError, RecursionError):
        return {}
    return data if isinstance(data, dict) else {}


def _as_utc(dt: datetime) -> datetime:
    return dt.replace(tzinfo=timezone.utc) if dt.tzinfo is None else dt.astimezone(timezone.utc)


def _month_start(now: datetime) -> datetime:
    return _as_utc(now).replace(day=1, hour=0, minute=0, second=0, microsecond=0)


def _safe_month_start_iso(now: datetime) -> str | None:
    try:
        return _month_start(now).isoformat()
    except (OverflowError, OSError, ValueError):
        return None


def _current_observation(start: Any, observed: Any, now: datetime) -> datetime | None:
    try:
        now_utc = _as_utc(now)
        month_start = _month_start(now_utc)
        parsed_start = parse_dt(start)
        timestamp = parse_dt(observed)
        if parsed_start is None or timestamp is None:
            return None
        parsed_start = _as_utc(parsed_start)
        timestamp = _as_utc(timestamp)
    except (OverflowError, OSError, ValueError):
        return None
    if parsed_start == month_start and month_start <= timestamp <= now_utc and now_utc - timestamp <= COUNTER_MAX_AGE:
        return timestamp
    return None


def _budget_fields(
    limit: float,
    counter: Mapping[str, Any],
    provider: str,
    family: str,
    account: Any,
    now: datetime,
) -> dict[str, Any]:
    period_start = _safe_month_start_iso(now)
    result: dict[str, Any] = {
        "budget_usd": limit,
        "consumed_usd": None,
        "budget_remaining_usd": None,
        "budget_basis": "config",
        "budget_period_start": period_start,
        "budget_observed_at": None,
    }
    if (
        period_start is None
        or not isinstance(account, str)
        or not account.strip()
        or counter.get("account") != account
        or counter.get("provider") != provider
        or counter.get("pool_family") != family
        or counter.get("currency") != "USD"
        or counter.get("complete") is not True
    ):
        return result
    observed = _current_observation(counter.get("period_start"), counter.get("observed_at"), now)
    consumed = amount(counter.get("consumed_usd"))
    if observed is not None and consumed is not None:
        remaining = max(0.0, limit - consumed)
        if math.isfinite(remaining):
            result.update(
                consumed_usd=consumed,
                budget_remaining_usd=0.0 if remaining == 0 else remaining,
                budget_basis="caller_counter",
                budget_observed_at=observed.isoformat(),
            )
    return result


def apply_monthly_budgets(accounts: list[dict[str, Any]], config: Any, *, now: datetime) -> None:
    """Replace cached budget fields with evidence from the configured counters."""
    raw_accounts: Sequence[Any] = accounts
    dict_accounts: list[dict[str, Any]] = []
    for account in raw_accounts:
        if not isinstance(account, dict):
            continue
        account.pop("budget_by_pool_family", None)
        dict_accounts.append(account)
    if not isinstance(config, Mapping):
        return
    raw = config.get("budgets")
    if not isinstance(raw, Mapping):
        return
    scopes: list[tuple[str, str, dict[str, Any]]] = []
    for account in dict_accounts:
        provider = canonical_provider(str(account.get("provider") or ""))
        windows = account.get("windows")
        window_list = windows if isinstance(windows, list) else []
        families = {str(w.get("pool_family") or "default") for w in window_list if isinstance(w, dict)}
        scopes.extend((provider, family, account) for family in families or {"default"})
    counts = Counter(
        (provider, family, account.get("account"))
        for provider, family, account in scopes
        if isinstance(account.get("account"), str)
    )
    for key, rule in raw.items():
        if not isinstance(key, str) or not isinstance(rule, Mapping):
            continue
        limit = amount(rule.get("monthly_usd"))
        if limit is None:
            continue
        provider, family = budget_selector(key)
        matches = [account for p, f, account in scopes if (p, f) == (provider, family)]
        if not matches:
            continue
        counter = _read_counter(rule.get("counter_file"))
        for account in matches:
            identity = account.get("account")
            evidence = counter if isinstance(identity, str) and counts[provider, family, identity] == 1 else {}
            account.setdefault("budget_by_pool_family", {})[family] = _budget_fields(
                limit, evidence, provider, family, identity, now
            )


def pool_budget(account: Any, family: str, now: datetime) -> dict[str, Any]:
    """Recheck time validity when callers reuse an already-enriched snapshot."""
    if not isinstance(account, Mapping):
        return {}
    budgets = account.get("budget_by_pool_family")
    value = budgets.get(family) if isinstance(budgets, Mapping) else None
    if not isinstance(value, Mapping):
        return {}
    budget = {key: value.get(key) for key in BUDGET_FIELDS}
    if _current_observation(budget["budget_period_start"], budget["budget_observed_at"], now) is None:
        budget.update(
            consumed_usd=None,
            budget_remaining_usd=None,
            budget_basis="config",
            budget_period_start=_safe_month_start_iso(now),
            budget_observed_at=None,
        )
    return budget
