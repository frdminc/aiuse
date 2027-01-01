"""Self-describing quota semantics (schema 1.3) — read the JSON, no docs needed.

Born from three real misreads on 2026-10-03:

1. ``used_percent: 100`` read as "100% free" (it means 100% CONSUMED).
2. agy's Claude/GPT pool read as "agy exhausted" while its Gemini pool still
   had ~75% left — one vendor, several independent pools by model family.
3. codex 5-hour 100% used + weekly 35% used read as usable — but the fullest
   window of an account binds, so codex was unusable for ~5 h.

Everything here is additive: no existing field is removed or renamed and the
numbers themselves are untouched — only their meaning is made explicit, so an
agent that has never opened a doc cannot get it wrong. Pure functions over
snapshot-shaped dicts (no I/O) so live ``--json``, the on-disk cache,
``aiuse serve`` and ``aiuse --available`` all share one truth.
"""

from __future__ import annotations

import math
from datetime import datetime, timedelta, timezone
from typing import Any, Callable, Iterable, Mapping

from aiuse.analysis.ceilings import window_is_ceiling
from aiuse.analysis.floors import (
    FLOOR_BASES,
    PREPAID_POOL_FAMILIES,
    finite_number,
    has_pool_family_rule,
    resolve_floor,
)
from aiuse.analysis.monthly_budgets import BUDGET_FIELDS, apply_monthly_budgets, pool_budget
from aiuse.analysis.pace import (
    cursor_breakdown_window,
    format_pace,
    overall_pace,
    window_pace,
    window_pace_ratio,
)
from aiuse.analysis.pool_keys import (
    hidden_pool_rules,
    normalize_pool_family,
    parse_pool_rule_key,
    window_matches_rule,
)
from aiuse.models import (
    COPILOT_COMPLETIONS_WINDOW_ID,
    OPERATOR_APPROVAL_NOTICE,
    PROVIDER_VENDORS,
    REUSED_QUERY_NOTE_MARKER,
    SAFE_MODEL_SCOPE_RE,
    QuotaWindow,
    Snapshot,
    canonical_provider,
    classify_window_minutes,
    claude_model_scope,
    parse_dt,
    provider_cli_binary,
    provider_pool_id,
    provider_transports,
    provider_vendor,
    utcnow,
)
from aiuse.timefmt import format_as_of, format_clock, format_lead

SCHEMA_VERSION = "1.10"

# state thresholds on remaining_percent
EXHAUSTED_BELOW = 1.0  # remaining <= 1 -> exhausted
TIGHT_BELOW = 15.0  # remaining < 15 -> tight
# A window this close to empty is a wall, not headroom: an agent starting work
# on it fails within minutes (2026-11-21: OpenCode Go weekly read 98% used,
# 2% left, "usable"; the next agent run hit GoUsageLimitError). It stays
# state "tight" in the window, but `usable_now` is false and its reset time
# becomes the pool's available_at, exactly as for an exhausted window.
NEAR_EMPTY_BELOW = 5.0  # remaining < 5 -> not usable_now

# Read-time projection (aiuse-o7n). A stored reading is minutes old when a
# consumer reads it, and a short window can burn through its headroom in that
# gap: on 2026-12-19 opencode-go/dclark read 47% used 17 minutes into its
# 5-hour window, was routed 11 minutes later as +33 above floor, and returned
# GoUsageLimitError about 16 minutes after the reading. Windows up to this
# length carry the window-average burn carried forward to read time.
PROJECTION_MAX_WINDOW_MINUTES = 300
PROJECTION_MIN_AGE_SECONDS = 120.0
# Too early in a window, one request is most of the average: no projection.
PROJECTION_MIN_ELAPSED_FRACTION = 0.05

# age threshold for the read-time `fresh` flag (config: analysis.fresh_threshold_seconds)
FRESH_THRESHOLD_SECONDS_DEFAULT = 1800.0  # 30 min
OMP_OPENAI_SOURCE = "omp_models_yml"


SEMANTICS: dict[str, Any] = {
    "taxonomy_version": "1.6",
    "provider_to_vendor": dict(PROVIDER_VENDORS),
    "pool_id_map": {
        "claude": "anthropic:subscription",
        "claude/default": "anthropic:subscription",
        "claude/fable": "anthropic:fable",
        "omp": "anthropic:claude_api",
        "omp/claude": "anthropic:claude_api",
        "omp/anthropic_api": "anthropic:anthropic_api",
        "omp/openai_api": "openai:openai_api",
        "codex": "openai:codex",
        "pi": "openai:openai_api",
        "antigravity/gemini": "google:gemini",
        "antigravity/gemini_argon": "google:gemini_argon",
        "antigravity/claude_gpt": "google:claude_gpt",
        "gemini-app": "google:gemini_app",
        "googleaiultra": "google:google_ai_ultra",
        "cursor/auto": "cursor:auto",
        "cursor/third_party": "cursor:third_party",
        "cursor/grok_bot": "grok:default",
        "cursor/total": "cursor:total",
        "grok": "grok:default",
        "opencode-go": "opencode:go",
        "opencode-zen": "opencode:zen",
        "clinepass": "clinepass:default",
        "zai": "zai:default",
        "deepseek": "deepseek:default",
        "rfab": "rfab:default",
        "bedrock": "aws:bedrock",
        "sipb": "sipb:default",
        "venice": "venice:default",
        "xai": "xai:xai_api",
    },
    "aiuse_version": "the aiuse build (package version) that COLLECTED the data, schema 1.7 additive; on an envelope or snapshot it is the build that took the readings, which is not necessarily the build serving them (a cache file keeps its collector's version). Absent or null means unknown: records written by 5.1.3 or earlier never carry it. Use it to find, discount or recompute data collected by a build with a known bug (docs/data-corrections.md)",
    "vendor": "billing vendor authority (schema 1.6 additive bridge; e.g. anthropic, openai, google, cursor)",
    "pool_id": "canonical <vendor>:<pool_family> identifier (schema 1.6 additive bridge; e.g. anthropic:subscription, openai:codex, google:gemini_argon)",
    "transports": "client harnesses/transports that can spend this pool (schema 1.6 additive bridge; e.g. ['claude'], ['cursor-agent'])",
    "pace_percent": "round((pace_ratio - 1) * 100); positive ahead, negative behind even spend; null when exhausted or unclocked",
    "pace_ratio": "unblended used fraction / elapsed fraction (minimum elapsed 0.05), at snapshot collection time",
    "pace_early": "true when window elapsed fraction is below 0.10 (early in the window, pace is noisy); false when pace is null or not early",
    "overall_pace_percent": "highest non-null window pace_percent; null when no window has pace or any window is exhausted",
    "overall_pace_early": "true when the window that supplied overall_pace_percent is early; false when overall_pace_percent is null or not early",
    "used_percent": "share CONSUMED; 100 means exhausted, 0 means untouched",
    "remaining_percent": "share still available; decide from this",
    "headroom_percent": "window: alias of remaining_percent; routing entry: least applicable headroom, with Fable's cap scaled to shared-weekly units",
    "state": "exhausted (<=1% left) | tight (<15% left) | ok | unknown (no data); never compute it yourself",
    "usable_now": "false if any applicable window is exhausted or has under 5% left (near empty: work cannot finish on it; available_at is then the latest reset among the depleted windows) or no shared quota has data; Claude model caps restrict that model only, but shared limits restrict every Claude model. On an ACCOUNT, a spent prepaid balance (pool_family openai_api, codex's 'OpenAI API credits') does not count while the account has any other window: it is its own routing pool, and it must not make the account read exhausted while the subscription serves (schema 1.9)",
    "binding_window": "label of the window with the least remaining_percent — the one that stops you first",
    "available_at": "when the whole pool is usable again: the LATEST resets_at among its depleted windows (exhausted, or under 5% left), because every one must reset first (before schema 1.8 this was the earliest, which named a reset after which the pool was still out); null when nothing is depleted, or when any depleted window has no reset time (the return time is then unknown, so no other window's reset is named; binding_window on an unavailable item is that window; on an unavailable item `recovery` says whether null means a prepaid balance that never resets by itself (top_up) or a reset time nobody knows (unknown)); for omp, the later of the shared Claude window's reset (rate_gated_by) and its own depleted windows",
    "pool_family": "routing family, not necessarily independent quota: antigravity gemini (every Gemini model that has no window of its own), gemini_argon (Gemini 4 Argon, only on plans that report an Argon-own weekly window; schema 1.5) and claude_gpt are independent; Claude default is shared quota and fable is a model sublimit within it",
    "model_pool_family": "antigravity model id -> pool_family, for dispatchers (aiuse.quota_refusals.pool_family_for_acp_model; schema 1.5, derived from the reported windows since 1.8): claude-* / gpt-* -> claude_gpt; gemini-4-argon* -> gemini_argon only when the account reports an Argon-own window (Google AI Pro did: 'Gemini 4 Argon weekly'); every other gemini-* -> gemini, and so is Argon on an account with no Argon window (Google AI Ultra: Carbon, Neon, Hydrogen and Argon share the one Gemini pool). Read the families an account actually has from its routing entries' pool_family. Without an account's families the function returns the nominal gemini_argon. A recorded Argon refusal or ACP turn is folded into gemini only on positive evidence the account has no Argon window (3+ consecutive readings over 6+ hours, none with one; a hidden or unreadable window is never evidence), judged per account",
    "quota_scope": "shared, model_sublimit or informational; a model_sublimit cannot exhaust the whole account; an informational window is shown in reports and does not participate in routing",
    "shared_pool_family": "parent routing family whose windows also constrain this model sublimit",
    "max_share_of_parent_percent": "model cap as a share of the shared weekly budget; Fable <=50%, not an extra 50%",
    "model_sublimits": "on a Claude shared (default) entry: one item per model cap the account reports, whatever its state {pool_family, label, state, usable_now, reason (only when usable_now is false: cap exhausted | reading frozen | no reading | not usable), headroom_percent, available_at (that cap's own reset), max_share_of_parent_percent}. --available lists only usable pools, so an exhausted cap (Fable at 0% left) has no entry of its own; this field is where it shows. usable_now false, whatever the state: do not route that model until its available_at; the other Claude models are unaffected. Omitted when the account reports no model cap (older or partial data)",
    "headroom_basis": "shared_weekly for Fable routing entries: min(shared headroom, 0.5 * Fable cap headroom); window percentages remain relative to their own limits",
    "age_seconds": "seconds since collected_at (an account's own collected_at when its collector served a reused/cached payload), computed at read time; a future timestamp is clock skew, clamped to 0; stale data can hide a fresh exhaustion",
    "fresh": "age_seconds <= the pool's fresh limit (analysis.fresh_threshold_seconds, default 1800s; analysis.fresh_threshold_seconds_by_provider overrides per provider — antigravity ships at 600s because its pools drain fast and its collector reuses payloads up to its 900s query gate); when false, re-collect before trusting ok states. In --available/serve envelopes the top-level fresh is true only when every usable entry is fresh too",
    "stale": "age_seconds > the pool's fresh limit (per-provider, see fresh); the reading is old enough to hide a fresh exhaustion — re-collect before trusting an ok state",
    "stale_reason": "present on a stale pool/account: why the reading is old — its age against the pool's fresh limit, plus the collector's own note when a throttled (query_min_interval) or backed-off query reused an earlier payload; dispatchers quote it when they refuse a stale pool",
    "refresh_blocked_by_gate": "present on a stale pool/account of a gated provider (antigravity: one live query per 15 minutes, query_min_interval): true while the next live query is not yet allowed, so --live would only return the same reused reading; false once a re-collect can refresh it. refreshable_at is when the gate opens (read from the throttle state: the last query's time plus the interval in force, stretched after repeated empty answers, and pushed back by a timeout backoff; the reading's own time plus the interval only when there is no state) and gate_remaining_seconds counts down to it (0 once open). A stale entry with refresh_blocked_by_gate true is waiting on the gate, not abandoned: retry at refreshable_at instead of looping on --live. Absent for providers with no query gate",
    "sibling_pools": "on every Cursor routing entry: the account's other pools, whatever their state {pool_family (total | auto | third_party | on_demand | grok_bot), kind, label, state, usable_now, reason (only when usable_now is false), headroom_percent, available_at}. --available lists only usable pools, so with the monthly auto / third_party pools exhausted the shortlist kept cursor/grok_bot at ~80% headroom while cursor-agent's own models were plan-rejected; this field is where the exhausted pools show. The grok_bot entry is the Grok Bot weekly allowance drawing the unified Grok / X Subscription weekly pool (grok:default), not cursor-agent monthly headroom: its cli_binary is null and its models_hint names the monthly pools that are out. A spent total ceiling makes the auto and third_party entries usable_now false too (reason monthly total exhausted, available_at the ceiling's reset, the later of the two when the entry's own window is out too). Omitted when the account reports a single pool",
    "stale_pools": "--available and serve /v1/snapshot envelopes: usable_now entries whose own reading is past their pool's fresh limit; the envelope's top-level fresh is true only when this list is empty and the snapshot itself is fresh. Do not route on a stale usable entry without re-collecting (--live): a burst drain or a reused query can have emptied it between reads",
    "summary_lines": "one human line per pool; always shows used AND left, never a bare percentage",
    "agent_notes": "exhaustion overrides reported by agents (source: agent-reported); expire at their reset time, after which a live collector reading wins; also auto-persisted from recent acp-run logs that show Individual quota / QUOTA_EXHAUSTED with a multi-day reset",
    "measurement_frozen": "used_percent identical across recent snapshots for longer than analysis.frozen_quota_seconds (default 45m) AND an acp-run turn spent that provider/pool_family during the flat span; idle flats stay routable; usable_now is false so --available will not route on a spent-but-stuck reading",
    "client_limits": "per-client rate limits the quota windows cannot show, read passively (e.g. agy CLI 429s from its own logs; Paseo agent 429s from the daemon's per-agent error files, short cooldown, never an exhaustion); state limited means that client is failing now while another client (agy ACP) may still work; usable_now stays quota-based",
    "unavailable": "--available only: one item per routing entry that is NOT usable_now and is neither operator-excluded (those are dropped here; `excluded` holds only usable pools, so an excluded pool that is also unusable is listed in neither array) nor a hidden ceiling (total) row; the pools missing from 'available' because they are empty or blocked, so a consumer can tell 'empty until Monday' from 'not reported'. Item {provider, account, pool_family, pool_id (when the entry has one), reason, binding_window (here: the depleted window that resets LAST, not the least-headroom window that binding_window means on available[] entries and accounts[]), available_at, headroom_percent, then state / refusal_kind / operator_action_required on a blocked pool (an operator action, not a re-collect, clears it), floor_percent, floor_basis, headroom_above_floor_percent, plus refreshable_at / refresh_blocked_by_gate / gate_remaining_seconds when the reading is stale and gated, and rate_gated_by when set}; soonest available_at first, nulls last. Additive, schema 1.8; [] when every pool is usable. Never route to an item before its available_at (null: read `recovery`: top_up = prepaid balance that never resets by itself, only adding funds restores it; unknown = re-collect with --live; operator = a blocked pool with operator_action_required, which only the operator clears)",
    "recovery": "on an unavailable item (schema 1.9): what a null available_at means. reset (available_at names the time) | top_up (every undated depleted window is a prepaid balance, pool_family openai_api or a prepaid_balance/payg_api account such as Venice: it never resets by itself, only adding funds restores it, and re-collecting changes nothing) | operator (a blocked pool only the operator clears) | unknown (no reset time and no prepaid basis: re-collect with --live)",
    "unavailable_reason": "unavailable item reason, the first that holds: rate_gated (omp while the shared Claude window is exhausted, rate_gated_by names it; or an API key blocked until a known time) | exhausted (a window with <= 1% left, or marked exhausted or blocked, including a spent Cursor monthly ceiling) | near_empty (a window under 5% left, none exhausted: work cannot finish on it) | projected_empty (every depleted window is under 5% only by projected_remaining_percent: a 5-hour-or-shorter window's average burn, carried to read time, has used it up since the reading) | no_reading (no usable measurement: every window unknown, or the reading is frozen); the item's available_at is when the whole pool is usable again",
    "budget_usd": "configured monthly USD cap on a pool. consumed_usd and budget_remaining_usd are null until a current, complete, account-bound counter is available. Pools with a configured cap and unknown or spent budget are unavailable",
    "budget_basis": "caller_counter for measured spend, config when only the cap is known. The UTC month start and the coverage timestamp are budget_period_start and budget_observed_at",
    "floor_percent": "advisory headroom floor for a consumer, on every --available entry (available and unavailable), schema 1.8: clamp(reserve_usd / plan_monthly_price * 100, min_percent, max_percent) rounded to 1 decimal, plan_monthly_price from the account's [plans.<provider>] monthly_price; defaults reserve_usd 10.0, min 2.0, max 20.0 (a $199.99 plan gives 5.0, a $20 plan 20.0 via the cap); default_percent (10.0) when no positive numeric plan price is known (none, 0 or non-numeric) or the pool is prepaid (openai_api: the plan price does not price a dollar balance; override with [floors.pool_families.<family>]). headroom_percent, usable_now and the 5% near-empty rule are unchanged: a pool below its floor is still usable_now",
    "floor_basis": "where floor_percent came from: reserve_usd (the formula, with the default reserve_usd or a provider's own) | config (a [floors.providers.<provider>] or [floors.pool_families.<family>] percent fixed it) | default (no positive numeric plan price known, or a prepaid pool such as openai_api, so default_percent)",
    "floor_by_pool_family": "account level, only when one of its pool families has its own floor rule (a [floors.pool_families.<family>] override or a prepaid family such as openai_api): {pool_family: {floor_percent, floor_basis}}; the routing entries of those families take their floor from it, the account's floor_percent stays for its other pools",
    "headroom_above_floor_percent": "headroom_percent - floor_percent: how far the pool is above its advisory floor, negative below it; null when headroom_percent is null",
    "projected_remaining_percent": "window of 5 hours or less: remaining_percent minus the window's average burn so far (used / elapsed) carried from the reading's collected_at to read time, floored at 0; absent when the reading is under 2 minutes old, the window is under 5% elapsed, idle, exhausted or has reset since. Under 5 makes the window depleted (unavailable reason projected_empty)",
    "projected_exhausted_at": "window of 5 hours or less: when the window's average burn would empty it, absent when that is after resets_at; on a routing entry the earliest across its windows",
    "projected_headroom_percent": "routing entry: least headroom across its windows with projected_remaining_percent in place of a measured value where present; headroom_percent stays the measurement. projected_headroom_above_floor_percent subtracts floor_percent",
    "carried_forward": "account: true when a full sample skipped this provider for sampler cadence/backoff and the row was copied from the previous latest.json; its collected_at is the original reading's, so age_seconds/fresh/stale judge it",
    "collector_errors": "--available --json: '<collector>: <message>' for each collector that failed in this sample, so a pool missing from both 'available' and 'unavailable' can be told from one that was never configured; [] when none failed. A provider whose rows were carried forward over a sampler cadence skip keeps its error",
    "burst_overlay": "--available from the cache: providers whose rows came from a burst-tier partial sample newer than latest.json (the sampler's few-minute readings of burning providers); [] when latest.json alone",
    "excluded": "--available only: usable pools the operator ruled out (analysis.excluded_pools), with the reason; never route to them",
    "disabled_services": "operator-disabled providers (config [disabled_services]) with the reason; no rows are collected for them — do not route to or spend them until the operator removes the entry",
    "hidden_pools": "operator-hidden pools (config [hidden_pools]) with the reason; rows are dropped at collection and omitted from human outputs and --available by default",
    "role": "window routing role: ceiling (total umbrella), breakdown (sub-row of a ceiling), or omitted for standalone windows",
    "effective_left_percent": "breakdown sub-row headroom after applying the ceiling: min(own remaining, ceiling remaining)",
    "ceiling_binding": "true when effective_left_percent is lower than the sub-row's own remaining because the ceiling binds",
    "ceiling_headroom_percent": "remaining percent on the ceiling window that caps this sub-row",
    "ceiling_window_id": "window_id of the ceiling row binding this sub-row, when ceiling_binding",
    "context_usage": "ACP context-window fill and this turn's token counts. used/size is the session context, not a 5h or weekly plan. turn_quota is per-turn tokens. Plan windows stay on windows[]",
    "monthly_price": "configured monthly plan price (USD) for this account/provider, honoring per-account overrides and active starts_at/ends_at phases",
    "headroom_usd": "dollar value of the binding window's remaining quota at the configured monthly_price",
    "spent_usd": "dollars already spent from an expiring dollar grant (claude-api), or a pay-as-you-go openai-api meter's organization OpenAI API spend; balance_usd (when known) is dollars left, windows[0].refill_capacity the grant size, windows[0].resets_at its expiry (no refill: unused dollars are lost then). Not usage_credits (an overage wallet)",
    "expires_at": "ISO time an expiring dollar grant lapses (claude-api); unused dollars are lost then. On accounts and on --available pool entries that have one",
    "source": "which reading a Pi API account carries (claude-api uses legacy provider ID omp; openai-api uses pi): codexbar, admin-api (Admin API reading), or operator-override (aiuse set-credits; the console figure, preferred while it is at least as new as CodexBar or CodexBar shows more credits than it, since a grant never grows). Pool entries carry it with observed_at",
    "observed_at": "ISO time of the reading an omp account/pool carries (the override's set time or CodexBar's updatedAt); age_seconds/stale derive from it",
    "superseded_reading": "present on an omp account when an operator override replaced the CodexBar reading: {source, observed_at, balance_usd} of the reading it replaced",
    "superseded_override": "present on an omp account when a fresher CodexBar reading won over an operator override or Admin API reading: {source, observed_at, remaining_usd} of the figure it passed over",
    "reading_expired": "true on an omp account whose CodexBar reading is older than 24h and no override supersedes it: balance and percentages are dropped, so the pool is state unknown and not in --available",
    "api_key_pool": "present on omp API-key route accounts/pools from local credential metadata: source omp_agent_db for Anthropic API keys in agent.db, source omp_models_yml for the OpenAI apiKey route in models.yml. Shape is additive: {usable, reason, enabled_credentials} plus optional provider/credential_source; the pool entry omits available_at, so read it at the top level. Anthropic usable is true when the omp binary exists, an enabled Anthropic api_key credential exists and at least one such key has no active rate-limit block; the shared-Claude-window rate gate can force only that route false. OpenAI usable advertises configured and not disabled, not authenticated: omp on PATH, a non-blank providers.openai.apiKey string in models.yml, and no openai in the same directory config.yml disabledProviders flat string list (config.yaml only when config.yml is absent; a present empty config.yml takes precedence). Missing both config filenames uses defaults; malformed, unreadable, oversized or invalid-shape config fails closed with a sanitized reason. Each YAML read caps at 256 KiB, opens nonblocking and validates the opened descriptor is a regular file (regular symlinks supported). YAML aliases and merge keys are unsupported and rejected before expansion; invalid models mean no OpenAI row. Models follow PI_CONFIG_DIR, OMP_PROFILE (PI_PROFILE fallback), and otherwise PI_CODING_AGENT_DIR with Node path.resolve semantics (no tilde expansion). Explicit empty/default OMP_PROFILE discards an inherited valid PI_PROFILE-derived agent directory but preserves custom overrides. Invalid active profiles suppress the OpenAI row even with an explicit models override. AIUSE_OMP_MODELS_YML overrides models and uses sibling config.yml/config.yaml. Automatic models.yaml fallback and models.json migration are unobserved; select such an existing models file explicitly with AIUSE_OMP_MODELS_YML. No subprocess, key resolution or execution occurs. Project overlays, CLI/runtime flags, extensions and PI_CONFIG_FILES overlays are not observed; failing key commands and unset environment references are not detected. Custom baseUrl retains openai_api. Explicit omp source pins suppress this independent row. The Claude rate gate does not apply to OpenAI. These pools record no balance, so headroom_percent is null (unknown, not 0) and the window state is unknown. Anthropic available_at is the earliest block end once every key is blocked. No spend figure: omp's usage_cost_history is not read",
    "rate_gated_by": "present on omp Claude/Anthropic accounts/pools when every Claude account with observed shared-window data shows a multi-day (weekly/monthly) shared window exhausted with a future reset: those routes spend through the same Claude API account, so credits cannot be used until that window resets regardless of dollars left. It never applies to source omp_models_yml / pool_family openai_api. Carries {provider, account, window_label, resets_at, evidence}; sets usable_now false and available_at to the gate reset. Durable since 2026-10-22: observed evidence (exhausted shared window, or an Anthropic 429 retry-after parsed from omp's logs) is latched in ~/.local/state/aiuse/rate-gates.json and keeps gating until its own reset passes — missing/stale Claude data and headroom blinks no longer ungate omp; window_label is 'shared Claude window (latched)' while a latch holds. See `aiuse gate status`. Short (5h) windows never gate omp — the observed 429 pins the block to the weekly reset (2026-10-21)",
    "burn_before_reset": "on a pool entry whose expiring grant lapses within 21 days while more is left than a bar that is 50% at 10+ days out and slides toward 0 at expiry: {expires_at, days_left, remaining_percent, remaining_usd, suggestion}; spend it before it lapses. Omitted otherwise; remaining_percent semantics are unchanged",
    "requires_operator_approval": "true on an account, --available routing entry or alert the operator gated: an agent must not spend it, route work to it, or recommend burning it without first asking the operator. aiuse only reports it; the agent toolchain's dispatchers refuse such a slice unless the operator approved that run. No account is gated since 2026-10-19 (omp's grant, the Claude API credits, became a normal tier). Omitted when false",
    "credits_label": 'human label of a credits pool whose provider name is a tool name: omp carries "Claude API credits" (the Claude Max plan\'s monthly promotional API grant); pi carries "OpenAI API costs" (organization API spend, not a balance). Omitted when unset',
    "ai_notice": f"the operator gate in words ({OPERATOR_APPROVAL_NOTICE}); present exactly when requires_operator_approval is true",
    "resets_at_carried_from": "present only when resets_at was not measured by this collection: the source dropped the reset, so aiuse carried forward the last one an earlier reading measured ({source, collected_at} of that reading); an estimate, shown as ~. Only carried while still in the future and usage has not fallen since",
}

