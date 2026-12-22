# Proposal: Handling "fresh but false exhaustion" (`#68`)

**Status:** Proposal (docs-only; no runtime or schema changes on `main` yet)
**Issue:** `frdminc/aiuse#68` (2026-11-29, `codex` / `openai:codex` and `openai:openai_api`)
**Baseline:** `origin/main` at `1446fca0c9f4a8138072a9a3efd566b515c4a297` (v5.11.3, schema `1.10`)

## Summary

On 2026-11-29 at ~22:02Z, `aiuse --available --live --json` reported both
`openai:codex` (`"Codex weekly quota (2)"`, `available_at: 2026-12-01T10:48:10Z`)
and `openai:openai_api` (`"OpenAI API credits"`) as `exhausted` (`headroom_percent: 0.0`)
with top-level `age_seconds: 2.9` and `fresh: true`. One minute later, a real
`codex/gpt-6.2-astra` request succeeded.

This proposal documents:

1. What public evidence and `main` (`1446fca0`) prove offline versus what still
   needs a raw capture.
2. Which parts of `#68`'s three suggestions `main` already covers (`file:line`).
3. An additive, schema-`1.10`-compatible JSON design for exhaustion provenance
   and `exhausted_unconfirmed`.
4. Strict opt-in rules for any future confirmation probe (never spending quota
   automatically).
5. A concrete test plan and numbered operator decisions.

## Offline Reproduction & Evidence Boundary

### What public evidence proves vs what needs a real capture

| Claim                                                                                                                 | Status                 | Evidence                                                                                                                          |
| --------------------------------------------------------------------------------------------------------------------- | ---------------------- | --------------------------------------------------------------------------------------------------------------------------------- |
| On 2026-11-29, `codex` weekly quota was 100% used at 22:00:28Z and 22:02:24Z, then 2% used at 22:12:48Z after reset.  | Public repo record     | `docs/handoffs/HANDOFF_lead-false-exhaustion-5-8-0_2026-12-02.md:20-27`, `48-53` (notes `codexResetCredits` anchor at 22:02:39Z). |
| Missing `account.collected_at` is silently backfilled from `snapshot.collected_at` and marked `fresh: true`.          | Proven offline on main | `src/aiuse/analysis/selfdescribe.py:707-719` (Case A below).                                                                      |
| Missing `collected_at` on both account and snapshot still emits `reason: "exhausted"` with `headroom_percent: 0.0`.   | Proven offline on main | `src/aiuse/analysis/selfdescribe.py:731-734`, `1512-1513` (Case B below).                                                         |
| A stale account (40m old) inside a fresh snapshot (2.9s old) loses its freshness fields in `unavailable[]`.           | Proven offline on main | `src/aiuse/analysis/selfdescribe.py:2245-2268`, `src/aiuse/cli.py:1431` (Case C below).                                           |
| `unavailable[]` omits `source` for rows lacking `observed_at` and `api_key_pool` (including `codex`).                 | Proven offline on main | `src/aiuse/analysis/selfdescribe.py:1829-1833`, `2245-2268`.                                                                      |
| Whether `usage.updatedAt` was actually absent in the 2026-11-29T22:02Z CodexBar payload.                              | Needs real capture     | Raw `codexbar usage --provider codex --format json` output is not committed in the repo.                                          |
| Whether CodexBar's HTTP stale-while-revalidate path served an older payload without `updatedAt`.                      | Needs real capture     | `src/aiuse/collectors/codexbar.py:1343-1345` returns payloads without `updatedAt` as-is; live capture needed to confirm.          |
| Exact lag between applying a Codex limit-reset credit and CodexBar advancing `usage.updatedAt` / dropping `used:100`. | Needs real capture     | Only snapshot timestamps (`22:02:24Z` vs `22:12:48Z`) are recorded publicly; sub-minute transition capture does not exist yet.    |

### Minimal offline reproducer

Run from repo root against `origin/main` (`1446fca0`) with no network or cache:

