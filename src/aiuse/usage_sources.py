"""Which usage sources can speak for each vendor, and which one is pinned.

Quota sources (cswap, CodexBar, caut, caam, OpenUsage, tokscale, and the
native collectors) report plan windows and balances. They do not need the vendor
TUI. The ACP log source reports context-window fill and per-turn tokens
from ``~/.local/state/acp-run`` and is never blended into those percents.

``[usage_sources]`` maps a provider to ``blend`` (the default) or to one
collector id. A pin drops every other source for that provider.
"""

from __future__ import annotations

import math
import os
from collections.abc import Mapping, Sequence
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

from aiuse.collectors.acp_usage import (
    ACP_AGENT_PROVIDERS,
    ACP_AGENTS_WITHOUT_USAGE,
    AcpReading,
    scan_acp_logs,
)
from aiuse.collectors.base import which
from aiuse.models import canonical_provider, provider_display_name

ACP_SOURCE = "acp"
_DEFAULT_MAX_AGE_HOURS = 168.0

# Collectors that can report plan or balance data for a provider. Multi-provider
# tools are listed only where that tool is known to track the service.
QUOTA_COVERAGE: dict[str, tuple[str, ...]] = {
    "claude": ("cswap", "codexbar", "caut", "openusage_ai", "openusage_sh", "tokscale", "hermes", "caam", "paseo"),
    "codex": ("codexbar", "caut", "openusage_ai", "openusage_sh", "tokscale", "hermes", "caam", "paseo"),
    "copilot": ("copilot", "tokscale", "codexbar", "openusage_ai", "openusage_sh", "paseo"),
    "cursor": ("codexbar", "openusage_ai", "openusage_sh", "tokscale", "caam"),
    "grok": ("codexbar", "openusage_ai", "openusage_sh", "tokscale", "grok_billing", "hermes", "caam", "paseo"),
    "antigravity": ("codexbar", "openusage_ai", "openusage_sh", "tokscale", "hermes", "paseo"),
    "opencode-go": ("opencode_go", "codexbar", "openusage_ai", "openusage_sh", "tokscale"),
    "opencode-zen": ("opencode_zen",),
    "omp": (
        "codexbar",
        "omp_agent_db",
    ),  # grant dollars via CodexBar's Claude Platform row; key-pool presence via omp's agent.db
    "deepseek": ("deepseek", "codexbar", "openusage_ai", "openusage_sh", "tokscale", "hermes"),
    "openrouter": ("openrouter", "codexbar", "openusage_ai", "hermes"),
    "rfab": ("rfab",),
    "qwencloud": ("qwencloud", "codexbar"),
    "alibaba": ("bailian", "codexbar"),
    "sipb": ("sipb",),
    "muse": ("muse",),
    "clinepass": ("clinepass",),
    "zai": ("codexbar", "openusage_ai", "openusage_sh", "tokscale"),
    "devin": ("codexbar", "openusage_ai", "tokscale"),
}

_MULTI_PROVIDER = frozenset({"codexbar", "openusage_ai", "openusage_sh", "tokscale", "caut", "caam", "hermes", "paseo"})

_TOOL: dict[str, str] = {
    "cswap": "cswap",
    "codexbar": "codexbar",
    "caut": "caut",
    "caam": "caam",
    "openusage_sh": "openusage-sh",
    "tokscale": "tokscale",
    "paseo": "paseo",
    "clinepass": "cline",
    "copilot": "gh",
    "muse": "muse",
    "qwencloud": "qwencloud",
    "bailian": "bl",
    "grok_billing": "grok",
}

_CREDENTIAL_ENV: dict[str, str | tuple[str, ...]] = {
    "opencode_go": "AIUSE_OPENCODE_ZEN_COOKIE",
    "opencode_zen": "AIUSE_OPENCODE_ZEN_COOKIE",
    "openrouter": "AIUSE_OPENROUTER_MANAGEMENT_KEY",
    "deepseek": "AIUSE_DEEPSEEK_API_KEY",
    "rfab": ("AIUSE_RFAB_API_KEY", "RFAB_API_KEY"),
}

_OPENUSAGE_APP = Path("/Applications/OpenUsage.app/Contents/Helpers/openusage")


def _as_str(value: object) -> str | None:
    return value if isinstance(value, str) else None


