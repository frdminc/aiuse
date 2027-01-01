"""Load the canonical TOML config with defaults.

Normal user configuration lives in ``~/.config/aiuse/config.toml`` (or under
``$XDG_CONFIG_HOME``). A legacy ``services.yaml`` remains readable only when
it is the sole default config file; having both is an explicit migration error.
``--config`` continues to accept TOML, YAML, and JSON for automation.
"""

from __future__ import annotations

import calendar
import hashlib
import json
import math
import os
import sys
from collections.abc import Mapping
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from aiuse.models import (
    PROVIDER_ID_ALIASES,
    PROVIDER_TRANSPORTS,
    PROVIDER_VENDORS,
    SAFE_MODEL_SCOPE_RE,
    canonical_provider,
    parse_dt,
    provider_config_key,
    utcnow,
)
from aiuse.provider_select import get_selection, known_providers, reenabled_by_include

# Default wall-clock budget for every external CLI subprocess. Tools either
# return within tens of seconds or hang; long budgets only delay failure.
DEFAULT_SUBPROCESS_TIMEOUT = 45.0
# `cswap list --json` is one subprocess. Beside the other collectors it crossed
# 45s (snapshot 2026-10-04T12:55:23Z), and Claude then had no canonical row.
# Same 90s budget as OpenUsage.sh: long enough for that slow success.
CSWAP_TIMEOUT = 90.0
# `openusage-sh export` polls every configured provider. A quiet run is about
# 30s, and the same export often crosses 45s while the other collectors run.
OPENUSAGE_SH_TIMEOUT = 90.0
# `caam limits --format json` sweeps four providers under caam's own 60s
# deadline; the same 90s budget as OpenUsage.sh covers a slow sweep.
CAAM_TIMEOUT = 90.0
# Direct JSON GET against api.rfab.ai/api/tokens/balance.
RFAB_TIMEOUT = 15.0
# Minimum seconds between live quota queries per provider, shared by every aiuse
# process (collectors/throttle.py). agy answers probes in quick succession with
# 429s on every model, so its quota is read at most once per 15 minutes.
DEFAULT_QUERY_MIN_INTERVAL: dict[str, float] = {"antigravity": 900.0}
# The longest minimum gap between live queries a config may ask for (7 days). A
# larger or non-finite value is a typo (inf made timedelta overflow in every
# enrichment path): validate_config rejects it, and the throttle and the
# refresh-gate fields clamp whatever slips through.
MAX_QUERY_MIN_INTERVAL = 7 * 24 * 3600.0

# Per-provider fresh limits (seconds) that override analysis.fresh_threshold_seconds.
# Fast-draining pools need a shorter limit than the 30-min global: on 2026-11-12 a
# burst of agents emptied the antigravity Claude/GPT and Gemini weekly pools
# inside the 15-min antigravity query gate (throttle.py), and `aiuse --available
# --json` kept reporting `fresh: true` / `usable_now: true` with 15-20-minute-old
# headroom because one global threshold judged every pool. 600s is shorter than
# the 900s gate, so a reused (never a live) antigravity payload always reads
# stale and the envelope says so.
DEFAULT_FRESH_MAX_AGE_BY_PROVIDER: dict[str, float] = {"antigravity": 600.0}

# Collectors deprecated 2026-10-22 for overlap with cswap/CodexBar/tokscale/
# paseo (docs/collectors-caut-openusage.md). They still run when the binary is
# present and the collector is enabled, but nothing force-collects them: the
# watch "a" sweep leaves them at their configured state instead of re-enabling
# (an uninstalled deprecated tool must not turn the operator-only sweep into
# four "not found on PATH" error lines).
DEPRECATED_COLLECTORS = frozenset({"caut", "caam", "openusage_ai", "openusage_sh", "omp_agent_db"})

