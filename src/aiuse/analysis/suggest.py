"""Single-winner recommendation: which pool to burn next."""

from __future__ import annotations

import math
import numbers
from collections.abc import Iterable, Mapping
from typing import Any

from aiuse.analysis.ranking import _Pricing, alert_sort_key, pool_masked
from aiuse.models import Urgency, UseOrLoseAlert, provider_display_name


def _finite_float(value: object) -> float | None:
    """Return a finite float with ``-0.0`` normalized to ``0.0``, else None."""
    if value is None or isinstance(value, bool) or not isinstance(value, numbers.Real):
        return None
    try:
        f = float(value)
    except (OverflowError, TypeError, ValueError):
        return None
    if not math.isfinite(f):
        return None
    return 0.0 if f == 0.0 else f


def _single_line_text(value: object, fallback: str = "") -> str:
    """Replace ASCII control chars with spaces and collapse whitespace."""
    if not isinstance(value, str):
        return fallback
    cleaned = "".join(" " if ord(c) < 32 or ord(c) == 127 else c for c in value)
    collapsed = " ".join(cleaned.split())
    return collapsed or fallback


_REQUIRED_ALERT_ATTRS = (
    "kind",
    "urgency",
    "provider",
    "account",
    "window_label",
    "remaining_percent",
    "days_until_reset",
    "score",
    "window_minutes",
    "plan",
    "pace",
)


def _coerce_alerts(alerts: object) -> list[UseOrLoseAlert] | None:
    """Materialize a non-string iterable of alert-like objects once."""
    if alerts is None or isinstance(alerts, (str, bytes, bytearray, memoryview)) or not isinstance(alerts, Iterable):
        return None
    return [a for a in alerts if a is not None and all(hasattr(a, attr) for attr in _REQUIRED_ALERT_ATTRS)]


def _coerce_config(config: object) -> dict[str, Any] | None:
    """Return config as a dict when it is a Mapping, else None."""
    if isinstance(config, dict):
        return config
    if isinstance(config, Mapping):
        return dict(config)
    return None


def _urgency_value(urgency: object) -> str:
    """Serialize an Urgency enum or fall back to str()."""
    return urgency.value if isinstance(urgency, Urgency) else str(urgency)


def pick_suggestion(
    alerts: Iterable[UseOrLoseAlert],
    config: Mapping[str, Any] | None = None,
) -> UseOrLoseAlert | None:
    """Return the best **burn** alert, or None if nothing is urgent to use.

    Conserve alerts mean slow down — they never win as “use next.”
    INFO / prepaid inventory never wins.

    Among the burns that qualify, the winner is the one the board ranks highest:
    the highest band, then the board's own priority within it (dollars projected
    to expire unspent; ``analysis.ranking``), priced from ``config`` as the board
    prices its rows.  So the suggestion is the board's top actionable row.  A
    burn the board hides behind a stronger alert in its own pool (a conserve or
    empty sibling; ``ranking.pool_masked``) is skipped: the board is telling the
    user to slow down, not to burn.
    """
    alert_list = _coerce_alerts(alerts)
    if not alert_list:
        return None
    burns = [a for a in alert_list if a.kind == "burn" and a.urgency not in (Urgency.INFO, Urgency.NONE)]
    if not burns:
        return None
    pricing = _Pricing.from_config(_coerce_config(config))
    visible = [a for a in burns if not pool_masked(a, alert_list)]
    if not visible:
        return None
    return max(visible, key=lambda a: alert_sort_key(a, pricing))


def suggestion_to_dict(alert: UseOrLoseAlert | None) -> dict[str, Any] | None:
    """Stable JSON shape for ``suggestion`` (null when nothing to burn)."""
    if alert is None:
        return None
    return {
        "provider": alert.provider,
        "account": alert.account,
        "window_label": alert.window_label,
        "kind": alert.kind,
        "urgency": _urgency_value(alert.urgency),
        "remaining_percent": _finite_float(alert.remaining_percent),
        "days_until_reset": _finite_float(alert.days_until_reset),
        "score": _finite_float(alert.score),
        "reason": alert.message,
        "source": alert.source,
        "plan": alert.plan,
    }


def format_suggestion_line(alert: UseOrLoseAlert | None) -> str:
    """One human line for ``aiuse suggest`` stdout."""
    if alert is None:
        return "suggest: nothing urgent (no burn alerts under current thresholds)"
    name = _single_line_text(provider_display_name(alert.provider), "unknown")
    who = _single_line_text(alert.account, "default")
    label = _single_line_text(alert.window_label, "window")
    rem = _finite_float(alert.remaining_percent)
    when = _finite_float(alert.days_until_reset)
    if when is None:
        when_s = "reset time unknown"
    elif when < 1:
        hours = 1 if when <= 0 else max(1, int(round(when * 24)))
        when_s = f"within ~{hours}h"
    else:
        when_s = f"within {when:.1f} days"
    if rem is None:
        usage_s = "?% used / ?% left"
    else:
        used = max(0.0, 100.0 - rem)
        used = 0.0 if used == 0.0 else used
        usage_s = f"{used:.0f}% used / {rem:.0f}% left"
    score = _finite_float(alert.score)
    score_s = "?" if score is None else f"{score:.0f}"
    return f"suggest: {name} · {who} · {label}: {usage_s} · use {when_s} · score {score_s}"
