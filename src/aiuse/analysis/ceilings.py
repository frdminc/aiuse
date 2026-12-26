"""Ceiling (total) rows vs breakdown sub-rows — explicit registry, not guesswork."""

from __future__ import annotations

import math
import numbers
from collections.abc import Iterable

from aiuse.models import QuotaWindow

# provider -> ceiling family -> sub-row families under that ceiling.
CEILING_FAMILIES: dict[str, dict[str, frozenset[str]]] = {
    "cursor": {"total": frozenset({"auto", "third_party"})},
}


def _as_nonempty_str(value: object) -> str | None:
    if isinstance(value, str) and value:
        return value
    return None


def _has_remaining(value: object) -> bool:
    return value is not None and callable(getattr(value, "remaining", None))


def _is_window_like(value: object) -> bool:
    return _has_remaining(value) and hasattr(value, "label") and hasattr(value, "window_id")


def _normalize_windows(windows: object) -> list[QuotaWindow]:
    if windows is None or isinstance(windows, (str, bytes, bytearray, memoryview)) or not isinstance(windows, Iterable):
        return []
    return [window for window in windows if _is_window_like(window)]


def _finite_float(value: object) -> float | None:
    if value is None or isinstance(value, bool) or not isinstance(value, numbers.Real):
        return None
    try:
        num = float(value)
    except (OverflowError, TypeError, ValueError):
        return None
    if not math.isfinite(num):
        return None
    # Clamp negative remaining percentages (and -0.0) to +0.0 to match QuotaWindow.remaining().
    return 0.0 if num <= 0.0 else num


def _sanitize_label(value: object) -> str:
    if not isinstance(value, str):
        return ""
    cleaned = "".join(" " if ord(ch) < 32 or ord(ch) == 127 else ch for ch in value)
    return " ".join(cleaned.split())


def split_ceiling(
    provider: str,
    windows: list[QuotaWindow],
) -> tuple[QuotaWindow | None, list[QuotaWindow]]:
    """Return (ceiling, sub_rows) when at least one sub-row is present."""
    window_list = _normalize_windows(windows)
    prov = _as_nonempty_str(provider)
    if prov is None:
        return None, window_list
    families = CEILING_FAMILIES.get(prov)
    if not families:
        return None, window_list

    from aiuse.analysis.selfdescribe import pool_family_id

    by_family: dict[str, QuotaWindow] = {}
    for window in window_list:
        family = pool_family_id(prov, window.label, window.window_id)
        if family:
            by_family[family] = window

    for ceiling_family, sub_families in families.items():
        ceiling = by_family.get(ceiling_family)
        if ceiling is None:
            continue
        sub_rows = [window for family, window in by_family.items() if family in sub_families]
        if sub_rows:
            return ceiling, sub_rows
    return None, window_list


def window_is_ceiling(provider: str, pool_family: str | None) -> bool:
    prov = _as_nonempty_str(provider)
    fam = _as_nonempty_str(pool_family)
    if prov is None or fam is None:
        return False
    families = CEILING_FAMILIES.get(prov)
    if not families:
        return False
    return fam in families


def window_is_breakdown(provider: str, pool_family: str | None) -> bool:
    prov = _as_nonempty_str(provider)
    fam = _as_nonempty_str(pool_family)
    if prov is None or fam is None:
        return False
    families = CEILING_FAMILIES.get(prov)
    if not families:
        return False
    for sub_families in families.values():
        if fam in sub_families:
            return True
    return False


def effective_remaining(
    window: QuotaWindow,
    provider: str,
    windows: list[QuotaWindow],
) -> tuple[float | None, bool]:
    """(headroom, ceiling_binding) for one window on a live account."""
    if not _is_window_like(window):
        return None, False
    own = _finite_float(window.remaining())
    if own is None:
        return None, False
    prov = _as_nonempty_str(provider)
    if prov is None:
        return own, False
    from aiuse.analysis.selfdescribe import pool_family_id

    family = pool_family_id(prov, window.label, window.window_id)
    if not window_is_breakdown(prov, family):
        return own, False
    ceiling, _ = split_ceiling(prov, windows)
    if ceiling is None:
        return own, False
    cap = _finite_float(ceiling.remaining())
    if cap is None:
        return own, False
    effective = min(own, cap)
    return effective, effective < own


def ceiling_binding_note(window: QuotaWindow, provider: str, windows: list[QuotaWindow]) -> str | None:
    if not _has_remaining(window):
        return None
    own = _finite_float(window.remaining())
    effective, binding = effective_remaining(window, provider, windows)
    if not binding or own is None or effective is None:
        return None
    label = _sanitize_label(getattr(window, "label", "")) or "window"
    return f"{label}: own {own:.0f}% left, capped by total at {effective:.0f}% — total binds"