_GEMINI_SHARED_HINT = "agy models — gemini-* models draw this pool"

_GROK_UNIFIED_HINT = (
    "Unified Grok / X Subscription weekly pool (shared across Grok Bot, Grok Build, "
    "legacy Cursor, Bugbot, and Grok Chat; overflow draws shared prepaid Additional Usage credits)"
)
_CURSOR_GROK_BOT_HINT = (
    "Grok Bot weekly allowance — draws the unified Grok / X Subscription weekly pool "
    "(shared across Grok Bot, Grok Build, legacy Cursor, Bugbot, and Grok Chat; "
    "overflow draws shared prepaid Additional Usage credits)"
)

# (substring, family, models_hint) matched against the lowercased window label,
# first hit wins. Claude families are routing views of one shared pool.
_FAMILY_RULES: dict[str, list[tuple[str, str, str]]] = {
    "grok": [
        ("weekly", "default", _GROK_UNIFIED_HINT),
        ("usage limit", "default", _GROK_UNIFIED_HINT),
        ("plan", "default", _GROK_UNIFIED_HINT),
    ],
    "antigravity": [
        ("claude/gpt", "claude_gpt", "agy models — claude-* / gpt-* models draw this pool"),
        ("claude", "claude_gpt", "agy models — claude-* / gpt-* models draw this pool"),
        ("gemini", "gemini", _GEMINI_SHARED_HINT),
    ],
    # z.ai credits nest: the 5-hour window refreshes on its own clock inside the
    # weekly, so a 5-hour refusal (429 code 1308) must exhaust only that window.
    "zai": [
        ("5-hour", "5h", "z.ai 5-hour credits (refresh five hours after consumption)"),
        ("weekly", "weekly", "z.ai weekly credits"),
    ],
    "claude": [
        ("5-hour", "default", "Claude models without a reported model cap; quota is shared with capped models"),
        ("weekly", "default", "Claude models without a reported model cap; quota is shared with capped models"),
    ],
    "cursor": [
        ("on-demand", "on_demand", "Cursor on-demand dollar cap"),
        (
            "grok-bot",
            "grok_bot",
            _CURSOR_GROK_BOT_HINT,
        ),
        (
            "grok bot",
            "grok_bot",
            _CURSOR_GROK_BOT_HINT,
        ),
        ("auto", "auto", "Cursor Auto/Composer models (breakdown of total)"),
        ("total", "total", "Cursor total monthly usage (ceiling)"),
        ("third party", "third_party", "Cursor third-party models (breakdown)"),
        ("third-party", "third_party", "Cursor third-party models (breakdown)"),
        ("included", "total", "Cursor total monthly usage (legacy label)"),
        ("other", "third_party", "Cursor third-party models (legacy label)"),
    ],
    "omp": [
        (
            "openai api key",
            "openai_api",
            "OpenAI API key in legacy oh-my-pi records (platform credits): openai/gpt-* models",
        ),
        (
            "api key",
            "anthropic_api",
            "Anthropic API key (Console credits): anthropic/claude-* models; spent apart from the Claude plan windows (the shared-window rate gate still applies); balance unknown",
        ),
        (
            "credits",
            "claude",
            "Pi — Claude models via the API; an expiring dollar grant (cloud-session credits), not the Claude plan windows",
        ),
    ],
    "pi": [
        ("credits", "codex_api", "Pi TUI — OpenAI API credits, independent of Codex subscription windows"),
    ],
    "codex": [
        (
            "5-hour",
            "default",
            "Codex subscription window (gpt-6-luna and other ChatGPT-subscription models)",
        ),
        (
            "weekly",
            "default",
            "Codex subscription window (gpt-6-luna and other ChatGPT-subscription models)",
        ),
        (
            "monthly",
            "default",
            "Codex subscription window (gpt-6-luna and other ChatGPT-subscription models)",
        ),
        (
            "openai api credits",
            "openai_api",
            "Codex CLI OpenAI API prepaid credits (API-only models gpt-6.1-sol / gpt-6-astra); independent of the Codex subscription windows",
        ),
    ],
}


def pool_family_id(provider: str, label: str, window_id: str | None = None) -> str | None:
    """Single source of truth for a window's pool_family slug."""
    from aiuse.analysis.pace import cursor_pool_family

    if provider == "cursor":
        family = cursor_pool_family(label, window_id=window_id, provider=provider)
        if family is not None:
            return family
    family, _ = window_family(provider, label, window_id)
    return family


