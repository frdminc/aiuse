"""Per-run provider selection: ``--include`` / ``--exclude`` adjust ``config.toml``.

The command line can add providers to, or remove them from, the set one run
collects and shows, without editing ``[disabled_services]``:

- ``--include LIST`` adds providers: a match that ``[disabled_services]`` disables
  is re-enabled for this run. Every other provider stays as the config has it.
- ``--exclude LIST`` removes providers that would otherwise be in the set. When a
  provider matches both flags, exclusion wins.

Each ``LIST`` is comma-separated and may repeat; every entry is a provider id or
alias, a display name, or a glob (``*``, ``?``, ``[...]``). Matching is
case-insensitive. A glob is tried against the canonical id and the display name
only (``oc-*``, ``claude*``), never against aliases: ``open*`` would otherwise
catch ``codex`` and ``pi`` through their ``openai`` aliases.

The selection lives under ``config["provider_selection"]`` for the run only; it
is never read from or written to ``config.toml``.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from fnmatch import fnmatchcase
from typing import Any

from aiuse.models import PROVIDER_DISPLAY_NAMES, canonical_provider

SELECTION_KEY = "provider_selection"
EXCLUDE_REASON = "excluded by --exclude (this run only)"
_GLOB_CHARS = frozenset("*?[")


def split_patterns(values: Any) -> list[str]:
    """Flatten repeated, comma-separated flag values into lowercase patterns, in order."""
    if values is None:
        return []
    if isinstance(values, str):
        values = (values,)
    elif isinstance(values, (bytes, bytearray, memoryview, Mapping)) or not isinstance(values, Iterable):
        return []
    patterns: list[str] = []
    for value in values:
        for item in str(value).split(","):
            item = item.strip().lower().replace(" ", "-")
            if item and item not in patterns:
                patterns.append(item)
    return patterns


def _coerce_pattern_list(raw: Any) -> list[str]:
    if not isinstance(raw, (list, tuple, set, frozenset)):
        return []
    return [p for p in raw if isinstance(p, str) and p.strip()]


def _names(provider: str) -> set[str]:
    """The canonical id and display name of a provider: what a glob is matched against."""
    return {provider, PROVIDER_DISPLAY_NAMES.get(provider, provider).lower()}


def matches(provider: Any, pattern: Any) -> bool:
    """Whether ``pattern`` (id, alias, display name or glob) names ``provider``."""
    if not isinstance(provider, str) or not isinstance(pattern, str):
        return False
    provider = canonical_provider(provider)
    pattern = pattern.strip().lower().replace(" ", "-")
    if not provider or not pattern:
        return False
    names = _names(provider)
    if _GLOB_CHARS & set(pattern):
        return any(fnmatchcase(name, pattern) for name in names)
    return pattern in names or canonical_provider(pattern) == provider


def matches_any(provider: str, patterns: Iterable[str]) -> bool:
    return any(matches(provider, pattern) for pattern in patterns)


def get_selection(config: Any) -> tuple[list[str], list[str]]:
    """The run's ``(include, exclude)`` patterns; both empty when no flag was given."""
    if not isinstance(config, Mapping):
        return [], []
    raw = config.get(SELECTION_KEY)
    if not isinstance(raw, Mapping):
        return [], []
    return _coerce_pattern_list(raw.get("include")), _coerce_pattern_list(raw.get("exclude"))


def set_selection(config: dict[str, Any], include: list[str], exclude: list[str]) -> None:
    """Record the run's patterns on ``config`` (removing the key when both are empty)."""
    if include or exclude:
        config[SELECTION_KEY] = {"include": list(include), "exclude": list(exclude)}
    else:
        config.pop(SELECTION_KEY, None)


def selection_active(config: Mapping[str, Any] | None) -> bool:
    return any(get_selection(config))


def blocked_reason(config: Mapping[str, Any] | None, provider: str) -> str | None:
    """Why this run's ``--exclude`` drops ``provider``, or ``None`` when it leaves it alone."""
    _include, exclude = get_selection(config)
    return EXCLUDE_REASON if exclude and matches_any(provider, exclude) else None


def reenabled_by_include(config: Mapping[str, Any] | None, provider: str) -> bool:
    """``--include`` names this provider, so ``[disabled_services]`` no longer applies to it."""
    include, _exclude = get_selection(config)
    return bool(include) and matches_any(provider, include)


def reenabled_providers(config: Any) -> list[str]:
    """Config-disabled providers this run's ``--include`` brings back (a cache cannot have their rows)."""
    if not isinstance(config, Mapping):
        return []
    raw = config.get("disabled_services")
    if not isinstance(raw, Mapping):
        return []
    names = {canonical_provider(str(key).strip()) for key in raw if str(key).strip()}
    return sorted(p for p in names if reenabled_by_include(config, p) and blocked_reason(config, p) is None)


def known_providers(config: Any = None) -> list[str]:
    """Canonical ids globs expand against: the registry plus anything the config disables."""
    names = set(PROVIDER_DISPLAY_NAMES)
    raw = config.get("disabled_services") if isinstance(config, Mapping) else None
    if isinstance(raw, Mapping):
        names.update(canonical_provider(str(key).strip()) for key in raw if str(key).strip())
    return sorted(names)


def blocked_providers(config: Mapping[str, Any] | None) -> set[str]:
    """Known providers this run's flags drop (used to skip their collectors)."""
    return {p for p in known_providers(config) if blocked_reason(config, p)}


def split_known(config: Any) -> tuple[list[str], list[str]]:
    """``(included, excluded)`` over the known providers, after config and flags."""
    from aiuse.config import canonical_disabled_services

    mapping = config if isinstance(config, Mapping) else {}
    disabled = canonical_disabled_services(dict(mapping))
    included: list[str] = []
    excluded: list[str] = []
    for provider in known_providers(mapping):
        if provider in disabled or blocked_reason(mapping, provider):
            excluded.append(provider)
        else:
            included.append(provider)
    return included, excluded


def with_include(config: Any, include: list[str]) -> dict[str, Any]:
    """A copy of ``config`` whose ``--include`` is ``include`` (``--exclude`` kept)."""
    preview = dict(config) if isinstance(config, Mapping) else {}
    set_selection(preview, include, get_selection(config)[1])
    return preview


def unmatched_patterns(config: Mapping[str, Any] | None, patterns: Iterable[str]) -> list[str]:
    """Patterns naming no known provider: usually a typo, so callers warn."""
    known = known_providers(config)
    return [pattern for pattern in patterns if not any(matches(provider, pattern) for provider in known)]


def selection_warnings(config: Mapping[str, Any] | None) -> list[str]:
    """One warning per ``--include`` / ``--exclude`` pattern that matches no known provider."""
    include, exclude = get_selection(config)
    return [
        f"warning: --{flag} {pattern!r} matches no known provider"
        for flag, group in (("include", include), ("exclude", exclude))
        for pattern in unmatched_patterns(config, group)
    ]