DEFAULT_CONFIG: dict[str, Any] = {
    # Subprocess timeouts (seconds). ``default`` applies to any tool that does
    # not set its own key. Known keys: cswap, codexbar, codexbar_discovery,
    # tokscale. Override via config.toml or CLI ``--timeout`` / ``-t``.
    "timeouts": {
        "default": DEFAULT_SUBPROCESS_TIMEOUT,
        "cswap": CSWAP_TIMEOUT,
        "openusage_sh": OPENUSAGE_SH_TIMEOUT,
        "caam": CAAM_TIMEOUT,
        "rfab": RFAB_TIMEOUT,
    },
    "analysis": {
        "min_remaining_percent": 40,
        "max_days_until_reset": 14,
        "urgent_remaining_percent": 70,
        "urgent_days_until_reset": 7,
        "use_multi_dim_scoring": True,
        "scoring_mode": "pace",
        "pace": {
            "waste_alert_fraction": 0.30,
            "min_elapsed_fraction": 0.15,
            "conserve_min_lead_hours": 4.0,
        },
        # Persist JSON under ~/.cache/aiuse/snapshots without changing scoring.
        # learn_from_history true/auto-active implies persist (see cli.save gate).
        "persist_snapshots": False,
        # true | false | "auto" — auto learns once enough snapshots exist (>= 2).
        "learn_from_history": "auto",
        "snapshot_retention_days": 90,
        # Age (seconds) at or below which a cached snapshot counts as `fresh`
        # in --json/--available/serve output. 30 min covers the watch refresh
        # cadence (10-20 min) plus the hourly LaunchAgent with margin.
        "fresh_threshold_seconds": 1800.0,
        # Per-provider overrides of fresh_threshold_seconds (provider id as it
        # appears in JSON, e.g. "antigravity"). Fast-draining pools need a
        # shorter fresh limit than the global; DEFAULT_FRESH_MAX_AGE_BY_PROVIDER
        # ships the defaults. --available's top-level `fresh` is true only when
        # every usable entry is within its own pool's limit.
        "fresh_threshold_seconds_by_provider": dict(DEFAULT_FRESH_MAX_AGE_BY_PROVIDER),
        # Minutes of agy CLI log history scanned (passively, no requests) for
        # RESOURCE_EXHAUSTED 429 retries; a hit marks the CLI client limited
        # in client_limits (issue #33). 0 disables.
        "agy_cli_lockout_minutes": 60,
        "waking_hours_per_day": 16,
        "min_value_at_risk_usd": 0.50,
        "min_value_fraction": 0.05,
        "max_sustained_tokens_per_minute": 200000,
        "max_requests_per_minute": 0.5,
        "max_usd_per_minute": 0.05,
        "consumption_flexibility_defaults": {
            "5h": 0.0,
            "weekly": 0.7,
            "monthly": 1.0,
        },
        "provider_priority": ["cursor", "devin", "codex"],
        "provider_overrides": {
            "claude": {
                "shared_allotment": True,  # 5h ⊂ weekly; pace-score governing window only
                "5h": {"flexibility": 0.0, "refill_capacity_unit": "requests", "refill_capacity": 45},
            },
            "gemini": {
                "shared_allotment": True,
                "5h": {"flexibility": 0.0, "refill_capacity_unit": "requests", "refill_capacity": 50},
            },
            # 5h ⊂ weekly ⊂ monthly — burning a short window draws the same Go budget.
            "opencode": {"shared_allotment": True},
            # total is the monthly ceiling; auto and third-party are breakdown rows.
            "cursor": {"shared_allotment": True},
            # ClinePass: 5h ⊂ weekly ⊂ monthly subscription limits.
            "clinepass": {"shared_allotment": True},
            # z.ai coding plan: 5h credits ⊂ weekly credits (Lite 2k / 10k).
            "zai": {"shared_allotment": True},
            # Devin self-serve: daily ⊂ weekly included quota.
            "devin": {"shared_allotment": True},
            "grok": {"weekly": {"flexibility": 0.5, "refill_capacity_unit": "requests", "refill_capacity": 100}},
        },
        # Advisory only: probe local LLM ports when cloud quotas look empty.
        "local_runtimes": {
            "enabled": False,
            "when": "empty",  # empty | always
            "probe_timeout_seconds": 0.35,
            "allow_non_loopback": False,
            "endpoints": [
                {"name": "Ollama", "host": "127.0.0.1", "port": 11434},
                {"name": "LM Studio", "host": "127.0.0.1", "port": 1234},
            ],
        },
        # Operator-declared dead subscriptions ("provider/account" -> reason).
        # A not-renewed plan keeps serving stale collector cache (cswap lastGood
        # windows with resets still ahead) that looks like usable quota; only
        # the operator knows renewal state, so it is declared here and the
        # account renders as empty instead of on-pace.
        "lapsed_accounts": {},
        # Operator routing exclusions ("provider" or "provider/pool_family" ->
        # reason). The quota is real and still reported; the operator has ruled
        # the pool out, so `--available` omits it and lists it under `excluded`.
        "excluded_pools": {},
        # Hide total/ceiling rows in human outputs; JSON keeps them with role=ceiling.
        "show_total_rows": False,
    },
    # Operator-hidden pools ("provider" or "provider/pool_family" -> reason).
    # Display-only: rows are dropped at collection and omitted from human outputs
    # and --available. Stronger than excluded_pools (routing-only) but weaker
    # than disabled_services (off-limits overall).
    "hidden_pools": {},
    # Operator-disabled services ("provider" -> reason or true). Stronger than
    # analysis.excluded_pools (routing-only): a disabled service is off-limits
    # overall — provider-only collectors skip it, its rows are dropped from
    # every report/snapshot, and `--available` never lists it even from a
    # stale cache. Use for TUIs that must temporarily not be used even though
    # they have headroom.
    "disabled_services": {},
    # monthly_price prices the dollars at risk in a window and, through them,
    # orders the slow/mid/use bands on the board: defaults are each provider's
    # lowest tier. Override per provider ([plans.claude] monthly_price = 200) or
    # per account via a sub-table ([plans.claude."me@x"] monthly_price = 200);
    # see plan_monthly_price().
    "plans": {
        "codex": {
            "name": "OpenAI / ChatGPT Codex Plus / Pro",
            "notes": (
                "OpenAI / ChatGPT Codex subscription (POOL=openai, SCOPE=codex; aliases: openai, chatgpt): "
                "Plus $20 / Pro Lite $100 / Pro $200. "
                "5h and weekly limits reset; unused weekly quota is lost. "
                "Separate from openai-api (PAYG/credits)."
            ),
            "monthly_price": 20,
        },
        "claude": {
            "name": "Claude Pro / Max",
            "notes": (
                "Anthropic Claude Code 5h/weekly (Pro $20, Max 5x $100, Max 20x $200); "
                "multi-account via cswap. Fable has a 50% weekly sublimit within the shared pool. "
                "Not the same as Google Antigravity's Claude/GPT pool or claude-api."
            ),
            "monthly_price": 20,
            "value_multiplier": {"5h": 1.4},
        },
        "cursor": {
            "name": "Cursor Pro / Ultra",
            "notes": (
                "Pro $20, Pro+ $60, Ultra $200. Transitioned onto the unified Grok / "
                "The X Subscription weekly pool (grok:default); legacy monthly pools: "
                "total (umbrella), auto, third-party, on-demand."
            ),
            "monthly_price": 20,
        },
        "copilot": {
            "name": "GitHub Copilot",
            "notes": "Free chat and completions, or paid-plan premium requests and rate windows.",
            "monthly_price": 10,
        },
        "grok": {
            "name": "SuperGrok",
            "notes": (
                "SuperGrok / The X Subscription unified weekly pool (shared across "
                "Grok Build, Grok Bot, legacy Cursor, Bugbot, and Grok Chat) plus "
                "shared prepaid Additional Usage credits."
            ),
            "monthly_price": 30,
        },
        "gemini": {
            "name": "Google AI Pro / Ultra",
            "notes": (
                "Antigravity / Gemini CLI (Pro $20, Ultra $199.99). Independent pools: "
                "gemini (every Gemini model without its own window), gemini_argon (Gemini 4 Argon, "
                "only on plans that report an Argon-own window; Ultra shares one Gemini pool), and claude_gpt. "
                "Claude/GPT here is Google-sold, not Anthropic Claude Code."
            ),
            "monthly_price": 20,
        },
        "opencode": {
            "name": "OpenCode Go",
            "notes": (
                "5h / weekly / monthly windows ($10 base tier, 2x better value for DeepSeek Flash; "
                "$40 higher tier). Supports per-account overrides and [[plans.opencode.<acct>.phases]] "
                "with starts_at/ends_at for scheduled tier changes."
            ),
            "monthly_price": 10,
        },
        "clinepass": {
            "name": "ClinePass",
            "notes": "ClinePass ($10/mo). 5h / weekly / monthly subscription limits; unused is lost.",
            "monthly_price": 10,
        },
        "zai": {
            "name": "z.ai Lite",
            "notes": "GLM coding plan (~$18-$20/mo): 5h and weekly credit windows (shared allotment).",
            "monthly_price": 18,
        },
        "devin": {
            "name": "Devin",
            "notes": (
                "Free/Pro/Max: included daily + weekly quota. Free has no list "
                "price; set monthly_price if on Pro ($20) or Max ($200)."
            ),
        },
        "deepseek": {
            "name": "DeepSeek (prepaid API)",
            "notes": "No monthly subscription — purchased tokens do not expire; never use-or-lose.",
        },
        "openrouter": {
            "name": "OpenRouter (prepaid)",
            "notes": "API credits usually roll until spent (not use-or-lose).",
        },
        "rfab": {
            "name": "Reality Fabricator (rfab.ai)",
            "notes": "Prepaid token balance (50,000 tokens = $1.00 USD); purchased tokens do not expire.",
        },
        "muse": {
            "name": "Muse Spark / Muse Code",
            "notes": "Pay-as-you-go via Meta Model API ($1.25/$4.25 per 1M; contributor $0.10/$4.25). Rate limits 3k/4M tokens/min (contributor 60/2.1M). No subscription windows.",
        },
        "qwencloud": {
            "name": "QwenCloud",
            "notes": (
                "Coding plan: 5h / weekly / monthly credit windows (unused lost). "
                "Token plan: rolling credit pool. PAYG optional with a billing limit. "
                "Authenticate the CLI with `qwencloud auth login`."
            ),
        },
        "alibaba": {
            "name": "Alibaba Cloud (Bailian)",
            "notes": (
                "Token/coding plan 5h + weekly quota windows on the Alibaba Cloud "
                "Model Studio account (distinct from qwencloud.com). Authenticate "
                "bailian-cli once with `bl auth login --console`."
            ),
        },
        "omp": {
            "name": "Claude API",
            "notes": (
                "Anthropic API credits / PAYG (POOL=claude-api). "
                "Prepaid grants are recorded with `aiuse set-credits claude-api` "
                "or refreshed via `aiuse refresh-credits claude-api` ($ANTHROPIC_ADMIN_KEY)."
            ),
        },
        "pi": {
            "name": "OpenAI API",
            "notes": (
                "Organization API spend meter from CodexBar (POOL=openai-api). Does not include "
                "Codex subscription quota. Monthly spend limit sets a budget ceiling; "
                "prepaid credit grants are recorded with `aiuse set-credits openai-api`."
            ),
        },
        "bedrock": {
            "name": "AWS Bedrock",
            "notes": "Pay-as-you-go AWS Bedrock spend meter (no monthly plan price; never_route without gateway cap).",
        },
        "sipb": {
            "name": "MIT SIPB LLMs",
            "notes": "MIT SIPB endpoint; quota not measured; slow — use sparingly / last resort.",
        },
    },
    # Per-service headroom floors (schema 1.8): an ADVISORY reserve a consumer
    # keeps unspent, shown on every `aiuse --available --json` entry (available[]
    # and unavailable[]) as floor_percent, floor_basis and
    # headroom_above_floor_percent (headroom_percent - floor_percent; negative
    # below the floor, null when headroom is unknown). It varies per service by
    # what the plan costs, so a flat dollar reserve protects a cheap plan more:
    #   floor_percent = clamp(reserve_usd / plan_monthly_price * 100,
    #                         min_percent, max_percent), rounded to 1 decimal
    # where plan_monthly_price is the account's [plans.*] monthly_price. Examples
    # with the defaults: a 199.99 USD plan -> 5.0; a 20 USD plan -> 50 clamped
    # to the 20.0 cap; a 1000 USD plan -> 1.0 raised to the 2.0 minimum; no
    # known price -> default_percent (10.0).
    # floor_basis says where the number came from: "reserve_usd" (the formula,
    # with this reserve_usd or a provider's own), "config" (a provider's fixed
    # `percent`), "default" (no plan price known: default_percent).
    # headroom_percent, usable_now and the 5% near-empty rule do NOT change:
    # floors are advice for consumers, not a routing gate inside aiuse.
    #   reserve_usd      USD to keep per month (> 0)
    #   min_percent      lowest floor_percent the formula may give (0-100)
    #   max_percent      highest floor_percent the formula may give (0-100)
    #   default_percent  floor_percent when the plan price is unknown (0-100)
    #   providers        per-provider overrides, [floors.providers.<provider>]:
    #                    `percent` = a fixed floor (floor_basis "config"), or
    #                    `reserve_usd` = this provider's own reserve in the formula
    #   pool_families    per-pool-family overrides, [floors.pool_families.<family>],
    #                    same two keys, beat the provider's. Prepaid pools
    #                    (openai_api: the Codex CLI's OpenAI API credits) are not
    #                    priced by the plan: built in, they take default_percent
    #                    (floor_basis "default") unless overridden here.
    "floors": {
        "reserve_usd": 10.0,
        "min_percent": 2.0,
        "max_percent": 20.0,
        "default_percent": 10.0,
        "providers": {},
        "pool_families": {},
    },
    "collectors": {
        "openai_cost": {"enabled": False},
        "cswap": {"enabled": True},
        "codexbar": {
            "enabled": True,
            "providers": "enabled",
            # Matches CodexBar's own `--web-timeout` default (60s). The 45s
            # collector budget killed OpenCode Go before that fetch could
            # finish, and the auto fallback is a local SQLite rescan rather
            # than a cached usage snapshot.
            "provider_timeouts": {"opencodego": 60},
            "use_cache": True,
            "max_cache_age_seconds": 600.0,
            "cache_path": None,
        },
        # caut: disabled by default due to disruptive macOS Keychain prompts
        # and incomplete/flaky Claude credential layout. See docs/collectors-caut-openusage.md.
        "caut": {"enabled": False, "providers": "both"},
        # caam (Coding Agent Account Manager) reads vault-profile limits for
        # claude/codex/grok/cursor — last-resort source, never ahead of the
        # direct collectors. See docs/caam.md.
        "caam": {"enabled": True},
        "openusage_ai": {
            "enabled": True,
            "force_refresh": False,
            "try_launch_app": True,
            "base_url": "http://127.0.0.1:6736",
            # Doctor / preflight probe (payload collect still uses /v1/limits via base_url).
            "health_path": "/v1/limits",
        },
        "openusage_sh": {"enabled": True},
        # Opt-in at runtime via AIUSE_OPENCODE_ZEN_COOKIE; never stores a credential in TOML.
        "opencode_zen": {"enabled": True},
        # Same console cookie as Zen; detects a lapsed Go plan the local $cap path cannot.
        "opencode_go": {"enabled": True},
        "tokscale": {
            "enabled": True,
            "use_cache": True,
            "max_cache_age_seconds": 600.0,
            "cache_path": None,
        },
        # Paseo agent daemon usage reports (`paseo usage ls`; five-minute
        # daemon cache, no vendor API traffic). See docs/paseo.md.
        "paseo": {"enabled": True},
        "copilot": {"enabled": True},
        "hermes": {"enabled": True},
        "muse": {"enabled": True},
        "qwencloud": {"enabled": True},
        "bailian": {"enabled": True},
        # Retired omp TUI Anthropic API-key pool from ~/.omp/agent/agent.db (disabled by default).
        "omp_agent_db": {"enabled": False},
        # SIPB LLMs (MIT): Opt-in only; unlimited but very slow.
        "sipb": {"enabled": False},
        # Passive ACP context fill from acp-run JSONL. Not a plan-quota source.
        # max_age_hours drops logs older than this (0 keeps every log).
        "acp": {"enabled": True, "max_age_hours": 168},
        "openrouter": {"enabled": True},
        "deepseek": {"enabled": True},
        # Every signed-in Google Developer Program credit, not just the first.
        "google_developer": {"enabled": True, "cache_max_age_days": 7},
        "rfab": {"enabled": True},
        "clinepass": {"enabled": True},
    },
    # Provider -> "blend" (default) or one collector id. A collector id is the
    # only reading kept for that service. Quota collectors stay the blend
    # winner; "acp" is context fill, not the 5h/weekly window.
    "usage_sources": {},
    # Provider id -> minimum seconds between live quota queries, across all aiuse
    # processes (CLI, `aiuse sample`, watch, serve). 0 disables the limit. An
    # invalid value (text, true/false, nan) is a config error and the default applies.
    "query_min_interval": dict(DEFAULT_QUERY_MIN_INTERVAL),
    # Source-specific local account ids can be mapped to the account label used
    # by other collectors.  Normally this stays empty: runner.py automatically
    # resolves providers where every source has exactly one named account.
    # Example: {"codex": {"openusage_sh": {"codex-cli": "me@example.com"}}}
    "account_aliases": {},
    # Adaptive cadence for `aiuse sample` (the scheduled entry point). The
    # scheduler fires every ``burst_interval``; most firings return immediately.
    "sampling": {
        "idle_interval": 3600,  # nothing moved since the previous sample
        "active_interval": 1800,  # some window moved
        "burst_interval": 300,  # a window is burning fast (hot providers only)
        "min_move_percent": 0.5,  # smallest rise that counts as "moved"
        # Burst needs both: an absolute rate, and a multiple of the pace that
        # would exactly exhaust the window (so a 5-hour window's normal 20
        # points/hour is not a burst, but a weekly window's 8 is).
        "burst_percent_per_hour": 8.0,
        "burst_pace_ratio": 3.0,
        "cooldown_samples": 3,  # quiet samples before stepping down one tier
        # Per-provider minimum sample interval in seconds (overrides shorter
        # tier intervals for expensive CLI probes like antigravity, issue #34).
        "provider_intervals": {
            "antigravity": 900,
        },
        # Exponential backoff when a provider probe returns no data (empty probe).
        "empty_probe_backoff_factor": 2.0,
        "max_empty_probe_interval": 7200,
    },
    # Token ledgers set beside the quota meters by `aiuse attribute`.
    "attribution": {
        # true | false | "auto" — capture tokscale's per-client session-file
        # totals with each persisted snapshot (auto: when tokscale is on PATH).
        "ledger": "auto",
        # "tokscale-client/tokscale-provider" (fnmatch) -> aiuse provider id,
        # checked before the built-in table. Example: {"hermes/openai": "codex"}
        "provider_map": {},
        "litellm": {
            # Postgres URL of a LiteLLM proxy's spend database; empty = off.
            "database_url": "",
            "psql": "psql",
            # model_group (fnmatch) -> aiuse provider id, for routes whose
            # upstream cannot be told from the api_base (a local bridge).
            "provider_map": {},
        },
    },
}


# Top-level and nested keys recognized by the loader / doctor (unknown → warning).
KNOWN_TOP_LEVEL_KEYS = frozenset(
    {
        "timeouts",
        "analysis",
        "plans",
        "credits",
        "collectors",
        "query_min_interval",
        "account_aliases",
        "macos",
        "sampling",
        "attribution",
        "disabled_services",
        "hidden_pools",
        "operator_gated",
        "budgets",
        "usage_sources",
        "floors",
        "seats",
    }
)
KNOWN_FLOORS_KEYS = frozenset(
    {"reserve_usd", "min_percent", "max_percent", "default_percent", "providers", "pool_families"}
)
KNOWN_FLOORS_PROVIDER_KEYS = frozenset({"percent", "reserve_usd"})
KNOWN_TIMEOUT_KEYS = frozenset(
    {
        "default",
        "force",
        "cswap",
        "codexbar",
        "codexbar_discovery",
        "caut",
        "caam",
        "openusage_ai",
        "openusage_sh",
        "opencode_zen",
        "opencode_go",
        "sipb",
        "tokscale",
        "hermes",
        "muse",
        "qwencloud",
        "bailian",
        "openrouter",
        "deepseek",
        "rfab",
        "clinepass",
        "grok_billing",
    }
)
KNOWN_COLLECTOR_KEYS = frozenset(
    {
        "openai_cost",
        "cswap",
        "codexbar",
        "caut",
        "caam",
        "openusage_ai",
        "openusage_sh",
        "opencode_zen",
        "opencode_go",
        "tokscale",
        "hermes",
        "muse",
        "qwencloud",
        "bailian",
        "omp_agent_db",
        "openrouter",
        "sipb",
        "deepseek",
        "rfab",
        "clinepass",
        "google_developer",
        "grok_billing",
        "acp",
        "paseo",
        "copilot",
    }
)
KNOWN_COLLECTOR_ENTRY_KEYS = frozenset(
    {
        "enabled",
        "providers",
        "force_refresh",
        "try_launch_app",
        "base_url",
        "health_path",
        "probe_url",
        "provider_timeouts",
        "timeout_backoff",
        "log_dir",
        "max_age_hours",
        "cache_max_age_days",
        "use_cache",
        "max_cache_age_seconds",
        "max_cache_age",
        "cache_path",
        "all_accounts",
        "include_disabled",
        "http_url",
        "http_token",
        "accounts",
        "ignore_expired_certificates",
        "verify_ssl",
        "operator_gated",
        "requires_operator_approval",
    }
)
KNOWN_MACOS_KEYS = frozenset({"codesign_identity"})