def window_remaining(window: Mapping[str, Any]) -> float | None:
    """Effective remaining percent: remaining if given, else 100 - used."""
    rem = window.get("remaining_percent")
    if rem is not None:
        return float(rem)
    used = window.get("used_percent")
    if used is not None:
        return max(0.0, 100.0 - float(used))
    return None


def window_depleted(window: Mapping[str, Any]) -> bool:
    """True when the window is exhausted, or so near empty that work cannot finish on it.

    A short window whose burn, carried forward to read time, leaves it under
    NEAR_EMPTY_BELOW counts too (``projected_remaining_percent``).
    """
    if window.get("state") in ("exhausted", "blocked"):
        return True
    rem = window_remaining(window)
    if rem is not None and rem < NEAR_EMPTY_BELOW:
        return True
    projected = window.get("projected_remaining_percent")
    return isinstance(projected, (int, float)) and projected < NEAR_EMPTY_BELOW


def window_depleted_by_projection(window: Mapping[str, Any]) -> bool:
    """Depleted only because of the read-time projection, not the measurement."""
    if window.get("state") in ("exhausted", "blocked"):
        return False
    rem = window_remaining(window)
    return window_depleted(window) and not (rem is not None and rem < NEAR_EMPTY_BELOW)


def project_window(window: dict[str, Any], *, read_at: datetime | None, now: datetime) -> None:
    """Set ``projected_remaining_percent`` / ``projected_exhausted_at`` on a short window.

    The rate is the window's average so far (used percent over elapsed time),
    carried from the reading's time to ``now``. Absent for long windows, a
    reading under PROJECTION_MIN_AGE_SECONDS old, the first
    PROJECTION_MIN_ELAPSED_FRACTION of a window, an idle or exhausted window,
    or a window that has reset since the reading.
    """
    window.pop("projected_remaining_percent", None)
    window.pop("projected_exhausted_at", None)
    try:
        minutes = finite_number(window.get("window_minutes"))
        resets = parse_dt(window.get("resets_at"))
        raw_rem = window.get("remaining_percent")
        if raw_rem is not None:
            rem = finite_number(raw_rem)
        else:
            used_measurement = finite_number(window.get("used_percent"))
            rem = max(0.0, 100.0 - used_measurement) if used_measurement is not None else None
        if not isinstance(read_at, datetime) or not isinstance(now, datetime):
            return
        # Treat naive timestamps as UTC, as parse_dt does for ISO strings.
        read_at = (
            read_at.replace(tzinfo=timezone.utc) if read_at.utcoffset() is None else read_at.astimezone(timezone.utc)
        )
        now = now.replace(tzinfo=timezone.utc) if now.utcoffset() is None else now.astimezone(timezone.utc)
        if (
            resets is None
            or rem is None
            or not 0 <= rem <= 100
            or minutes is None
            or not 0 < minutes <= PROJECTION_MAX_WINDOW_MINUTES
            or window.get("state") in ("exhausted", "blocked")
            or now >= resets
        ):
            return
        used = 100.0 - rem
        span = minutes * 60.0
        elapsed = (read_at - (resets - timedelta(seconds=span))).total_seconds()
        age = (now - read_at).total_seconds()
        if (
            used <= 0
            or elapsed <= 0
            or elapsed < span * PROJECTION_MIN_ELAPSED_FRACTION
            or age < PROJECTION_MIN_AGE_SECONDS
        ):
            return
        rate = used / elapsed  # percent per second
        projected = rem - rate * age
        seconds_left = rem / rate
        if not all(math.isfinite(value) for value in (rate, projected, seconds_left)):
            return
        exhausted_at = read_at + timedelta(seconds=seconds_left)
    except (OverflowError, ValueError, OSError, ZeroDivisionError):
        return
    window["projected_remaining_percent"] = round(max(0.0, projected), 1)
    if exhausted_at < resets:
        window["projected_exhausted_at"] = exhausted_at.isoformat()


def _window_family_key(window: Mapping[str, Any]) -> str:
    return str(window.get("pool_family") or "").strip().casefold()


def window_state(window: Mapping[str, Any]) -> str:
    """exhausted | tight | ok | unknown — explicit so nobody computes it."""
    rem = window_remaining(window)
    if rem is None:
        return "unknown"
    if rem <= EXHAUSTED_BELOW:
        return "exhausted"
    if rem < TIGHT_BELOW:
        return "tight"
    return "ok"


_GEMINI_FRONTIER_HINTS = {"argon": "gemini-4-argon* draws this pool"}


def window_family(provider: str, label: str, window_id: str | None = None) -> tuple[str | None, str | None]:
    """(pool_family, models_hint) for split vendors; (None, None) otherwise.

    An Antigravity Gemini frontier window (Argon) is its own family, found by
    its window id or its model name in the label; see ``gemini_pool_family``.
    """
    model = claude_model_scope(label) if provider == "claude" else None
    if model is not None:
        return model.casefold().replace(" ", "_"), f"Claude {model}; also draws shared Claude quota"
    rules = _FAMILY_RULES.get(provider)
    if not rules:
        return None, None
    low = str(label).lower()
    if provider == "antigravity":
        wid = (window_id or "").strip().casefold()
        if "-3p-" in wid or "claude-gpt" in wid or "claude_gpt" in wid:
            return "claude_gpt", "agy models — claude-* / gpt-* models draw this pool"
        if "claude" not in low:
            from aiuse.analysis.pace import gemini_frontier_name

            # Before the label needles: an id that names a frontier model decides even
            # when the label lacks "gemini" (matrix/history keys already do).
            name = gemini_frontier_name(label, window_id)
            if name:
                return f"gemini_{name}", _GEMINI_FRONTIER_HINTS.get(name, f"gemini-*-{name}* draws this pool")
    for needle, family, hint in rules:
        if needle in low:
            return family, hint
    return None, None


def enrich_window(window: dict[str, Any], *, provider: str) -> dict[str, Any]:
    """Add state / headroom_percent (+ pool_family, models_hint) to one window.

    Drops any stale agent-reported markers first so re-enriching a stored
    snapshot after a note expires returns the window to its collector truth.
    """
    window.pop("state_source", None)
    window.pop("agent_reported", None)
    window.pop("measurement_frozen", None)
    window.pop("frozen_span_seconds", None)
    window.pop("frozen_note", None)
    window["state"] = window_state(window)
    window["headroom_percent"] = window_remaining(window)
    for key in ("quota_scope", "shared_pool_family", "max_share_of_parent_percent"):
        window.pop(key, None)
    if provider == "claude":
        model = claude_model_scope(str(window.get("label") or ""))
        window["quota_scope"] = "model_sublimit" if model else "shared"
        if model:
            window["shared_pool_family"] = "default"
            if model.casefold() == "fable":
                window["max_share_of_parent_percent"] = 50.0
    wid = str(window.get("window_id") or "").strip().casefold()
    if provider == "copilot" and wid == COPILOT_COMPLETIONS_WINDOW_ID:
        window["quota_scope"] = "informational"
    if provider == "antigravity" and window.get("label"):
        from aiuse.analysis.pace import canonical_gemini_label

        window["label"] = canonical_gemini_label(str(window["label"]), wid or None)
    family = pool_family_id(provider, str(window.get("label") or ""), wid or None)
    if family is not None:
        window["pool_family"] = family
    if provider == "cursor":
        if wid == "cursor-grok-bot" or family == "grok_bot":
            window["models_hint"] = _CURSOR_GROK_BOT_HINT
        elif family in ("auto", "third_party"):
            window["quota_scope"] = "model_sublimit"
            window["shared_pool_family"] = "total"
            window["role"] = "breakdown"
        elif family == "total":
            window["role"] = "ceiling"
        elif family == "on_demand":
            window["models_hint"] = "Cursor on-demand dollar cap"
    _, hint = window_family(provider, str(window.get("label") or ""), wid or None)
    # Antigravity's hint follows its family, so a stored pre-1.5 snapshot re-enriched
    # here swaps the Argon window's old "gemini-*" hint for its own.
    stored_hint = window.get("models_hint")
    obsolete_omp_hint = provider == "omp" and isinstance(stored_hint, str) and stored_hint.startswith("omp TUI")
    if hint is not None and (stored_hint is None or provider == "antigravity" or obsolete_omp_hint):
        window["models_hint"] = hint
    return window


def _is_blocked_note(note: Mapping[str, Any]) -> bool:
    return (
        note.get("state") == "blocked"
        or note.get("refusal_kind") == "spend_limit"
        or bool(note.get("operator_action_required"))
    )


def _window_measured_depleted(window: Mapping[str, Any]) -> bool:
    """True when the window's own measurement or projection is below ``NEAR_EMPTY_BELOW``."""
    rem = window_remaining(window)
    if rem is not None and rem < NEAR_EMPTY_BELOW:
        return True
    projected = window.get("projected_remaining_percent")
    return isinstance(projected, (int, float)) and not isinstance(projected, bool) and projected < NEAR_EMPTY_BELOW


def _depleted_window_reset(window: Mapping[str, Any]) -> datetime | None:
    """Reset clock governing a depleted window's ``available_at``.

    An agent-reported note can close a window whose grant still has balance
    (for example a monthly spend cap resetting Jan 1 while the grant expires
    Jan 8). When the window is not measured depleted, the note's reset governs;
    when both apply, the later reset governs (or ``None`` if the depleted
    window itself has no reset).
    """
    own_reset = parse_dt(window.get("resets_at"))
    reported = window.get("agent_reported")
    reported_reset = parse_dt(reported.get("resets_at")) if isinstance(reported, Mapping) else None
    if window.get("state_source") == "agent-reported" and reported_reset is not None:
        if not _window_measured_depleted(window):
            return reported_reset
        return None if own_reset is None else max(own_reset, reported_reset)
    return own_reset


def _apply_note_to_window(window: dict[str, Any], note: Mapping[str, Any]) -> bool:
    blocked = _is_blocked_note(note)
    target_state = "blocked" if blocked else "exhausted"
    if window.get("state") == "blocked" and not blocked:
        return False
    note_reset = parse_dt(note.get("resets_at"))
    own_reset = parse_dt(window.get("resets_at"))
    existing_reported = window.get("agent_reported")
    existing_reported_reset = (
        parse_dt(existing_reported.get("resets_at")) if isinstance(existing_reported, Mapping) else None
    )
    current_resets = [dt for dt in (own_reset, existing_reported_reset) if dt is not None]
    current_reset = max(current_resets) if current_resets else None
    extends_reset = note_reset is not None and current_reset is not None and note_reset > current_reset
    if window.get("state") == target_state and not extends_reset:
        return False
    if window.get("state") == "exhausted" and not blocked and not extends_reset:
        return False
    window["state"] = target_state
    window["state_source"] = "agent-reported"
    reported: dict[str, Any] = {
        "resets_at": note.get("resets_at"),
        "reason": note.get("reason"),
    }
    for meta_key in ("refusal_kind", "scope", "organization"):
        if note.get(meta_key):
            reported[meta_key] = note[meta_key]
    if blocked:
        if note.get("refusal_kind"):
            window["refusal_kind"] = note["refusal_kind"]
        if note.get("operator_action_required"):
            window["operator_action_required"] = True
            reported["operator_action_required"] = True
    window["agent_reported"] = reported
    return True


def _tune_gemini_hints(windows: list[dict[str, Any]]) -> None:
    """Word the shared Gemini hint after the Gemini frontier windows the account reports.

    A frontier model (Argon) is carved out of ``gemini`` only when the account
    reports its own window; without one (Google AI Ultra) every gemini-* model,
    Argon included, draws the shared pool.
    """
    from aiuse.analysis.pace import GEMINI_FRONTIER_MODEL_PREFIXES

    carved = sorted(
        prefix
        for prefix, name in GEMINI_FRONTIER_MODEL_PREFIXES.items()
        if any(w.get("pool_family") == f"gemini_{name}" for w in windows)
    )
    if not carved:
        return
    hint = f"agy models — gemini-* models (except {', '.join(p + '*' for p in carved)}) draw this pool"
    for window in windows:
        if window.get("pool_family") == "gemini":
            window["models_hint"] = hint


def _reported_families(windows: Iterable[Any]) -> set[str]:
    return {str(w["pool_family"]) for w in windows if isinstance(w, Mapping) and w.get("pool_family")}


def _account_reported_families(account: Mapping[str, Any], windows: Iterable[Any]) -> set[str]:
    """The pool families this ACCOUNT may have: its windows' families, plus Argon unless proven absent.

    ``gemini_argon`` folds into the shared ``gemini`` pool only on positive
    evidence the plan has no Argon window (``aiuse.analysis.argon_evidence``,
    set by ``enrich_snapshot`` as ``_argon_proven_absent``). A window that is
    hidden, unreadable or missing from one reading is not that evidence, so
    an unproven account keeps Argon as a family it may report.
    """
    families = _reported_families(windows)
    if str(account.get("provider") or "") == "antigravity" and not account.get("_argon_proven_absent"):
        families.add("gemini_argon")
    return families


def _note_family(note: Mapping[str, Any], provider: str, reported: set[str]) -> Any:
    """The pool family a note applies to on an account reporting ``reported`` families.

    A refusal log names the model's nominal family (``gemini_argon`` for
    ``gemini-4-argon``); on a plan with no Argon window that model draws the
    shared Gemini pool, so the note belongs to ``gemini`` there.
    """
    family = note.get("pool_family")
    if provider == "antigravity" and isinstance(family, str):
        from aiuse.analysis.pace import collapse_gemini_family

        return collapse_gemini_family(family, reported)
    return family


def _note_scope_matches_account(note: Mapping[str, Any], provider: str, account: Mapping[str, Any] | None) -> bool:
    """Enforce optional workspace/organization scope attached to a refusal note."""
    del provider
    if str(note.get("scope") or "").strip().casefold() == "workspace":
        note_ws = str(note.get("workspace") or "").strip()
        if not note_ws or account is None:
            return False
        acct_ws = account.get("console_workspace") or account.get("workspace")
        return isinstance(acct_ws, str) and bool(acct_ws.strip()) and acct_ws.strip().casefold() == note_ws.casefold()
    org = note.get("organization")
    if isinstance(org, str) and org.strip():
        if account is None:
            return False
        from aiuse.config import omp_organization_label, organization_names_match

        return organization_names_match(org.strip(), omp_organization_label(account))
    return True


def _note_matches_account(note: Mapping[str, Any], provider: str, account: Mapping[str, Any]) -> bool:
    if str(note.get("provider") or "") != provider:
        return False
    if not _note_scope_matches_account(note, provider, account):
        return False
    windows = account.get("windows") or []
    family = _note_family(note, provider, _account_reported_families(account, windows))
    if not family:
        return True
    if provider == "pi" and family == "openai_api" and account.get("source") == OMP_OPENAI_SOURCE:
        return True
    return any(w.get("pool_family") == family for w in windows if isinstance(w, Mapping))


def _note_matches(
    note: Mapping[str, Any],
    provider: str,
    window: Mapping[str, Any],
    reported: set[str] | None = None,
    account: Mapping[str, Any] | None = None,
) -> bool:
    if str(note.get("provider") or "") != provider:
        return False
    if not _note_scope_matches_account(note, provider, account):
        return False
    family = _note_family(note, provider, reported if reported is not None else {str(window.get("pool_family"))})
    if not family:
        return True
    return window.get("pool_family") == family


