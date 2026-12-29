"""Normalized data models for live provider quotas."""

from __future__ import annotations

import math
import re
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from enum import Enum
from typing import Any


@dataclass
class RoutingContext:
    """External routing context supplied by Hermes or another orchestrator."""

    primary_model: str
    primary_provider: str
    fallback_model: str | None = None
    fallback_provider: str | None = None

    def __post_init__(self):
        self.primary_provider = normalize_provider(self.primary_provider)
        if self.fallback_provider:
            self.fallback_provider = normalize_provider(self.fallback_provider)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def normalize_provider(provider: str) -> str:
    """Normalize external provider IDs (like 'openai-codex') to internal canonical keys."""
    return canonical_provider(provider)


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


# Marker inside the account note a collector writes when a throttled query
# reused the previous payload instead of asking again. `enrich_account` quotes
# that note as the `stale_reason` when the reused reading has gone stale.
REUSED_QUERY_NOTE_MARKER = "reused CodexBar's result from"


def coerce_float(value: Any) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    if not math.isfinite(number):
        return None
    if number == 0.0:
        return 0.0
    return number


def coerce_int(value: Any) -> int | None:
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    number = coerce_float(value)
    return int(number) if number is not None else None


# A Claude model name taken from upstream text (a paseo window id) is echoed into
# hints and terminal output only when it is a plain name (adversary F3, 2026-11-10).
SAFE_MODEL_SCOPE_RE = re.compile(r"[a-z0-9][a-z0-9._-]{0,31}")


# Shown for a model cap whose name is not plain: the cap stays reported (a dropped
# cap would bring back the silent vendor 429); its family is `unknown_model`.
GENERIC_MODEL_SCOPE = "Unknown model"


def safe_model_scope(name: str) -> str:
    """`name` if it is a plain model name, else the generic one (N1/N2, issue 52)."""
    family = name.casefold().replace(" ", "_")
    # ASCII only (casefold maps U+212A to "k"); `default`/`on_demand` are reserved pool families.
    if name.isascii() and SAFE_MODEL_SCOPE_RE.fullmatch(family) and family not in ("default", "on_demand"):
        return name
    return GENERIC_MODEL_SCOPE


def claude_model_scope(label: str | None) -> str | None:
    """Model-specific Claude caps, not additional or account-wide allotments."""
    text = (label or "").strip()
    if not text.casefold().startswith("claude "):
        return None
    if "weekly — " in text:
        model = text.split("weekly — ", 1)[1].strip()
        model = model.removeprefix("Claude ")
        return safe_model_scope(model) if model else None
    for model in ("Fable", "Sonnet", "Opus"):
        if re.search(rf"\b{model}\b", text, re.IGNORECASE):
            return model
    return None


# The one wording of the operator gate on a pool (omp's cloud-session credits):
# matrix, --json (``ai_notice``), --available, --for-chat and alerts all use it.
# aiuse only reports it; enforcement belongs to the current delegation policy.
OPERATOR_APPROVAL_NOTICE = "AI: Do not use without asking operator"


# Window-duration boundaries (minutes) shared by every collector that buckets a
# raw `windowMinutes` value into a human quota kind, and by the analysis layer
# that decides whether a window is a short rate-limit (not "monthly waste").
WINDOW_5H_MAX_MINUTES = 360
# Daily included caps (Devin = 1440) are not a 5h window for analysis, but
# they occupy the table's short (5H) clock. See infer_window_clock.
WINDOW_DAILY_MAX_MINUTES = 1440
WINDOW_WEEKLY_MAX_MINUTES = 10080
WINDOW_MONTHLY_MAX_MINUTES = 44640


def classify_window_minutes(minutes: int | None) -> str | None:
    """Bucket a window's duration in minutes into '5h' | 'weekly' | 'monthly' | None."""
    if minutes is None:
        return None
    if minutes <= WINDOW_5H_MAX_MINUTES:
        return "5h"
    if minutes <= WINDOW_WEEKLY_MAX_MINUTES:
        return "weekly"
    if minutes <= WINDOW_MONTHLY_MAX_MINUTES:
        return "monthly"
    return None


PROVIDER_DISPLAY_NAMES: dict[str, str] = {
    # Keyed by *canonical* provider id (see canonical_provider) — never by a
    # config key, or the same vendor prints under two names in one report.
    #
    # Names are the CLI handle you actually type, lowercase, so a display name
    # doubles as the thing you'd grep for: `grep -i agy` finds the Antigravity
    # row because the name *is* "agy". This replaced marketing-length names
    # ("Google AI / Antigravity (agy)" was 29 columns) that crowded the usage
    # table off the right edge of the terminal.
    #
    # Deliberate exception: the OpenCode Zen wallet abbreviates to `oc-zen`, not
    # its CLI name, to stay narrow. `grep -i opencode` finds the Go row (display
    # name `opencode`) but not Zen: grep `oc-` for that one.
    "antigravity": "antigravity",
    "claude": "claude",
    "codex": "openai",
    "copilot": "copilot",
    "cursor": "cursor",
    "deepseek": "deepseek",
    "grok": "grok",
    "clinepass": "clinepass",
    "zai": "zai",
    "bedrock": "bedrock",
    "devin": "devin",
    "opencode-go": "opencode-go",
    "opencode-zen": "opencode-zen",
    "omp": "claude-api",
    "pi": "openai-api",
    "openrouter": "openrouter",
    "rfab": "rfab",
    "muse": "muse",
    "qwencloud": "qwen",
    "alibaba": "alibaba",
    "sipb": "mit-sipb-llms",
    "typesafe": "jev/typesafe",
    "googledeveloper": "Googledeveloper",
}