```python
import json
from datetime import datetime, timedelta, timezone

from aiuse.analysis.selfdescribe import (
    available_pools,
    enrich_snapshot,
    envelope_freshness,
    unavailable_pools,
)

NOW = datetime(2026, 11, 29, 22, 2, 27, tzinfo=timezone.utc)
SNAP_TS = (NOW - timedelta(seconds=2.9)).isoformat()
STALE_TS = (NOW - timedelta(seconds=2400)).isoformat()
RESET_TS = "2026-12-01T10:48:10+00:00"


def make_codex_account(collected_at):
    acct = {
        "provider": "codex",
        "account": "example@acct",
        "source": "codexbar",
        "billing_kind": "subscription_window",
        "cli_binary": "codex",
        "windows": [
            {
                "label": "Codex weekly quota (2)",
                "window_id": "secondary",
                "used_percent": 100.0,
                "remaining_percent": 0.0,
                "resets_at": RESET_TS,
                "window_minutes": 10080,
            },
            {
                "label": "OpenAI API credits",
                "window_id": "codex-api-credits",
                "used_percent": None,
                "remaining_percent": 0.0,
                "resets_at": None,
            },
        ],
    }
    if collected_at is not None:
        acct["collected_at"] = collected_at
    return acct


for name, snap_ts, acct_ts in [
    ("A: acct=None, snap=now-2.9s", SNAP_TS, None),
    ("B: acct=None, snap=None", None, None),
    ("C: acct=now-2400s, snap=now-2.9s", SNAP_TS, STALE_TS),
]:
    snap = {"collected_at": snap_ts, "accounts": [make_codex_account(acct_ts)]}
    enrich_snapshot(snap, now=NOW)
    acct = snap["accounts"][0]
    avail = available_pools(snap)
    unavail = unavailable_pools(snap, now=NOW)
    env = envelope_freshness(snap.get("collected_at"), avail, now=NOW)
    print(name, json.dumps({
        "acct": {k: acct.get(k) for k in ("collected_at", "age_seconds", "fresh", "stale", "usable_now")},
        "envelope": env,
        "unavailable": [
            {
                "pool_id": u["pool_id"],
                "reason": u["reason"],
                "headroom_percent": u["headroom_percent"],
                "recovery": u["recovery"],
                "has_fresh_or_collected": any(k in u for k in ("collected_at", "fresh", "stale", "age_seconds")),
            }
            for u in unavail
        ],
    }))
```

Observed output (run via `.venv/bin/python` against `1446fca0`; full pretty-printed
output is in task deliverables). This also reconciles the 2026-12-02 handoff's
note that suggestion 3 "could not be reproduced"
(`HANDOFF_lead-false-exhaustion-5-8-0_2026-12-02.md:63-65`): `unavailable[]` omits
`collected_at`/`fresh`, while `accounts[]` silently gains the snapshot clock.

- **Case A (`acct=None`, `snap=now-2.9s`):** `acct` becomes
  `collected_at: "2026-11-29T22:02:24.100000+00:00"`, `age_seconds: 2.9`,
  `fresh: true`, `stale: false`, `usable_now: false`; `envelope` is
  `{"age_seconds": 2.9, "fresh": true, "stale_pools": []}`; `unavailable[]`
  emits `openai:codex` (`reason: "exhausted"`, `headroom_percent: 0.0`,
  `recovery: "reset"`) and `openai:openai_api` (`reason: "exhausted"`,
  `headroom_percent: 0.0`, `recovery: "top_up"`), both with
  `has_fresh_or_collected: false`.
- **Case B (`acct=None`, `snap=None`):** `acct` has `collected_at: null`,
  `age_seconds: null`, `fresh: false`, `stale: false`, `usable_now: false`;
  `envelope` has `fresh: false`, `age_seconds: null`; both `unavailable[]` rows
  still emit `reason: "exhausted"`, `headroom_percent: 0.0`.