def enrich_account(
    account: dict[str, Any],
    *,
    collected_at: str | None = None,
    now: datetime | None = None,
    notes: list[Mapping[str, Any]] | None = None,
    threshold_seconds: float = FRESH_THRESHOLD_SECONDS_DEFAULT,
    threshold_by_provider: Mapping[str, float] | None = None,
    query_interval_by_provider: Mapping[str, float] | None = None,
    next_query_at: Callable[[str, float], datetime | None] | None = None,
) -> dict[str, Any]:
    """Add self-describing fields to one account dict (windows enriched too).

    ``query_interval_by_provider`` (provider id -> seconds) is the minimum gap
    between live queries (collectors/throttle.py). A stale reading from a gated
    provider then carries ``refreshable_at``, ``refresh_blocked_by_gate`` and
    ``gate_remaining_seconds``, so a consumer can tell "cannot be re-collected
    yet" from "re-collect now". ``next_query_at(provider, min_interval)`` reads
    the throttle state (the last query's own time, the empty-answer backoff, the
    timeout backoff); without it, or when it knows nothing, the reading's time
    plus the interval stands in.

    ``threshold_by_provider`` (provider id -> seconds) overrides the global
    ``threshold_seconds`` per provider: a fast-draining pool (antigravity) must
    read stale long before the 30-min global limit — its collector legitimately
    serves reused payloads up to its query gate interval old, and a burst can
    empty the pool inside that window (2026-11-12 agy incident).
    """
    now = now or utcnow()
    provider = str(account.get("provider") or "")
    family_hint = (
        "openai_api" if (canonical_provider(provider) == "omp" and account.get("source") == OMP_OPENAI_SOURCE) else None
    )
    if canonical_provider(provider) == "omp" and account.get("cli_binary") in (None, "omp", "pi"):
        account["cli_binary"] = provider_cli_binary(provider, source=account.get("source"))
    if not account.get("vendor"):
        account["vendor"] = provider_vendor(provider, pool_family=family_hint)
    if not account.get("pool_id"):
        account["pool_id"] = provider_pool_id(provider, pool_family=family_hint)
    if not account.get("transports"):
        account["transports"] = provider_transports(provider)
    windows = [w for w in (account.get("windows") or []) if isinstance(w, dict)]
    for window in windows:
        enrich_window(window, provider=provider)
    uc = account.get("usage_credits")
    if isinstance(uc, dict) and provider == "cursor":
        for window in windows:
            if str(window.get("window_id") or "").casefold() != "on-demand":
                continue
            for key in ("used", "limit", "currency"):
                if uc.get(key) is not None:
                    window[key] = uc[key]
            if uc.get("resets_at") and not window.get("resets_at"):
                window["resets_at"] = uc["resets_at"]
    account["windows"] = windows
    if provider == "antigravity":
        _tune_gemini_hints(windows)

    reported_families = _account_reported_families(account, windows)
    for note in notes or []:
        for window in windows:
            if _note_matches(note, provider, window, reported_families, account=account):
                _apply_note_to_window(window, note)
    read_at = parse_dt(account.get("collected_at") or collected_at)
    for window in windows:
        project_window(window, read_at=read_at, now=now)

    applicable = [
        w
        for w in windows
        if w.get("quota_scope") not in {"model_sublimit", "informational"} and w.get("pool_family") != "on_demand"
    ]
    # A prepaid balance (codex's "OpenAI API credits", pool_family openai_api) is its
    # own routing pool: a spent balance must not make the account's headline read
    # exhausted with no reset while the subscription pool serves (2026-12-02: the
    # codex account showed usable_now false, "OpenAI API credits", available_at null
    # with the weekly window at 7% used). Judge the account by its non-prepaid
    # windows when it has any; a prepaid-only account is judged by its balance.
    subscription = [w for w in applicable if _window_family_key(w) not in PREPAID_POOL_FAMILIES]
    if subscription:
        applicable = subscription
    states = [str(w.get("state")) for w in applicable]
    blocked_note = next(
        (n for n in (notes or []) if _is_blocked_note(n) and _note_matches_account(n, provider, account)),
        None,
    )
    if (
        blocked_note is not None
        or any(s in ("exhausted", "blocked") for s in states)
        or any(window_depleted(w) for w in applicable)
    ):
        usable_now: bool | None = False
    elif applicable and any(s != "unknown" for s in states):
        usable_now = True
    else:
        # no windows at all, or every window unknown: no evidence of headroom
        usable_now = False
    key_pool = account.get("api_key_pool")
    if (
        blocked_note is None
        and isinstance(key_pool, dict)
        and account.get("source") in {"omp_agent_db", OMP_OPENAI_SOURCE}
    ):
        # A pool with no measurable balance: the collector's verdict, not window percentages.
        usable_now = bool(key_pool.get("usable"))
    account["usable_now"] = usable_now
    if blocked_note is not None:
        account["state"] = "blocked"
        account["refusal_kind"] = blocked_note.get("refusal_kind") or "spend_limit"
        account["operator_action_required"] = bool(blocked_note.get("operator_action_required", True))
    else:
        account.pop("state", None)
        account.pop("refusal_kind", None)
        account.pop("operator_action_required", None)

    numbered = [w for w in applicable if w.get("headroom_percent") is not None]
    if numbered:
        binding = min(numbered, key=lambda w: float(w["headroom_percent"]))
        account["binding_window"] = str(binding.get("label") or "")
        account["binding_headroom_percent"] = float(binding["headroom_percent"])
    else:
        account["binding_window"] = None
        account["binding_headroom_percent"] = None

    depleted_resets = [_depleted_window_reset(w) for w in applicable if window_depleted(w)]
    reset_times = [t for t in depleted_resets if t is not None]
    if blocked_note is not None:
        account["available_at"] = None
    elif isinstance(key_pool, dict):
        account["available_at"] = key_pool.get("available_at")
    elif len(reset_times) < len(depleted_resets):
        # A depleted window with no parseable reset keeps the pool out for an
        # unknown time: naming another window's reset would claim it is back.
        account["available_at"] = None
    elif reset_times:
        account["available_at"] = max(reset_times).isoformat()
    else:
        account["available_at"] = None

    acct_collected = account.get("collected_at") or collected_at
    limit = _provider_fresh_limit(provider, threshold_seconds, threshold_by_provider)
    if acct_collected:
        account["collected_at"] = acct_collected
        dt = parse_dt(acct_collected)
        if dt:
            # A reading timestamped in the future is clock skew, not time travel:
            # clamp so age never goes negative and the entry reads fresh, not
            # pre-fresh (the envelope's freshness() clamps the same way).
            age = max(0.0, (now - dt).total_seconds())
            account["age_seconds"] = round(age, 1)
            account["fresh"] = age <= limit
            account["stale"] = age > limit
            if account["stale"]:
                account["stale_reason"] = _stale_reason(account, age, limit)
                _apply_refresh_gate(account, provider, dt, now, query_interval_by_provider, next_query_at)
            else:
                account.pop("stale_reason", None)
                for key in _REFRESH_GATE_KEYS:
                    account.pop(key, None)
        else:
            account["age_seconds"] = None
            account["fresh"] = False
            account["stale"] = False
    else:
        account["age_seconds"] = None
        account["fresh"] = False
        account["stale"] = False

    _apply_ceiling_caps(provider, windows)
    return account


_REFRESH_GATE_KEYS = ("refreshable_at", "refresh_blocked_by_gate", "gate_remaining_seconds")


def _apply_refresh_gate(
    account: dict[str, Any],
    provider: str,
    read_at: datetime,
    now: datetime,
    intervals: Mapping[str, float] | None,
    next_query_at: Callable[[str, float], datetime | None] | None = None,
) -> None:
    """Say whether a stale reading can be re-collected yet.

    A gated provider (antigravity: one live query per 15 minutes) serves reused
    payloads. The next allowed query comes from the throttle state: the last
    query's own time plus the interval in force (stretched after repeated empty
    answers), pushed back by a timeout backoff. The reading's time is only a
    stand-in when there is no state (it can lag the query by many minutes, so
    it can name a time that has already passed while the gate is still shut).
    Before the time ``--live`` only returns the same payload; after, it can
    refresh. No interval for the provider: the fields stay absent (an ungated
    provider is simply stale).
    """
    for key in _REFRESH_GATE_KEYS:
        account.pop(key, None)
    if not intervals:
        return
    try:
        interval = float(intervals.get(provider.strip().lower(), 0.0))
    except (TypeError, ValueError):
        return
    if math.isnan(interval) or interval <= 0:
        return
    # inf / 1e20 in query_min_interval would overflow timedelta in every enrichment path.
    from aiuse.config import MAX_QUERY_MIN_INTERVAL

    interval = min(interval, MAX_QUERY_MIN_INTERVAL)
    try:
        refreshable_at = next_query_at(provider.strip().lower(), interval) if next_query_at is not None else None
    except (OSError, OverflowError, ValueError):
        refreshable_at = None
    if refreshable_at is None:
        refreshable_at = read_at + timedelta(seconds=interval)
    remaining = (refreshable_at - now).total_seconds()
    account["refreshable_at"] = refreshable_at.isoformat()
    account["refresh_blocked_by_gate"] = remaining > 0
    account["gate_remaining_seconds"] = round(max(0.0, remaining), 1)


def _provider_fresh_limit(
    provider: str,
    threshold_seconds: float,
    threshold_by_provider: Mapping[str, float] | None,
) -> float:
    """This provider's fresh limit: its mapping entry, else the global limit."""
    if threshold_by_provider:
        key = provider.strip().lower()
        try:
            return float(threshold_by_provider.get(key, threshold_seconds))
        except (TypeError, ValueError):
            return threshold_seconds
    return threshold_seconds


def _stale_reason(account: Mapping[str, Any], age: float, threshold_seconds: float) -> str:
    """Why a reading is stale: its age, and the collector's own note when it skipped or reused a query.

    Dispatchers that refuse a stale pool quote this, so the refusal names the
    cause (a throttled or backed-off collector) rather than just "no fresh reading".
    """
    reason = f"reading is {format_lead(age)} old (fresh limit {format_lead(threshold_seconds)})"
    for note in account.get("notes") or []:
        text = str(note)
        if REUSED_QUERY_NOTE_MARKER in text:
            return f"{reason}; {text}"
    return reason


def _apply_ceiling_caps(provider: str, windows: list[dict[str, Any]]) -> None:
    """Set effective_left_percent and ceiling_* on breakdown sub-rows."""
    ceilings = [w for w in windows if window_is_ceiling(provider, w.get("pool_family"))]
    if not ceilings:
        return
    ceiling_by_family = {str(w.get("pool_family")): w for w in ceilings}
    for ceiling_family, ceiling in ceiling_by_family.items():
        from aiuse.analysis.ceilings import CEILING_FAMILIES

        sub_families = CEILING_FAMILIES.get(provider, {}).get(ceiling_family, frozenset())
        ceiling_left = window_remaining(ceiling)
        if ceiling_left is None:
            continue
        from aiuse.models import classify_window_minutes

        ceiling_duration = classify_window_minutes(ceiling.get("window_minutes"))
        for window in windows:
            family = window.get("pool_family")
            if family not in sub_families:
                continue
            own = window_remaining(window)
            if own is None:
                continue
            effective = min(own, ceiling_left)
            window["effective_left_percent"] = effective
            window["ceiling_headroom_percent"] = ceiling_left
            window["ceiling_window_id"] = ceiling.get("window_id")
            window["ceiling_binding"] = effective < own
            window["role"] = "breakdown"
            if ceiling_duration:
                window["ceiling_duration_kind"] = ceiling_duration
            if effective != own:
                window["headroom_percent"] = effective


_GATE_NOTE_PREFIX = "Rate-gated"


def _apply_shared_rate_gate(accounts: list[dict[str, Any]], *, now: datetime) -> None:
    """Mark omp accounts unspendable while the shared Claude rate window is exhausted.

    omp runs Claude through the account's Claude API access, so the account's
    multi-day shared quota window rate-limits it independently of the dollar
    credits: with the weekly window 100% used, Anthropic answers 429 with
    retry-after pointing at the weekly reset even with most of the grant left
    (2026-10-21). Derivation still gates only on positive evidence — every
    Claude account with observed shared-window data must show an exhausted
    weekly/monthly window with a future reset — but a derived gate is now
    recorded as durable evidence (``aiuse.rate_gates``), and recorded evidence
    keeps gating until its own reset passes: missing Claude data, a stale
    reading, or a headroom blink can no longer silently ungate omp while
    Anthropic is still refusing (2026-10-22, after five display-layer fixes
    regressed one input at a time). 5h windows never gate.
    """
    from aiuse.rate_gates import active_gate, record_evidence

    for account in accounts:
        account.pop("rate_gated_by", None)
        notes = account.get("notes")
        if isinstance(notes, list):
            account["notes"] = [n for n in notes if not str(n).startswith(_GATE_NOTE_PREFIX)]
    omp_accounts = [a for a in accounts if str(a.get("provider") or "") == "omp"]
    gate_targets = [a for a in omp_accounts if a.get("source") != OMP_OPENAI_SOURCE]
    if not gate_targets:
        return
    from aiuse.omp_rate_events import omp_has_active_api_key

    omp_api_key = omp_has_active_api_key(now=now)
    gate_reset: datetime | None = None
    gate_label = ""
    gate_account = ""
    gate_observed: datetime | None = None
    headroom_seen = False
    if not omp_api_key:
        for account in accounts:
            if str(account.get("provider") or "") != "claude":
                continue
            known = [
                w
                for w in account.get("windows") or []
                if isinstance(w, dict)
                and w.get("quota_scope") != "model_sublimit"
                and str(w.get("state") or "unknown") != "unknown"
            ]
            if not known:
                continue
            worst: tuple[Mapping[str, Any], datetime] | None = None
            for window in known:
                if str(window.get("state")) != "exhausted":
                    continue
                duration = classify_window_minutes(window.get("window_minutes"))
                reset = parse_dt(window.get("resets_at"))
                if (
                    duration in ("weekly", "monthly")
                    and reset is not None
                    and reset > now
                    and (worst is None or reset > worst[1])
                ):
                    worst = (window, reset)
            if worst is None:
                # A Claude account with observed shared headroom blocks further
                # *derivation*; recorded evidence below still applies.
                headroom_seen = True
                break
            if gate_reset is None or worst[1] < gate_reset:
                gate_reset = worst[1]
                gate_label = str(worst[0].get("label") or "weekly window")
                gate_account = str(account.get("account") or "")
                gate_observed = parse_dt(account.get("collected_at")) or now
    evidence_text = (
        "every observed Claude account's shared multi-day window is exhausted; "
        "Anthropic 429 retry-after matched this reset (2026-10-21)"
    )
    if headroom_seen:
        gate_reset = None  # derivation is void: an observed account has headroom
    if gate_reset is not None:
        record_evidence(
            "omp",
            resets_at=gate_reset,
            observed_at=gate_observed or now,
            source="claude-shared-window",
            event_id=f"claude-shared-window:{gate_label}:{gate_reset.isoformat()}",
            note=gate_label,
            now=now,
        )
    latch = active_gate("omp", now=now)
    if latch is not None:
        latch_reset = parse_dt(latch.get("resets_at"))
        if latch_reset is not None and (gate_reset is None or latch_reset > gate_reset):
            gate_reset = latch_reset
            gate_label = "shared Claude window (latched)"
            gate_account = ""
            evidence_text = (
                f"durable latch ({latch.get('source')}, observed {latch.get('observed_at')}) — "
                "survives missing/stale Claude readings; see `aiuse gate status`"
            )
    if gate_reset is None:
        return
    reset_iso = gate_reset.isoformat()
    until = format_clock(gate_reset, date=gate_reset - now > timedelta(hours=24))
    for account in gate_targets:
        account["rate_gated_by"] = {
            "provider": "claude",
            "account": gate_account or None,
            "window_label": gate_label,
            "resets_at": reset_iso,
            "evidence": evidence_text,
        }
        account["usable_now"] = False
        account["available_at"] = _gated_available_at(account, gate_reset)
        account.setdefault("notes", []).insert(
            0,
            f"{_GATE_NOTE_PREFIX}: the shared Claude account window ({gate_label}) is exhausted until {until} — "
            "omp spends through the same Claude API account, so credits cannot be used before it resets.",
        )