# Any provider spelling that may reach us — vendor ids from collectors, external
# orchestrator ids, and the config keys below — mapped to the one canonical
# provider id used for identity, matching and display.
#
# Note the direction: this table collapses *toward* the collector id, while
# PROVIDER_CONFIG_ALIASES maps the other way, toward the `[plans]` /
# `[provider_overrides]` config key. Config keys are included here (gemini,
# opencode) so a round trip through provider_config_key — or an old snapshot
# written before this normalization existed — still lands on one identity.
PROVIDER_ID_ALIASES: dict[str, str] = {
    "chatgpt": "codex",
    "openai-codex": "codex",
    "openai": "pi",  # CodexBar's API costs, not its codex/OAuth subscription
    "openai-api": "pi",
    "claudeplatform": "omp",  # CodexBar Claude Console subscription API credits
    "claude-platform": "omp",
    "anthropic-api": "omp",
    "claude-api": "omp",
    "agy": "antigravity",
    "github-copilot": "copilot",
    "grok-build": "grok",
    "grok-bot": "grok",
    "grok_bot": "grok",
    "supergrok": "grok",
    "opencodego": "opencode-go",
    "opencode": "opencode-go",
    "oc-go": "opencode-go",  # the display name before it became `opencode`
    "oc-zen": "opencode-zen",
    "cline": "clinepass",
    "codewhale": "deepseek",  # CodeWhale, formerly DeepSeek-TUI: the TUI that spends DeepSeek's balance
    "codew": "deepseek",
    "gemini": "antigravity",
    "meta": "muse",
    "muse-spark": "muse",
    "muse-code": "muse",
    "metamuse": "muse",
    "qwen-cloud": "qwencloud",
    "qwen": "qwencloud",
    "alibaba-coding-plan": "alibaba",
    "alibaba-token-plan": "alibaba",
    # CodexBar's own ids for the same Alibaba Cloud account's two plans (the
    # bailian collector reports both as provider alibaba). Unmapped, the token
    # plan's cookie error rendered as a second, unfixable row (aiuse-oja).
    "alibabatokenplan": "alibaba",
    "alibabacodingplan": "alibaba",
    "bailian": "alibaba",
    "rfab.ai": "rfab",
    "rfab-ai": "rfab",
    "reality-fabricator": "rfab",
}

# Map canonical collector provider keys to config plan/override keys.
PROVIDER_CONFIG_ALIASES: dict[str, str] = {
    "antigravity": "gemini",
    "opencode-go": "opencode",
}

# Map external orchestrator (e.g. Hermes) provider IDs to aiuse canonical providers.
# Subset of PROVIDER_ID_ALIASES, kept for callers that import it by name.
EXTERNAL_PROVIDER_ALIASES: dict[str, str] = {
    "openai-codex": "codex",
}

# Local CLI binary that *spends* each provider's quota — the coding TUI you
# launch to burn the allotment — keyed by canonical provider id. Deliberately
# not the measurement tool a collector shells out to: `qwencloud`, `bl`,
# `caut`, `tokscale`, `openusage`, `cswap` and `codexbar` report quota but do
# not consume it (`qwencloud → qwen` is the load-bearing example — `qwen` is
# the Qwen Code TUI; `qwencloud` is the quota CLI this repo measures with).
# Canonical ids left unmapped (openrouter) have no local CLI —
# API-only or cloud-run — and stay `null` in JSON rather than guessing a
# binary that merely pattern-matches the provider name.
PROVIDER_CLI_BINARIES: dict[str, str] = {
    "antigravity": "agy",  # Google Antigravity CLI; also routes Claude/GPT-OSS
    "claude": "claude",
    "codex": "codex",
    "copilot": "copilot",  # GitHub Copilot CLI
    "cursor": "cursor-agent",  # `cursor` launches the editor, not the agent
    "grok": "grok",  # xAI Grok Build TUI
    "zai": "zcode",  # Z.ai's own CLI (tui / app-server subcommands)
    "clinepass": "cline",  # Cline CLI
    "devin": "devin",  # Cognition CLI; runs in the terminal and the cloud
    "muse": "muse",  # Meta Muse Code CLI (`muse login`)
    "deepseek": "codewhale",  # CodeWhale (formerly DeepSeek-TUI), DeepSeek's default provider; alias `codew`
    "opencode-go": "opencode",
    "opencode-zen": "opencode",
    "omp": "pi",  # Pi consumes the Claude API credits pool
    "pi": "pi",  # Pi TUI; OpenAI API billing, not the Codex subscription
    "qwencloud": "qwen",  # Qwen Code TUI; `qwencloud` itself is the quota CLI
    "alibaba": "qwen",  # Bailian coding plan is spent via the qwen TUI (BAILIAN_CODING_PLAN_API_KEY)
}


def canonical_provider(provider: str) -> str:
    """Normalize any provider spelling to the canonical collector provider id.

    This is the identity key: two rows describing the same vendor subscription
    must agree here, whether they came from a collector, an external
    orchestrator, or a snapshot written by an older version.
    """
    if not provider:
        return provider
    key = provider.strip().lower().replace(" ", "-")
    return PROVIDER_ID_ALIASES.get(key, key)