- **Case C (`acct=now-2400s`, `snap=now-2.9s`):** `acct` has `age_seconds: 2400.0`,
  `fresh: false`, `stale: true`, `stale_reason: "reading is 40 minutes old (fresh limit 30 minutes)"`;
  `envelope` is still `{"age_seconds": 2.9, "fresh": true, "stale_pools": []}`;
  both `unavailable[]` rows have `has_fresh_or_collected: false` and drop
  `stale_reason`.

## (a) Coverage Check: `#68`'s Three Suggestions vs `main`

| `#68` suggestion                                                                            | Status on `main` (`1446fca0`) | What exists (`file:line`)                                                                                                                                                                                              | Remaining gap                                                                                                                                                                                                                                                                                                                                                                                                                           |
| ------------------------------------------------------------------------------------------- | ----------------------------- | ---------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- | --------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| 1. Expiry independent of the reported window (`available_at`).                              | Partial (refusal notes only)  | `agent_notes.py:146-157` prunes Paseo refusal notes when the evidence file no longer shows the refusal. `frozen_quota.py:38`, `305-408` flags flat-while-spent readings only after 45m of `acp-run` turns.             | Measured `exhausted` windows stay `reason: "exhausted"` until `resets_at` passes or a collector returns lower `used_percent`. There is no unconfirmed expiry or `exhausted_unconfirmed` reason.                                                                                                                                                                                                                                         |
| 2. Cheap confirmation probe against the pool.                                               | Not covered                   | No runtime probe exists; `cli.py:293-297` `--live` only re-runs collectors (`codexbar`, etc.), never model inference. `cli.py:940-974` probes tool versions and HTTP health only.                                      | No opt-in confirmation command or policy exists. `codexResetCredits` is surfaced only as free-text notes (`codexbar.py:1571-1575`, `1695-1697`).                                                                                                                                                                                                                                                                                        |
| 3. Record provenance; do not let missing `collected_at` claim `exhausted` as `fresh: true`. | Partial (prepaid/account fix) | Schema 1.9 (`selfdescribe.py:646-648`, `1533-1540`) stopped prepaid `openai_api` from tainting `codex` `accounts[]` and added `unavailable[].recovery`. `models.py:859-860` omits null `collected_at` on raw accounts. | `enrich_account` (`selfdescribe.py:707-719`) overwrites missing `account.collected_at` with `snapshot.collected_at`. `pool_entries` (`1829-1833`) drops `source` unless `observed_at`/`api_key_pool`. `unavailable_pools` (`2245-2268`) strips `collected_at`, `fresh`, `stale`, `age_seconds`, `stale_reason`, and `source`. `envelope_freshness` (`cli.py:1431`, `serve.py:159`, `selfdescribe.py:1370`) inspects `available[]` only. |

## (b) Additive JSON Design (Schema `1.10`-Compatible)

All changes below are additive optional keys (or one new closed enum value in
`UNAVAILABLE_REASONS`, matching how `projected_empty` landed under schema `1.10`
in `docs/json-contract.md:153-176`). Existing fields keep their shape; consumers
ignoring new keys see no breaking change.

### 1. New / propagated fields on `unavailable[]` (and `pool_entries`)