def _throttle_lookup(config: Mapping[str, Any] | None) -> Callable[[str, float], datetime | None]:
    """``next_query_at(provider, min_interval)`` over the on-disk throttle state, with the configured timeout backoff."""
    from aiuse.collectors.codexbar import DEFAULT_TIMEOUT_BACKOFF_SECONDS
    from aiuse.collectors.throttle import next_query_at

    base = DEFAULT_TIMEOUT_BACKOFF_SECONDS
    collectors = config.get("collectors") if isinstance(config, Mapping) else None
    codexbar = collectors.get("codexbar") if isinstance(collectors, Mapping) else None
    if isinstance(codexbar, Mapping) and "timeout_backoff" in codexbar:
        try:
            base = max(0.0, float(codexbar["timeout_backoff"]))
        except (TypeError, ValueError):
            pass

    def lookup(provider: str, min_interval: float) -> datetime | None:
        return next_query_at(provider, min_interval=min_interval, timeout_backoff=base)

    return lookup


def _apply_argon_evidence(
    snap: Mapping[str, Any],
    accounts: list[dict[str, Any]],
    collected: object,
    *,
    now: datetime,
    record: bool = False,
) -> None:
    """Mark antigravity accounts whose plan is PROVEN to have no Argon-own window.

    Sets the private ``_argon_proven_absent`` marker ``enrich_account`` and the
    frozen-quota pass read; removed again at the end of ``enrich_snapshot``. Only
    the collection path (``record=True``, from ``history.save_snapshot``) writes this
    snapshot's readings into the durable evidence store; every read path just
    looks the stored evidence up.
    """
    from aiuse.analysis.argon_evidence import account_key, record_readings

    for account in accounts:
        account.pop("_argon_proven_absent", None)
    if not any(str(a.get("provider") or "") == "antigravity" for a in accounts):
        return
    proven = record_readings(
        accounts, collected_at=collected, hidden_pools=snap.get("hidden_pools"), now=now, record=record
    )
    for account in accounts:
        if str(account.get("provider") or "") == "antigravity" and proven.get(
            account_key("antigravity", account.get("account"))
        ):
            account["_argon_proven_absent"] = True


def _gated_available_at(account: Mapping[str, Any], gate_reset: datetime) -> str | None:
    """A gated account is usable again when the gate AND its own depleted windows reset.

    The later of the gate's reset and the account's own ``available_at`` (set by
    ``enrich_account`` from its depleted windows), the same maximum the routing
    entry takes. A depleted own window with no reset time leaves it unknown.
    """
    own_windows = [
        w
        for w in account.get("windows") or []
        if isinstance(w, dict) and w.get("quota_scope") != "model_sublimit" and w.get("pool_family") != "on_demand"
    ]
    if any(window_depleted(w) and parse_dt(w.get("resets_at")) is None for w in own_windows):
        return None
    own = parse_dt(account.get("available_at"))
    return (max(gate_reset, own) if own is not None else gate_reset).isoformat()


def apply_shared_rate_gate_to_snapshot(snapshot: Snapshot, *, now: datetime | None = None, record: bool = True) -> bool:
    """Mirror the dict-world omp rate gate onto ``Snapshot`` model accounts.

    Sets ``AccountUsage.rate_gated_by`` and a note on omp accounts so model
    consumers (``--for-chat``, board note surfaces) see the gate without going
    through ``enrich_snapshot``. Same positive-evidence rule and durable latch
    as ``_apply_shared_rate_gate``; returns True when a gate was applied.
    """
    from aiuse.rate_gates import active_gate, record_evidence

    now = now or utcnow()
    omp_rows = [a for a in snapshot.accounts if a.provider == "omp"]
    gate_targets = [a for a in omp_rows if a.source != OMP_OPENAI_SOURCE]
    for account in snapshot.accounts:
        if account.rate_gated_by is not None:
            account.rate_gated_by = None
        if account.notes:
            account.notes = [n for n in account.notes if not str(n).startswith(_GATE_NOTE_PREFIX)]
    if not gate_targets:
        return False
    from aiuse.omp_rate_events import omp_has_active_api_key

    omp_api_key = omp_has_active_api_key(now=now)
    gate_reset: datetime | None = None
    gate_label = ""
    gate_account = ""
    gate_observed: datetime | None = None
    headroom_seen = False
    if not omp_api_key:
        for account in snapshot.accounts:
            if account.provider != "claude":
                continue
            known = [
                w
                for w in account.windows
                if claude_model_scope(w.label) is None
                and (w.remaining_percent is not None or w.used_percent is not None)
            ]
            if not known:
                continue
            worst: tuple[QuotaWindow, datetime] | None = None
            for window in known:
                remaining = window.remaining_percent
                if remaining is None and window.used_percent is not None:
                    remaining = max(0.0, 100.0 - window.used_percent)
                if remaining is None or remaining > EXHAUSTED_BELOW:
                    continue
                duration = classify_window_minutes(window.window_minutes)
                reset = window.resets_at
                if (
                    duration in ("weekly", "monthly")
                    and reset is not None
                    and reset > now
                    and (worst is None or reset > worst[1])
                ):
                    worst = (window, reset)
            if worst is None:
                # Observed shared headroom blocks further derivation; a recorded
                # latch (below) still applies until its own reset passes.
                headroom_seen = True
                break
            if gate_reset is None or worst[1] < gate_reset:
                gate_reset = worst[1]
                gate_label = worst[0].label or "weekly window"
                gate_account = account.account or ""
                gate_observed = account.collected_at or now
    evidence_text = (
        "every observed Claude account's shared multi-day window is exhausted; "
        "Anthropic 429 retry-after matched this reset (2026-10-21)"
    )
    if headroom_seen:
        gate_reset = None  # derivation is void: an observed account has headroom
    if gate_reset is not None and record:
        record_evidence(
            "omp",
            resets_at=gate_reset,
            observed_at=gate_observed or now,
            source="claude-shared-window",
            event_id=f"claude-shared-window:{gate_label}:{gate_reset.isoformat()}",
            note=gate_label,
            now=now,
        )
    latch = active_gate("omp", now=now)
    if latch is not None:
        latch_reset = parse_dt(latch.get("resets_at"))
        if latch_reset is not None and (gate_reset is None or latch_reset > gate_reset):
            gate_reset = latch_reset
            gate_label = "shared Claude window (latched)"
            gate_account = ""
            evidence_text = (
                f"durable latch ({latch.get('source')}, observed {latch.get('observed_at')}) — "
                "survives missing/stale Claude readings; see `aiuse gate status`"
            )
    if gate_reset is None:
        return False
    reset_iso = gate_reset.isoformat()
    until = format_clock(gate_reset, date=gate_reset - now > timedelta(hours=24))
    for account in gate_targets:
        account.rate_gated_by = {
            "provider": "claude",
            "account": gate_account or None,
            "window_label": gate_label,
            "resets_at": reset_iso,
            "evidence": evidence_text,
        }
        account.notes.insert(
            0,
            f"{_GATE_NOTE_PREFIX}: the shared Claude account window ({gate_label}) is exhausted until {until} — "
            "omp spends through the same Claude API account, so credits cannot be used before it resets.",
        )
    return True


def enrich_snapshot(
    snap: dict[str, Any],
    *,
    now: datetime | None = None,
    notes: list[Mapping[str, Any]] | None = None,
    client_limits: Mapping[str, list[dict[str, Any]]] | None = None,
    threshold_seconds: float = FRESH_THRESHOLD_SECONDS_DEFAULT,
    threshold_by_provider: Mapping[str, float] | None = None,
    query_interval_by_provider: Mapping[str, float] | None = None,
    history: list[Mapping[str, Any]] | None = None,
    min_frozen_seconds: float | None = None,
    check_frozen: bool = False,
    acp_log_dir: str | None = None,
    credit_overrides: Mapping[str, Mapping[str, Any]] | None = None,
    config: Mapping[str, Any] | None = None,
    record_argon_evidence: bool = False,
) -> dict[str, Any]:
    """Enrich accounts in place and attach summary_lines / semantics.

    ``record_argon_evidence`` is for the collection path alone (``save_snapshot``, where a
    reading is first collected): it folds this snapshot's antigravity readings into
    the durable Argon evidence store. Read paths leave it False and only look the
    stored evidence up, so re-reading a cached snapshot never advances it.

    ``client_limits`` (provider -> entries, from aiuse.client_limits) replaces
    each matching account's ``client_limits``; read-time evidence wins over
    whatever a cached snapshot carried.

    ``threshold_by_provider`` (provider id -> seconds) overrides the global
    ``threshold_seconds`` per account; when omitted it is read from
    ``config['analysis']['fresh_threshold_seconds_by_provider']`` so every
    enrichment path (read, save, serve) applies the same per-pool limits.

    When ``check_frozen`` is true, identical ``used_percent`` values that span
    ``min_frozen_seconds`` of ``history`` (or recent on-disk snapshots when
    ``history`` is omitted) mark the window ``measurement_frozen`` only if an
    acp-run turn spent that provider/pool during the flat span — idle flats
    stay routable. Production ``--json`` / ``--available`` / serve enable this;
    unit tests leave it off (or pass a temp ``acp_log_dir``) so they stay hermetic.
    """
    now = now or utcnow()
    if threshold_by_provider is None and isinstance(config, Mapping):
        analysis_cfg = config.get("analysis")
        if isinstance(analysis_cfg, Mapping):
            threshold_by_provider = analysis_cfg.get("fresh_threshold_seconds_by_provider")
    if query_interval_by_provider is None:
        from aiuse.collectors.throttle import min_intervals

        # The very table the throttle enforces, so the refresh-gate fields can never
        # disagree with the real gate (an invalid value falls back to the default).
        query_interval_by_provider = min_intervals(config)
    throttle_next_query = _throttle_lookup(config)
    if credit_overrides is not None or any(
        isinstance(a, dict) and a.get("provider") in ("omp", "pi") for a in snap.get("accounts") or []
    ):
        from aiuse.credits_override import apply_credit_overrides

        apply_credit_overrides(snap, credit_overrides, now=now, config=config)
    accounts = [a for a in (snap.get("accounts") or []) if isinstance(a, dict)]
    apply_operator_gates_dict(snap, config)
    collected = snap.get("collected_at")
    plans_cfg = (
        config.get("plans") if isinstance(config, Mapping) and isinstance(config.get("plans"), Mapping) else None
    )
    analysis_cfg_map = (
        config.get("analysis") if isinstance(config, Mapping) and isinstance(config.get("analysis"), Mapping) else None
    )
    waking_hours = float(analysis_cfg_map.get("waking_hours_per_day", 16.0)) if analysis_cfg_map else 16.0
    if plans_cfg is not None:
        from aiuse.config import plan_monthly_price
    _apply_argon_evidence(snap, accounts, collected, now=now, record=record_argon_evidence)
    floors_cfg = config.get("floors") if isinstance(config, Mapping) else None
    for account in accounts:
        account.pop("measurement_frozen", None)
        if plans_cfg is not None:
            price = plan_monthly_price(
                plans_cfg,
                str(account.get("provider") or ""),
                account.get("account"),
                now=now,
                reported_plan=account.get("plan"),
            )
            if price is not None:
                account["monthly_price"] = price
                account["_waking_hours_per_day"] = waking_hours
            else:
                account.pop("monthly_price", None)
        floor_percent, floor_basis = resolve_floor(
            floors_cfg,
            str(account.get("provider") or ""),
            account.get("monthly_price"),
        )
        account["floor_percent"] = floor_percent
        account["floor_basis"] = floor_basis
        enrich_account(
            account,
            collected_at=collected,
            now=now,
            notes=notes,
            threshold_seconds=threshold_seconds,
            threshold_by_provider=threshold_by_provider,
            query_interval_by_provider=query_interval_by_provider,
            next_query_at=throttle_next_query,
        )
        _apply_family_floors(account, floors_cfg)
        if client_limits is not None:
            limits = client_limits.get(str(account.get("provider") or ""))
            if limits:
                account["client_limits"] = [dict(entry) for entry in limits]
                cli_limited = any(
                    isinstance(entry, Mapping) and entry.get("client") == "cli" and entry.get("state") == "limited"
                    for entry in limits
                )
                if cli_limited:
                    account["transport_status"] = {
                        "cli": {"usable": False, "state": "limited"},
                        "acp": {
                            "usable": bool(account.get("usable_now")),
                            "state": "ok" if account.get("usable_now") else "exhausted",
                        },
                    }
            else:
                account.pop("client_limits", None)
                account.pop("transport_status", None)
    _apply_shared_rate_gate(accounts, now=now)
    pace_now = parse_dt(collected) or now
    for account in accounts:
        quota_windows = []
        for window in account.get("windows") or []:
            if not isinstance(window, dict):
                continue
            quota = QuotaWindow(
                label=str(window.get("label") or ""),
                used_percent=window.get("used_percent"),
                remaining_percent=window.get("remaining_percent"),
                resets_at=parse_dt(window.get("resets_at")),
                window_minutes=window.get("window_minutes"),
                window_id=window.get("window_id"),
            )
            quota_windows.append(quota)
            pct, early = window_pace(quota, pace_now)
            window["pace_percent"] = pct
            window["pace_ratio"] = window_pace_ratio(quota, pace_now)
            window["pace_early"] = early
        headline_windows = [
            w
            for w in quota_windows
            if w.window_id != COPILOT_COMPLETIONS_WINDOW_ID
            and not cursor_breakdown_window(w, provider=str(account.get("provider") or ""))
        ]
        ovr_pct, ovr_early = overall_pace(headline_windows, pace_now)
        account["overall_pace_percent"] = ovr_pct
        account["overall_pace_early"] = ovr_early
    snap["accounts"] = accounts
    if check_frozen:
        from aiuse.analysis.frozen_quota import DEFAULT_MIN_FROZEN_SECONDS, apply_frozen_measurements

        frozen_s = DEFAULT_MIN_FROZEN_SECONDS if min_frozen_seconds is None else float(min_frozen_seconds)
        apply_frozen_measurements(
            snap,
            now=now,
            history=history,
            min_frozen_seconds=frozen_s,
            log_dir=acp_log_dir,
        )
    refresh_routing_policy(snap, config, now=now)
    for account in accounts:
        account.pop("_waking_hours_per_day", None)
        account.pop("_argon_proven_absent", None)
    snap["semantics"] = dict(SEMANTICS)
    # Snapshots written before this field existed have no key; every reader
    # can rely on it being present (empty = nothing disabled).
    snap.setdefault("disabled_services", {})
    snap.setdefault("hidden_pools", {})
    if notes:
        snap["agent_notes"] = [
            {
                "provider": n.get("provider"),
                "pool_family": n.get("pool_family"),
                "resets_at": n.get("resets_at"),
                "reason": n.get("reason"),
                "source": "agent-reported",
                **({"state": n["state"]} if n.get("state") else {}),
                **({"refusal_kind": n["refusal_kind"]} if n.get("refusal_kind") else {}),
                **({"operator_action_required": True} if n.get("operator_action_required") else {}),
                **({"usable_now": n["usable_now"]} if "usable_now" in n else {}),
            }
            for n in notes
        ]
    return snap