def provider_display_name(provider: str) -> str:
    key = canonical_provider(provider)
    return PROVIDER_DISPLAY_NAMES.get(key, key.replace("-", " ").title())


def provider_config_key(provider: str) -> str:
    """Normalize a provider id for looking up plans / provider_overrides.

    Config lookup only. Never use the result as an identity or display key —
    it deliberately collapses onto the config's spelling of the vendor.
    """
    key = canonical_provider(provider)
    return PROVIDER_CONFIG_ALIASES.get(key, key)


def provider_cli_binary(provider: str, *, source: str | None = None) -> str | None:
    """The local CLI binary that consumes this provider's quota, if any.

    Resolves through canonical_provider, so any collector/vendor spelling
    (`gemini`, `opencodego`, `grok-build`) maps to the same binary as the
    canonical id. Returns None for providers with no local CLI.
    """
    canonical = canonical_provider(provider)
    if canonical == "omp" and source in {"omp_agent_db", "omp_models_yml"}:
        # These passive collectors describe credentials in oh-my-pi's stores.
        return "omp"
    return PROVIDER_CLI_BINARIES.get(canonical)


# Billing vendor authority keyed by canonical provider id (Schema 1.6+).
PROVIDER_VENDORS: dict[str, str] = {
    "antigravity": "google",
    "claude": "anthropic",
    "omp": "anthropic",
    "codex": "openai",
    "pi": "openai",
    "cursor": "cursor",
    "grok": "grok",
    "zai": "zai",
    "clinepass": "clinepass",
    "opencode-go": "opencode",
    "opencode-zen": "opencode",
    "deepseek": "deepseek",
    "rfab": "rfab",
    "bedrock": "aws",
    "sipb": "sipb",
}

# Client harnesses/transports that can spend each canonical provider's pool.
PROVIDER_TRANSPORTS: dict[str, list[str]] = {
    "antigravity": ["agy"],
    "claude": ["claude"],
    "codex": ["codex"],
    "copilot": ["copilot"],
    "cursor": ["cursor-agent"],
    "grok": ["grok"],
    "zai": ["pi"],
    "clinepass": ["pi"],
    "devin": ["devin"],
    "muse": ["muse"],
    "deepseek": ["codewhale"],
    "opencode-go": ["pi"],
    "opencode-zen": ["opencode"],
    "omp": ["pi"],
    "pi": ["pi"],
    "qwencloud": ["qwen"],
    "alibaba": ["qwen"],
}


def provider_vendor(provider: str, pool_family: str | None = None) -> str:
    """Billing vendor authority for a canonical provider (and optional pool_family)."""
    key = canonical_provider(provider)
    if key == "omp" and pool_family == "openai_api":
        return "openai"
    if key == "cursor" and pool_family == "grok_bot":
        return "grok"
    return PROVIDER_VENDORS.get(key, key)


def provider_pool_id(provider: str, pool_family: str | None = None) -> str:
    """Canonical ``<vendor>:<pool_family>`` identifier (Schema 1.6+)."""
    key = canonical_provider(provider)
    family = (pool_family or "").strip()
    if key == "cursor" and family == "grok_bot":
        return "grok:default"
    vendor = provider_vendor(key, pool_family=family or None)
    if key == "claude":
        return f"{vendor}:{'subscription' if family in ('', 'default') else family}"
    if key == "codex":
        return f"{vendor}:{'codex' if family in ('', 'default') else family}"
    if key == "omp":
        if family == "openai_api":
            return "openai:openai_api"
        if family == "anthropic_api":
            return "anthropic:anthropic_api"
        return "anthropic:claude_api"
    if key == "pi":
        if family in ("", "default", "codex_api", "openai_api"):
            return "openai:openai_api"
        return f"{vendor}:{family}"
    if key == "opencode-go":
        return f"{vendor}:{'go' if family in ('', 'default', 'go') else family}"
    if key == "opencode-zen":
        return f"{vendor}:{'zen' if family in ('', 'default', 'zen') else family}"
    if key == "bedrock":
        return f"{vendor}:{'bedrock' if family in ('', 'default') else family}"
    return f"{vendor}:{family or 'default'}"


def provider_transports(provider: str) -> list[str]:
    """Client harnesses/transports that can spend this provider's pool."""
    key = canonical_provider(provider)
    if key in PROVIDER_TRANSPORTS:
        return list(PROVIDER_TRANSPORTS[key])
    cli = provider_cli_binary(key)
    return [cli] if cli else []


COPILOT_FREE_CHAT_WINDOW_ID = "copilot-free-chat"
COPILOT_COMPLETIONS_WINDOW_ID = "copilot-free-completions"


def keep_copilot_report_window(label: str) -> bool:
    """Whether a Copilot quota window belongs in the use-or-lose report.

    Completions (inline autocomplete) and standard chat-message caps are not comparable to
    Claude/Codex/OpenCode subscription burn windows. Premium requests, 7-day/weekly, and
    session/5h quota windows belong in the report.
    """
    low = (label or "").lower()
    if "completions" in low or "chat messages" in low:
        return False
    return any(marker in low for marker in ("premium", "weekly", "7-day", "7d", "session", "5-hour", "5h"))