# Collectors that serve exactly one provider. When that provider is disabled
# via [disabled_services] the collector is skipped entirely — no subprocess,
# no authenticated fetch whose result would only be filtered out afterwards.
# Multi-provider collectors (codexbar, caut, caam, openusage_*, tokscale,
# hermes) still run; their rows for disabled providers are dropped after
# collection.
# Lives here (not collectors/runner.py) so validate_config can check for
# redundant collector overrides against it without an import cycle.
SINGLE_PROVIDER_COLLECTORS: dict[str, str] = {
    "openai_cost": "pi",
    "cswap": "claude",
    "grok_billing": "grok",
    "muse": "muse",
    "qwencloud": "qwencloud",
    "bailian": "alibaba",
    "opencode_go": "opencode-go",
    "opencode_zen": "opencode-zen",
    "clinepass": "clinepass",
    "copilot": "copilot",
    "openrouter": "openrouter",
    "deepseek": "deepseek",
    "rfab": "rfab",
    "omp_agent_db": "omp",
    "google_developer": "googledeveloper",
}


# Run-time key a burst sample sets on its config copy (never read from a file):
# the canonical providers that sample collects. It takes precedence over
# ``collectors.codexbar.providers``, which then only narrows what CodexBar
# fetches. Without it, a CodexBar-only list such as ``claudeplatform`` would
# drop a hot provider served by another collector (2026-12-19: opencode-go).
SAMPLE_SCOPE_KEY = "sample_scope_providers"


def requested_providers(config: dict[str, Any] | None) -> frozenset[str] | None:
    """Explicit provider allow-list from ``collectors.codexbar.providers`` or CLI ``--providers``.

    Returns ``None`` when the default enabled-provider discovery should run
    (all configured collectors). A non-empty set limits collection to those
    canonical provider ids. A burst sample's own scope (``SAMPLE_SCOPE_KEY``)
    wins over the CodexBar list.
    """
    scope = (config or {}).get(SAMPLE_SCOPE_KEY)
    if isinstance(scope, (list, tuple, set, frozenset)) and scope:
        return frozenset(canonical_provider(str(p).strip().lower()) for p in scope if str(p).strip())
    collectors = (config or {}).get("collectors")
    if not isinstance(collectors, dict):
        return None
    codexbar = collectors.get("codexbar")
    if not isinstance(codexbar, dict):
        return None
    raw = codexbar.get("providers", "enabled")
    if isinstance(raw, list):
        items = [str(p).strip().lower() for p in raw if str(p).strip()]
    else:
        text = str(raw).strip().lower()
        if text in ("", "enabled", "configured", "default", "all"):
            return None
        items = [p.strip().lower() for p in text.split(",") if p.strip()]
    if not items:
        return None
    return frozenset(canonical_provider(p) for p in items)


def collector_serves_requested(collector_name: str, requested: frozenset[str]) -> bool:
    """Whether a collector should run under an explicit ``--providers`` filter."""
    if collector_name == "codexbar":
        return True
    provider = SINGLE_PROVIDER_COLLECTORS.get(collector_name)
    if provider is not None:
        return canonical_provider(provider) in requested
    # Multi-provider collectors may still return a requested provider.
    return True


# Collector entry keys that change which rows a collect emits. URLs and other
# endpoint settings are left out; they are not the disable-list bug, and the
# fingerprint is stored on the snapshot.
# ``all_accounts`` / ``accounts`` change which account rows a collector emits,
# so a running watch/serve must not reuse a snapshot taken without them.
_POLICY_COLLECTOR_KEYS = (
    "enabled",
    "providers",
    "force_refresh",
    "try_launch_app",
    "log_dir",
    "max_age_hours",
    "all_accounts",
    "include_disabled",
    "accounts",
    "operator_gated",
    "requires_operator_approval",
)


def canonical_disabled_services(config: dict[str, Any] | None) -> dict[str, str]:
    """Canonical provider -> reason from top-level ``[disabled_services]``.

    A provider the run's ``--include`` names is left out: the flag overrides the
    config disable for this run (``aiuse.provider_select``).
    """
    raw = (config or {}).get("disabled_services")
    if not isinstance(raw, dict):
        return {}
    disabled: dict[str, str] = {}
    for key, value in raw.items():
        provider = canonical_provider(str(key).strip())
        if not provider or reenabled_by_include(config, provider):
            continue
        reason = value.strip() if isinstance(value, str) and value.strip() else "disabled by operator"
        disabled[provider] = reason
    return disabled


def canonical_operator_gated(config: dict[str, Any] | None) -> dict[str, str]:
    """Canonical provider -> reason from top-level ``[operator_gated]``."""
    raw = (config or {}).get("operator_gated")
    if not isinstance(raw, dict):
        return {}
    gated: dict[str, str] = {}
    for key, value in raw.items():
        if ":" in str(key):
            continue
        provider = canonical_provider(str(key).split("/", 1)[0].strip())
        if not provider:
            continue
        if value is True:
            gated[provider] = "operator gated"
        elif isinstance(value, str) and value.strip():
            gated[provider] = value.strip()
    return gated


def operator_gated_pool_families(config: Mapping[str, Any] | None) -> dict[str, set[str]]:
    """Pool-scoped gates, independent of the legacy provider-wide rules."""
    from aiuse.analysis.monthly_budgets import budget_selector

    raw = (config or {}).get("operator_gated")
    gates: dict[str, set[str]] = {}
    if isinstance(raw, Mapping):
        for key, value in raw.items():
            if isinstance(key, str) and ":" in key and (value is True or isinstance(value, str) and value.strip()):
                provider, family = budget_selector(key)
                gates.setdefault(provider, set()).add(family)
    return gates


def _plan_gate_providers(config: Mapping[str, Any] | None) -> frozenset[str]:
    """Canonical providers gated under any ``[plans.<key>]`` spelling.

    Scans every plan table rather than stopping at ``_plan_meta_lookup``'s first
    pricing table, so a gate under ``[plans.antigravity]`` or ``[plans."rfab.ai"]``
    is never shadowed by a built-in default table under another spelling
    (``[plans.gemini]``, ``[plans.rfab]``).
    """
    if not isinstance(config, Mapping):
        return frozenset()
    plans = config.get("plans")
    if not isinstance(plans, Mapping):
        return frozenset()
    gated: set[str] = set()
    for key, meta in plans.items():
        if not isinstance(meta, Mapping):
            continue
        if meta.get("requires_operator_approval") is True or meta.get("operator_gated") is True:
            provider = canonical_provider(str(key).strip())
            if provider:
                gated.add(provider)
    return frozenset(gated)


def effective_operator_gated_providers(config: Mapping[str, Any] | None) -> frozenset[str]:
    """Canonical providers gated by top-level ``[operator_gated]`` or any ``[plans.*]`` table."""
    if not isinstance(config, Mapping):
        return frozenset()
    gated = set(canonical_operator_gated(dict(config)))
    gated.update(_plan_gate_providers(config))
    return frozenset(gated)


def effective_operator_gated_collectors(config: Mapping[str, Any] | None) -> frozenset[str]:
    """Collector keys gated via ``[collectors.<name>]`` (``operator_gated`` / ``requires_operator_approval``)."""
    if not isinstance(config, Mapping):
        return frozenset()
    collectors = config.get("collectors")
    if not isinstance(collectors, Mapping):
        return frozenset()
    gated: set[str] = set()
    for key, entry in collectors.items():
        if isinstance(entry, Mapping) and (
            entry.get("requires_operator_approval") is True or entry.get("operator_gated") is True
        ):
            name = str(key).strip()
            if name:
                gated.add(name)
    return frozenset(gated)


def provider_requires_operator_approval(
    config: Mapping[str, Any] | None,
    provider: str,
    collector_name: str | None = None,
) -> bool:
    """Whether config marks ``provider`` (or its collector) as operator-gated.

    Recognizes ``[collectors.<name>] operator_gated = true`` /
    ``requires_operator_approval = true``, top-level ``[operator_gated]``, and
    ``[plans.<provider>] operator_gated`` / ``requires_operator_approval`` across
    canonical provider ids and registered aliases (shared with
    :func:`collection_policy_fingerprint`).
    """
    if not isinstance(config, Mapping):
        return False
    canon = canonical_provider(provider)
    if canon in effective_operator_gated_providers(config):
        return True
    gated_collectors = effective_operator_gated_collectors(config)
    if any(key in gated_collectors for key in filter(None, (collector_name, provider, canon))):
        return True
    for name in gated_collectors:
        mapped = SINGLE_PROVIDER_COLLECTORS.get(name)
        if mapped is not None and canonical_provider(mapped) == canon:
            return True
    return False


def collection_policy_fingerprint(config: dict[str, Any] | None) -> str:
    """Stable id for the config knobs that decide which services a collect returns.

    Long-running ``aiuse watch`` and ``aiuse serve`` compare this with the
    snapshot they are about to reuse. A match means the on-disk rows were
    collected under the same disables, collector switches, and source pins.
    """
    cfg = config or {}
    collectors_raw = cfg.get("collectors")
    collectors: dict[str, Any] = {}
    if isinstance(collectors_raw, dict):
        for name in sorted(collectors_raw):
            entry = collectors_raw[name]
            if isinstance(entry, dict):
                item = {key: entry[key] for key in _POLICY_COLLECTOR_KEYS if key in entry}
                item.setdefault("enabled", True)
            else:
                item = {"enabled": bool(entry)}
            collectors[str(name)] = item
    pins_raw = cfg.get("usage_sources")
    pins = {str(key): str(value) for key, value in pins_raw.items()} if isinstance(pins_raw, dict) else {}
    from aiuse.analysis.pool_keys import hidden_pool_rules

    payload: dict[str, Any] = {
        "bedrock_meter_version": 4,
        "disabled_services": canonical_disabled_services(cfg),
        "hidden_pools": {f"{p}/{f}" if f else p: r for p, f, r in hidden_pool_rules(cfg)},
        "collectors": collectors,
        "usage_sources": pins,
    }
    include, exclude = get_selection(cfg)
    if include or exclude:
        # Only when a flag is given, so every fingerprint without one is unchanged.
        payload["provider_selection"] = {"include": sorted(include), "exclude": sorted(exclude)}
    effective_gated = sorted(effective_operator_gated_providers(cfg))
    if effective_gated:
        payload["effective_operator_gated"] = effective_gated
    raw = json.dumps(payload, sort_keys=True, default=str, separators=(",", ":"))
    return hashlib.sha256(raw.encode()).hexdigest()[:16]


def snapshot_matches_policy(row: dict[str, Any] | None, config: dict[str, Any] | None) -> bool:
    """Whether a stored snapshot was collected under ``config``'s current policy.

    Snapshots written before the fingerprint exist are reusable only when their
    ``disabled_services`` map still matches. A different map is the stale-watch
    failure: the process kept an old disable list and rewrote ``latest.json``.
    """
    if not isinstance(row, dict):
        return False
    current = collection_policy_fingerprint(config)
    found = row.get("config_fingerprint")
    nested = row.get("snapshot")
    if not isinstance(found, str) or not found:
        found = nested.get("config_fingerprint") if isinstance(nested, dict) else None
    if isinstance(found, str) and found:
        return found == current
    stored = row.get("disabled_services")
    if not isinstance(stored, dict) and isinstance(nested, dict):
        stored = nested.get("disabled_services")
    if not isinstance(stored, dict):
        stored = {}
    return {str(key): str(value) for key, value in stored.items()} == canonical_disabled_services(config)