def freshness(
    collected_at: str | None,
    *,
    now: datetime | None = None,
    threshold_seconds: float = FRESH_THRESHOLD_SECONDS_DEFAULT,
) -> dict[str, Any]:
    """Read-time age/fresh pair for a snapshot's collected_at."""
    now = now or utcnow()
    dt = parse_dt(collected_at)
    if dt is None:
        return {"age_seconds": None, "fresh": False}
    age = max(0.0, (now - dt).total_seconds())
    return {"age_seconds": round(age, 1), "fresh": age <= threshold_seconds}


def stale_pool_summaries(entries: list[Mapping[str, Any]]) -> list[dict[str, Any]]:
    """Compact identity rows for usable-now entries past their pool's fresh limit.

    These are the pools an orchestrator must not trust from this envelope: the
    reading is old enough (per-provider limit, see enrich_account) to hide a
    burst drain — re-collect (--live) before routing on them.
    """
    out: list[dict[str, Any]] = []
    for entry in entries:
        if not entry.get("usable_now") or entry.get("fresh"):
            continue
        summary: dict[str, Any] = {
            "provider": entry.get("provider"),
            "account": entry.get("account"),
            "pool_family": entry.get("pool_family"),
            "age_seconds": entry.get("age_seconds"),
        }
        if entry.get("stale_reason"):
            summary["stale_reason"] = entry["stale_reason"]
        for key in _REFRESH_GATE_KEYS:
            if key in entry:
                summary[key] = entry[key]
        out.append(summary)
    return out


def envelope_freshness(
    collected_at: str | None,
    entries: list[Mapping[str, Any]],
    *,
    now: datetime | None = None,
    threshold_seconds: float = FRESH_THRESHOLD_SECONDS_DEFAULT,
) -> dict[str, Any]:
    """Top-level age/fresh for an envelope whose entries route independently.

    ``fresh`` is true only when the snapshot itself is within the global
    threshold AND no usable-now entry is past its own pool's fresh limit
    (per-provider thresholds) — the 2026-11-12 agy incident: the snapshot said
    fresh while its reused antigravity reading was 15-20 min old and the pools
    drained minutes later. ``stale_pools`` names the offenders so a consumer
    can re-collect just those.
    """
    base = freshness(collected_at, now=now, threshold_seconds=threshold_seconds)
    stale = stale_pool_summaries(entries)
    return {**base, "fresh": bool(base["fresh"]) and not stale, "stale_pools": stale}


BURN_BEFORE_RESET_DAYS = 21.0
BURN_BEFORE_RESET_MIN_LEFT_PERCENT = 50.0
# The bar slides down in the last days: 50% at 10+ days out, 25% at 5, 5% at 1.
_BURN_SLIDE_DAYS = 10.0


def _account_expiry(account: Mapping[str, Any]) -> datetime | None:
    """When an expiring dollar grant lapses: ``expires_at``, else the usd window's reset."""
    expiry = parse_dt(account.get("expires_at"))
    if expiry is None:
        for window in account.get("windows") or []:
            if isinstance(window, dict) and window.get("refill_capacity_unit") == "usd":
                expiry = parse_dt(window.get("resets_at"))
                break
    return expiry


def refresh_routing_policy(
    snap: dict[str, Any], config: Mapping[str, Any] | None, *, now: datetime | None = None
) -> None:
    """Refresh spend policy independently of the underlying quota sample."""
    from aiuse.config import operator_gated_pool_families

    now = now or utcnow()
    accounts = [a for a in snap.get("accounts") or [] if isinstance(a, dict)]
    gates = operator_gated_pool_families(config)
    for account in accounts:
        account.pop("operator_gated_pool_families", None)
        families = gates.get(canonical_provider(str(account.get("provider") or "")))
        if families:
            account["operator_gated_pool_families"] = sorted(families)
    apply_monthly_budgets(accounts, config, now=now)
    snap["summary_lines"] = summary_lines(pool_entries(snap, now=now))


def burn_before_reset(
    account: Mapping[str, Any], headroom_percent: float | None, *, now: datetime
) -> dict[str, Any] | None:
    """The nudge for an expiring grant with most of it unspent (see SEMANTICS)."""
    expiry = _account_expiry(account)
    if expiry is None or headroom_percent is None or account.get("balance_usd") is None:
        return None
    days = (expiry - now).total_seconds() / 86400.0
    bar = BURN_BEFORE_RESET_MIN_LEFT_PERCENT * min(1.0, days / _BURN_SLIDE_DAYS)
    if not 0 < days <= BURN_BEFORE_RESET_DAYS or headroom_percent <= bar:
        return None
    days_text = f"{days:.1f}d" if days < 1 else f"{days:.0f}d"
    left = float(account["balance_usd"])
    provider = str(account.get("provider") or "?")
    return {
        "expires_at": expiry.isoformat(),
        "days_left": round(days, 1),
        "remaining_percent": headroom_percent,
        "remaining_usd": left,
        "suggestion": (
            f"{provider}: ↓ ${left:.2f} ({headroom_percent:.0f}% of the grant) expires in {days_text} "
            f"({expiry.date().isoformat()}); use it before it lapses"
        ),
    }


UNAVAILABLE_REASONS = ("exhausted", "near_empty", "projected_empty", "rate_gated", "no_reading")


def _unavailable_detail(
    *,
    windows: list[dict[str, Any]],
    ceiling: list[dict[str, Any]],
    gate: Mapping[str, Any] | None,
    key_pool: Any,
    is_blocked: bool,
    binding_label: str | None,
    available_known: bool = False,
    prepaid_account: bool = False,
) -> dict[str, Any]:
    """Why a pool entry is not usable_now and which window binds, by the usable_now logic.

    ``reason`` is the first that holds: ``rate_gated`` (the omp shared-Claude gate,
    or an API key blocked until a known time), ``exhausted`` (a window at <= 1% left
    or marked exhausted/blocked, including a spent Cursor monthly ceiling),
    ``near_empty`` (a window under NEAR_EMPTY_BELOW left but none exhausted),
    otherwise ``no_reading`` (no measurement to route on, or a frozen one).
    The binding window is the depleted window that resets LAST (the one that
    decides ``available_at``), the gate's window when the gate resets later.

    ``recovery`` says what a null ``available_at`` means, because "no clock" is
    not one thing: ``reset`` (``available_at`` names the time), ``top_up`` (every
    undated depleted window is a prepaid balance: it never resets by itself, only
    adding funds restores it, and re-collecting will not change that),
    ``operator`` (a blocked pool only the operator clears) or ``unknown`` (no
    reset time and no prepaid basis: re-collect with ``--live``).
    """
    depleted = [w for w in windows + ceiling if window_depleted(w)]
    dated: list[tuple[datetime, str]] = []
    for window in depleted:
        reset = _depleted_window_reset(window)
        if reset is not None:
            dated.append((reset, str(window.get("label") or "")))
    if gate:
        gate_reset = parse_dt(gate.get("resets_at"))
        if gate_reset is not None:
            dated.append((gate_reset, str(gate.get("window_label") or "shared Claude window")))
    if gate:
        reason = "rate_gated"
    elif is_blocked or any(w.get("state") in ("exhausted", "blocked") for w in depleted):
        reason = "exhausted"
    elif depleted and all(window_depleted_by_projection(w) for w in depleted):
        reason = "projected_empty"
    elif depleted:
        reason = "near_empty"
    elif isinstance(key_pool, dict) and not key_pool.get("usable") and parse_dt(key_pool.get("available_at")):
        reason = "rate_gated"
    else:
        reason = "no_reading"
    undated = [w for w in depleted if _depleted_window_reset(w) is None]
    if undated:
        # A depleted window with no reset time decides when the pool is back
        # (never): available_at is null and this is the window to blame.
        binding_window: str | None = str(min(undated, key=lambda w: window_remaining(w) or 0.0).get("label") or "")
    elif dated:
        binding_window = max(dated, key=lambda item: item[0])[1]
    elif depleted:
        binding_window = str(min(depleted, key=lambda w: window_remaining(w) or 0.0).get("label") or "")
    else:
        binding_window = binding_label
    if is_blocked:
        recovery = "operator"
    elif available_known:
        recovery = "reset"
    elif undated and all(_window_family_key(w) in PREPAID_POOL_FAMILIES or prepaid_account for w in undated):
        recovery = "top_up"
    else:
        recovery = "unknown"
    return {"reason": reason, "binding_window": binding_window, "recovery": recovery}


def _apply_family_floors(account: dict[str, Any], floors_cfg: Mapping[str, Any] | None) -> None:
    """``floor_by_pool_family``: the floors of the account's pool families that have their own rule.

    A family has its own rule when ``[floors.pool_families.<family>]`` names it or it is a
    prepaid family (``PREPAID_POOL_FAMILIES``); the other families use the account's
    ``floor_percent``, so the map is absent for most accounts.
    """
    account.pop("floor_by_pool_family", None)
    provider = str(account.get("provider") or "")
    families = sorted(
        {
            str(w["pool_family"])
            for w in account.get("windows") or []
            if isinstance(w, Mapping) and w.get("pool_family") and w.get("pool_family") != "default"
        }
    )
    out: dict[str, dict[str, Any]] = {}
    for family in families:
        if has_pool_family_rule(floors_cfg, family):
            percent, basis = resolve_floor(floors_cfg, provider, account.get("monthly_price"), family)
            out[family] = {"floor_percent": percent, "floor_basis": basis}
    if out:
        account["floor_by_pool_family"] = out