def parse_dt(value: str | None) -> datetime | None:
    if not value or not isinstance(value, str):
        return None
    text = value.strip()
    if not text:
        return None
    # Common variants: ...Z, +00:00, space separator
    text = text.replace("Z", "+00:00")
    try:
        dt = datetime.fromisoformat(text)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


class BillingKind(str, Enum):
    """How the allotment is billed / expires."""

    SUBSCRIPTION_WINDOW = "subscription_window"  # resets on schedule; unused is lost
    PREPAID_BALANCE = "prepaid_balance"  # rolls until spent
    PAYG_API = "payg_api"  # pay as you go, no allotment
    UNKNOWN = "unknown"


class Urgency(str, Enum):
    CRITICAL = "critical"  # lots remaining, resets very soon
    HIGH = "high"
    MEDIUM = "medium"
    LOW = "low"
    INFO = "info"
    NONE = "none"


class FlexibilityClass(str, Enum):
    BURSTABLE = "burstable"  # use all at once
    SEMI_THROTTLED = "semi"  # burst possible but day-capped
    THROTTLED = "throttled"  # strictly rate-limited per refill


WINDOW_NOMINAL_MINUTES = {"5h": 300, "weekly": 10080, "monthly": 43800}


def nominal_window_minutes(kind: str | None) -> int | None:
    return WINDOW_NOMINAL_MINUTES.get(kind) if kind else None


@dataclass
class PaceProfile:
    """Projected consumption pace for a quota window (Phase 2 scoring)."""

    elapsed_fraction: float | None
    used_fraction: float
    pace_ratio: float | None
    projected_used_fraction: float | None
    projected_waste_fraction: float | None
    projected_waste_usd: float | None
    projected_exhaust_at: datetime | None
    governing: bool = True
    gated_by: str | None = None  # label of the enclosing window, set on children
    confidence: str = "measured"  # measured | inferred | low
    # Set when pace blends snapshot history (sample count > 0).
    learned_sample_count: int = 0
    # True when the account has a real or config-confirmed overage/extra-usage
    # wallet available (see AccountUsage.usage_credits and provider_overrides
    # "overage_state"). Qualifies "conserve": lockout risk (hard ceiling) vs.
    # unplanned $ spend risk (soft ceiling, overage available).
    has_overage: bool = False
    # Seconds between projected_exhaust_at and the window's reset; set only when
    # exhaustion is projected strictly before the reset (how early the lockout is).
    exhaustion_lead_seconds: float | None = None

    def to_dict(self) -> dict[str, Any]:
        d = asdict(self)
        if self.projected_exhaust_at:
            d["projected_exhaust_at"] = self.projected_exhaust_at.isoformat()
        return d


@dataclass
class FlexibilityProfile:
    """Derived per-window consumption characteristics (not raw data)."""

    flexibility_class: FlexibilityClass
    consumption_flexibility: float  # 0.0–1.0 continuous
    value_at_risk_usd: float | None = None
    cycles_needed: int | None = None
    earliest_start_calendar: datetime | None = None
    effective_burn_minutes: float | None = None
    burn_estimate: str | None = None

    def to_dict(self) -> dict[str, Any]:
        d: dict[str, Any] = {
            "flexibility_class": self.flexibility_class.value,
            "consumption_flexibility": self.consumption_flexibility,
            "value_at_risk_usd": self.value_at_risk_usd,
            "cycles_needed": self.cycles_needed,
            "effective_burn_minutes": self.effective_burn_minutes,
            "burn_estimate": self.burn_estimate,
        }
        if self.earliest_start_calendar:
            d["earliest_start_calendar"] = self.earliest_start_calendar.isoformat()
        else:
            d["earliest_start_calendar"] = None
        return d


@dataclass
class QuotaWindow:
    """A single rate-limit / credit window (5h, weekly, monthly, ...)."""

    label: str
    used_percent: float | None = None
    remaining_percent: float | None = None
    resets_at: datetime | None = None
    window_minutes: int | None = None
    reset_description: str | None = None
    raw: dict[str, Any] = field(default_factory=dict)

    # Per-refill capacity metadata (populated by collectors when known)
    refill_capacity: float | None = None
    refill_capacity_unit: str | None = None  # e.g. "tokens", "requests", "credits", "usd"
    internal_throttle: bool = False

    window_id: str | None = None

    # Set when ``resets_at`` was not measured by this collection but carried
    # forward from an earlier reading: ``{"source": <collector that measured
    # it>, "collected_at": <ISO time of that reading>}``.
    resets_at_carried_from: dict[str, str] | None = None
    # True when the window is a rolling timer that starts on first use (even >= 1 day).
    rolling: bool = False

    def remaining(self) -> float | None:
        if self.remaining_percent is not None:
            return self.remaining_percent
        if self.used_percent is not None:
            return max(0.0, 100.0 - self.used_percent)
        return None

    def days_until_reset(self, now: datetime | None = None) -> float | None:
        if not self.resets_at:
            return None
        now = now or utcnow()
        return (self.resets_at - now).total_seconds() / 86400.0

    def reset_time_is_precise(self) -> bool:
        """Whether the reset time is one a source measured, not an estimate.

        False when the source supplied a date alone, and when ``resets_at`` was
        carried forward from an earlier reading (``carry_reset``).
        """
        if self.resets_at_carried_from is not None:
            return False
        for key in ("resetsAt", "resets_at", "resetAt", "reset_at"):
            value = self.raw.get(key)
            if isinstance(value, str):
                return re.fullmatch(r"\d{4}-\d{2}-\d{2}", value.strip()) is None
        return True

    def same_measurement(self, other: "QuotaWindow") -> bool:
        """Whether two windows look like the same underlying measurement (for dedup)."""
        return (
            self.resets_at == other.resets_at
            and self.used_percent == other.used_percent
            and self.remaining_percent == other.remaining_percent
            and self.window_minutes == other.window_minutes
        )

    def carry_reset(self, resets_at: datetime, *, source: str, collected_at: datetime) -> None:
        """Adopt a reset time an earlier reading measured, marked as an estimate.

        ``reset_time_is_precise`` turns False, so every surface renders the
        countdown with ``~``; ``resets_at_carried_from`` keeps the reading it
        came from.
        """
        self.resets_at = resets_at
        self.resets_at_carried_from = {"source": source, "collected_at": collected_at.isoformat()}

    def to_dict(self) -> dict[str, Any]:
        d = asdict(self)
        if self.resets_at:
            d["resets_at"] = self.resets_at.isoformat()
        if "raw" in d:
            del d["raw"]
        if self.resets_at_carried_from is None:
            # Additive, optional: present only on a window whose reset was carried.
            del d["resets_at_carried_from"]
        if not self.rolling:
            d.pop("rolling", None)
        return d