| Field                          | Type                                             | Meaning                                                                                                                                                            |
| ------------------------------ | ------------------------------------------------ | ------------------------------------------------------------------------------------------------------------------------------------------------------------------ |
| `source`                       | `string \| null`                                 | Collector id that produced the row (e.g. `"codexbar"`). Always emitted on `unavailable[]`, not gated on `observed_at` or `api_key_pool`.                           |
| `collected_at`                 | `string \| null`                                 | Source measurement timestamp (`usage.updatedAt` for CodexBar). Unchanged pending Open Question 3 before altering `account.collected_at` backfill semantics.        |
| `source_collected_at`          | `string \| null`                                 | Strictly additive upstream timestamp preserved _before_ any snapshot fallback (`null` when the collector reported no `updatedAt`).                                 |
| `collected_at_source`          | `"upstream" \| "snapshot_fallback" \| "missing"` | Provenance of freshness evaluation: `"upstream"` (collector timestamp), `"snapshot_fallback"` (collection run time used), `"missing"` (neither timestamp present). |
| `age_seconds`                  | `number \| null`                                 | Same read-time age as `pool_entries`; `null` when timestamp is missing or unparsable.                                                                              |
| `fresh`                        | `bool`                                           | Same per-provider freshness verdict as `pool_entries` (`false` when missing, unparsable, stale, or frozen).                                                        |
| `stale`                        | `bool`                                           | Same per-provider staleness verdict as `pool_entries` (`false` when missing/unparseable; `true` when older than provider limit or frozen).                         |
| `stale_reason`                 | `string` (omitted when not stale)                | Copied from `pool_entries` when `stale` is `true`.                                                                                                                 |
| `exhaustion_unconfirmed_since` | `string` (ISO-8601, omitted when confirmed)      | Timestamp after which an exhaustion claim stopped being positively confirmed (earliest of missing/stale/horizon expiry).                                           |
| `reset_credits_available`      | `int` (omitted when unknown)                     | Optional structured count from `codexResetCredits.availableCount` (`codexbar.py:1695-1697`); informational only, never alters `usable_now`.                        |

Per `tests/test_unavailable_pools.py:220-249`, implementation MUST simultaneously
document every new key in `SEMANTICS["unavailable"]` and in
`docs/json-contract.md`'s `### unavailable[]` section, and document any new
reason in `SEMANTICS["unavailable_reason"]`.

### 2. New `UNAVAILABLE_REASONS` value: `exhausted_unconfirmed`

Keep `reason` a closed machine-readable enum (snake_case, matching existing
values) instead of `#68`'s free-form string `"exhausted (unconfirmed since <ts>)"`;
put the timestamp in `exhaustion_unconfirmed_since`.

```python
UNAVAILABLE_REASONS = (
    "exhausted", "exhausted_unconfirmed", "near_empty", "projected_empty", "rate_gated", "no_reading"
)
```

`usable_now` stays **`false`** for `exhausted_unconfirmed` (fail closed). A router may treat it as a candidate for inspection or an opt-in probe, never as automatically routable headroom. `recovery` (`reset` / `top_up` / `operator` / `unknown`, `selfdescribe.py:1533-1540`) stays unchanged.

### 3. Reason precedence

Evaluated in `pool_entries()` / `_unavailable_detail()` (`selfdescribe.py:1472-1521`, `1739-1746`):

1. **`budget_blocked and not is_blocked`** (`1739-1746`, unchanged): `"no_reading"` if `budget_remaining is None` else `"exhausted"`, `binding_window: "monthly budget"`, `recovery: "unknown"`.
2. **`rate_gated`** (`gate` present, `1510-1511`): unchanged.
3. **`exhausted` (confirmed)**: `is_blocked`, OR any depleted window with `state_source == "agent-reported"` (direct 429 refusal), OR any depleted window with `state == "exhausted"` whose reading has `collected_at_source == "upstream"`, `fresh == True`, and has not exceeded the unconfirmed horizon.
4. **`exhausted_unconfirmed`**: no item matched (1)–(3), and a depleted window has `state == "exhausted"` with `collected_at_source != "upstream"`, `stale == True` (older than provider limit or frozen), or age > optional `analysis.exhausted_confirm_after_seconds` (default `0`, disabled).
5. **`projected_empty`** (`1514-1515`), then **`near_empty`** (`1516-1517`), then **`rate_gated`** for blocked `api_key_pool` (`1518-1519`), then **`no_reading`** (`1520-1521`): all unchanged.

An unexpired `agent-reported` refusal note or `is_blocked` spend limit **always** stays `exhausted`, preserving fail-closed behavior after real 429s.

## (c) Confirmation Probe: Location, Cost, and Strict Opt-In Rules