def collector_health_url(config: dict[str, Any] | None, name: str) -> str | None:
    """Optional HTTP health/probe URL for a collector (doctor / preflight).

    Precedence:

    1. ``collectors.<name>.probe_url`` — full URL
    2. ``base_url`` + ``health_path`` (path may be absolute path on the host)
    3. For ``openusage_ai`` only: ``base_url`` + ``/v1/limits`` when path omitted
    """
    collectors = (config or {}).get("collectors")
    if not isinstance(collectors, dict):
        return None
    entry = collectors.get(name)
    if not isinstance(entry, dict):
        return None
    probe = entry.get("probe_url")
    if probe:
        return str(probe).strip() or None
    base = entry.get("base_url")
    if not base:
        return None
    base_s = str(base).rstrip("/")
    path = entry.get("health_path")
    if path is None and name == "openusage_ai":
        path = "/v1/limits"
    if path is None:
        return None
    path_s = str(path).strip()
    if path_s.startswith("http://") or path_s.startswith("https://"):
        return path_s
    if not path_s.startswith("/"):
        path_s = "/" + path_s
    return base_s + path_s


KNOWN_ANALYSIS_KEYS = frozenset(DEFAULT_CONFIG["analysis"].keys())
KNOWN_SAMPLING_KEYS = frozenset(DEFAULT_CONFIG["sampling"].keys())
KNOWN_ATTRIBUTION_KEYS = frozenset(DEFAULT_CONFIG["attribution"].keys())
KNOWN_ATTRIBUTION_LITELLM_KEYS = frozenset(DEFAULT_CONFIG["attribution"]["litellm"].keys())
KNOWN_PACE_KEYS = frozenset(DEFAULT_CONFIG["analysis"]["pace"].keys())
KNOWN_SCORING_MODES = frozenset({"pace", "multi_dim", "legacy"})

# Collector provider ids that resolve via provider_config_key / aliases.
# Using these as *plan* or *provider_overrides* keys is a no-op (dead config).
_DEAD_PLAN_KEYS: dict[str, str] = {
    "antigravity": "gemini",
    "opencode-go": "opencode",
    "opencodego": "opencode",
    "chatgpt": "codex",
    "openai-codex": "codex",
    "github-copilot": "copilot",
    "supergrok": "grok",
    "grok-build": "grok",
    "grok-bot": "grok",
    "grok_bot": "grok",
}