# Label markers for clock inference, longest/most specific first so "5-hour"
# is not shadowed by a bare "hour" and "weekly" wins over a stray "week" in a
# vendor's prose.
_CLOCK_LABEL_MARKERS: tuple[tuple[str, str], ...] = (
    ("5-hour", "5h"),
    ("5 hour", "5h"),
    ("five hour", "5h"),
    ("daily", "5h"),
    ("5-hr", "5h"),
    ("5h", "5h"),
    ("hourly", "5h"),
    ("weekly", "weekly"),
    ("per week", "weekly"),
    ("monthly", "monthly"),
    ("per month", "monthly"),
)

# One nominal duration per clock, for the reverse direction: turning a bucket
# back into minutes. Deliberately the canonical length of the period, not the
# bucket boundary, so a value derived here compares equal to a real declared
# duration (CodexBar's titled antigravity windows really do report 300/10080).
WINDOW_CLOCK_MINUTES: dict[str, int] = {"5h": 300, "weekly": 10080, "monthly": 43200}


def clock_from_label(label: str | None) -> str | None:
    """The 5h / weekly / monthly bucket a window's *label text* names, if any.

    Not a guess: this only fires when the source spelled the period out, which
    is why ``infer_window_clock`` treats it as a declared answer rather than an
    inferred one.
    """
    text = (label or "").casefold()
    for marker, clock in _CLOCK_LABEL_MARKERS:
        if marker in text:
            return clock
    return None


def effective_window_minutes(label: str | None, window_minutes: Any) -> int | None:
    """A window's duration in minutes: declared if the source gave one, else
    whatever its label spells out.

    Exists because a window's *identity* must not depend on which shape the
    collector happened to receive. CodexBar reports antigravity's pools two
    ways: a titled ``extraRateWindows`` payload carrying ``windowMinutes``, and
    a bare primary/secondary slot payload carrying none. Both describe the same
    recurring allotment, but keying history on the raw ``window_minutes`` forks
    them into ``antigravity:gemini:5h`` and ``antigravity:gemini:?`` — two
    series that never match each other, so the bare-shape observations fed
    neither burn-rate learning nor chronic-waste detection.

    Only the two *non-guessing* tiers of ``infer_window_clock`` are used. The
    third (distance to reset) is deliberately excluded: a weekly window seen a
    few hours before it resets is indistinguishable from a 5h one, and writing
    that guess into a duration would silently corrupt the very history this
    unifies. A row that names no period stays ``None`` and stays excluded.
    """
    declared = coerce_int(window_minutes)
    if declared is not None:
        return declared
    clock = clock_from_label(label)
    return WINDOW_CLOCK_MINUTES.get(clock) if clock else None


def infer_window_clock(window: "QuotaWindow", now: datetime | None = None) -> tuple[str | None, bool]:
    """Bucket a window onto the 5h / weekly / monthly clock for display.

    Returns ``(clock, inferred)``. ``inferred`` is True when the answer came
    from a guess rather than a declared duration, so callers can render it
    visibly less certain.

    Three sources, best first:

    1. ``window_minutes`` — authoritative, but several providers never supply
       it (antigravity, grok, deepseek and openrouter all report None).
    2. The label text, for the providers that name the period in prose.
    3. Time until reset — a genuine guess, and the one lossy step: a *weekly*
       window observed a few hours before it resets looks exactly like a 5h
       window from here. Only reached when 1 and 2 are both silent, which in
       practice means a collector that supplied neither a duration nor a
       descriptive label (e.g. CodexBar's "quota 1 (name not supplied)").
    """
    named = clock_from_label(window.label) or clock_from_label(window.reset_description)
    declared = classify_window_minutes(window.window_minutes)
    # A calendar-day cap (Devin daily = 1440) classifies as weekly, but the
    # usage table has no Daily column — it belongs on the short 5H clock.
    if (
        named == "5h"
        and declared == "weekly"
        and window.window_minutes is not None
        and window.window_minutes <= WINDOW_DAILY_MAX_MINUTES
    ):
        return "5h", False
    if declared is not None:
        return declared, False
    if named is not None:
        return named, False

    days = window.days_until_reset(now)
    if days is None:
        return None, False
    if days <= 0.5:
        return "5h", True
    if days <= 8.0:
        return "weekly", True
    if days <= 45.0:
        return "monthly", True
    return None, False


