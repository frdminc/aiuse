"""Shared pool-family normalization for config keys and matching."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from aiuse.models import canonical_provider

# Legacy config spellings -> canonical pool_family (snake_case).
POOL_FAMILY_ALIASES: dict[str, str] = {
    "cursor_grok": "grok_bot",
    "included": "total",
    "other": "third_party",
    "cursor_other_models": "third_party",
}


def _has_control_chars(value: str) -> bool:
    return any(ord(c) < 32 or ord(c) == 127 for c in value)


def _as_str(value: object) -> str | None:
    return value if isinstance(value, str) else None


def _as_mapping(value: object) -> Mapping[object, object] | None:
    return value if isinstance(value, Mapping) else None


def _as_clean_token(value: object) -> str | None:
    if not isinstance(value, str) or _has_control_chars(value):
        return None
    stripped = value.strip()
    if not stripped:
        return None
    return stripped


def _clean_reason(value: object, default: str) -> str:
    if not isinstance(value, str):
        return default
    cleaned = " ".join("".join(" " if ord(c) < 32 or ord(c) == 127 else c for c in value).split())
    return cleaned or default


def normalize_pool_family(raw: str | None) -> str | None:
    token = _as_clean_token(raw)
    if token is None:
        return None
    key = token.casefold().replace("-", "_")
    return POOL_FAMILY_ALIASES.get(key, key)


def parse_pool_rule_key(key: str) -> tuple[str, str | None]:
    """Parse ``provider`` or ``provider/pool_family`` with alias normalization."""
    raw_key = _as_str(key)
    if raw_key is None or _has_control_chars(raw_key):
        return "", None
    provider_raw, _, family_raw = raw_key.partition("/")
    provider_tok = _as_clean_token(provider_raw)
    if provider_tok is None:
        return "", None
    provider = canonical_provider(provider_tok)
    if not provider:
        return "", None
    if family_raw.strip():
        family = normalize_pool_family(family_raw)
        if family is None:
            return "", None
    else:
        family = None
    return provider, family


def pool_rules(config: Mapping[str, Any], section: str) -> list[tuple[str, str | None, str]]:
    """Return [(provider, pool_family|None, reason)] from a config mapping."""
    cfg = _as_mapping(config)
    sec = _as_str(section)
    if cfg is None or not sec:
        return []
    raw = _as_mapping(cfg.get(sec))
    if raw is None:
        if sec == "excluded_pools":
            analysis = _as_mapping(cfg.get("analysis"))
            raw = _as_mapping(analysis.get("excluded_pools")) if analysis is not None else None
        if raw is None:
            return []
    default_reason = "hidden by operator" if sec == "hidden_pools" else "excluded by operator"
    rules: list[tuple[str, str | None, str]] = []
    for key, value in raw.items():
        if not isinstance(key, str):
            continue
        provider, family = parse_pool_rule_key(key)
        if not provider:
            continue
        reason = _clean_reason(value, default_reason)
        rules.append((provider, family, reason))
    return rules


def hidden_pool_rules(config: Mapping[str, Any]) -> list[tuple[str, str | None, str]]:
    return pool_rules(config, "hidden_pools")


def excluded_pool_rules(config: Mapping[str, Any]) -> list[tuple[str, str | None, str]]:
    return pool_rules(config, "excluded_pools")


def window_matches_rule(
    provider: str,
    pool_family: str | None,
    rule_provider: str,
    rule_family: str | None,
) -> bool:
    prov_tok = _as_clean_token(provider)
    rule_prov_tok = _as_clean_token(rule_provider)
    if prov_tok is None or rule_prov_tok is None:
        return False
    if canonical_provider(prov_tok) != canonical_provider(rule_prov_tok):
        return False
    if rule_family is None:
        return True
    norm_rule = normalize_pool_family(rule_family)
    if norm_rule is None:
        return False
    return normalize_pool_family(pool_family) == norm_rule