def _positive_number(value: Any) -> float | None:
    """A strictly positive finite number, else None (bool and text excluded)."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    number = float(value)
    return number if number > 0.0 and number != float("inf") else None


def _is_price(value: Any) -> bool:
    """A non-negative number; 0 is a legitimate free-plan price."""
    return not isinstance(value, bool) and isinstance(value, (int, float)) and value >= 0


def _plan_entry_bounds(entry: Mapping[str, Any]) -> tuple[Any, Any, bool]:
    """Return ``(starts_at, ends_at, valid)`` for a plan table or phase."""
    start_raw = entry.get("starts_at") if entry.get("starts_at") is not None else entry.get("start_date")
    end_raw = entry.get("ends_at") if entry.get("ends_at") is not None else entry.get("end_date")
    starts_at = parse_dt(str(start_raw)) if start_raw is not None else None
    ends_at = parse_dt(str(end_raw)) if end_raw is not None else None
    if start_raw is not None and starts_at is None:
        return None, None, False
    if end_raw is not None and ends_at is None:
        return None, None, False
    if starts_at is not None and ends_at is not None and starts_at >= ends_at:
        return starts_at, ends_at, False
    return starts_at, ends_at, True


def _plan_entry_active(entry: Mapping[str, Any], moment: Any) -> bool:
    """True when ``moment`` falls inside the optional ``[starts_at, ends_at)`` window."""
    starts_at, ends_at, valid = _plan_entry_bounds(entry)
    if not valid:
        return False
    if starts_at is not None and moment < starts_at:
        return False
    if ends_at is not None and moment >= ends_at:
        return False
    return True


def _resolve_plan_price(table: Mapping[str, Any], moment: Any) -> float | None:
    """Resolve active ``monthly_price`` from ``table.phases`` then ``table``."""
    phases = table.get("phases")
    if isinstance(phases, list):
        for phase in phases:
            if not isinstance(phase, dict):
                continue
            if _plan_entry_active(phase, moment):
                price = _positive_number(phase.get("monthly_price"))
                if price is not None:
                    return price
    if _plan_entry_active(table, moment):
        return _positive_number(table.get("monthly_price"))
    return None


def _plan_meta_lookup(plans: Mapping[str, Any], provider: str) -> dict[str, Any] | None:
    """Find the plans table for ``provider`` across config aliases."""
    canon = canonical_provider(provider)
    candidates = [provider_config_key(provider), provider, canon]
    if canon == "omp":
        candidates.extend(["claude-api", "anthropic-api"])
    elif canon == "pi":
        candidates.extend(["openai-api"])
    elif canon == "codex":
        candidates.extend(["openai"])
    for key in candidates:
        meta = plans.get(key)
        if isinstance(meta, dict):
            return meta
    return None


def plan_monthly_price(
    plans: Any,
    provider: str,
    account: str | None = None,
    *,
    now: Any = None,
    reported_plan: str | None = None,
) -> float | None:
    """Configured monthly plan price for a provider, optionally per account.

    ``[plans.claude."me@x"] monthly_price = 200`` overrides the provider-level
    ``[plans.claude] monthly_price`` for that one account (matched
    case-insensitively); other accounts keep the provider value.  Both levels
    also support optional ``starts_at``/``ends_at`` (or ``start_date``/``end_date``)
    bounds and ``[[...phases]]`` arrays for scheduled tier transitions (e.g. a
    $40 OpenCode Go phase dropping to $10 when it expires).  Returns None when
    nothing positive is configured/active.  Dict-valued plan keys other than the
    reserved ``value_multiplier`` are per-account sub-tables. The confirmed
    Copilot Free tier costs zero even if a paid-tier default is configured.
    """
    if provider_config_key(provider) == "copilot" and reported_plan == "Free":
        return 0.0
    if not isinstance(plans, dict):
        return None
    meta = _plan_meta_lookup(plans, provider)
    if not isinstance(meta, dict):
        return None
    moment = now if now is not None else utcnow()
    want = (account or "").strip().casefold()
    if want:
        for key, sub in meta.items():
            if key == "value_multiplier" or not isinstance(sub, dict):
                continue
            if str(key).strip().casefold() == want:
                price = _resolve_plan_price(sub, moment)
                if price is not None:
                    return price
    return _resolve_plan_price(meta, moment)


def _credit_config_table(credits: Mapping[str, Any], provider: str) -> Mapping[str, Any] | None:
    canonical = canonical_provider(provider)
    alias = {"omp": "claude-api", "pi": "openai-api"}.get(canonical)
    # Keep a complete legacy table authoritative when both spellings exist.
    # Mixing fields could associate a grant with the wrong organization.
    for key in (canonical, alias):
        if key is not None and isinstance(table := credits.get(key), Mapping):
            return table
    return None


def credit_grant_from_config(config: Any, provider: str) -> tuple[float, Any, Any] | None:
    """Configured promotional grant for ``omp`` / ``pi`` when the console/API omits dates.

    ``[credits.omp] grant_total_usd``, ``granted_at``, and ``expires_at`` or
    ``next_credit_at`` (ISO date or datetime). These mark when the **next** monthly
    API credit arrives (claude.ai **Settings → Billing → API credits → Next credit**).
    Date-only values use UTC midnight on that calendar day (CodexBar Console convention).
    """
    if not isinstance(config, dict):
        return None
    credits = config.get("credits")
    if not isinstance(credits, dict):
        return None
    meta = _credit_config_table(credits, provider)
    if meta is None:
        return None
    total = _positive_number(meta.get("grant_total_usd") or meta.get("total_usd"))
    granted = parse_dt(meta.get("granted_at"))
    expires_raw = meta.get("expires_at") if meta.get("expires_at") is not None else meta.get("next_credit_at")
    expires = parse_dt(expires_raw) if expires_raw is not None else None
    if total is None or granted is None:
        return None
    return total, granted, expires


def _add_months(anchor: datetime, months: int) -> datetime:
    """``anchor`` moved ``months`` later, keeping its day of month (clamped to the target month's length)."""
    index = anchor.year * 12 + (anchor.month - 1) + months
    year, month = divmod(index, 12)
    month += 1
    day = min(anchor.day, calendar.monthrange(year, month)[1])
    return anchor.replace(year=year, month=month, day=day)


def _roll_forward(anchor: datetime, step_months: int, now: datetime) -> datetime:
    """First ``anchor + k * step_months`` (k >= 0) after ``now``; always counted from the anchor,
    so a 31st clamped to Feb 28 comes back as Mar 31."""
    k = 0
    while True:
        candidate = _add_months(anchor, k * step_months)
        if candidate > now:
            return candidate
        k += 1


def _next_monthly_day(day: int, now: datetime) -> datetime:
    """Next UTC midnight after ``now`` on day-of-month ``day`` (clamped to the month's length)."""
    year, month = now.year, now.month
    while True:
        candidate = datetime(year, month, min(day, calendar.monthrange(year, month)[1]), tzinfo=timezone.utc)
        if candidate > now:
            return candidate
        year, month = (year + 1, 1) if month == 12 else (year, month + 1)


def codex_credits_expiry(
    config: Any, account: str | None = None, *, now: datetime | None = None
) -> tuple[datetime, str] | None:
    """Configured next expiry of the Codex/OpenAI credit balance, as ``(datetime, text)``.

    CodexBar sends a balance and no date, so the operator records it under ``[credits.codex]``:

    - ``expires_at = "2026-12-16"`` (ISO date or datetime; date-only is UTC midnight): the
      next lapse. Once it has passed it **rolls forward by itself**, adding ``repeat_months``
      (default 1: the ChatGPT Pro/Business API-credit benefit expires at the end of every
      billing cycle) until the result is in the future, always counted from the configured
      date (a 31st clamps to Feb 28, then returns to Mar 31). ``repeat_months = 0`` marks a
      one-off date (purchased credits: 12 months after purchase; a promotion), which is
      returned as is once past so the caller can say it has lapsed. ``12`` is a yearly lapse.
    - ``monthly_day = 16``: shorthand when only the day of the month is known; same as an
      ``expires_at`` on the next such day with ``repeat_months = 1``.

    A per-account table wins over the shared key: ``[credits.codex."me@example.com"]``.
    Returns None when nothing usable is set.
    """
    if not isinstance(config, dict):
        return None
    credits = config.get("credits")
    meta = credits.get("codex") if isinstance(credits, dict) else None
    if not isinstance(meta, dict):
        return None
    now = now or utcnow()
    scopes: list[dict[Any, Any]] = []
    if account:
        want = account.strip().casefold()
        scopes.extend(sub for key, sub in meta.items() if isinstance(sub, dict) and str(key).strip().casefold() == want)
    scopes.append(meta)
    for scope in scopes:
        raw = scope.get("expires_at")
        text = str(raw).strip() if raw is not None else ""
        parsed = parse_dt(text) if text else None
        if parsed is not None:
            if parsed > now:
                return parsed, text
            step = scope.get("repeat_months", 1)
            if isinstance(step, int) and not isinstance(step, bool) and step >= 1:
                rolled = _roll_forward(parsed, step, now)
                return rolled, rolled.isoformat() if "T" in text or " " in text else rolled.date().isoformat()
            return parsed, text  # one-off and past: the caller reports it lapsed
        day = scope.get("monthly_day")
        if isinstance(day, int) and not isinstance(day, bool) and 1 <= day <= 31:
            nxt = _next_monthly_day(day, now)
            return nxt, nxt.date().isoformat()
    return None


def credit_organization_name(config: Any, provider: str = "omp") -> str | None:
    """Console organization label for ``omp`` when several API orgs exist.

    ``[credits.omp] organization = "Freedom Included"`` (aliases: ``organization_name``,
    ``org``, ``org_name``). CodexBar Claude Platform uses the first readable org until
    upstream supports multi-org selection; aiuse drops ``omp`` rows whose
    ``account`` / ``accountOrganization`` does not match this name.
    """
    if not isinstance(config, dict):
        return None
    credits = config.get("credits")
    if not isinstance(credits, dict):
        return None
    meta = _credit_config_table(credits, provider)
    if meta is None:
        return None
    for key in ("organization", "organization_name", "org", "org_name"):
        raw = meta.get(key)
        if isinstance(raw, str) and raw.strip():
            return raw.strip()
    return None


def pi_anthropic_organization_name(config: Any) -> str | None:
    """Anthropic Console organization backing Pi's direct ``anthropic/*`` route.

    Guards mapping Pi ``anthropic/*`` organization spend-limit refusals onto
    ``omp`` / ``claude`` (legacy internal ID for ``claude-api``): without
    proven shared-organization evidence the refusal is left unmapped. Checks
    ``[credits.pi]`` first, then ``[credits.omp] pi_anthropic_organization`` or
    ``pi_shared_organization = true``.
    """
    if not isinstance(config, Mapping):
        return None
    credits = config.get("credits")
    if not isinstance(credits, Mapping):
        return None
    pi_meta = _credit_config_table(credits, "pi")
    if isinstance(pi_meta, Mapping):
        for key in ("anthropic_organization", "organization", "organization_name", "org", "org_name"):
            raw = pi_meta.get(key)
            if isinstance(raw, str) and raw.strip():
                return raw.strip()
    omp_meta = _credit_config_table(credits, "omp")
    if isinstance(omp_meta, Mapping):
        raw = omp_meta.get("pi_anthropic_organization")
        if isinstance(raw, str) and raw.strip():
            return raw.strip()
        if omp_meta.get("pi_shared_organization") is True:
            return credit_organization_name(dict(config), "omp")
    return None


def organization_names_match(expected: str, observed: str | None) -> bool:
    """Case-insensitive match after collapsing whitespace."""

    def norm(text: str) -> str:
        return " ".join(text.casefold().split())

    if not observed or not str(observed).strip():
        return False
    return norm(expected) == norm(str(observed))


def omp_organization_label(account: Any) -> str | None:
    """Console organization for ``[credits.omp] organization`` checks.

    Uses the collector's organization identity, not a display alias applied later
    by ``[account_aliases]``.
    """
    pinned = getattr(account, "console_organization", None)
    if pinned is None and isinstance(account, dict):
        pinned = account.get("console_organization")
    if isinstance(pinned, str) and pinned.strip():
        return pinned.strip()
    raw = getattr(account, "raw", None)
    if raw is None and isinstance(account, dict):
        raw = account.get("raw")
    acct = getattr(account, "account", None)
    if acct is None and isinstance(account, dict):
        acct = account.get("account")
    if isinstance(raw, dict):
        pinned = raw.get("account_organization")
        if isinstance(pinned, str) and pinned.strip():
            return pinned.strip()
        source_row = raw.get("source_row")
        if isinstance(source_row, dict):
            usage = source_row.get("usage")
            if isinstance(usage, dict):
                identity = usage.get("identity")
                if isinstance(identity, dict):
                    org = identity.get("accountOrganization")
                    if isinstance(org, str) and org.strip():
                        return org.strip()
            row_account = source_row.get("account")
            if isinstance(row_account, str) and row_account.strip():
                return row_account.strip()
    if isinstance(acct, str) and acct.strip():
        return acct.strip()
    return None


def plan_monthly_spend_limit(plans: Any, provider: str, account: str | None = None) -> float | None:
    """Configured monthly spend limit / budget cap for a provider, optionally per account.

    ``[plans.pi] monthly_spend_limit = 100`` sets an organizational budget cap
    against a pay-as-you-go cost meter or API spend. Per-account sub-tables
    are supported (e.g. ``[plans.pi."account"] monthly_spend_limit = 100``).
    Accepts ``monthly_spend_limit`` or alias ``spend_limit``.
    """
    if not isinstance(plans, dict):
        return None
    meta = plans.get(provider_config_key(provider)) or plans.get(provider)
    if not isinstance(meta, dict):
        return None
    want = (account or "").strip().casefold()
    if want:
        for key, sub in meta.items():
            if key == "value_multiplier" or not isinstance(sub, dict):
                continue
            if str(key).strip().casefold() == want:
                limit = _positive_number(sub.get("monthly_spend_limit") or sub.get("spend_limit"))
                if limit is not None:
                    return limit
    return _positive_number(meta.get("monthly_spend_limit") or meta.get("spend_limit"))


def timeout_for(config: dict[str, Any] | None, name: str) -> float:
    """Resolve subprocess timeout (seconds) for a named tool.

    Precedence:

    1. ``timeouts.force`` — set by CLI ``--timeout`` / ``-t`` (wins over everything)
    2. ``timeouts.<name>`` — per-tool override in config.toml
    3. ``timeouts.default``
    4. :data:`DEFAULT_SUBPROCESS_TIMEOUT`
    """
    timeouts_value = (config or {}).get("timeouts")
    timeouts = timeouts_value if isinstance(timeouts_value, dict) else {}
    if timeouts.get("force") is not None:
        return float(timeouts["force"])
    default = float(timeouts.get("default", DEFAULT_SUBPROCESS_TIMEOUT))
    if name in timeouts and timeouts[name] is not None:
        return float(timeouts[name])
    return default


def _validate_floors(floors: Any) -> list[str]:
    """Problems in the ``[floors]`` table (see DEFAULT_CONFIG's comment)."""
    if floors is None:
        return []
    if not isinstance(floors, dict):
        return ["error: floors must be a mapping"]
    issues: list[str] = []

    def number(where: str, value: Any, *, lo: float, hi: float | None) -> float | None:
        if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(float(value)):
            issues.append(f"error: {where} must be a number (got {value!r})")
            return None
        num = float(value)
        if hi is not None and not lo <= num <= hi:
            issues.append(f"error: {where} must be between {lo:g} and {hi:g} (got {num:g})")
            return None
        if hi is None and num <= lo:
            issues.append(f"error: {where} must be greater than {lo:g} (got {num:g})")
            return None
        return num

    for key in floors:
        if key not in KNOWN_FLOORS_KEYS:
            issues.append(f"warning: unknown floors key {key!r} (ignored)")
    if "reserve_usd" in floors:
        number("floors.reserve_usd", floors["reserve_usd"], lo=0.0, hi=None)
    bounds: dict[str, float | None] = {}
    for key in ("min_percent", "max_percent", "default_percent"):
        bounds[key] = number(f"floors.{key}", floors[key], lo=0.0, hi=100.0) if key in floors else None
    low, high = bounds["min_percent"], bounds["max_percent"]
    if low is not None and high is not None and low > high:
        issues.append(f"error: floors.min_percent ({low:g}) must not exceed floors.max_percent ({high:g})")
    elif (low is None) != (high is None):
        # One bound set alone crosses the other's DEFAULT: resolve_floor swaps the pair
        # silently, so the table does not say what the operator meant.
        from aiuse.analysis.floors import DEFAULT_MAX_PERCENT, DEFAULT_MIN_PERCENT

        if low is not None and low > DEFAULT_MAX_PERCENT:
            issues.append(
                f"warning: floors.min_percent ({low:g}) exceeds the effective floors.max_percent "
                f"({DEFAULT_MAX_PERCENT:g}, the default): the bounds are swapped and floors run "
                f"{DEFAULT_MAX_PERCENT:g}..{low:g}; set floors.max_percent too"
            )
        elif high is not None and high < DEFAULT_MIN_PERCENT:
            issues.append(
                f"warning: floors.max_percent ({high:g}) is below the effective floors.min_percent "
                f"({DEFAULT_MIN_PERCENT:g}, the default): the bounds are swapped and floors run "
                f"{high:g}..{DEFAULT_MIN_PERCENT:g}; set floors.min_percent too"
            )
    providers = floors.get("providers")
    if providers is not None and not isinstance(providers, dict):
        issues.append("error: floors.providers must be a provider -> table mapping")
    elif isinstance(providers, dict):
        seen: dict[str, str] = {}
        known_providers = (
            set(PROVIDER_VENDORS)
            | set(PROVIDER_TRANSPORTS)
            | set(PROVIDER_ID_ALIASES.values())
            | {canonical_provider(str(p)) for p in DEFAULT_CONFIG.get("plans", {})}
        )
        for provider, entry in providers.items():
            where = f"floors.providers.{provider}"
            canonical = canonical_provider(str(provider))
            if canonical in seen:
                issues.append(
                    f"warning: {where} and floors.providers.{seen[canonical]} are the same provider "
                    f"({canonical}): only the first in the table applies"
                )
            else:
                seen[canonical] = str(provider)
            if canonical not in known_providers:
                issues.append(f"warning: {where}: unknown provider {str(provider)!r} (no effect)")
            if not isinstance(entry, dict):
                issues.append(f"error: {where} must be a table with percent or reserve_usd")
                continue
            for key in entry:
                if key not in KNOWN_FLOORS_PROVIDER_KEYS:
                    issues.append(f"warning: unknown {where} key {key!r} (ignored)")
            if "percent" in entry:
                number(f"{where}.percent", entry["percent"], lo=0.0, hi=100.0)
            if "reserve_usd" in entry:
                number(f"{where}.reserve_usd", entry["reserve_usd"], lo=0.0, hi=None)
            if "percent" in entry and "reserve_usd" in entry:
                issues.append(f"warning: {where} sets both percent and reserve_usd (percent wins)")
            if not entry:
                issues.append(f"warning: {where} sets neither percent nor reserve_usd (no effect)")
            elif "percent" in entry or "reserve_usd" in entry:
                issues.extend(_prepaid_family_hints(where, canonical, floors.get("pool_families")))
    families = floors.get("pool_families")
    if families is not None and not isinstance(families, dict):
        issues.append("error: floors.pool_families must be a pool_family -> table mapping")
    elif isinstance(families, dict):
        known = _known_pool_families()
        seen_families: dict[str, str] = {}
        for family, entry in families.items():
            where = f"floors.pool_families.{family}"
            folded = str(family).strip().casefold()
            if folded in seen_families:
                issues.append(
                    f"warning: {where} and floors.pool_families.{seen_families[folded]} are the same pool family "
                    f"(names match ignoring case): only the first in the table applies"
                )
            else:
                seen_families[folded] = str(family)
            if not isinstance(entry, dict):
                issues.append(f"error: {where} must be a table with percent or reserve_usd")
                continue
            name = str(family).strip().casefold()
            if name == "default":
                issues.append(
                    f"warning: {where} names no real pool family: 'default' is every provider's default pool "
                    "(use [floors.providers.<provider>] for those)"
                )
            elif name not in known and not name.startswith("gemini_"):
                issues.append(f"warning: {where}: no pool reports the family {str(family)!r} (no effect)")
            for key in entry:
                if key not in KNOWN_FLOORS_PROVIDER_KEYS:
                    issues.append(f"warning: unknown {where} key {key!r} (ignored)")
            if "percent" in entry:
                number(f"{where}.percent", entry["percent"], lo=0.0, hi=100.0)
            if "reserve_usd" in entry:
                number(f"{where}.reserve_usd", entry["reserve_usd"], lo=0.0, hi=None)
            if "percent" in entry and "reserve_usd" in entry:
                issues.append(f"warning: {where} sets both percent and reserve_usd (percent wins)")
            if not entry:
                issues.append(f"warning: {where} sets neither percent nor reserve_usd (no effect)")
    return issues


def _prepaid_family_hints(where: str, provider: str, families: Any) -> list[str]:
    """Warn that a provider floor does not reach the provider's prepaid pool: its built-in default still applies."""
    from aiuse.analysis.floors import PREPAID_FAMILY_PROVIDERS

    configured = (
        {str(k).strip().casefold() for k, v in families.items() if isinstance(v, dict) and v}
        if isinstance(families, dict)
        else set()
    )
    return [
        f"warning: {where} does not apply to the prepaid {family} pool: its built-in pool-family default still "
        f"applies (default_percent, floor_basis 'default'); set floors.pool_families.{family} to change it"
        for family, providers in sorted(PREPAID_FAMILY_PROVIDERS.items())
        if provider in providers and family not in configured
    ]


def _known_pool_families() -> frozenset[str]:
    """Pool families the routing entries can carry (Claude model families are open-ended: the common ones)."""
    from aiuse.analysis.selfdescribe import _FAMILY_RULES

    names = {family for rules in _FAMILY_RULES.values() for _needle, family, _hint in rules}
    return frozenset(names | {"gemini_argon", "fable", "opus", "sonnet", "haiku"})


def unknown_top_level_config_warnings(config: Mapping[str, Any]) -> list[str]:
    """Report top-level settings that aiuse ignores."""
    return [
        f"warning: unknown top-level config key {key!r} (ignored)" for key in config if key not in KNOWN_TOP_LEVEL_KEYS
    ]


def routing_policy_errors(config: Mapping[str, Any]) -> list[str]:
    """Invalid spend policies fail closed on routing entry points."""
    from aiuse.analysis.monthly_budgets import amount, budget_selector, counter_path
    from aiuse.analysis.pace import gemini_frontier_name

    issues: list[str] = []
    budgets = config.get("budgets", {})
    operators = config.get("operator_gated")
    providers = set(known_providers(config))
    families = _known_pool_families() | {"default"}

    def valid_selector(key: str) -> bool:
        provider, family = budget_selector(key)
        gemini_model = family.removeprefix("gemini_")
        dynamic_gemini = (
            provider == "antigravity"
            and family.startswith("gemini_")
            and gemini_frontier_name(f"Gemini 4 {gemini_model} weekly") == gemini_model
        )
        dynamic_claude = provider == "claude" and SAFE_MODEL_SCOPE_RE.fullmatch(family) is not None
        return (
            provider in providers
            and family not in {"total", "on_demand"}
            and (family in families or dynamic_gemini or dynamic_claude)
            and (":" not in key or (key.count(":") == 1 and bool(key.split(":")[1].strip())))
            and "/" not in key
        )

    if not isinstance(budgets, Mapping):
        issues.append("error: budgets must be a mapping")
    else:
        selectors = set()
        for key, entry in budgets.items():
            if not isinstance(key, str) or not valid_selector(key):
                issues.append(f"error: budgets.{key} needs a known provider or provider:pool_family")
                continue
            selector = budget_selector(key)
            if selector in selectors:
                issues.append(f"error: budgets.{key} duplicates another pool selector")
            selectors.add(selector)
            if not isinstance(entry, Mapping) or amount(entry.get("monthly_usd")) is None:
                issues.append(f"error: budgets.{key}.monthly_usd must be a non-negative finite number")
            elif entry.keys() - {"monthly_usd", "counter_file"}:
                issues.append(f"error: budgets.{key} accepts only monthly_usd and counter_file")
            elif "counter_file" in entry and counter_path(entry["counter_file"]) is None:
                issues.append(f"error: budgets.{key}.counter_file must be an absolute path")
    if isinstance(operators, Mapping):
        for key, value in operators.items():
            if (
                isinstance(key, str)
                and ":" in key
                and (
                    not valid_selector(key) or not (isinstance(value, bool) or isinstance(value, str) and value.strip())
                )
            ):
                issues.append(f"error: operator_gated.{key} needs a valid pool selector and a reason string or boolean")
    return issues


def validate_config(config: dict[str, Any] | None) -> list[str]:
    """Return human-readable config problems/warnings (empty = clean).

    Does not raise. Used by ``ai doctor``; safe to call after ``load_config``.
    Severity is encoded in the message prefix: ``error:`` vs ``warning:``.
    """
    cfg = config or {}
    issues = unknown_top_level_config_warnings(cfg) + routing_policy_errors(cfg)

    timeouts = cfg.get("timeouts")
    if timeouts is not None and not isinstance(timeouts, dict):
        issues.append("error: timeouts must be a mapping")
    elif isinstance(timeouts, dict):
        for key, value in timeouts.items():
            if key not in KNOWN_TIMEOUT_KEYS:
                issues.append(f"warning: unknown timeouts key {key!r}")
            if value is None:
                continue
            try:
                num = float(value)
            except (TypeError, ValueError):
                issues.append(f"error: timeouts.{key} must be a number (got {value!r})")
                continue
            if num <= 0:
                issues.append(f"error: timeouts.{key} must be positive (got {num:g})")

    collectors = cfg.get("collectors")
    if collectors is not None and not isinstance(collectors, dict):
        issues.append("error: collectors must be a mapping")
    elif isinstance(collectors, dict):
        for name, entry in collectors.items():
            if name not in KNOWN_COLLECTOR_KEYS:
                issues.append(f"warning: unknown collector {name!r} (known: {', '.join(sorted(KNOWN_COLLECTOR_KEYS))})")
            if isinstance(entry, bool):
                continue
            if not isinstance(entry, dict):
                issues.append(f"error: collectors.{name} must be a bool or mapping")
                continue
            for ek in entry:
                if ek not in KNOWN_COLLECTOR_ENTRY_KEYS:
                    issues.append(f"warning: unknown collectors.{name} key {ek!r}")
            provider_timeouts = entry.get("provider_timeouts")
            if provider_timeouts is not None and not isinstance(provider_timeouts, dict):
                issues.append(f"error: collectors.{name}.provider_timeouts must be a provider -> seconds mapping")
            elif isinstance(provider_timeouts, dict):
                for provider, value in provider_timeouts.items():
                    try:
                        ok = float(value) > 0
                    except (TypeError, ValueError):
                        ok = False
                    if not ok:
                        issues.append(
                            f"error: collectors.{name}.provider_timeouts.{provider} must be a positive "
                            f"number of seconds (got {value!r})"
                        )
            if "timeout_backoff" in entry:
                try:
                    ok = float(entry["timeout_backoff"]) >= 0
                except (TypeError, ValueError):
                    ok = False
                if not ok:
                    issues.append(
                        f"error: collectors.{name}.timeout_backoff must be a non-negative number of seconds "
                        f"(got {entry['timeout_backoff']!r})"
                    )
            if "use_cache" in entry and not isinstance(entry["use_cache"], bool):
                issues.append(f"error: collectors.{name}.use_cache must be a boolean (got {entry['use_cache']!r})")
            if "ignore_expired_certificates" in entry and not isinstance(entry["ignore_expired_certificates"], bool):
                issues.append(
                    f"error: collectors.{name}.ignore_expired_certificates must be a boolean (got {entry['ignore_expired_certificates']!r})"
                )
            for gate_key in ("operator_gated", "requires_operator_approval"):
                if gate_key in entry and not isinstance(entry[gate_key], bool):
                    issues.append(f"error: collectors.{name}.{gate_key} must be a boolean (got {entry[gate_key]!r})")
            for age_key in ("max_cache_age_seconds", "max_cache_age"):
                if age_key in entry:
                    try:
                        ok = float(entry[age_key]) >= 0
                    except (TypeError, ValueError):
                        ok = False
                    if not ok:
                        issues.append(
                            f"error: collectors.{name}.{age_key} must be a non-negative number of seconds "
                            f"(got {entry[age_key]!r})"
                        )
            if "cache_path" in entry and entry["cache_path"] is not None and not isinstance(entry["cache_path"], str):
                issues.append(
                    f"error: collectors.{name}.cache_path must be a string path (got {entry['cache_path']!r})"
                )
            all_accounts = entry.get("all_accounts")
            if all_accounts is not None and not (
                isinstance(all_accounts, str)
                or (isinstance(all_accounts, list) and all(isinstance(item, str) for item in all_accounts))
            ):
                issues.append(
                    f"error: collectors.{name}.all_accounts must be a list of provider ids or a "
                    f"comma-separated string (got {all_accounts!r})"
                )
            accounts = entry.get("accounts")
            if accounts is not None:
                if not isinstance(accounts, list):
                    issues.append(f"error: collectors.{name}.accounts must be an array of tables")
                else:
                    for index, account in enumerate(accounts):
                        if not isinstance(account, dict) or not str(account.get("label") or "").strip():
                            issues.append(f"error: collectors.{name}.accounts[{index}] needs a non-empty label")

    query_min_interval = cfg.get("query_min_interval")
    if query_min_interval is not None and not isinstance(query_min_interval, dict):
        issues.append("error: query_min_interval must be a provider -> seconds mapping")
    elif isinstance(query_min_interval, dict):
        for provider, value in query_min_interval.items():
            if isinstance(value, bool):
                issues.append(f"error: query_min_interval.{provider} must be a number of seconds, not {value!r}")
                continue
            try:
                seconds = float(value)
            except OverflowError:  # an int of 309+ digits does not fit a float
                issues.append(
                    f"error: query_min_interval.{provider} is too large a number of seconds "
                    f"(at most {MAX_QUERY_MIN_INTERVAL:g}, 7 days)"
                )
                continue
            except (TypeError, ValueError):
                issues.append(f"error: query_min_interval.{provider} must be a number of seconds (got {value!r})")
                continue
            if not math.isfinite(seconds):
                issues.append(
                    f"error: query_min_interval.{provider} must be a finite number of seconds (got {value!r}); "
                    "0 disables the gate"
                )
            elif seconds < 0:
                issues.append(f"error: query_min_interval.{provider} must not be negative (got {seconds:g})")
            elif seconds > MAX_QUERY_MIN_INTERVAL:
                issues.append(
                    f"error: query_min_interval.{provider} must be at most {MAX_QUERY_MIN_INTERVAL:g} seconds "
                    f"(7 days; got {seconds:g})"
                )

    issues.extend(_validate_floors(cfg.get("floors")))

    aliases = cfg.get("account_aliases")
    if aliases is not None and not isinstance(aliases, dict):
        issues.append("error: account_aliases must be a provider -> source -> account mapping")
    elif isinstance(aliases, dict):
        for provider, sources in aliases.items():
            if not isinstance(sources, dict):
                issues.append(f"error: account_aliases.{provider} must be a mapping")
                continue
            for source, accounts in sources.items():
                if not isinstance(accounts, dict):
                    issues.append(f"error: account_aliases.{provider}.{source} must be a mapping")
                    continue
                for local, canonical in accounts.items():
                    if not str(local).strip() or not isinstance(canonical, str) or not canonical.strip():
                        issues.append(
                            f"error: account_aliases.{provider}.{source} entries need non-empty account names"
                        )

    analysis = cfg.get("analysis")
    if analysis is not None and not isinstance(analysis, dict):
        issues.append("error: analysis must be a mapping")
    elif isinstance(analysis, dict):
        for key in analysis:
            if key not in KNOWN_ANALYSIS_KEYS:
                issues.append(f"warning: unknown analysis key {key!r}")
        mode = analysis.get("scoring_mode")
        if mode is not None and str(mode) not in KNOWN_SCORING_MODES:
            issues.append(
                f"warning: analysis.scoring_mode {mode!r} is not one of {', '.join(sorted(KNOWN_SCORING_MODES))}"
            )
        by_provider = analysis.get("fresh_threshold_seconds_by_provider")
        if by_provider is not None and not isinstance(by_provider, dict):
            issues.append("error: analysis.fresh_threshold_seconds_by_provider must be a provider -> seconds mapping")
        elif isinstance(by_provider, dict):
            for provider, value in by_provider.items():
                try:
                    seconds = float(value)
                except (TypeError, ValueError):
                    issues.append(
                        f"error: analysis.fresh_threshold_seconds_by_provider.{provider} must be a number of "
                        f"seconds (got {value!r})"
                    )
                    continue
                if seconds < 0:
                    issues.append(
                        f"error: analysis.fresh_threshold_seconds_by_provider.{provider} must not be negative "
                        f"(got {seconds:g})"
                    )
        pace = analysis.get("pace")
        if pace is not None and not isinstance(pace, dict):
            issues.append("error: analysis.pace must be a mapping")
        elif isinstance(pace, dict):
            for key in pace:
                if key not in KNOWN_PACE_KEYS:
                    issues.append(f"warning: unknown analysis.pace key {key!r}")
        overrides = analysis.get("provider_overrides")
        if overrides is not None and not isinstance(overrides, dict):
            issues.append("error: analysis.provider_overrides must be a mapping")
        elif isinstance(overrides, dict):
            for name in overrides:
                canon = _DEAD_PLAN_KEYS.get(str(name).lower().replace(" ", "-"))
                if canon:
                    issues.append(
                        f"warning: analysis.provider_overrides key {name!r} is dead — "
                        f"use {canon!r} (see provider_config_key aliases)"
                    )
        lapsed = analysis.get("lapsed_accounts")
        if lapsed is not None and not isinstance(lapsed, dict):
            issues.append("error: analysis.lapsed_accounts must be a 'provider/account' -> reason mapping")
        elif isinstance(lapsed, dict):
            for key, value in lapsed.items():
                if not str(key).strip() or "/" not in str(key) or not str(key).split("/", 1)[1].strip():
                    issues.append(f"error: analysis.lapsed_accounts key {key!r} needs a 'provider/account' shape")
                if not (value is True or (isinstance(value, str) and value.strip())):
                    issues.append(f"error: analysis.lapsed_accounts.{key} needs a reason string or true")
        excluded_pools = analysis.get("excluded_pools")
        if excluded_pools is not None and not isinstance(excluded_pools, dict):
            issues.append("error: analysis.excluded_pools must be a 'provider[/pool_family]' -> reason mapping")
        elif isinstance(excluded_pools, dict):
            for key, value in excluded_pools.items():
                if not str(key).split("/", 1)[0].strip():
                    issues.append(f"error: analysis.excluded_pools key {key!r} needs a provider")
                if not (value is True or (isinstance(value, str) and value.strip())):
                    issues.append(f"error: analysis.excluded_pools.{key} needs a reason string or true")

    hidden_pools = cfg.get("hidden_pools")
    if hidden_pools is not None and not isinstance(hidden_pools, dict):
        issues.append("error: hidden_pools must be a 'provider[/pool_family]' -> reason mapping")
    elif isinstance(hidden_pools, dict):
        for key, value in hidden_pools.items():
            if not str(key).split("/", 1)[0].strip():
                issues.append(f"error: hidden_pools key {key!r} needs a provider")
            if not (value is True or (isinstance(value, str) and value.strip())):
                issues.append(f"error: hidden_pools.{key} needs a reason string or true")

    seats = cfg.get("seats")
    if seats is not None and not isinstance(seats, dict):
        issues.append("error: seats must be a 'name' -> route mapping")
    elif isinstance(seats, dict):
        from aiuse.seat_pool import resolve_route

        for key, value in seats.items():
            if isinstance(value, dict):
                for ek in value:
                    if ek != "route":
                        issues.append(f"warning: unknown seats.{key} key {ek!r}")
                route = value.get("route")
            else:
                route = value
            if not (isinstance(route, str) and route.strip()):
                issues.append(f"error: seats.{key} needs a route string (e.g. 'claude/claude-opus-5-5')")
            else:
                res = resolve_route(route)
                if not res.resolved:
                    issues.append(f"error: seats.{key} route {route!r} cannot be resolved ({res.reason})")

    disabled_services = cfg.get("disabled_services")
    if disabled_services is not None and not isinstance(disabled_services, dict):
        issues.append("error: disabled_services must be a 'provider' -> reason mapping")
    elif isinstance(disabled_services, dict):
        disabled_providers: set[str] = set()
        for key, value in disabled_services.items():
            if not str(key).split("/", 1)[0].strip():
                issues.append(f"error: disabled_services key {key!r} needs a provider")
            if not (value is True or (isinstance(value, str) and value.strip())):
                issues.append(f"error: disabled_services.{key} needs a reason string or true")
            canon = canonical_provider(str(key).split("/", 1)[0].strip())
            if canon:
                disabled_providers.add(canon)
        # Two-layer drift check: an explicit enabled override on a provider-only
        # collector of an overall-disabled provider silently does nothing (the
        # runner skips the collector regardless), which is exactly the confusion
        # that motivated [disabled_services]. Only flag overrides that differ
        # from the built-in default, so the quiet default state stays quiet.
        if disabled_providers and isinstance(collectors, dict):
            for name, provider in sorted(SINGLE_PROVIDER_COLLECTORS.items()):
                if provider not in disabled_providers:
                    continue
                default_entry = DEFAULT_CONFIG.get("collectors", {}).get(name)
                default_enabled = bool(default_entry.get("enabled", True)) if isinstance(default_entry, dict) else True
                entry = collectors.get(name)
                current = bool(entry.get("enabled", True)) if isinstance(entry, dict) else bool(entry)
                if current != default_enabled:
                    issues.append(
                        f"warning: collectors.{name} enabled override has no effect — "
                        f"provider {provider} is disabled overall via [disabled_services]"
                    )

    operator_gated = cfg.get("operator_gated")
    if operator_gated is not None and not isinstance(operator_gated, dict):
        issues.append("error: operator_gated must be a provider -> reason or bool mapping")
    elif isinstance(operator_gated, dict):
        for key, value in operator_gated.items():
            if not str(key).split("/", 1)[0].strip():
                issues.append(f"error: operator_gated key {key!r} needs a provider")
            if not (isinstance(value, bool) or (isinstance(value, str) and value.strip())):
                issues.append(f"error: operator_gated.{key} needs a reason string or boolean")

    plans = cfg.get("plans")
    if plans is not None and not isinstance(plans, dict):
        issues.append("error: plans must be a mapping")
    elif isinstance(plans, dict):
        for name in plans:
            canon = _DEAD_PLAN_KEYS.get(str(name).lower().replace(" ", "-"))
            if canon:
                issues.append(
                    f"warning: plans key {name!r} is dead — use {canon!r} (collector id aliases to that config key)"
                )
            meta = plans[name]
            if not isinstance(meta, dict):
                continue
            if "monthly_price" in meta and not _is_price(meta["monthly_price"]):
                issues.append(
                    f"warning: plans.{name}.monthly_price must be a non-negative number (got {meta['monthly_price']!r})"
                )
            for limit_key in ("monthly_spend_limit", "spend_limit"):
                if limit_key in meta and not _is_price(meta[limit_key]):
                    issues.append(
                        f"warning: plans.{name}.{limit_key} must be a non-negative number (got {meta[limit_key]!r})"
                    )
            for gate_key in ("operator_gated", "requires_operator_approval"):
                if gate_key in meta and not isinstance(meta[gate_key], bool):
                    issues.append(f"error: plans.{name}.{gate_key} must be a boolean (got {meta[gate_key]!r})")
            _, _, bounds_ok = _plan_entry_bounds(meta)
            if not bounds_ok:
                issues.append(
                    f"warning: plans.{name} has invalid starts_at/ends_at bounds (must be ISO dates with starts_at < ends_at)"
                )
            if "phases" in meta:
                phases = meta["phases"]
                if not isinstance(phases, list):
                    issues.append(f"warning: plans.{name}.phases must be a list of tables")
                else:
                    for idx, phase in enumerate(phases):
                        if not isinstance(phase, dict):
                            issues.append(f"warning: plans.{name}.phases[{idx}] must be a table")
                            continue
                        if "monthly_price" in phase and not _is_price(phase["monthly_price"]):
                            issues.append(
                                f"warning: plans.{name}.phases[{idx}].monthly_price must be a non-negative number "
                                f"(got {phase['monthly_price']!r})"
                            )
                        _, _, p_ok = _plan_entry_bounds(phase)
                        if not p_ok:
                            issues.append(f"warning: plans.{name}.phases[{idx}] has invalid starts_at/ends_at bounds")
            for sub_key, sub in meta.items():
                # Dict-valued keys other than value_multiplier are per-account
                # sub-tables: [plans.<provider>."<account>"] monthly_price = N.
                if sub_key == "value_multiplier" or not isinstance(sub, dict):
                    continue
                allowed_sub_fields = (
                    "monthly_price",
                    "monthly_spend_limit",
                    "spend_limit",
                    "starts_at",
                    "ends_at",
                    "start_date",
                    "end_date",
                    "phases",
                )
                for field in sub:
                    if field not in allowed_sub_fields:
                        issues.append(
                            f"warning: unknown plans.{name}.{sub_key!r} key {field!r} "
                            "(per-account plan sub-tables take monthly_price, monthly_spend_limit, starts_at/ends_at, or phases)"
                        )
                for field in ("monthly_price", "monthly_spend_limit", "spend_limit"):
                    if field in sub and not _is_price(sub[field]):
                        issues.append(
                            f"warning: plans.{name}.{sub_key!r}.{field} must be a non-negative number "
                            f"(got {sub[field]!r})"
                        )
                _, _, sub_bounds_ok = _plan_entry_bounds(sub)
                if not sub_bounds_ok:
                    issues.append(f"warning: plans.{name}.{sub_key!r} has invalid starts_at/ends_at bounds")
                if "phases" in sub:
                    sub_phases = sub["phases"]
                    if not isinstance(sub_phases, list):
                        issues.append(f"warning: plans.{name}.{sub_key!r}.phases must be a list of tables")
                    else:
                        for idx, phase in enumerate(sub_phases):
                            if not isinstance(phase, dict):
                                issues.append(f"warning: plans.{name}.{sub_key!r}.phases[{idx}] must be a table")
                                continue
                            if "monthly_price" in phase and not _is_price(phase["monthly_price"]):
                                issues.append(
                                    f"warning: plans.{name}.{sub_key!r}.phases[{idx}].monthly_price must be a "
                                    f"non-negative number (got {phase['monthly_price']!r})"
                                )
                            _, _, p_ok = _plan_entry_bounds(phase)
                            if not p_ok:
                                issues.append(
                                    f"warning: plans.{name}.{sub_key!r}.phases[{idx}] has invalid starts_at/ends_at bounds"
                                )

    sampling = cfg.get("sampling")
    if sampling is not None and not isinstance(sampling, dict):
        issues.append("error: sampling must be a mapping")
    elif isinstance(sampling, dict):
        for key, value in sampling.items():
            if key not in KNOWN_SAMPLING_KEYS:
                issues.append(f"warning: unknown sampling key {key!r}")
                continue
            if key == "provider_intervals":
                if not isinstance(value, dict):
                    issues.append("error: sampling.provider_intervals must be a mapping")
                    continue
                for prov, raw_interval in value.items():
                    try:
                        pnum = float(raw_interval)
                    except (TypeError, ValueError):
                        issues.append(
                            f"error: sampling.provider_intervals.{prov} must be a number (got {raw_interval!r})"
                        )
                        continue
                    if pnum <= 0:
                        issues.append(f"error: sampling.provider_intervals.{prov} must be positive (got {pnum:g})")
                continue
            try:
                num = float(value)
            except (TypeError, ValueError):
                issues.append(f"error: sampling.{key} must be a number (got {value!r})")
                continue
            if key == "empty_probe_backoff_factor":
                if num < 1.0:
                    issues.append(f"error: sampling.{key} must be >= 1.0 (got {num:g})")
            elif num <= 0:
                issues.append(f"error: sampling.{key} must be positive (got {num:g})")

    attribution = cfg.get("attribution")
    if attribution is not None and not isinstance(attribution, dict):
        issues.append("error: attribution must be a mapping")
    elif isinstance(attribution, dict):
        for key in attribution:
            if key not in KNOWN_ATTRIBUTION_KEYS:
                issues.append(f"warning: unknown attribution key {key!r}")
        if not isinstance(attribution.get("provider_map", {}), dict):
            issues.append("error: attribution.provider_map must be a mapping")
        litellm = attribution.get("litellm")
        if litellm is not None and not isinstance(litellm, dict):
            issues.append("error: attribution.litellm must be a mapping")
        elif isinstance(litellm, dict):
            for key in litellm:
                if key not in KNOWN_ATTRIBUTION_LITELLM_KEYS:
                    issues.append(f"warning: unknown attribution.litellm key {key!r}")

    usage_sources = cfg.get("usage_sources")
    if usage_sources is not None and not isinstance(usage_sources, dict):
        issues.append("error: usage_sources must be a provider -> source mapping")
    elif isinstance(usage_sources, dict):
        allowed = KNOWN_COLLECTOR_KEYS | {"blend"}
        for key, value in usage_sources.items():
            if not str(key).strip():
                issues.append("error: usage_sources needs a provider id")
            if not isinstance(value, str) or not value.strip():
                issues.append(f"error: usage_sources.{key} must be 'blend' or a collector id")
            elif value.strip() not in allowed:
                issues.append(
                    f"error: usage_sources.{key}={value!r} is not a collector (known: {', '.join(sorted(allowed))})"
                )

    macos = cfg.get("macos")
    if macos is not None and not isinstance(macos, dict):
        issues.append("error: macos must be a mapping")
    elif isinstance(macos, dict):
        for key in macos:
            if key not in KNOWN_MACOS_KEYS:
                issues.append(f"warning: unknown macos key {key!r}")
        identity = macos.get("codesign_identity")
        if identity is not None and not str(identity).strip():
            issues.append("error: macos.codesign_identity must be a non-empty string when set")

    return issues


def load_config(path: str | Path | None = None) -> dict[str, Any]:
    cfg = _deep_copy(DEFAULT_CONFIG)
    if path:
        candidate = Path(path).expanduser()
        if not candidate.is_file():
            raise SystemExit(f"Config file not found: {candidate}")
        data = _canonicalize_collector_names(_read_file(candidate))
        return _deep_merge(cfg, data) if isinstance(data, dict) else cfg

    toml_path = default_config_path()
    legacy_path = legacy_services_config_path()
    if toml_path.is_file() and legacy_path.is_file():
        raise SystemExit(
            f"Both user config files exist: {toml_path} and {legacy_path}. "
            "Move the settings from services.yaml into config.toml, then remove services.yaml."
        )
    candidate = toml_path if toml_path.is_file() else legacy_path
    if candidate.is_file():
        data = _canonicalize_collector_names(_read_file(candidate))
        if isinstance(data, dict):
            cfg = _deep_merge(cfg, data)
    return cfg


def default_config_dir() -> Path:
    """User config directory: ``$XDG_CONFIG_HOME/aiuse`` or ``~/.config/aiuse``."""
    return _xdg_config_home() / "aiuse"


def default_config_path() -> Path:
    """Return the canonical XDG user configuration path for config.toml."""
    return default_config_dir() / "config.toml"


def default_toml_config_path() -> Path:
    """Compatibility alias for the canonical TOML configuration path."""
    return default_config_path()


def legacy_services_config_path() -> Path:
    """Return the retired default YAML path, used only for migration detection."""
    return default_config_dir() / "services.yaml"


def _xdg_config_home() -> Path:
    """XDG config home: prefer absolute ``$XDG_CONFIG_HOME``, else ``~/.config``."""
    configured = os.environ.get("XDG_CONFIG_HOME", "").strip()
    if configured:
        candidate = Path(configured).expanduser()
        # XDG requires these environment-variable paths to be absolute.
        if candidate.is_absolute():
            return candidate
    return Path.home() / ".config"


def ensure_config_dir() -> Path:
    """Create ``~/.config`` (or XDG home) and ``…/aiuse`` if missing; return it.

    Raises ``OSError`` if a component exists but is not a directory.
    """
    xdg = _xdg_config_home()
    app_dir = xdg / "aiuse"
    for path in (xdg, app_dir):
        if path.exists():
            if not path.is_dir():
                raise OSError(f"config path exists but is not a directory: {path}")
            continue
        path.mkdir(mode=0o755)
    return app_dir


def generate_user_config() -> dict[str, list[str]]:
    """Write default config files under the standard config directory.

    Creates parent directories as needed. Never overwrites an existing file —
    conflicts are listed in the return value under ``skipped``.

    Returns a dict with keys ``created``, ``skipped``, ``errors`` (path strings).
    """
    created: list[str] = []
    skipped: list[str] = []
    errors: list[str] = []

    try:
        ensure_config_dir()
    except OSError as exc:
        return {"created": [], "skipped": [], "errors": [str(exc)]}

    legacy_path = legacy_services_config_path()
    if legacy_path.exists():
        return {
            "created": [],
            "skipped": [],
            "errors": [
                f"legacy config exists: {legacy_path}; migrate it into {default_config_path()} and remove it first"
            ],
        }

    targets: list[tuple[Path, str]] = [(default_config_path(), _default_toml_text())]
    for path, content in targets:
        try:
            if path.exists():
                skipped.append(str(path))
                continue
            path.write_text(content, encoding="utf-8")
            # Restrictive perms for user config (plans are not secrets, but habit).
            try:
                path.chmod(0o600)
            except OSError:
                pass
            created.append(str(path))
        except OSError as exc:
            errors.append(f"{path}: {exc}")

    return {"created": created, "skipped": skipped, "errors": errors}


def _toml_bool(value: bool) -> str:
    return "true" if value else "false"


def _toml_string(value: str) -> str:
    if any(ch in value for ch in ('"', "\n", "\\")):
        escaped = value.replace("\\", "\\\\").replace('"', '\\"')
        return f'"{escaped}"'
    return f'"{value}"'


def _toml_inline_table(mapping: dict[str, Any]) -> str:
    parts: list[str] = []
    for key, value in mapping.items():
        if isinstance(value, bool):
            parts.append(f"{key} = {_toml_bool(value)}")
        elif isinstance(value, (int, float)) and not isinstance(value, bool):
            parts.append(f"{key} = {value:g}" if isinstance(value, float) else f"{key} = {value}")
        elif isinstance(value, str):
            parts.append(f"{key} = {_toml_string(value)}")
        elif value is None:
            continue
        else:
            parts.append(f"{key} = {json.dumps(value)}")
    return "{ " + ", ".join(parts) + " }"


def _toml_collector_section(name: str, entry: dict[str, Any]) -> str:
    lines = [f"[collectors.{name}]"]
    skip = {"cache_path"}
    for key in sorted(entry):
        if key in skip:
            continue
        value = entry[key]
        if value is None:
            continue
        if key == "enabled" and isinstance(value, bool):
            lines.append(f"enabled = {_toml_bool(value)}")
        elif key == "providers" and isinstance(value, str):
            lines.append(f"providers = {_toml_string(value)}")
        elif key == "provider_timeouts" and isinstance(value, dict):
            lines.append(f"provider_timeouts = {_toml_inline_table(value)}")
        elif key == "use_cache" and isinstance(value, bool):
            lines.append(f"use_cache = {_toml_bool(value)}")
        elif key == "max_cache_age_seconds" and isinstance(value, (int, float)):
            lines.append(f"max_cache_age_seconds = {float(value):g}")
        elif key == "force_refresh" and isinstance(value, bool):
            lines.append(f"force_refresh = {_toml_bool(value)}")
        elif key == "try_launch_app" and isinstance(value, bool):
            lines.append(f"try_launch_app = {_toml_bool(value)}")
        elif key == "base_url" and isinstance(value, str):
            lines.append(f"base_url = {_toml_string(value)}")
        elif key == "health_path" and isinstance(value, str):
            lines.append(f"health_path = {_toml_string(value)}")
        elif key == "max_age_hours" and isinstance(value, (int, float)):
            lines.append(f"max_age_hours = {int(value)}")
        elif key == "ignore_expired_certificates" and isinstance(value, bool):
            lines.append(f"ignore_expired_certificates = {_toml_bool(value)}")
    lines.extend(_COLLECTOR_SECTION_EXAMPLES.get(name, ()))
    return "\n".join(lines)


# Commented examples appended to a generated collector section.
_COLLECTOR_SECTION_EXAMPLES: dict[str, tuple[str, ...]] = {
    "codexbar": (
        "# Query these providers with `--all-accounts`: one row per CodexBar token",
        "# account (they skip the widget-snapshot cache, which holds one account).",
        '# all_accounts = ["clinepass"]',
    ),
    "clinepass": (
        "# Several ClinePass accounts, one labelled row each. Per account: `env`",
        "# first, then `secretspec get <secret>`, then `sudo-secretspec get <secret>`.",
        "# Without accounts: AIUSE_CLINE_API_KEY, else sudo-secretspec CLINE_API_KEY.",
        "# [[collectors.clinepass.accounts]]",
        '# label = "work"',
        '# env = "CLINEPASS_API_KEY_WORK"',
        '# secret = "CLINE_API_KEY"',
        "# [[collectors.clinepass.accounts]]",
        '# label = "personal"',
        '# secret = "CLINE_API_KEY_PERSONAL"',
    ),
}


def _generated_collector_defaults() -> dict[str, dict[str, Any]]:
    """Collector entries written by ``--generate-config`` (every known name)."""
    raw = DEFAULT_CONFIG.get("collectors")
    defaults: dict[str, dict[str, Any]] = dict(raw) if isinstance(raw, dict) else {}
    for name in KNOWN_COLLECTOR_KEYS:
        defaults.setdefault(name, {"enabled": True})
    # Documented opt-out in config.example.toml; runtime default is still enabled.
    defaults["grok_billing"] = {"enabled": False}
    return defaults


def _default_toml_text() -> str:
    """Starter TOML config; omitted settings retain their built-in defaults."""
    collector_sections: list[str] = []
    for name in sorted(_generated_collector_defaults()):
        entry = _generated_collector_defaults()[name]
        collector_sections.append(_toml_collector_section(name, entry))
    lines = [
        "# User configuration for the `aiuse` CLI (generated by `aiuse --generate-config`).",
        f"# Location: {default_config_path()}",
        "#",
        "# This is the only default user config file. Omitted settings use built-in defaults.",
        "",
        "[timeouts]",
        "# Wall-clock seconds for every external data source",
        "# (cswap, codexbar, caut, caam, openusage_ai, openusage_sh, tokscale).",
        "# Tools either return quickly or hang — long budgets only delay failure.",
        f"default = {DEFAULT_SUBPROCESS_TIMEOUT:g}",
        "",
        "# Optional per-tool overrides (omit to use the built-in for that tool):",
        "# cswap = 90",
        "# codexbar = 45",
        "# codexbar_discovery = 45   # `codexbar config providers` (local, usually ms)",
        "# caut = 45",
        "# caam = 90",
        "# openusage_ai = 45",
        "# openusage_sh = 90",
        "# tokscale = 45",
        "# hermes = 45",
        "# grok_billing = 15",
        "# openrouter = 45",
        "# deepseek = 45",
        "# rfab = 15",
        "# clinepass = 45",
        "",
        "# CLI `--timeout` / `-t` overrides every tool for that run.",
        "# Install tools: packaging/install-deps.sh",
        "",
        "# Per-collector switches. Set enabled = false to skip a source.",
    ]
    lines.extend(collector_sections)
    lines.extend(
        [
            "",
            "# Optional macOS codesign identity for `aiuse trust sign-caut`",
            "# (Keychain Always Allow for cargo-installed caut). See",
            "# docs/macos-keychain-trust.md",
            "# [macos]",
            '# codesign_identity = "aiuse-local-codesign"',
            "",
        ]
    )
    return "\n".join(lines) + "\n"


def _read_file(path: Path) -> Any:
    text = path.read_text(encoding="utf-8")
    suffix = path.suffix.lower()
    if suffix in {".yaml", ".yml"}:
        try:
            import yaml
        except ImportError as exc:
            raise SystemExit(
                "PyYAML is required for YAML config. Install with: pip install pyyaml  (or use JSON config)"
            ) from exc
        return yaml.safe_load(text)
    if suffix == ".toml":
        if sys.version_info >= (3, 11):
            import tomllib
        else:  # pragma: no cover — project requires 3.11+
            import tomli as tomllib  # type: ignore[no-redef]
        return tomllib.loads(text)
    return json.loads(text)


def _deep_copy(obj: Any) -> Any:
    if isinstance(obj, dict):
        return {k: _deep_copy(v) for k, v in obj.items()}
    if isinstance(obj, list):
        return [_deep_copy(v) for v in obj]
    return obj


def _canonicalize_collector_names(data: Any) -> Any:
    """Map ambiguous or legacy collector names to canonical keys."""
    if not isinstance(data, dict):
        return data
    data = _deep_copy(data)
    collectors = data.get("collectors")
    if isinstance(collectors, dict):
        if "openusage" in collectors:
            collectors.setdefault("openusage_ai", collectors.pop("openusage"))
        for alias in ("sipb-llms", "sipb_llms", "mit-sipb-llms", "mit_sipb_llms"):
            if alias in collectors:
                collectors.setdefault("sipb", collectors.pop(alias))
    timeouts = data.get("timeouts")
    if isinstance(timeouts, dict):
        if "openusage" in timeouts:
            timeouts.setdefault("openusage_ai", timeouts.pop("openusage"))
        for alias in ("sipb-llms", "sipb_llms", "mit-sipb-llms", "mit_sipb_llms"):
            if alias in timeouts:
                timeouts.setdefault("sipb", timeouts.pop(alias))
    return data


def _deep_merge(base: dict[str, Any], override: dict[str, Any]) -> dict[str, Any]:
    out = _deep_copy(base)
    for key, value in override.items():
        if key in out and isinstance(out[key], dict) and isinstance(value, dict):
            out[key] = _deep_merge(out[key], value)
        else:
            out[key] = _deep_copy(value)
    return out