def pool_entries(
    snap: Mapping[str, Any],
    *,
    now: datetime | None = None,
    details: list[dict[str, Any]] | None = None,
) -> list[dict[str, Any]]:
    """One entry per (account, pool_family) — the unit an orchestrator routes on.

    ``details``, when given, receives one dict per returned entry (same order):
    ``{reason, binding_window, recovery}`` from ``_unavailable_detail``, for the entries whose
    ``usable_now`` is false (see ``unavailable_pools``).
    """
    now = now or utcnow()
    pools: list[dict[str, Any]] = []
    for account in snap.get("accounts") or []:
        if not isinstance(account, dict):
            continue
        provider = str(account.get("provider") or "")
        by_family: dict[str, list[dict[str, Any]]] = {}
        hints: dict[str, str] = {}
        first_entry = len(pools)
        for window in account.get("windows") or []:
            if not isinstance(window, dict) or window.get("quota_scope") == "informational":
                continue
            family = str(window.get("pool_family") or "default")
            by_family.setdefault(family, []).append(window)
            if window.get("models_hint"):
                hints[family] = str(window["models_hint"])
        # A named account with a collector error still needs an unavailable
        # entry when its collector could not return any quota windows.
        if not by_family and (
            account.get("budget_by_pool_family") or (account.get("account") and account.get("error"))
        ):
            by_family["default"] = []
        for family, windows in by_family.items():
            if family == "on_demand":
                continue
            budget = pool_budget(account, family, now)
            budget_remaining = budget.get("budget_remaining_usd")
            budget_blocked = bool(budget) and (budget_remaining is None or budget_remaining <= 0)
            model_sublimit = provider == "claude" and family != "default"
            family_has_data = any(str(w.get("state") or "unknown") != "unknown" for w in windows)
            shared = by_family.get("default", []) if model_sublimit else windows
            if model_sublimit:
                windows = shared + windows
            # Cursor's auto / third_party pools are breakdowns of the monthly total
            # ceiling: an exhausted ceiling stops them too (the plan rejects the
            # model), whatever their own percentages say. The ceiling's windows
            # judge usability and the reset but are not listed under the entry.
            ceiling = (
                [w for w in by_family.get("total", []) if w.get("state") == "exhausted"]
                if provider == "cursor" and family in ("auto", "third_party")
                else []
            )
            states = [str(w.get("state") or "unknown") for w in windows + ceiling]
            numbered = [w for w in windows if w.get("headroom_percent") is not None]
            # Antigravity's families are independent budgets: a frozen reading in one
            # (Argon) must not zero its siblings, so judge each by its own windows.
            # The account flag stays for account-level consumers and unsplit accounts.
            frozen = any(w.get("measurement_frozen") for w in windows) or (
                not _independent_families(provider, by_family) and bool(account.get("measurement_frozen"))
            )
            gate = account.get("rate_gated_by")
            key_pool = account.get("api_key_pool")
            is_blocked = account.get("state") == "blocked" or any(s == "blocked" for s in states)
            if (
                is_blocked
                or budget_blocked
                or any(s == "exhausted" for s in states)
                or any(window_depleted(w) for w in windows)
                or frozen
                or gate
            ):
                usable: bool | None = False
            elif isinstance(key_pool, dict):
                usable = bool(key_pool.get("usable"))
            elif family_has_data and any(str(w.get("state") or "unknown") != "unknown" for w in shared):
                usable = True
            else:
                usable = False
            depleted_resets = [_depleted_window_reset(w) for w in windows if window_depleted(w)]
            resets = [t for t in depleted_resets if t is not None]
            # A depleted window (own or ceiling) with no parseable reset: unknown.
            undated_depleted = len(resets) < len(depleted_resets) or any(
                window_depleted(w) and _depleted_window_reset(w) is None for w in ceiling
            )
            ceiling_resets = [parse_dt(w.get("resets_at")) for w in ceiling if w.get("resets_at")]
            ceiling_resets = [t for t in ceiling_resets if t is not None]
            # The pool is usable again only when EVERY depleted window (its own, the
            # Cursor monthly ceiling's, the omp shared-Claude gate's) has reset: the
            # latest reset binds (2026-11-21: OpenCode Go read the weekly 11-23 reset
            # while the monthly window stayed out until 11-27).
            gate_reset = parse_dt(gate.get("resets_at")) if gate else None
            pending = resets + ceiling_resets + ([gate_reset] if gate_reset is not None else [])
            if budget_blocked or is_blocked or undated_depleted:
                pool_available: datetime | None = None
            elif pending:
                pool_available = max(pending)
            elif isinstance(key_pool, dict) and not key_pool.get("usable"):
                pool_available = parse_dt(key_pool.get("available_at"))
            else:
                pool_available = None

            def effective_headroom(window: Mapping[str, Any]) -> float:
                headroom = window.get("effective_left_percent")
                if headroom is None:
                    headroom = window.get("headroom_percent")
                share = float(window.get("max_share_of_parent_percent", 100.0)) / 100.0
                if headroom is None:
                    return 0.0
                return float(headroom) * share

            binding = min(numbered, key=effective_headroom) if numbered else None
            nudge = (
                burn_before_reset(account, effective_headroom(binding), now=now)
                if binding is not None and not frozen and not gate and account.get("spent_usd") is not None
                else None
            )
            grant_expiry = _account_expiry(account) if account.get("spent_usd") is not None else None
            monthly_price = account.get("monthly_price")
            headroom_usd: float | None = None
            price_value = finite_number(monthly_price)
            if (
                price_value is not None
                and binding is not None
                and isinstance(binding.get("window_minutes"), int)
                and binding["window_minutes"] > 0
            ):
                from aiuse.analysis.use_or_lose import _compute_value_at_risk

                headroom_usd = round(
                    _compute_value_at_risk(
                        remaining=effective_headroom(binding),
                        window_minutes=int(binding["window_minutes"]),
                        monthly_price=price_value,
                        waking_hours_per_day=float(account.get("_waking_hours_per_day", 16.0)),
                    ),
                    2,
                )
            headroom_percent = effective_headroom(binding) if binding else None
            # The measured headroom stays the headline; the projection says how
            # much is likely left now (the lowest window, measured or projected).
            projected = [w for w in numbered if isinstance(w.get("projected_remaining_percent"), (int, float))]
            projected_headroom: float | None = None
            projected_exhausted_at: str | None = None
            if projected:
                share_of = [
                    min(
                        effective_headroom(w),
                        float(w["projected_remaining_percent"])
                        * float(w.get("max_share_of_parent_percent", 100.0))
                        / 100.0,
                    )
                    if w in projected
                    else effective_headroom(w)
                    for w in numbered
                ]
                projected_headroom = round(min(share_of), 1)
                times = [str(w["projected_exhausted_at"]) for w in projected if w.get("projected_exhausted_at")]
                projected_exhausted_at = min(times, key=lambda t: parse_dt(t) or now) if times else None
            floor_percent = account.get("floor_percent")
            floor_basis = account.get("floor_basis")
            if not isinstance(floor_percent, (int, float)) or floor_basis not in FLOOR_BASES:
                floor_percent, floor_basis = resolve_floor(None, provider, monthly_price)
            family_floors = account.get("floor_by_pool_family")
            own = family_floors.get(family) if isinstance(family_floors, Mapping) else None
            if (
                isinstance(own, Mapping)
                and isinstance(own.get("floor_percent"), (int, float))
                and own.get("floor_basis") in FLOOR_BASES
            ):
                floor_percent, floor_basis = own["floor_percent"], own["floor_basis"]
            elif has_pool_family_rule(None, family):
                floor_percent, floor_basis = resolve_floor(None, provider, monthly_price, family)
            if details is not None and budget_blocked and not is_blocked:
                details.append(
                    {
                        "reason": "no_reading" if budget_remaining is None else "exhausted",
                        "binding_window": "monthly budget",
                        "recovery": "unknown",
                    }
                )
            elif details is not None:
                details.append(
                    _unavailable_detail(
                        windows=windows,
                        ceiling=ceiling,
                        gate=gate if isinstance(gate, Mapping) else None,
                        key_pool=key_pool,
                        is_blocked=is_blocked,
                        binding_label=str(binding.get("label") or "") if binding else None,
                        available_known=pool_available is not None,
                        prepaid_account=str(account.get("billing_kind") or "") in ("prepaid_balance", "payg_api"),
                    )
                    if not usable
                    else {}
                )
            pools.append(
                {
                    "provider": provider,
                    "vendor": provider_vendor(provider, pool_family=family),
                    "pool_id": provider_pool_id(provider, pool_family=family),
                    "account": account.get("account"),
                    "pool_family": family if family != "default" or _vendor_splits(provider) else None,
                    "quota_scope": (
                        "model_sublimit"
                        if model_sublimit
                        else (
                            "ceiling"
                            if provider == "cursor" and family == "total"
                            else "shared"
                            if provider == "claude"
                            else "pool"
                        )
                    ),
                    "transports": (
                        provider_transports("grok")
                        if (provider == "cursor" and family == "grok_bot")
                        else list(account.get("transports") or provider_transports(provider))
                    ),
                    "cli_binary": account.get("cli_binary"),
                    "usable_now": usable,
                    "binding_window": "monthly budget"
                    if budget_blocked and not is_blocked
                    else (str(binding.get("label") or "") if binding else None),
                    "headroom_percent": headroom_percent,
                    "floor_percent": floor_percent,
                    "floor_basis": floor_basis,
                    "headroom_above_floor_percent": (
                        round(headroom_percent - floor_percent, 6) if headroom_percent is not None else None
                    ),
                    **(
                        {
                            "projected_headroom_percent": projected_headroom,
                            "projected_headroom_above_floor_percent": round(projected_headroom - floor_percent, 1),
                        }
                        if projected_headroom is not None
                        else {}
                    ),
                    **({"projected_exhausted_at": projected_exhausted_at} if projected_exhausted_at else {}),
                    **({"monthly_price": monthly_price} if monthly_price is not None else {}),
                    **({"headroom_usd": headroom_usd} if headroom_usd is not None else {}),
                    **(
                        {"shared_pool_family": "default", "headroom_basis": "shared_weekly"}
                        if model_sublimit and family == "fable"
                        else {"shared_pool_family": "default"}
                        if model_sublimit
                        else {}
                    ),
                    "available_at": pool_available.isoformat() if pool_available is not None else None,
                    **({"rate_gated_by": dict(gate)} if gate else {}),
                    **(
                        {"api_key_pool": {k: v for k, v in key_pool.items() if k != "available_at"}}
                        if isinstance(key_pool, dict)
                        else {}
                    ),
                    "models_hint": hints.get(family),
                    **(
                        {"spent_usd": account["spent_usd"], "balance_usd": account.get("balance_usd")}
                        if account.get("spent_usd") is not None
                        else ({"balance_usd": account["balance_usd"]} if account.get("balance_usd") is not None else {})
                    ),
                    **(
                        {"requires_operator_approval": True, "ai_notice": OPERATOR_APPROVAL_NOTICE}
                        if account.get("requires_operator_approval")
                        or family in (account.get("operator_gated_pool_families") or [])
                        else {}
                    ),
                    **(
                        {"source": account["source"]}
                        if account.get("observed_at") or isinstance(key_pool, dict)
                        else {}
                    ),
                    **({"observed_at": account["observed_at"]} if account.get("observed_at") else {}),
                    **({"expires_at": grant_expiry.isoformat()} if grant_expiry is not None else {}),
                    **({"burn_before_reset": nudge} if nudge else {}),
                    "age_seconds": account.get("age_seconds"),
                    "fresh": False if frozen else account.get("fresh"),
                    "stale": True if frozen else account.get("stale"),
                    **({"stale_reason": account["stale_reason"]} if account.get("stale_reason") else {}),
                    **{key: account[key] for key in _REFRESH_GATE_KEYS if key in account},
                    **({"collected_at": account["collected_at"]} if account.get("collected_at") else {}),
                    **({"measurement_frozen": True} if frozen else {}),
                    **({"client_limits": account["client_limits"]} if account.get("client_limits") else {}),
                    **({"transport_status": account["transport_status"]} if account.get("transport_status") else {}),
                    **(
                        {
                            "state": "blocked",
                            "refusal_kind": account.get("refusal_kind") or "spend_limit",
                            "operator_action_required": True,
                        }
                        if is_blocked
                        else {}
                    ),
                    "windows": windows,
                    **budget,
                }
            )
        if provider == "claude":
            _attach_model_sublimits(pools[first_entry:])
        elif provider == "cursor":
            _attach_sibling_pools(account, pools[first_entry:])
    return pools


_CURSOR_POOL_KIND = {
    "total": "monthly ceiling",
    "auto": "monthly Auto/Composer pool",
    "third_party": "monthly third-party (API-rate) pool",
    "on_demand": "on-demand spend cap",
    "grok_bot": "Grok Bot weekly allowance",
}

_CURSOR_GROK_BOT_NOTE = (
    "Draws the unified Grok / X Subscription weekly pool (grok:default), not cursor-agent's legacy monthly "
    "auto / third-party pools (see sibling_pools)"
)


def _sibling_item(
    family: str, windows: list[dict[str, Any]], entry: Mapping[str, Any] | None, *, ceiling_out: bool = False
) -> dict[str, Any]:
    """One other pool of a Cursor account, whatever its state.

    A family with its own routing entry reports that entry's ``usable_now``,
    headroom and reset, so a frozen reading or rate gate reads the same here as
    on the entry; only ``on_demand`` (no entry of its own) is judged from its
    windows.
    """
    numbered = [w for w in windows if window_remaining(w) is not None]
    binding = min(numbered, key=lambda w: window_remaining(w) or 0.0) if numbered else windows[0]
    states = [str(w.get("state") or "unknown") for w in windows]
    state = "exhausted" if "exhausted" in states else str(binding.get("state") or "unknown")
    resets = [parse_dt(w.get("resets_at")) for w in windows if w.get("state") == "exhausted" and w.get("resets_at")]
    resets = [t for t in resets if t is not None]
    if entry is not None:
        usable = bool(entry.get("usable_now"))
        headroom = entry.get("headroom_percent")
        available_at = entry.get("available_at")
        frozen = bool(entry.get("measurement_frozen")) or any(
            w.get("measurement_frozen") for w in entry.get("windows") or []
        )
        reason = (
            "reading frozen"
            if frozen
            else "pool exhausted"
            if state == "exhausted"
            else "monthly total exhausted"
            if ceiling_out
            else "no reading"
            if state == "unknown"
            else "not usable"
        )
    else:
        usable = state not in ("exhausted", "unknown")
        headroom = binding.get("headroom_percent")
        available_at = max(resets).isoformat() if resets else None
        reason = "pool exhausted" if state == "exhausted" else "no reading"
    return {
        "pool_family": family,
        "kind": _CURSOR_POOL_KIND[family],
        "label": binding.get("label"),
        "state": state,
        "usable_now": usable,
        **({} if usable else {"reason": reason}),
        "headroom_percent": headroom,
        "available_at": available_at,
    }


def _attach_sibling_pools(account: Mapping[str, Any], entries: list[dict[str, Any]]) -> None:
    """Name a Cursor account's other pools on each of its routing entries.

    ``--available`` lists only usable pools, and Cursor reports several that
    differ in what spends them: the legacy monthly Auto and third-party pools
    are what ``cursor-agent`` models draw, while ``grok_bot`` draws the unified
    Grok / X Subscription weekly pool (``grok:default``). With the monthly pools
    exhausted the shortlist kept ``cursor`` / ``grok_bot`` at ~80% headroom, so
    a plan-rejected Cursor model still read as usable (2026-11-13). Every Cursor
    entry now carries ``sibling_pools`` (the account's other pools in any state,
    with their own reset) and the Grok Bot entry drops ``cli_binary``:
    ``cursor-agent`` does not spend it. Only the five known Cursor families are
    named, so no upstream text is echoed.
    """
    by_family: dict[str, list[dict[str, Any]]] = {}
    for window in account.get("windows") or []:
        if isinstance(window, dict):
            family = str(window.get("pool_family") or "default")
            if family in _CURSOR_POOL_KIND:
                by_family.setdefault(family, []).append(window)
    by_entry = {str(e.get("pool_family") or "default"): e for e in entries}
    total_out = any(w.get("state") == "exhausted" for w in by_family.get("total", []))
    for entry in entries:
        own = str(entry.get("pool_family") or "default")
        siblings = [
            _sibling_item(f, ws, by_entry.get(f), ceiling_out=total_out and f in ("auto", "third_party"))
            for f, ws in by_family.items()
            if f != own
        ]
        if siblings:
            entry["sibling_pools"] = siblings
        if own != "grok_bot":
            continue
        entry["cli_binary"] = None
        note = _CURSOR_GROK_BOT_NOTE
        out = [s for s in siblings if not s["usable_now"] and s["pool_family"] != "on_demand"]
        if out:
            names = ", ".join(f"{s['pool_family']}{_cap_until(s)} ({s['reason']})" for s in out)
            note += f"; not usable now: {names}"
        base = entry.get("models_hint")
        entry["models_hint"] = f"{base}. {note}" if base else note


def _cap_reason(entry: Mapping[str, Any], state: str) -> str:
    """Why a model cap's entry is not usable: what to tell the operator and agents."""
    if any(w.get("measurement_frozen") for w in entry.get("windows") or []):
        return "reading frozen"
    if state == "exhausted":
        return "cap exhausted"
    if state == "unknown":
        return "no reading"
    return "not usable"


def _attach_model_sublimits(entries: list[dict[str, Any]]) -> None:
    """Name an account's Claude model caps on its shared entry.

    ``--available`` lists only usable pools, so a model cap that is out (Fable's
    own weekly window at 0% left) vanishes as an entry while the shared entry
    stays usable and its hint said "without a reported model cap". Consumers
    then dispatch to the capped model and hit the vendor's 429 (2026-11-10).
    The shared entry now carries ``model_sublimits``, one item per cap whatever
    its state, and its hint names every model whose entry is not usable, each
    with its own reset. ``usable_now: false`` alone means do not route.
    """
    shared = next((e for e in entries if (e.get("pool_family") or "default") == "default"), None)
    if shared is None:
        return
    caps: list[dict[str, Any]] = []
    for entry in entries:
        family = entry.get("pool_family")
        # A family name is upstream text (a paseo window id): never echo one that is
        # not a plain model name into the hint or the terminal.
        if entry is shared or not family or not SAFE_MODEL_SCOPE_RE.fullmatch(str(family)):
            continue
        own = [w for w in entry.get("windows") or [] if w.get("quota_scope") == "model_sublimit"]
        if not own:
            continue
        binding = min(own, key=lambda w: (window_remaining(w) is None, window_remaining(w) or 0.0))
        state = str(binding.get("state") or "unknown")
        usable = bool(entry.get("usable_now"))
        caps.append(
            {
                "pool_family": family,
                "label": binding.get("label"),
                "state": state,
                "usable_now": usable,
                **({} if usable else {"reason": _cap_reason(entry, state)}),
                "headroom_percent": entry.get("headroom_percent"),
                "available_at": entry.get("available_at"),
                **(
                    {"max_share_of_parent_percent": binding["max_share_of_parent_percent"]}
                    if binding.get("max_share_of_parent_percent") is not None
                    else {}
                ),
            }
        )
    if not caps:
        return
    shared["model_sublimits"] = caps
    out = [c for c in caps if not c["usable_now"]]
    if out:
        names = ", ".join(str(c["pool_family"]).title() for c in out)
        parts = "; ".join(model_cap_notice(c) for c in out)
        shared["models_hint"] = (
            f"Claude models except {names}; not usable now: {parts}. "
            "See model_sublimits; the other models draw only the shared quota"
        )


def _cap_until(cap: Mapping[str, Any]) -> str:
    return f" until {cap['available_at']}" if cap.get("available_at") else ""


def model_cap_notice(cap: Mapping[str, Any]) -> str:
    """``Fable until <reset> (cap exhausted)``: one cap's own reset and reason."""
    return f"{str(cap['pool_family']).title()}{_cap_until(cap)} ({cap.get('reason') or 'not usable'})"