def _as_mapping(value: object) -> Mapping[str, Any] | None:
    return value if isinstance(value, Mapping) else None


def _as_sequence(value: object) -> Sequence[Any]:
    if isinstance(value, Sequence) and not isinstance(value, (str, bytes, bytearray, memoryview)):
        return value
    return ()


def _valid_max_age_hours(value: object, default: float = _DEFAULT_MAX_AGE_HOURS) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float, str)):
        return default
    try:
        parsed = float(value)
    except (TypeError, ValueError, OverflowError):
        return default
    if not math.isfinite(parsed) or parsed < 0:
        return default
    return 0.0 if parsed == 0 else parsed


def _valid_log_dir(value: object) -> str | Path | None:
    if isinstance(value, Path):
        return None if "\x00" in str(value) else value
    if isinstance(value, str):
        stripped = value.strip()
        if not stripped or "\x00" in stripped:
            return None
        return stripped
    return None


def _env_has_value(env: Mapping[str, Any], name: str) -> bool:
    raw = env.get(name)
    return isinstance(raw, str) and bool(raw.strip())


def _tool_available(lookup: Callable[[str], str | None], tool: str) -> bool:
    found: object = lookup(tool)
    return bool(found.strip()) if isinstance(found, str) else bool(found)


def _comparable_dt(dt: datetime) -> datetime:
    return dt.replace(tzinfo=timezone.utc) if dt.tzinfo is None else dt.astimezone(timezone.utc)


def pinned_usage_source(usage_sources: Mapping[str, Any] | None, provider: str) -> str | None:
    """Collector id pinned as the only reading for ``provider``, or None to blend."""
    mapping = _as_mapping(usage_sources)
    if mapping is None:
        return None
    provider_text = _as_str(provider)
    if provider_text is None or not provider_text.strip():
        return None
    provider_id = canonical_provider(provider_text)
    for key, value in mapping.items():
        key_text = _as_str(key)
        if key_text is None or canonical_provider(key_text) != provider_id:
            continue
        source = value.strip() if isinstance(value, str) else ""
        if not source or source.casefold() == "blend":
            return None
        return source
    return None