A confirmation probe spends real provider quota or money and must **never** run implicitly.

- **Location:** Do **not** embed inference probes in `aiuse --available` (cache or `--live`), `aiuse --json`, `aiuse watch`, `aiuse sample`, or `aiuse serve`. Two valid homes exist:
  - _Recommended:_ a standalone subcommand, `aiuse probe <provider> [--family F] [--account A] --confirm-spend [--allow-metered] [--json]`, isolated from collectors; or
  - leave probing solely in the external fleet dispatcher (which already owns `paseo run`) so `aiuse` stays 100% read-only.
- **Cost & blast radius:** One minimal single-turn prompt (`max_tokens: 1` where supported) on the cheapest model for `(provider, pool_family)`. Subscription pools spend one small turn; metered pools (`openai:openai_api`, `rfab`, `bedrock`) spend USD; `antigravity` risks hitting its 15-minute query gate (`config.py:52`).
- **Strict opt-in guardrails:**
  1. Disabled everywhere by default (`DEFAULT_CONFIG` enables no probes).
  2. Requires explicit `--confirm-spend`; never implied by `--live`, `--available`, or `refresh=1`.
  3. Refuses `[disabled_services]`, `analysis.excluded_pools`, and `requires_operator_approval: true` pools unconditionally.
  4. Refuses `prepaid_balance` / `payg_api` / `openai_api` pools unless `--allow-metered` is also passed.
  5. Enforces a per-`(provider, account, pool_family)` cooldown (default >= 900s) via a lockfile under the throttle state directory, with **zero** automatic retries on timeout or HTTP 429.
  6. Never rewrites `used_percent` or `remaining_percent`. HTTP 429 / refusal writes an `agent-reported` note (`agent_notes.py:50-92`); success writes a short-lived confirmation record (e.g. `probe_ok_at`) clearing unconfirmed exhaustion notes only until the next live read or refusal.
  7. Logs structured audit metadata (timestamp, provider, account, pool family, model, outcome, error class) with no secrets or prompt bodies.

## (d) Test Plan

Fixture helpers reuse `_account` / `_window` / `_snap` from `tests/test_unavailable_pools.py:34-66` (offline, fixed `NOW`, zero network). Place cases 1–9 in `tests/test_false_exhaustion.py`, case 10 in `tests/test_unavailable_pools.py`, and cases 11–12 in `tests/test_probe_opt_in.py`.