def model_cap_line(provider: str, cap: Mapping[str, Any]) -> str:
    """The `--available` text line for a model cap that is not usable."""
    return f"{provider} {cap['pool_family']}: NOT usable now{_cap_until(cap)} ({cap.get('reason') or 'not usable'})"


def sibling_pool_line(provider: str, sibling: Mapping[str, Any]) -> str:
    """The `--available` text line for a sibling pool that is not usable."""
    return (
        f"{provider} {sibling['pool_family']} ({sibling.get('kind')}): NOT usable now"
        f"{_cap_until(sibling)} ({sibling.get('reason') or 'not usable'})"
    )


def _independent_families(provider: str, by_family: Mapping[str, Any]) -> bool:
    """True when the account's pool families are independent quota (antigravity)."""
    return provider == "antigravity" and len(by_family) > 1


def _vendor_splits(provider: str) -> bool:
    return provider in _FAMILY_RULES


def _fmt_pct(value: float | None) -> str:
    if value is None:
        return "?"
    if 0.0 < value < 1.0:
        return "<1"
    return f"{value:.0f}"


def _reset_fragment(resets_at: Any, verb: str = "resets") -> str:
    dt = parse_dt(resets_at)
    if dt is None:
        return ""
    # Local 12-hour time, the same form the watch board uses.
    return f", {verb} {format_clock(dt, date=dt - utcnow() > timedelta(hours=24))}"


def _grant_fragment(pool: Mapping[str, Any], window: Mapping[str, Any]) -> str:
    """``, ↑ $0.73 spent · ↓ $249.27 left of $250.00 plan`` (omp only)."""
    spent = pool.get("spent_usd")
    if spent is None:
        return ""
    text = f", ↑ ${float(spent):.2f} spent"
    left = pool.get("balance_usd")
    if left is not None:
        text += f" · ↓ ${float(left):.2f} left"
        cap = window.get("refill_capacity")
        if cap and window.get("refill_capacity_unit") == "usd":
            text += f" of ${float(cap):.2f} plan"
        else:
            text += " plan"
    return text


def _sublimit_cap_fragment(window: Mapping[str, Any]) -> str:
    """Cap note for model_sublimit rows (Claude Fable vs Cursor ceiling breakdown)."""
    cap = window.get("max_share_of_parent_percent")
    if cap is not None:
        return f" [cap <={cap:g}% of shared weekly]"
    parent = window.get("shared_pool_family")
    if parent == "total":
        duration = window.get("ceiling_duration_kind")
        if duration:
            return f" [cap within {parent} ({duration})]"
        return f" [cap within {parent}]"
    return " [cap within shared weekly]"


def summary_line(pool: Mapping[str, Any]) -> str:
    """`codex 5-hour: EXHAUSTED (100% used / 0% left, resets 15:42); weekly … -> NOT usable now`"""
    provider = str(pool.get("provider") or "?")
    family = pool.get("pool_family")
    lead = f"{provider} {family}" if family else provider
    # The command you actually type, when it is not the provider id: `cursor`
    # opens the editor (the agent is cursor-agent), antigravity is `agy`.
    binary = pool.get("cli_binary")
    if binary and str(binary) != provider:
        lead += f" [{binary}]"
    # A rate-gated grant is not spendable. Leaving the credits window as "ok"
    # made the line read as available before the "NOT usable now" suffix
    # (2026-10-22). The JSON window state stays "ok": the dollars are not
    # exhausted. Only this human line changes.
    rate_gated = isinstance(pool.get("rate_gated_by"), Mapping)
    segments: list[str] = []
    for window in pool.get("windows") or []:
        label = str(window.get("label") or "?")
        state = str(window.get("state") or "unknown")
        used = window.get("used_percent")
        left = window.get("headroom_percent")
        if window.get("headroom_percent") is None and window.get("used_percent") is None:
            segments.append(f"{label}: UNKNOWN (no data)")
            continue
        if used is None and left is not None:
            used = max(0.0, 100.0 - float(left))
        if left is None and used is not None:
            left = max(0.0, 100.0 - float(used))
        word = {"exhausted": "EXHAUSTED", "tight": "TIGHT", "ok": "ok", "unknown": "UNKNOWN"}.get(state, state)
        if rate_gated and word == "ok":
            word = "GATED"
        pace = window.get("pace_percent")
        pace_early = bool(window.get("pace_early"))
        pace_text = f", pace {format_pace(pace, pace_early)}" if pace is not None else ""
        grant = _grant_fragment(pool, window)
        reset = _reset_fragment(window.get("resets_at"), "expires" if grant else "resets")
        seg = f"{label}: {word} ({_fmt_pct(used)}% used / {_fmt_pct(left)}% left{pace_text}{grant}{reset})"
        if window.get("quota_scope") == "model_sublimit":
            seg += _sublimit_cap_fragment(window)
        if window.get("state_source") == "agent-reported":
            seg += " [agent-reported]"
        segments.append(seg)
    line = f"{lead}: " + "; ".join(segments)
    for limit in pool.get("client_limits") or []:
        if isinstance(limit, dict) and limit.get("state") == "limited":
            client = limit.get("cli_binary") or limit.get("client") or "client"
            if limit.get("kind") == "capacity":
                line += f" [{client} model capacity error x{limit.get('failed_attempts', '?')}"
            else:
                line += f" [{client} {limit.get('client') or 'client'} rate-limited: 429 x{limit.get('failed_attempts', '?')}"
            when = parse_dt(limit.get("last_limited_at"))
            if when is not None:
                line += f", last {max(0, int((utcnow() - when).total_seconds() // 60))}m ago"
            line += "; native provider requires fresh quota and client checks]"
    if pool.get("usable_now") is False:
        line += " -> NOT usable now"
    elif all(str(w.get("state")) == "unknown" for w in pool.get("windows") or []):
        line += " -> unknown"
    gate = pool.get("rate_gated_by")
    if isinstance(gate, Mapping):
        gate_dt = parse_dt(gate.get("resets_at"))
        until = _reset_fragment(gate.get("resets_at"), "unlocks") if gate_dt is not None else ""
        line += (
            f" [rate-gated: {gate.get('window_label') or 'shared Claude window'} exhausted{until or ''};"
            " credits cannot be spent before it resets]"
        )
    if pool.get("stale"):
        when = parse_dt(pool.get("collected_at") if isinstance(pool.get("collected_at"), str) else None)
        if when is not None:
            line += " " + format_as_of(when)
        if pool.get("stale_reason"):
            line += f" [stale: {pool['stale_reason']}]"
    if pool.get("budget_usd") is not None:
        remaining = pool.get("budget_remaining_usd")
        line += (
            " [monthly budget: spend unknown]"
            if remaining is None
            else f" [monthly budget: ${remaining:.2f} remaining]"
        )
    if pool.get("requires_operator_approval"):
        line += f" — {OPERATOR_APPROVAL_NOTICE}"
    return line


def summary_lines(pools: Iterable[Mapping[str, Any]]) -> list[str]:
    return [summary_line(p) for p in pools]


def available_pools(snap: Mapping[str, Any]) -> list[dict[str, Any]]:
    """Only usable_now pools, most headroom first — what `--available` prints."""
    pools = [p for p in pool_entries(snap) if p.get("usable_now")]
    pools.sort(key=lambda p: (-(p.get("headroom_percent") or 0.0), str(p.get("provider"))))
    return pools


_UNAVAILABLE_GATE_KEYS = _REFRESH_GATE_KEYS
# A blocked pool (spend limit, operator action) never comes back by itself or by a re-collect.
_UNAVAILABLE_BLOCKED_KEYS = ("state", "refusal_kind", "operator_action_required")


def unavailable_pools(
    snap: Mapping[str, Any],
    *,
    now: datetime | None = None,
    show_total_rows: bool = False,
    exclusions: Mapping[str, Any] | None = None,
    wanted: Callable[[Mapping[str, Any]], bool] | None = None,
) -> list[dict[str, Any]]:
    """The pools ``--available`` does not list: one item per entry with ``usable_now`` false.

    Mirrors the shortlist's filters so the two lists partition the routable
    pools: hidden ceiling (``total``) rows are dropped unless
    ``show_total_rows``, a pool the operator ruled out
    (``analysis.excluded_pools``, ``[disabled_services]``) is dropped (it is
    listed under ``excluded`` only when it is usable), and ``wanted`` applies the
    caller's provider selection. Soonest ``available_at`` first, unknown last.
    """
    details: list[dict[str, Any]] = []
    entries = pool_entries(snap, now=now, details=details)
    detail_by_entry = {id(e): d for e, d in zip(entries, details, strict=True) if not e.get("usable_now")}
    candidates = [e for e in entries if id(e) in detail_by_entry]
    candidates = filter_ceiling_pools(candidates, show_total_rows=show_total_rows)
    if wanted is not None:
        candidates = [e for e in candidates if wanted(e)]
    kept, _excluded = apply_exclusions(candidates, exclusions)
    items: list[dict[str, Any]] = []
    for entry in kept:
        detail = detail_by_entry[id(entry)]
        items.append(
            {
                "provider": entry.get("provider"),
                "account": entry.get("account"),
                "pool_family": entry.get("pool_family"),
                **({"pool_id": entry["pool_id"]} if entry.get("pool_id") else {}),
                "reason": detail["reason"],
                "binding_window": detail["binding_window"],
                "available_at": entry.get("available_at"),
                "recovery": detail["recovery"],
                "headroom_percent": entry.get("headroom_percent"),
                "floor_percent": entry.get("floor_percent"),
                "floor_basis": entry.get("floor_basis"),
                "headroom_above_floor_percent": entry.get("headroom_above_floor_percent"),
                **{key: entry[key] for key in _UNAVAILABLE_BLOCKED_KEYS if key in entry},
                **{key: entry[key] for key in _UNAVAILABLE_GATE_KEYS if key in entry},
                **{
                    key: entry[key]
                    for key in (*BUDGET_FIELDS, "requires_operator_approval", "ai_notice")
                    if key in entry
                },
                **({"rate_gated_by": entry["rate_gated_by"]} if entry.get("rate_gated_by") else {}),
            }
        )

    def _order(item: Mapping[str, Any]) -> tuple[Any, ...]:
        when = parse_dt(item.get("available_at"))
        return (
            when is None,
            when.timestamp() if when is not None else 0.0,
            str(item.get("provider") or ""),
            str(item.get("account") or ""),
            str(item.get("pool_family") or ""),
        )

    items.sort(key=_order)
    return items


def apply_exclusions(
    pools: Iterable[dict[str, Any]], exclusions: Mapping[str, Any] | None
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Split routing entries into (kept, excluded) by ``analysis.excluded_pools``.

    Keys are ``"provider"`` (every pool of that vendor) or
    ``"provider/pool_family"`` (``default`` names the unsplit pool); values are
    the operator's reason or ``true``. An exclusion is a routing decision, not
    a quota fact: it drops the pool from the shortlist and leaves its numbers
    alone, so the full report still shows the windows.
    """
    rules: list[tuple[str, str | None, str]] = []
    for key, value in (exclusions or {}).items():
        provider, family = parse_pool_rule_key(str(key))
        if not provider:
            continue
        reason = value.strip() if isinstance(value, str) and value.strip() else "excluded by operator"
        rules.append((provider, family, reason))
    kept: list[dict[str, Any]] = []
    excluded: list[dict[str, Any]] = []
    for pool in pools:
        pool_provider = canonical_provider(str(pool.get("provider") or ""))
        pool_family = normalize_pool_family(str(pool.get("pool_family") or "default"))
        match = next(
            (
                r
                for p, f, r in rules
                if window_matches_rule(pool_provider, pool_family, p, f) or (f is None and p == pool_provider)
            ),
            None,
        )
        if match is None:
            kept.append(pool)
        else:
            excluded.append(
                {
                    "provider": pool.get("provider"),
                    "account": pool.get("account"),
                    "pool_family": pool.get("pool_family"),
                    "cli_binary": pool.get("cli_binary"),
                    "headroom_percent": pool.get("headroom_percent"),
                    "reason": match,
                }
            )
    return kept, excluded


def _window_hidden_by_rules(
    provider: str,
    label: str,
    window_id: str | None,
    rules: list[tuple[str, str | None, str]],
) -> str | None:
    family = pool_family_id(provider, label, window_id)
    for rule_provider, rule_family, reason in rules:
        if window_matches_rule(provider, family, rule_provider, rule_family):
            return reason
    return None


def apply_operator_gates_dict(snap: dict[str, Any], config: Mapping[str, Any] | None) -> None:
    """Apply config-declared operator gates onto account dicts without clearing recorded gates."""
    if not isinstance(config, Mapping):
        return
    from aiuse.config import provider_requires_operator_approval

    for account in snap.get("accounts") or []:
        if not isinstance(account, dict):
            continue
        if account.get("requires_operator_approval"):
            account.setdefault("ai_notice", OPERATOR_APPROVAL_NOTICE)
            continue
        provider = str(account.get("provider") or "")
        source = account.get("source")
        collector_name = str(source) if isinstance(source, str) and source else None
        if provider_requires_operator_approval(config, provider, collector_name):
            account["requires_operator_approval"] = True
            account["ai_notice"] = OPERATOR_APPROVAL_NOTICE


def apply_hidden_pools_dict(snap: dict[str, Any], config: dict[str, Any]) -> dict[str, str]:
    """Drop hidden windows from a snapshot dict; return applied hidden_pools map."""
    rules = hidden_pool_rules(config)
    if not rules:
        return {}
    hidden: dict[str, str] = {}
    accounts = snap.get("accounts") or []
    kept_accounts: list[dict[str, Any]] = []
    for account in accounts:
        if not isinstance(account, dict):
            continue
        provider = str(account.get("provider") or "")
        windows = [w for w in (account.get("windows") or []) if isinstance(w, dict)]
        kept_windows: list[dict[str, Any]] = []
        for window in windows:
            reason = _window_hidden_by_rules(
                provider,
                str(window.get("label") or ""),
                window.get("window_id"),
                rules,
            )
            if reason:
                family = pool_family_id(provider, str(window.get("label") or ""), window.get("window_id"))
                key = f"{provider}/{family}" if family else provider
                hidden[key] = reason
            else:
                kept_windows.append(window)
        # A row that arrived with no windows is a status or error line
        # (SIPB). Drop only accounts whose windows were all hidden.
        if windows and not kept_windows and not account.get("balance_usd") and not account.get("credits_remaining"):
            uc = account.get("usage_credits")
            if not (isinstance(uc, dict) and uc.get("used") is not None):
                continue
        account = dict(account)
        account["windows"] = kept_windows
        kept_accounts.append(account)
    snap["accounts"] = kept_accounts
    snap["hidden_pools"] = hidden
    return hidden


def filter_ceiling_pools(
    pools: list[dict[str, Any]],
    *,
    show_total_rows: bool,
) -> list[dict[str, Any]]:
    """Drop ceiling-only pool entries when show_total_rows is false."""
    if show_total_rows:
        return pools
    kept: list[dict[str, Any]] = []
    for pool in pools:
        provider = str(pool.get("provider") or "")
        family = pool.get("pool_family")
        windows = pool.get("windows") or []
        if window_is_ceiling(provider, family) and len(windows) == 1:
            continue
        kept.append(pool)
    return kept