def usage_source_report(
    config: Mapping[str, Any] | None = None,
    *,
    log_dir: str | Path | None = None,
    max_age_hours: float | None = None,
    which_fn: Callable[[str], str | None] | None = None,
    environ: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Active and inactive usage sources for every known vendor service.

    Does not run a quota collect and does not start an ACP turn. ``active``
    means the tool is on PATH, a credential env var is set, or a recent ACP
    log contains usage fields. A vendor TUI can be missing and the quota
    sources still show up.
    """
    raw_cfg = _as_mapping(config)
    cfg: Mapping[str, Any] = raw_cfg if raw_cfg is not None else {}
    raw_collectors = _as_mapping(cfg.get("collectors"))
    collectors: Mapping[str, Any] = raw_collectors if raw_collectors is not None else {}
    raw_pins = _as_mapping(cfg.get("usage_sources"))
    pins: Mapping[str, Any] = raw_pins if raw_pins is not None else {}
    lookup = which_fn if which_fn is not None else which
    if environ is None:
        env: Mapping[str, Any] = dict(os.environ)
    else:
        raw_env = _as_mapping(environ)
        env = raw_env if raw_env is not None else {}
    raw_acp = _as_mapping(collectors.get(ACP_SOURCE))
    acp_cfg: Mapping[str, Any] = raw_acp if raw_acp is not None else {}
    raw_max_age: object = (
        acp_cfg.get("max_age_hours", _DEFAULT_MAX_AGE_HOURS) if max_age_hours is None else max_age_hours
    )
    resolved_max_age = _valid_max_age_hours(raw_max_age)
    configured_dir = _valid_log_dir(log_dir if log_dir is not None else acp_cfg.get("log_dir"))
    scan = scan_acp_logs(log_dir=configured_dir, max_age_hours=resolved_max_age)
    fresh, stale = _acp_by_provider(scan.readings)

    providers = set(QUOTA_COVERAGE)
    providers.update(ACP_AGENT_PROVIDERS.values())
    providers.update(provider for provider in ACP_AGENTS_WITHOUT_USAGE.values() if provider != "goose")

    rows = []
    for provider in sorted(providers, key=str.casefold):
        pin = pinned_usage_source(pins, provider)
        sources = []
        for source in QUOTA_COVERAGE.get(provider, ()):
            sources.append(_quota_source_row(source, collectors, lookup, env, pin))
        sources.append(_acp_source_row(provider, collectors, fresh.get(provider), stale.get(provider), pin))
        rows.append(
            {
                "provider": provider,
                "display_name": provider_display_name(provider),
                "mode": "pinned" if pin else "blend",
                "pinned_source": pin,
                "sources": sources,
            }
        )

    from aiuse import __version__

    return {
        "aiuse_version": __version__,
        "note": (
            "Quota sources report plan windows and balances and do not need the vendor TUI. "
            "ACP reports context-window fill and per-turn tokens from existing acp-run logs. "
            "It is not 5h, weekly, or subscription quota. "
            "mode blend keeps today's source priority and attaches ACP context beside it. "
            "mode pinned uses only pinned_source. "
            "status active means the source can be read right now, not that the last snapshot had a number."
        ),
        "acp_agents_without_usage": scan.agents_without_usage,
        "acp_log_dir": str(scan.log_dir) if scan.log_dir is not None else None,
        "acp_log_dir_present": scan.log_dir_present,
        "providers": rows,
    }


def render_usage_sources(report: Mapping[str, Any]) -> str:
    """Plain-text form of :func:`usage_source_report`."""
    rep = _as_mapping(report)
    if rep is None:
        return ""
    lines = [
        f"usage sources (aiuse {rep.get('aiuse_version') or '?'})",
        str(rep.get("note") or ""),
        "",
    ]
    provider_index = 0
    for raw_provider in _as_sequence(rep.get("providers")):
        provider = _as_mapping(raw_provider)
        if provider is None:
            continue
        provider_index += 1
        pinned_text = _as_str(provider.get("pinned_source"))
        pinned = pinned_text.strip() if pinned_text is not None else ""
        mode = f"pinned:{pinned}" if pinned else (provider.get("mode") or "blend")
        provider_id = provider.get("provider") or "?"
        display_name = provider.get("display_name") or provider_id
        lines.append(f"{provider_index}. {display_name} ({provider_id})  {mode}")
        source_index = 0
        for raw_source in _as_sequence(provider.get("sources")):
            source = _as_mapping(raw_source)
            if source is None:
                continue
            source_index += 1
            source_id = str(source.get("id") or "?")
            status = str(source.get("status") or "?")
            kind = str(source.get("kind") or "?")
            detail = str(source.get("detail") or "")
            lines.append(f"   {provider_index}.{source_index} {source_id:<14} {status:<10} {kind:<8} {detail}")
        lines.append("")
    missing = [
        item for item in _as_sequence(rep.get("acp_agents_without_usage")) if isinstance(item, str) and item.strip()
    ]
    if missing:
        lines.append(
            "ACP servers with no usage fields (checked 2026-10-09, and any log in this directory "
            f"that still has none): {', '.join(missing)}."
        )
        lines.append("Plan quota for those services still comes from the quota sources above.")
    if not rep.get("acp_log_dir_present"):
        lines.append(f"ACP log directory is absent ({rep.get('acp_log_dir')}). No context readings.")
    return "\n".join(lines).rstrip() + "\n"


def _acp_by_provider(readings: Sequence[AcpReading]) -> tuple[dict[str, AcpReading], dict[str, AcpReading]]:
    fresh: dict[str, AcpReading] = {}
    stale: dict[str, AcpReading] = {}
    for reading in readings:
        bucket = stale if reading.stale else fresh
        current = bucket.get(reading.provider)
        if current is None or _comparable_dt(reading.measured_at) > _comparable_dt(current.measured_at):
            bucket[reading.provider] = reading
    return fresh, stale


def _enabled(collectors: Mapping[str, Any], name: str) -> bool:
    section = collectors.get(name)
    if section is None:
        return True
    if isinstance(section, bool):
        return section
    mapping = _as_mapping(section)
    if mapping is not None:
        enabled = mapping.get("enabled")
        return True if enabled is None else bool(enabled)
    return True


def _quota_source_row(
    source: str,
    collectors: Mapping[str, Any],
    lookup: Callable[[str], str | None],
    env: Mapping[str, Any],
    pin: str | None,
) -> dict[str, Any]:
    if not _enabled(collectors, source):
        status, detail = "disabled", "collectors." + source + " enabled = false"
    else:
        status, detail = _quota_availability(source, lookup, env)
    if pin and pin != source and status != "disabled":
        detail = f"pinned to {pin}; {detail}"
        status = "ignored"
    return {"id": source, "kind": "quota", "status": status, "detail": detail}


def _quota_availability(
    source: str,
    lookup: Callable[[str], str | None],
    env: Mapping[str, Any],
) -> tuple[str, str]:
    extra = (
        " Multi-provider: a row appears only when this tool tracks the service." if source in _MULTI_PROVIDER else ""
    )
    if source == "hermes":
        try:
            present = (Path.home() / ".local" / "state" / "hermes").is_dir()
        except (OSError, RuntimeError):
            present = False
        if present:
            return "active", "Hermes session logs under ~/.local/state/hermes." + extra
        return "inactive", "no ~/.local/state/hermes" + extra
    if source == "openusage_ai":
        try:
            app_present = _OPENUSAGE_APP.is_file()
        except (OSError, RuntimeError):
            app_present = False
        if app_present:
            return "active", "OpenUsage.app CLI." + extra
        if _tool_available(lookup, "openusage"):
            return "active", "openusage on PATH (confirm it is OpenUsage.app, not openusage.sh)." + extra
        return "inactive", "OpenUsage.app CLI not found; loopback HTTP may still answer." + extra
    env_spec = _CREDENTIAL_ENV.get(source)
    if env_spec:
        env_names = (env_spec,) if isinstance(env_spec, str) else env_spec
        for env_name in env_names:
            if _env_has_value(env, env_name):
                return "active", f"{env_name} is set."
        joined = " / ".join(env_names)
        return "enabled", f"collector on; quiet until {joined} or its SecretSpec key is set."
    if source == "sipb":
        if _env_has_value(env, "MIT_SIPB_API_KEY"):
            return "active", "MIT_SIPB_API_KEY is set."
        return "enabled", "collector on; public up/down probe active (no key set)."
    tool = _TOOL.get(source)
    if tool is None:
        return "enabled", "collector on."
    if _tool_available(lookup, tool):
        return "active", f"{tool} on PATH." + extra
    return "inactive", f"{tool} not on PATH." + extra


def _acp_source_row(
    provider: str,
    collectors: Mapping[str, Any],
    fresh: AcpReading | None,
    stale: AcpReading | None,
    pin: str | None,
) -> dict[str, Any]:
    if not _enabled(collectors, ACP_SOURCE):
        status, detail = "disabled", "collectors.acp enabled = false"
    elif fresh is not None:
        status, detail = "active", _acp_detail(fresh)
    elif stale is not None:
        status, detail = "inactive", _acp_detail(stale) + " Older than collectors.acp.max_age_hours."
    else:
        agents = [
            agent for agent, mapped in {**ACP_AGENT_PROVIDERS, **ACP_AGENTS_WITHOUT_USAGE}.items() if mapped == provider
        ]
        if agents:
            names = ", ".join(sorted(set(agents)))
            known_gap = any(agent in ACP_AGENTS_WITHOUT_USAGE for agent in agents)
            if known_gap and not any(agent in ACP_AGENT_PROVIDERS for agent in agents):
                detail = f"{names} ACP server emits no usage fields. Plan quota is unchanged."
            else:
                detail = f"no recent {names} log with usage fields."
            status = "inactive"
        else:
            status, detail = "inactive", "no ACP agent mapped to this service."
    if pin and pin != ACP_SOURCE and status != "disabled":
        detail = f"pinned to {pin}; {detail}"
        status = "ignored"
    return {"id": ACP_SOURCE, "kind": "context", "status": status, "detail": detail}


def _acp_detail(reading: AcpReading) -> str:
    signals = ", ".join(reading.signals) if reading.signals else "usage"
    used: object = reading.used
    size: object = reading.size
    if (
        isinstance(used, int)
        and not isinstance(used, bool)
        and isinstance(size, int)
        and not isinstance(size, bool)
        and size > 0
    ):
        window = f"{used}/{size} context tokens"
    else:
        window = "no context used/size"
    quota_note = ""
    if "quota" in reading.signals:
        quota_note = " _meta.quota is per-turn tokens, not the plan."
    return f"{reading.agent} {signals}: {window}.{quota_note} Log {reading.log_path.name}."