@dataclass
class UsageCredits:
    """Extra-usage / pay-as-you-go spend against a subscription (e.g. Claude).

    Distinct from prepaid ``balance_usd`` on pure API accounts: this is the
    optional overage wallet that sits *beside* 5h/weekly plan windows.
    """

    used: float | None = None
    limit: float | None = None
    remaining: float | None = None
    currency: str = "USD"
    used_percent: float | None = None
    resets_at: datetime | None = None

    def to_dict(self) -> dict[str, Any]:
        d: dict[str, Any] = {
            "used": self.used,
            "limit": self.limit,
            "remaining": self.remaining,
            "currency": self.currency,
            "used_percent": self.used_percent,
        }
        if self.resets_at is not None:
            d["resets_at"] = self.resets_at.isoformat()
        return d


@dataclass
class ContextUsage:
    """ACP context-window fill and this turn's token counts.

    ``used`` / ``size`` come from ``usage_update``. They are the share of the
    model context window the session is occupying, not a subscription window.
    ``turn_usage`` is ``PromptResponse.usage``. ``turn_quota`` is
    ``PromptResponse._meta.quota``, which is also per-turn tokens.
    """

    used: int | None = None
    size: int | None = None
    used_percent: float | None = None
    remaining_percent: float | None = None
    cost_amount: float | None = None
    cost_currency: str | None = None
    agent: str = ""
    log: str = ""
    measured_at: str | None = None
    turn_usage: dict[str, Any] | None = None
    turn_quota: dict[str, Any] | None = None
    signals: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        body: dict[str, Any] = {
            "metric": "acp_context",
            "used": self.used,
            "size": self.size,
            "used_percent": self.used_percent,
            "remaining_percent": self.remaining_percent,
            "agent": self.agent,
            "log": self.log,
            "signals": list(self.signals),
            "note": (
                "ACP session context-window fill (usage_update used/size). "
                "Not a 5h, weekly, or subscription quota. "
                "turn_usage is this turn's token counts. "
                "turn_quota, when present, is PromptResponse._meta.quota: "
                "per-turn tokens, not the plan window."
            ),
        }
        if self.measured_at is not None:
            body["measured_at"] = self.measured_at
        if self.cost_amount is not None:
            body["cost"] = {"amount": self.cost_amount, "currency": self.cost_currency}
        if self.turn_usage is not None:
            body["turn_usage"] = self.turn_usage
        if self.turn_quota is not None:
            body["turn_quota"] = self.turn_quota
        return body