| Test name                                                              | Fixture shape / input                                                                                 | Expected assertion                                                                                                          |
| ---------------------------------------------------------------------- | ----------------------------------------------------------------------------------------------------- | --------------------------------------------------------------------------------------------------------------------------- |
| `test_missing_account_timestamp_marks_source_missing_and_unconfirmed`  | `codex` account without `collected_at`, `snap["collected_at"] = NOW - 2.9s`, weekly `remaining: 0.0`. | `source_collected_at is None`, `collected_at_source == "snapshot_fallback"`, `reason == "exhausted_unconfirmed"`.           |
| `test_missing_both_timestamps_emits_unconfirmed`                       | `codex` account with `collected_at=None`, `snap["collected_at"]=None`, weekly `remaining: 0.0`.       | `collected_at_source == "missing"`, `age_seconds is None`, `fresh is False`, `reason == "exhausted_unconfirmed"`.           |
| `test_stale_unavailable_pool_preserves_freshness_fields`               | `codex` account `collected_at = NOW - 2400s`, `snap["collected_at"] = NOW - 2.9s`, weekly `rem: 0.0`. | `unavailable[]` carries `fresh is False`, `stale is True`, `age_seconds == 2400.0`, `stale_reason`, `source == "codexbar"`. |
| `test_fresh_upstream_exhausted_stays_confirmed`                        | `codex` account `collected_at = NOW - 30s`, weekly `remaining: 0.0`, future `resets_at`.              | `collected_at_source == "upstream"`, `fresh is True`, `reason == "exhausted"`.                                              |
| `test_agent_reported_refusal_never_downgrades_to_unconfirmed`          | Missing-timestamp fixture plus active `agent-reported` note (`state_source="agent-reported"`).        | `reason == "exhausted"` (fail closed; never `exhausted_unconfirmed`).                                                       |
| `test_rate_gated_and_blocked_beat_exhausted_unconfirmed`               | Stale `omp` with `rate_gated_by`; stale account with `state="blocked"`.                               | `omp` -> `reason == "rate_gated"`; blocked -> `reason == "exhausted"`, `recovery == "operator"`.                            |
| `test_exhausted_unconfirmed_beats_projected_empty_and_near_empty`      | Stale exhausted monthly + `projected_empty` 5h + `near_empty` weekly on one account.                  | `reason == "exhausted_unconfirmed"`, `binding_window` is the latest-resetting depleted window.                              |
| `test_budget_blocked_bypass_preserved`                                 | Configured monthly budget with `budget_remaining_usd == 0` and stale exhausted window.                | `reason == "exhausted"`, `binding_window == "monthly budget"`, `recovery == "unknown"`.                                     |
| `test_prepaid_recovery_top_up_unchanged_when_unconfirmed`              | `codex` with `OpenAI API credits` (`remaining: 0.0`, `resets_at: None`, no `collected_at`).           | `reason == "exhausted_unconfirmed"`, `available_at is None`, `recovery == "top_up"`.                                        |
| `test_every_item_field_is_documented_in_the_semantics_map`             | Existing parity test extended with new keys and `exhausted_unconfirmed`.                              | Every emitted key exists in `SEMANTICS["unavailable"]` & `docs/json-contract.md`; every reason in `UNAVAILABLE_REASONS`.    |
| `test_probe_refuses_without_confirm_spend_and_never_runs_in_available` | Mock transport raising on any call; invoke `--available --live`, `--json`, `probe codex`.             | Non-zero exit without `--confirm-spend`; transport called 0 times on all non-probe commands.                                |
| `test_probe_respects_operator_gate_metered_flag_and_cooldown`          | Operator-gated pool, `openai_api` without `--allow-metered`, second probe inside 900s cooldown.       | All three refuse before calling transport; 429 records an `agent-reported` note with no retry.                              |

## (e) Open Questions for Operator

1. **Probe ownership:** Should `aiuse` implement `aiuse probe --confirm-spend`
   itself, or remain strictly read-only and leave confirmation probes to the
   external fleet dispatcher?
2. **Trigger for `exhausted_unconfirmed`:** Should `exhausted_unconfirmed` apply
   only to missing/stale timestamps initially, or also enable a time-based
   re-confirmation horizon (`analysis.exhausted_confirm_after_seconds`) for
   fresh-but-long-horizon `exhausted` claims? If the latter, what default (e.g.
   2h, 6h, or 0/disabled)?
3. **`account.collected_at` fallback:** Keep `enrich_account` backfilling
   `account.collected_at` from `snapshot.collected_at` (relying on
   `source_collected_at` + `collected_at_source`), or stop backfilling so
   `account.collected_at` is `null` when the collector omits `updatedAt`?
4. **Top-level envelope `fresh` / `stale_pools`:** Keep `envelope_freshness()`
   scoped strictly to `available[]` (exposing staleness of exhausted rows inside
   `unavailable[]` only), or add a separate top-level `stale_unavailable_pools`
   array?
5. **Routing safety of `exhausted_unconfirmed`:** Confirm `usable_now` remains
   `false` unconditionally (never auto-routed without a fresh reading or probe).
6. **Structured `reset_credits_available`:** Should this proposal also promote
   `codexResetCredits.availableCount` (left open in the 2026-12-02 handoff) to a
   structured field, or track it in a separate PR?
7. **Evidence capture:** On the next Codex limit-reset credit event, can the
   operator capture raw `codexbar usage --provider codex --format json` output
   just before and after reset to verify `usage.updatedAt` presence and lag?