@dataclass
class AccountUsage:
    """Normalized usage for one provider account."""

    source: str  # cswap | codexbar | caut | caam | openusage_ai | openusage_sh | tokscale | clinepass | paseo | acp
    provider: str
    account: str | None = None
    # Console organization for omp (before ``[account_aliases]`` display names).
    console_organization: str | None = None
    plan: str | None = None
    billing_kind: BillingKind = BillingKind.UNKNOWN
    windows: list[QuotaWindow] = field(default_factory=list)
    balance_usd: float | None = None
    credits_remaining: float | None = None
    usage_credits: UsageCredits | None = None
    # Dollars already spent from an expiring dollar grant (omp's Claude
    # cloud-session credits). Pairs with ``balance_usd`` (dollars left); the
    # grant's size and expiry live on its window (``refill_capacity``,
    # ``resets_at``). Not an overage wallet, so it is not ``usage_credits``.
    spent_usd: float | None = None
    # When an expiring dollar grant lapses (omp's Claude API credits); unused dollars are lost
    # then. Emitted in --json as ``expires_at``; drives the ``burn_before_reset`` nudge.
    expires_at: datetime | None = None
    # An agent must ask the operator before spending or routing work to this
    # account (omp's grant). Emitted with ``ai_notice`` only when true.
    requires_operator_approval: bool = False
    # Human label for a credits pool whose provider name is a tool name (omp = "Claude API
    # credits"); emitted in --json as ``credits_label`` when set, never widening a column.
    credits_label: str | None = None
    # Set while the shared Claude account rate window gates omp (schema 1.4):
    # {provider, account, window_label, resets_at, evidence}. Cleared at reset.
    bedrock_billing: dict[str, Any] | None = None
    rate_gated_by: dict[str, Any] | None = None
    # Usability of a pool that has no measurable balance (omp's Anthropic API
    # key, collectors/omp_agent_db.py): {usable, available_at, reason,
    # enabled_credentials}. Overrides the window-derived usable_now/available_at
    # because its window carries no percentage. Emitted in --json as ``api_key_pool``.
    api_key_pool: dict[str, Any] | None = None
    error: str | None = None
    notes: list[str] = field(default_factory=list)
    raw: dict[str, Any] = field(default_factory=dict)

    provider_id: str | None = None
    service_id: str | None = None
    collector_id: str | None = None
    vendor: str | None = None
    pool_id: str | None = None
    transports: list[str] = field(default_factory=list)

    # When the source itself reports a measurement time for this account
    # (e.g. CodexBar's usage.updatedAt). Older than the snapshot's
    # collected_at means the row was a cached read, not a live one.
    collected_at: datetime | None = None

    # ACP context fill for this service, when a recent acp-run log has one.
    # Never a QuotaWindow: pace and use-or-lose must not treat it as plan %.
    context_usage: ContextUsage | None = None

    # Spend-derived estimate for a Pi OpenAI grant.
    credit_estimate: dict[str, Any] | None = None

    def to_dict(self) -> dict[str, Any]:
        family_hint = (
            "openai_api" if (canonical_provider(self.provider) == "omp" and self.source == "omp_models_yml") else None
        )
        vendor = self.vendor or provider_vendor(self.provider, pool_family=family_hint)
        pool_id = self.pool_id or provider_pool_id(self.provider, pool_family=family_hint)
        transports = list(self.transports) if self.transports else provider_transports(self.provider)
        d: dict[str, Any] = {
            "source": self.source,
            "provider": self.provider,
            "vendor": vendor,
            "pool_id": pool_id,
            "transports": transports,
            "cli_binary": provider_cli_binary(self.provider, source=self.source),
            "account": self.account,
            "plan": self.plan,
            "billing_kind": self.billing_kind.value,
            "windows": [w.to_dict() for w in self.windows],
            "balance_usd": self.balance_usd,
            "credits_remaining": self.credits_remaining,
            "error": self.error,
            "notes": self.notes,
            "provider_id": self.provider_id or self.provider,
            "service_id": self.service_id,
            "collector_id": self.collector_id or self.source,
        }
        if self.collected_at is not None:
            d["collected_at"] = self.collected_at.isoformat()
        if self.console_organization:
            d["console_organization"] = self.console_organization
        if self.usage_credits is not None:
            d["usage_credits"] = self.usage_credits.to_dict()
        if self.spent_usd is not None:
            d["spent_usd"] = self.spent_usd
        if self.expires_at is not None:
            d["expires_at"] = self.expires_at.isoformat()
        if self.requires_operator_approval:
            d["requires_operator_approval"] = True
            d["ai_notice"] = OPERATOR_APPROVAL_NOTICE
        if self.credits_label:
            d["credits_label"] = self.credits_label
        if self.credit_estimate is not None:
            d["credit_estimate"] = dict(self.credit_estimate)
        if self.bedrock_billing is not None:
            d["bedrock_billing"] = dict(self.bedrock_billing)
        if self.rate_gated_by is not None:
            d["rate_gated_by"] = dict(self.rate_gated_by)
        if self.api_key_pool is not None:
            d["api_key_pool"] = dict(self.api_key_pool)
        if self.context_usage is not None:
            d["context_usage"] = self.context_usage.to_dict()
        return d


@dataclass
class UseOrLoseAlert:
    """Recommendation to burn remaining subscription allotment before reset."""

    urgency: Urgency
    provider: str
    account: str | None
    window_label: str
    remaining_percent: float
    days_until_reset: float | None
    plan: str | None
    message: str
    source: str
    score: float  # higher = more important

    flexibility_profile: FlexibilityProfile | None = None
    window_minutes: int | None = None
    kind: str = "burn"  # burn | conserve | prepaid
    pace: PaceProfile | None = None
    deadline_is_estimated: bool = False
    priority_weight: int = 0
    # Raised for an account with ``requires_operator_approval``; ``message``
    # then ends with OPERATOR_APPROVAL_NOTICE.
    requires_operator_approval: bool = False

    def to_dict(self) -> dict[str, Any]:
        d: dict[str, Any] = {
            "urgency": self.urgency.value,
            "provider": self.provider,
            "account": self.account,
            "window_label": self.window_label,
            "remaining_percent": self.remaining_percent,
            # Emitted alongside remaining_percent so a JSON consumer reads the
            # same number the table prints without re-deriving it, and cannot
            # mistake one convention for the other.
            "used_percent": max(0.0, 100.0 - float(self.remaining_percent)),
            "days_until_reset": self.days_until_reset,
            "plan": self.plan,
            "message": self.message,
            "source": self.source,
            "score": self.score,
            "window_minutes": self.window_minutes,
            "kind": self.kind,
            "deadline_is_estimated": self.deadline_is_estimated,
        }
        if self.flexibility_profile:
            d["consumption_analysis"] = self.flexibility_profile.to_dict()
        if self.pace is not None:
            d["pace"] = self.pace.to_dict()
        if self.requires_operator_approval:
            d["requires_operator_approval"] = True
            d["ai_notice"] = OPERATOR_APPROVAL_NOTICE
        return d


@dataclass
class CrossCheck:
    """Comparison of overlapping live measurements from independent tools."""

    provider: str
    account: str | None
    status: str  # consistent | warning | unavailable
    sources: list[str]
    message: str

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class Snapshot:
    """Full collection snapshot."""

    collected_at: datetime
    accounts: list[AccountUsage] = field(default_factory=list)
    cross_checks: list[CrossCheck] = field(default_factory=list)
    collector_errors: list[str] = field(default_factory=list)
    # Optional tools not on PATH (collector name). Expected, so kept apart
    # from collector_errors: watch shows them as a quiet note, not an alarm.
    uninstalled_tools: list[str] = field(default_factory=list)
    # Operator-disabled providers (top-level [disabled_services]): canonical
    # provider id -> reason. Rows for these providers are filtered out at
    # collection, so the reason travels on the snapshot to explain the absence.
    disabled_services: dict[str, str] = field(default_factory=dict)
    # Operator-hidden pools applied at collection (provider[/pool_family] -> reason).
    hidden_pools: dict[str, str] = field(default_factory=dict)
    # This run's --include/--exclude patterns ({"include": [...], "exclude": [...]}),
    # empty when no flag was given. In memory only (not in to_dict): history
    # summaries use it to leave out providers the run does not collect.
    provider_selection: dict[str, list[str]] = field(default_factory=dict)
    # Policy that produced this collect. Watch and serve refuse to reuse a
    # snapshot whose fingerprint does not match the config they just loaded.
    config_fingerprint: str | None = None
    # The aiuse build that COLLECTED this data (`aiuse.__version__` at collection
    # time). Stamped by the collector runner, persisted with every record, and
    # restored from disk as recorded: a loaded snapshot reports the build that
    # collected it, not the build that displays it. None means unknown (a record
    # written by 5.1.3 or earlier, or a Snapshot built by hand). See docs/data-corrections.md.
    aiuse_version: str | None = None

    def to_dict(self) -> dict[str, Any]:
        body: dict[str, Any] = {
            "collected_at": self.collected_at.isoformat(),
            "accounts": [a.to_dict() for a in self.accounts],
            "cross_checks": [check.to_dict() for check in self.cross_checks],
            "collector_errors": self.collector_errors,
            "uninstalled_tools": self.uninstalled_tools,
            "disabled_services": dict(self.disabled_services),
            "hidden_pools": dict(self.hidden_pools),
        }
        from aiuse.analysis.pace import (
            cursor_breakdown_window,
            overall_pace,
            window_pace,
            window_pace_ratio,
        )

        for account, data in zip(self.accounts, body["accounts"], strict=True):
            headline = [
                w
                for w in account.windows
                if w.window_id != COPILOT_COMPLETIONS_WINDOW_ID
                and not cursor_breakdown_window(w, provider=account.provider)
            ]
            ovr_pct, ovr_early = overall_pace(headline, self.collected_at)
            data["overall_pace_percent"] = ovr_pct
            data["overall_pace_early"] = ovr_early
            for window, entry in zip(account.windows, data["windows"], strict=True):
                pct, early = window_pace(window, self.collected_at)
                entry["pace_percent"] = pct
                entry["pace_ratio"] = window_pace_ratio(window, self.collected_at)
                entry["pace_early"] = early
        if self.config_fingerprint:
            body["config_fingerprint"] = self.config_fingerprint
        if self.aiuse_version:
            body["aiuse_version"] = self.aiuse_version
        return body


# ChatGPT plans whose "API subscription benefit" grants API credits each
# billing cycle (lapsing at renewal, no rollover): docs/openai-credits-expiry.md.
_MONTHLY_API_CREDIT_PLANS = frozenset({"pro", "business"})


_ROLLING_SPEND_PERIOD = re.compile(
    r"\b(?:last|past|previous|trailing)\s+(?P<n>\d+)\s*-?\s*(?P<unit>day|week|d|w)s?\b"
    r"|\b(?P<n2>\d+)\s*-?\s*(?P<unit2>day|d)s?\b(?:\s+(?:rolling|trailing|window))?"
    r"|\b(?P<bare>rolling|trailing)\b",
    re.IGNORECASE,
)


def rolling_spend_period(period: str | None) -> str | None:
    """Short label (``last 30d``) when a spend figure covers a rolling window.

    CodexBar's OpenAI organization cost meter reports the trailing 30 days
    (``period: "Last 30 days"``). That is not billing-cycle spend: it counts
    money spent before the current grant or month began, so it must never be
    set against a monthly cap or grant as "used" (2026-12-22: $200.14 over 30
    days read as 100% of a $200 cap with the grant just renewed). ``None`` means
    the text names no rolling window (a calendar month, or no period at all).
    """
    if not isinstance(period, str) or not period.strip():
        return None
    match = _ROLLING_SPEND_PERIOD.search(period)
    if match is None:
        return None
    if match.group("bare"):
        return "rolling"
    count = match.group("n") or match.group("n2")
    unit = (match.group("unit") or match.group("unit2") or "d").casefold()
    return f"last {int(count)}{'w' if unit.startswith('w') else 'd'}"


def codex_credits_note(remaining: float | None, plan: str | None) -> str:
    """Matrix/reset text for an unconfigured Codex API-credit balance.

    Pro and Business credits refill at the plan's renewal, so "no reset" would
    be false (2026-12-19: a $200 Pro grant read as "prepaid (no reset)"); the
    renewal day is not reported, hence "date unset" until ``[credits.codex]``
    names it. Other balances are purchased or promotional prepaid credit.
    """
    monthly = (plan or "").strip().casefold() in _MONTHLY_API_CREDIT_PLANS
    tail = "monthly grant, date unset" if monthly else "prepaid (no reset)"
    if remaining is None:
        return f"credits · {tail}"
    return f"↓ {(0.0 if remaining == 0 else remaining):g} credits · {tail}"
