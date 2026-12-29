# JSON contract (`aiuse --json`)

Stable machine-readable fields for scripts and cron. Prefer these keys over
pretty text parsing.

`aiuse watch` does **not** emit this contract. It is an alternate-screen UI
(exit 0 on quit). Scripts that want JSON should use `aiuse --json` or
`aiuse serve`.

**Related:** exit codes in [README](../README.md#exit-codes); collector timing in
[collector-concurrency.md](collector-concurrency.md); scheduled runs in
[scheduling.md](scheduling.md).

## How to read this (start here — three real failure modes, worked)

These three misreads all happened on 2026-10-03. The 1.1 fields exist so the
next agent cannot repeat them without ignoring data that is right in front of
it. Or skip all of it and call `aiuse --available`.

1. **`used_percent` is the share CONSUMED.** An agent read
   `Codex 5-hour quota: used_percent 100` as "100% free" and dispatched work to
   codex, which failed with a usage-limit error. Decide from
   `remaining_percent` (or its alias `headroom_percent`), or better from the
   explicit `state` — here `state: "exhausted"`, `usable_now: false`,
   `available_at` set to the reset time. Every window in 1.1 carries `state`:
   `exhausted` (≤1% left) | `tight` (<15% left) | `ok` | `unknown`. A window
   under 5% left stays `tight` but also makes `usable_now` false (near empty:
   work cannot finish on it) and its reset becomes `available_at`.

2. **One vendor can hold several independent pools by model family.** agy
   (provider `antigravity`) has a Gemini pool and a separate Claude/GPT pool.
   The Claude/GPT 5-hour window read 0% used at probe time and was exhausted
   ~35 minutes later (one Opus-high review drained it), while Gemini still had
   ~75% left. The agent concluded "agy is exhausted" and moved to another
   vendor. In 1.1 each split-vendor window carries `pool_family`
   (`antigravity`: `gemini` vs `gemini_argon` vs `claude_gpt`;
   `cursor`: `total` / `auto` / `third_party` / `on_demand` / `grok_bot`) plus a `models_hint`
   naming which models draw it. One family `exhausted` does NOT make the
   vendor unusable — retry on the other family before abandoning it.
   Claude is **not** an independent split: `default` represents the shared
   quota, while `fable` is a model cap within that quota. Fable can consume up
   to 50% of the shared weekly budget, not an extra 50%. At overall 85% used
   and Fable 100% used, other models still have the shared 15% left; Fable
   cannot use it. An exhausted shared 5-hour or weekly window blocks Fable
   even when its own cap has headroom.

3. **The fullest window of an account binds.** codex at 5-hour 100% used /
   weekly 35% used is unusable for ~5 hours, but that requires reasoning
   across windows. In 1.1 the account carries `usable_now` (false if any
   applicable shared window is exhausted), `binding_window` (label of the window with the least
   remaining), and `available_at` (latest `resets_at` among depleted
   windows, schema 1.8; the earliest before that). `summary_lines` renders the whole account as one sentence with
   used AND left for every window.

Everything below is also stated inside the output itself: `--json` carries a
`semantics` object mapping each of these field names to its meaning, so a
consumer that never read this document can learn the conventions from the JSON
alone. When data is cached rather than live, `age_seconds` (computed at read
time) and `fresh` (age ≤ the pool's fresh limit) say how old it is — a stale
`ok` can hide a fresh exhaustion, so re-collect (`--live`) before trusting it
for routing. The fresh limit is per provider: `analysis.fresh_threshold_seconds`
(default 1800s) with `analysis.fresh_threshold_seconds_by_provider` overrides
per provider id — `antigravity` ships at 600s because its pools drain fast and
its collector legitimately reuses payloads up to its 900s query gate, so a
burst can empty the pool inside one "fresh" window (2026-11-12 agy incident).
A future `collected_at` is clock skew, clamped to age 0, never a negative age.
A stale pool or account also carries `stale_reason` (additive, schema 1.5): the
age against the pool's fresh limit plus, when a throttled query reused an earlier
payload, the collector's own note. Dispatchers should quote it when they
refuse a stale pool. A stale reading from a gated provider (antigravity: one
live query per 15 minutes) also carries `refreshable_at`,
`refresh_blocked_by_gate` and `gate_remaining_seconds` (additive, ships with
schema 1.8): the gate opens at the throttle's next allowed query time (the last
query's own time plus the interval in force, which stretches to an hour after
repeated empty answers, pushed back by a CodexBar timeout backoff; the reading's
time plus the interval only when there is no throttle state, because a reading's
`updatedAt` can lag the query by 15-30 minutes; a `queried_at` in the future is
clock skew and is ignored, as the gate itself allows a query then), and `--live` before then only
returns the same reused payload. A consumer that
sees `refresh_blocked_by_gate: true` should wait until `refreshable_at` (or
route on other pools) rather than loop on `--live`; `false` means a re-collect
can refresh the reading now. In the `--available` and serve `/v1/snapshot` envelopes,
top-level `fresh` is true only when every usable entry is within its own
pool's limit too, and `stale_pools` (additive, schema 1.5) names the usable
entries that are not: do not route on a stale usable entry without
re-collecting.

## What's new in schema 1.10

Metered routing pools can have a monthly USD budget. The configuration accepts
`[budgets.<provider>]` for the default pool and
`[budgets."provider:pool_family"]` for one family of a split provider.
`monthly_usd` is the configured cap. Set `counter_file` to an absolute local
JSON path (with optional leading `~`) for independently measured consumption.

The counter writer must publish the complete spend for the exact account and
pool from the first instant of the UTC month through `observed_at`. Write a
complete JSON record, then atomically replace the counter file. For example:

```json
{
  "provider": "codex",
  "pool_family": "openai_api",
  "account": "example-account",
  "currency": "USD",
  "complete": true,
  "period_start": "2026-01-01T00:00:00Z",
  "observed_at": "2026-01-12T12:00:00Z",
  "consumed_usd": 12.5
}
```

Use the reported account identifier, including case. The counter must name a
nonempty account and match one unambiguous routing row. Records are valid for
five minutes and only within their UTC billing month. A missing, stale,
future, malformed, incomplete or mismatched counter leaves consumption unknown.

Configured pools expose `budget_usd`, `consumed_usd`, `budget_remaining_usd`,
`budget_basis`, `budget_period_start` and `budget_observed_at` on routing rows
and under the account's `budget_by_pool_family` in the full snapshot.
`budget_basis` is `caller_counter` for accepted measurements or `config` for
a cap alone. With a cap alone, spend, remaining budget and observation time
are null. These fields are omitted for pools without a configured budget.

A configured pool with unknown spend or zero remaining budget is unavailable.
The routing row names `monthly budget` as its binding window and needs fresh
counter evidence before admission. A budget with room still needs usable
provider quota. The counter is a point-in-time input to routing and does not
reserve funds for concurrent launches.

A key like `"cursor:third_party" = true` in `[operator_gated]` applies the
existing `requires_operator_approval` and `ai_notice` fields to that routing
family. Provider-wide gate settings still apply to every pool on that provider.

### Additive (2026-12-24, named collector errors, schema stays 1.10)

- `collector_errors` (top level, `--available --json`): the sample's
  `"<collector>: <message>"` strings, `[]` when none failed. A pool can be
  absent from both `available` and `unavailable` because its collector cannot
  see the account (ClinePass HTTP 404); this names the cause.

### Additive (2026-12-19, sampler cadence skips, schema stays 1.10)

- `accounts[].carried_forward` (cache files): a full sample that skipped a
  provider for sampler cadence/backoff copies that provider's rows from the
  previous `latest.json` instead of dropping them, keeping each row's own
  `collected_at`, so `age_seconds` and `fresh`/`stale` judge it. Rows older
  than twice `sampling.max_empty_probe_interval` are not carried. Carried rows are
  written to `latest.json` only, never to the timestamped history files, and
  are the newest reading per account, including burst samples since the last
  full sample. A cadence
  skip is no longer recorded under `disabled_services`, which means operator
  disabled. Before this, such a provider vanished from `--available` until its
  next full sample (2026-12-19, opencode-go on vps-hub for about an hour).
- The sampler puts a provider on the burst tier as soon as a window of 5 hours
  or less opens (gains a `resets_at`, or starts a new cycle after the last one
  ran out), before it has moved. The status line says `<provider> <window>
opened`.

### Additive (2026-12-19, read-time readings, schema stays 1.10)

`aiuse --available` from the cache read only `latest.json`, a full sample up to
the full-sample interval old, while the sampler's burst tier re-reads burning
providers every few minutes into partial samples. On 2026-12-19 a 47% reading
of a 5-hour OpenCode Go window, 11 minutes old, was routed as +33 above floor
and the provider refused the next request about 5 minutes later.

- `burst_overlay` (top level, `--available --json`): providers whose rows come
  from a burst partial sample newer than `latest.json`, as an open `aiuse
watch` board already shows them; `[]` otherwise. The row's `collected_at` is
  the burst reading's time. `latest.json` is not rewritten.
- `projected_remaining_percent`, `projected_exhausted_at` (windows of 5 hours or
  less): the window's average burn so far carried from `collected_at` to read
  time. Absent for a reading under 2 minutes old, the first 5% of a window, an
  idle, exhausted or since-reset window.
- `projected_headroom_percent`, `projected_headroom_above_floor_percent`,
  `projected_exhausted_at` (routing entries, when any window has a
  projection). `headroom_percent` and `headroom_above_floor_percent` stay the
  measurement.
- A window whose projection is under 5% counts as depleted: the pool is not
  `usable_now`, and `unavailable[].reason` is the new value `projected_empty`
  when the projection alone depletes it (`available_at` is that window's reset).
  `aiuse --available --live` re-measures.

## What's new in schema 1.9

Schema 1.9 is additive in shape; one account-level value changes meaning because it
was misleading.

- **`unavailable[].recovery`** separates "never resets by itself" (a spent prepaid
  balance: Venice, the Codex CLI's OpenAI API credits) from "reset time unknown".
  Both used to read `available_at: null`, which the contract called unknown, so a
  spent prepaid balance looked like a broken reading.
- **A spent prepaid balance no longer decides the account headline.** On
  `accounts[]`, `usable_now`, `binding_window` and `available_at` of an account that
  has subscription windows ignore a `pool_family` `openai_api` window (codex's
  "OpenAI API credits"): it is its own routing pool (`openai:openai_api`, reported
  in `--available`), and with it spent the codex account read
  `usable_now: false`, `binding_window: "OpenAI API credits"`, `available_at: null`
  while the subscription pool served. An account with only prepaid windows is
  judged by them.

## What's new in schema 1.8 (unreleased)

Schema 1.8 is additive in shape; two values change meaning because they were
wrong (`available_at`, the Argon model map).

- **`available_at` is the latest depleted reset.** A pool with several
  depleted windows (exhausted, or under 5% left) is usable again only when
  every one has reset, so `available_at` is the LATEST `resets_at` among them
  (1.1-1.7 reported the earliest, which named a time at which the pool was
  still empty: OpenCode Go read the weekly reset 2026-11-23 while its monthly
  window stayed out until 2026-11-27). A depleted window with no reset time
  makes `available_at` null (the pool's return time is unknown; naming another
  window's reset would claim it is back while that window is still empty; the
  undated window is the unavailable item's `binding_window`); a healthy window
  with a later reset does not extend the wait. omp combines its rate gate's reset (`rate_gated_by.resets_at`) with
  its own depleted windows the same way, and a Cursor entry with the monthly
  ceiling spent waits for the later of the ceiling and its own window.
- **Model-to-pool map derived from the reported windows.** `gemini-4-argon*`
  maps to `gemini_argon` only when the account reports an Argon-own window
  (Google AI Pro did: "Gemini 4 Argon weekly"). On Google AI Ultra, Gemini 4
  Carbon, Neon, Hydrogen and Argon share the one `gemini` pool and no
  per-model window exists, so Argon maps to `gemini`. A recorded Argon refusal
  or ACP turn is folded into `gemini` only on POSITIVE evidence that the account
  has no Argon window: at least 3 consecutive readings over at least 6 hours
  that show the shared Gemini (Flash) window and no Argon window (a partial
  reading without the Gemini window is skipped), kept in
  `~/.local/state/aiuse/argon-evidence.json` (unsalted-hash account keys, pseudonymous not anonymous, no emails;
  `AIUSE_ARGON_EVIDENCE_STORE` overrides the path). Only the COLLECTION path
  writes that file: the sampler and any run that saves a snapshot
  (`history.save_snapshot`, which calls `enrich_snapshot(record_argon_evidence=True)`).
  A cache `--available`, a cache `--json`, the serve endpoints and a screen-only `watch`
  read it without writing (`--available --live`, or `--available` with no `latest.json`, is a
  collection and writes it) (and without creating its directory), a reading
  stamped in the future (clock skew) is skipped, and a corrupt record resets to
  "no evidence", so re-reading one cached snapshot never advances the evidence.
  A window that is hidden
  (`[hidden_pools]`), unreadable or missing from one reading is never that
  evidence, and a hidden `gemini_argon` family counts as reported: until the
  evidence exists the note matches nothing (it never exhausts Flash), and the
  evidence is judged per account, so a Pro account's Argon window does not
  change how an Ultra account folds. See
  [antigravity-pools.md](antigravity-pools.md) and `semantics.model_pool_family`.
- **`refreshable_at`, `refresh_blocked_by_gate`, `gate_remaining_seconds`** on
  a stale reading from a gated provider (antigravity): see "How to read this"
  above and the entry fields below.
- **Per-service floors** (`floor_percent`, `floor_basis`,
  `headroom_above_floor_percent`) on every `--available` entry, `available[]` and
  `unavailable[]` alike: an advisory reserve a consumer keeps unspent, scaled by
  plan value ("Headroom floors" below). `headroom_percent`, `usable_now` and the
  5% near-empty rule are unchanged.
- **`unavailable[]` in the `--available` envelope** (described in full under
  "`aiuse --available`" below): every routing entry that is not `usable_now`,
  is not operator-excluded and is not a hidden ceiling row, with a closed
  `reason` (`exhausted`, `near_empty`, `rate_gated`, `no_reading`), the
  `binding_window`, `available_at` and `headroom_percent`. `available` and
  `excluded` are unchanged.

## What's new in schema 1.7 (2026-11-21)

Schema 1.7 is additive: one new field, `aiuse_version`, so data can be traced
to the aiuse build that collected it and corrected retroactively when that
build is later found to have a bug (how-to:
[data-corrections.md](data-corrections.md)).

- **`aiuse_version`** (`string`, optional/nullable) = `aiuse.__version__` of the
  build that **collected** the readings (not necessarily the build that serves
  or displays them: a cache file keeps its collector's version). Where it
  appears:
  - the top-level envelope of `aiuse --json` (also `--alerts-only` and
    `--flatten`), of `aiuse --available --json`, and of serve `/v1/snapshot`;
  - the `snapshot` object (`snapshot.aiuse_version`);
  - every record persisted under `~/.cache/aiuse/snapshots/` (full samples,
    `latest.json`, and burst samples under `~/.cache/aiuse/samples/`), both top-level and in
    the mirrored `snapshot` object, and every token ledger sample under
    `~/.cache/aiuse/ledger/` (there it is the build that wrote the sample);
  - `aiuse attribute --json`: top-level `aiuse_version` is the build that
    computed the report, and `coverage.collected_by` counts the quota samples
    in range per collecting build (`"unknown"` for records without the field);
  - `aiuse usage-sources --json` and `aiuse gate status --json`: the build that
    produced the (live, not stored) answer.
- **Missing or `null` means unknown.** Records written by 5.1.3 or earlier
  never carry the field, and `--available` reports `null` for such a cache. A
  consumer must never fail on its absence.
- Human output shows the same value: the meta line reads `Collected by aiuse
X.Y.Z at …` (`aiuse ?` when unknown). A snapshot loaded from disk shows the
  version **recorded in it**, never the running build.
- **Test-build label.** A run from a source checkout (`./aiuse-test.sh`, an editable
  install) records `X.Y.Z+git.<short-sha>`, plus `.dirty` when tracked files carry
  uncommitted changes (`+git.unknown` when git cannot answer), a PEP 440 local
  label naming the commit the code is based on. Released wheel, Homebrew and
  pipx installs stay plain `X.Y.Z`. Compare builds on the part before `+`. No
  schema bump: the field stays a string and consumers already treat it as opaque.
- `semantics.aiuse_version` describes the field. `semantics.taxonomy_version`
  stays `"1.6"` (the taxonomy did not change).

## What's new in schema 1.6 (2026-11-16)

Schema 1.6 is an additive taxonomy bridge from TUI-centric names to the 4-axis
`vendor` / `pool_id` / `transports` model (see
[taxonomy-migration-plan.md](taxonomy-migration-plan.md)). Existing `provider`
and `pool_family` fields remain unchanged so consumers keying on them stay
unbroken until Schema 2.0.

- **`vendor`** (`str`) on each `accounts[]` and `--available` / `pool_entries`
  entry: billing authority (`anthropic`, `openai`, `google`, `cursor`, `zai`,
  `clinepass`, `opencode`, `deepseek`, `aws`, `sipb`, …).
- **`pool_id`** (`str`) on each `accounts[]` and `--available` / `pool_entries`
  entry: canonical `<vendor>:<pool_family>` identifier (e.g.
  `anthropic:subscription`, `anthropic:claude_api`, `openai:codex`,
  `openai:openai_api`, `google:gemini_argon`, `cursor:auto`, `opencode:go`,
  `opencode:zen`, `aws:bedrock`).
- **`transports`** (`list[str]`) on each `accounts[]` and `--available` /
  `pool_entries` entry: client harnesses/transports that can spend that pool
  (e.g. `["claude"]`, `["cursor-agent"]`, `["pi"]`).
- **`quota_scope`** on each `--available` / `pool_entries` entry: `pool` |
  `shared` | `model_sublimit` | `ceiling`.
- **`semantics` taxonomy metadata:** `semantics.taxonomy_version = "1.6"`,
  `semantics.provider_to_vendor`, and `semantics.pool_id_map`.
- **`monthly_price` & `headroom_usd`** (`float`, optional): when `[plans]` is configured (including per-account overrides and active `starts_at`/`ends_at` `phases`), emitted on `accounts[]` (`monthly_price`) and `--available` / `pool_entries` (`monthly_price` and `headroom_usd` for the binding window).
- **Display `POOL` / `SCOPE` alignment:** `antigravity` spells out `antigravity` (instead of `agy`); `codex` displays `POOL=openai`, `SCOPE=codex` for the subscription and `SCOPE=api-balance` for the Codex CLI prepaid credit balance; `pi` displays `POOL=openai-api`, `SCOPE=api-spend`; `omp` displays `POOL=claude-api`, `SCOPE=—` (`omp_agent_db` is deprecated and disabled by default); `googledeveloper` displays `POOL=Googledeveloper` and `SCOPE` is the Google account email.

## What's new in schema 1.5 (2026-10-31)

Schema 1.5 is additive: a new `pool_family` value splits Gemini 4 Argon out of
the Flash `gemini` pool.

- **`pool_family: "gemini_argon"`** on the antigravity window CodexBar reports
  as "Gemini 4 Argon weekly" (window id
  `antigravity-quota-summary-gemini-argon-wtu-weekly`; CodexBar has also
  titled it plain "Gemini weekly", so the id wins over the label). A real
  `agy --model gemini-4-argon` call moved only that window, never Gemini weekly
  (Flash), so it is an independent pool. `models_hint`:
  `gemini-4-argon* draws this pool`.
- **Separate rows.** `pool_entries` / `--available` list antigravity
  `gemini` and `gemini_argon` as two entries, each judged by its own windows:
  an exhausted Argon window no longer makes Flash `usable_now: false` (and no
  longer drops it from `--available`), and an exhausted Flash window no longer
  hides Argon. The matrix shows Argon as its own `gemini-argon` row. A frozen
  (flat-while-spent) reading is judged the same way: on an antigravity account
  with several families, each row's `usable_now` uses only its own windows'
  `measurement_frozen`; the account-level `measurement_frozen` / `usable_now`
  stay as they were for account-level consumers.
- **Breaking for consumers that map models themselves:** the `gemini` row no
  longer includes the Argon window, so an Argon dispatch gated on the `gemini`
  row is gated by Flash headroom, not Argon's. Any consumer that maps a model
  id to `("antigravity", "gemini")` must map `gemini-4-argon*` to `gemini_argon`
  (the Flash `models_hint` now says "except gemini-4-argon*") **when the account
  reports an Argon-own window**. Since schema 1.8 that mapping is derived from
  the windows an account actually reports, not fixed: on Google AI Ultra no
  Gemini 4 model has a window of its own (Carbon, Neon, Hydrogen and Argon draw
  the one shared `gemini` pool, checked 2026-11-21), so `gemini-4-argon*` maps
  to `gemini` there and the `gemini` entry's `models_hint` has no exception.
  An Argon refusal or ACP turn recorded as `gemini_argon` is applied to
  `gemini` on such an account once the evidence above exists (the dispatcher's
  model map only needs the account's entries; `pool_family_for_acp_model` without
  the account's families returns the nominal `gemini_argon`). The mapping is
  published in `aiuse schema` under `semantics.model_pool_family` so consumers
  need not hard-code it. An operator `[hidden_pools]` / `excluded_pools` rule
  for `antigravity/gemini` no longer covers Argon; add `antigravity/gemini_argon`.
- **The "Gemini 5-hour" window stays in `gemini` only.** CodexBar has never
  reported an Argon 5-hour window (none of the ~2,800 local snapshots that
  carry the Argon id has one). Whether an Argon call also draws the Gemini
  5-hour window is not measured directly; a review scan found 8 intervals where
  Argon weekly rose while Flash weekly and Gemini 5-hour stayed flat, which
  weakly suggests it does not. aiuse does not guess and keeps it in `gemini`.
- **Other frontier names.** A future `Gemini 4 Carbon weekly` (id
  `...-gemini-carbon-wtu-weekly`) becomes its own `gemini_carbon` family, not
  folded into Argon or Flash. Only the name `flash` (and unnamed
  "Gemini 5-hour" / "Gemini weekly") means the original `gemini` family; `wtu`
  in an id and the span words are never a model name. Any other word between
  "Gemini" (and an optional version) and the span in a label is taken as a model
  name, so an odd label such as "Gemini models weekly" becomes `gemini_models`:
  unknown labels fail separate, not into Flash. The window id wins over the
  label; an id that names a model but a label that does not is rewritten to
  `Gemini 4 Argon weekly` (`Gemini <Name> <span>` for other names) at collection
  and enrichment, so label-keyed surfaces (alert dedupe, suggestion masking,
  attribution series) split Argon from Flash too. A model id has no such
  shape, so a new frontier model needs a prefix added to aiuse's table; until
  then its turns and refusals map to `gemini` (fails closed for Flash).
- **Model → family** (`acp-run` logs, auto-persisted exhaustion notes):
  `gemini-4-argon*` → `gemini_argon`; every other `gemini-*` → `gemini`;
  `claude-*` / `gpt-*` → `claude_gpt`. Notes match by exact family, so an Argon
  `QUOTA_EXHAUSTED` note does not mark Flash exhausted, and the reverse.
  `aiuse note-exhausted antigravity --family gemini_argon …` records one by
  hand. An exhaustion note written before 1.5 with `--family gemini` (or from
  an Argon refusal, which used to map to `gemini`) still marks only Flash; let
  it expire or `rm` it from `~/.cache/aiuse/agent-notes/`.
- History: the series key changes. Argon moves from `antigravity:gemini:weekly`
  to `antigravity:gemini_argon:weekly`, re-keyed at read time from each record's
  label and window id, so past records split retroactively. Learned burn rates
  and chronic-waste detection for `gemini` weekly no longer include Argon
  (before 1.5 the two were mixed in one series; records with no window id stay
  `gemini`).

## What's new in schema 1.4 (2026-10-21)

Schema 1.4 adds the **omp rate gate** — omp credits are not spendable while the
shared Claude account window is exhausted:

- **`rate_gated_by`** on an `omp` account and on its `--available` pool entry:
  `{provider: "claude", account, window_label, resets_at, evidence}`. omp spends
  through the account's Claude API access, so an exhausted weekly/monthly shared
  Claude window blocks it via HTTP 429 regardless of dollars left
  (`retry-after` equals the window reset; observed 2026-10-21).
- While gated: `usable_now` is `false`, `available_at` is the gate's reset or a later reset of omp's own depleted windows (null when one of them has no reset time), the
  summary line says `credits: GATED` instead of `credits: ok`, then
  `-> NOT usable now [rate-gated: shared Claude <window> exhausted, unlocks
<time>; credits cannot be spent before it resets]`, and `--available` omits
  omp. The window's JSON `state` stays `ok` because the dollars are not
  exhausted.
- The gate is positive-evidence only: every Claude account with observed
  shared-window data must show an exhausted weekly/monthly window with a future
  reset. Missing Claude data, 5h windows, and exhausted model sublimits
  (e.g. Fable) never gate omp account-wide. The gate clears itself once the
  reset passes.
- Since 2026-10-22 the gate is also **durable** (fail closed): observed
  evidence is recorded in `~/.local/state/aiuse/rate-gates.json` — either the
  exhausted shared window above, or an actual Anthropic 429 with
  `retry-after` parsed from omp's own logs (`~/.omp/logs`, the strongest
  signal: Anthropic's own statement of when the account can spend again).
  Recorded evidence keeps gating until its own `resets_at` passes (+120s
  grace): a missing Claude row, a stale reading, or a headroom blink can no
  longer silently ungate omp while requests are still being refused. While a
  latch (not live derivation) holds the gate, `window_label` reads
  `shared Claude window (latched)` and `evidence` names the latch source.
  `aiuse gate status [--json]` (exit 1 while gated) is the one-call machine
  surface for spend-path tools; `aiuse gate clear omp` tombstones the
  evidence and is the operator's escape hatch. Design reviewed with codex
  gpt-6-astra 2026-10-22.

## What's new in schema 1.3 (2026-10-14)

Schema 1.3 adds ceiling/breakdown semantics, operator `[hidden_pools]`, and
per-window learned burn rates:

- **Top-level `hidden_pools`**: `{provider[/pool_family]: reason}` applied at
  collection; omitted from human outputs and `--available` by default.
- **Window fields**: `role` (`ceiling` | `breakdown`), `effective_left_percent`,
  `ceiling_binding`, `ceiling_headroom_percent`, `ceiling_window_id`.
- **Cursor `pool_family` values**: `total`, `auto`, `third_party`, `on_demand`,
  `grok_bot` (legacy config keys such as `cursor/cursor_grok` still match via
  alias normalization).
- **`overall_pace_percent`**: excludes breakdown rows (e.g. Cursor auto /
  third-party); only headline windows drive account pace and exit codes.
- **`learned_burn_rates` keys**: `provider:pool:duration` (per window series).

## What's new in schema 1.2 (2026-10-12)

Schema 1.2 adds per-window pace and per-account overall pace across all JSON
surfaces (`aiuse --json`, on-disk cached snapshots, `aiuse serve`, and
`aiuse --available`):

- **Every window (`windows[]`)**:
  - `pace_percent` (`integer | null`): `round((pace_ratio - 1) * 100)`. Signed
    percentage indicating whether usage is ahead (`+`) or behind (`-`) an even
    spend across the elapsed window duration. Floored at 5% elapsed. Null when
    the window is exhausted (≤1% remaining) or unclocked (no `resets_at` or no duration).
  - `pace_ratio` (`number | null`): unblended `used_fraction / elapsed_fraction`
    measured at snapshot collection time (minimum elapsed fraction 0.05). Null
    when the window is exhausted or unclocked.
  - `pace_early` (`bool`): `true` when window elapsed fraction is below 0.10
    (early in the window, pace is noisy); `false` when pace is null or not early.
- **Every account (`accounts[]`)**:
  - `overall_pace_percent` (`integer | null`): highest non-null `pace_percent`
    among the account's windows (the window furthest ahead of spend that will run
    out first). Null when no window in the account has a pace reading, or when
    **any** window in the account is exhausted (since the account is locked out
    until that reset).
  - `overall_pace_early` (`bool`): `true` when the window that supplied
    `overall_pace_percent` is early (<10% elapsed); `false` when
    `overall_pace_percent` is null or not early.
- **Shortlist and summary lines**:
  - `aiuse --available` includes pace in window summaries (e.g. `, pace +37%` or `, pace +1351%~`).
  - Top-level `summary_lines` format includes `, pace +N%` / `, pace -N%` (with `~` when early).
- **Top-level `semantics`**:
  - Contains explicit definitions for `pace_percent`, `pace_ratio`, `pace_early`,
    `overall_pace_percent`, and `overall_pace_early`.

### Changelog

#### Schema 1.8 (unreleased)

- Bump `schema_version` to **1.8**.
- Fix: `available_at` is the latest `resets_at` among depleted windows (was the
  earliest), on accounts, routing entries and Cursor `sibling_pools`.
- Fix: `gemini-4-argon*` -> `gemini_argon` only when the account reports an
  Argon-own window; otherwise `gemini`.
- Add (stale gated readings): `refreshable_at`, `refresh_blocked_by_gate`,
  `gate_remaining_seconds`.
- Add: top-level `unavailable[]` on `aiuse --available --json`.
- Add: `floor_percent`, `floor_basis`, `headroom_above_floor_percent` on every
  `--available` entry; new `[floors]` config table.

#### Schema 1.7 (2026-11-21)

- Bump `schema_version` to **1.7** (additive).
- New `aiuse_version` on the `aiuse --json` / `--available --json` / serve
  `/v1/snapshot` envelopes, on `snapshot`, on every persisted snapshot, burst
  sample and ledger sample, and on the `attribute`, `usage-sources` and
  `gate status` JSON (see "What's new in schema 1.7"). Old records lack it and
  mean "unknown".
- Human output: the meta line is now `Collected by aiuse X.Y.Z at …` (was
  `Collected at …`), the version shows once on every other screen, and the
  `Detail: …` hint line is gone (it read `Detail: ai --full` before 5.2.0, then
  `Detail: aiuse --full`). Layout strings are not a contract.

#### Additive (2026-11-13, Cursor `sibling_pools` — schema stays 1.5)

- Every Cursor routing entry (`provider: "cursor"`) gains `sibling_pools`: the
  account's **other** pools, whatever their state:
  `{pool_family, kind, label, state, usable_now, reason, headroom_percent,
available_at}` with `pool_family` one of `total`, `auto`, `third_party`,
  `on_demand`, `grok_bot`. `--available` lists only usable pools, so with the
  monthly Auto and third-party pools exhausted (Cursor "Upgrade your plan") the
  shortlist kept a lone `cursor` / `grok_bot` entry at ~80% headroom and a
  plan-rejected `cursor-agent` model still read as usable (2026-11-13).
  **`cursor-agent`'s own models draw the monthly `auto` / `third_party` pools**
  (the `total` row is their ceiling and `on_demand` the overflow spend cap);
  **`grok_bot` draws the unified Grok / The X Subscription weekly pool
  (`grok:default`, vendor `grok`, transports `["grok"]`).** The
  `grok_bot` entry therefore reports `cli_binary: null` (it was
  `cursor-agent`) and its `models_hint` says it is not drawn by cursor-agent's
  models and names every monthly pool that is out, with its reset. `reason`
  (only when `usable_now` is false) is `pool exhausted`, `monthly total exhausted`,
  `reading frozen` or `no reading`. **A spent `total` ceiling stops its `auto` and
  `third_party` breakdown entries too**: they report `usable_now: false` with
  `available_at` the ceiling's reset (the later of the two when the entry's own
  window is exhausted too) (their own percentages are not enough, the
  plan rejects the model), and `--available` drops them. Each
  sibling reads like its own entry (a frozen reading is `reading frozen`), and
  only these five families are named. The
  field is omitted when the account reports a single pool family. `aiuse --available`
  text prints one `cursor auto (...): NOT usable now until ... (pool
exhausted)` line per unusable sibling per account (the on-demand cap only when exhausted). Entries
  and their `pool_family` values are unchanged, and so is `usable_now` except
  that a spent `total` ceiling now makes the `auto` and `third_party` entries
  `false` (above); the `grok_bot` entry's `cli_binary`, `models_hint` and text
  line change as above; consumers that key on `(provider, pool_family)` (djbclark-ade's
  `route_agent.pool_service`) need no change, and a consumer that keyed on the
  provider alone should read `cli_binary` / `sibling_pools` instead of
  `usable_now`.

#### Additive (2026-11-12, schema stays 1.5)

- Freshness is judged **per pool**, not with one global threshold:
  `analysis.fresh_threshold_seconds_by_provider` (provider id → seconds)
  overrides `analysis.fresh_threshold_seconds` per provider, and the shipped
  default covers `antigravity` at 600s (its query gate reuses payloads for up
  to 900s, so a fast drain could hide inside a "fresh" 30-min window: on
  2026-11-12 `--available` reported `fresh: true` / `usable_now: true` with
  36%/31% left while Antigravity was already refusing with "Individual quota
  reached"). A future `collected_at` clamps to `age_seconds: 0` instead of a
  negative age.
- **Top-level `fresh` in `--available` and serve `/v1/snapshot` tightened**
  (meaning change, shape unchanged): it is `true` only when the snapshot is
  within the global limit AND every usable entry is within its own pool's
  limit. New additive envelope field `stale_pools`: one compact row per
  usable-now entry past its pool's limit
  (`{provider, account, pool_family, age_seconds, stale_reason?, refreshable_at?,
refresh_blocked_by_gate?, gate_remaining_seconds?}`). A stale
  usable entry still reports `usable_now: true` (quota-based) but always with
  its own `stale: true` / `stale_reason`; consumers must treat it as
  unverified and re-collect before routing on it.

#### Additive (2026-11-12, paseo refusals — schema stays 1.5)

- Paseo agent error files are a passive refusal source: a multi-day
  `Individual quota reached … Resets in XhYmZs` refusal persists as an
  `agent-reported` exhaustion note for its pool
  (provider + model → family via the existing antigravity split), so
  `--available` fails closed after the first refusal even when the quota
  endpoint still serves cached percentages. Reset is anchored to the error's
  `updatedAt`, never the scan time. The refusal beats a stale or optimistic
  reading until its reset — or, when the text carries no reset (the OpenAI
  enforced spend limit), until a fresh successful probe: a note whose Paseo
  evidence file no longer shows the refusal is pruned. Pi models named
  `openai/*` map to the `pi` provider's `openai_api` pool (never codex); its
  exhaustion is refusal-driven only (see above). A short rate limit (Pi z.ai
  429 code 1302, "Rate limit reached for requests") is NEVER an exhaustion:
  it appears as a `client_limits` entry (`client: "paseo-agent"`, state
  `limited`, `cooldown_until`, 10 min) on the `pi` account, quota-based
  `usable_now` untouched. New fields inside `client_limits[]` entries:
  `provider_hint`, `cooldown_until`, `cooldown_minutes` (agy entries keep
  their shape); note files gain an optional `evidence` path (additive).

#### Additive (2026-11-10, schema stays 1.5)

- Claude shared (`pool_family: "default"`) entries gain `model_sublimits`: one
  item per model cap the account reports, whatever its state:
  `{pool_family, label, state, usable_now, reason, headroom_percent,
available_at, max_share_of_parent_percent}`. `--available` lists only usable
  pools, so an exhausted cap (Fable's own weekly window at 0% left) had no entry
  and the shared entry read as plain usable with the hint "without a reported
  model cap" (a Fable dispatch then failed with the vendor's 429, 2026-11-10).
  **`usable_now: false` alone means do not route that model** until that cap's
  own `available_at`, whatever its `state`; `reason` (only then) is `cap
exhausted`, `reading frozen`, `no reading` or `not usable`. The other Claude
  models and the shared entry's `usable_now` are unchanged. The shared entry's
  `models_hint` names every such model with its own reset and reason. The field
  is omitted when the account reports no model cap (older or partial data). A
  model name that is not a plain name (`[a-z0-9._-]` after lower-casing and
  `_` for spaces, at most 32 characters) is never echoed as a model name (ASCII
  only; `default` and `on_demand` are reserved), whether it comes from a
  `weekly_model_*` id or from a label (control characters are also stripped
  from other labels, capped at 64 characters): the cap is kept under the generic model `unknown_model`
  (label `Unknown model`), so the shared hint still reports a model cap. `aiuse --available` text
  prints one `claude fable: NOT usable now until ... (cap exhausted)` line under
  the pool.

#### Additive (2026-11-07, schema stays 1.5)

- Collector `omp_agent_db` reads omp's local credential metadata and can emit
  two independent `omp` API-key routes. The existing Anthropic route reads
  `~/.omp/agent/agent.db` read-only (credential metadata only, never the key)
  and has `source: "omp_agent_db"`, `pool_family: "anthropic_api"` and a
  `models_hint` naming `anthropic/claude-*` models. The OpenAI route reads only
  the presence of a non-empty `providers.openai.apiKey` string in
  `~/.omp/agent/models.yml` (path override: `AIUSE_OMP_MODELS_YML`), requires the
  `omp` binary on PATH, never executes or emits the `apiKey` value, and has
  `source: "omp_models_yml"`, `pool_family: "openai_api"` and `models_hint:
"OpenAI API key in legacy oh-my-pi records (platform credits): openai/gpt-* models"`.
  Both local routes have `headroom_percent: null` (omp records no balance:
  unknown, not 0), window `state: "unknown"` and an `api_key_pool` object
  `{usable, reason, enabled_credentials}` plus optional provider/source fields.
  Anthropic `usable_now` is true when the `omp` binary exists, an enabled
  Anthropic `api_key` credential exists and at least one such key has no active
  rate-limit block; once every key is blocked `available_at` is the earliest
  block end. The OpenAI route advertises configuration only: a non-blank string
  `providers.openai.apiKey` in `models.yml`, the `omp` binary on PATH, and no
  `openai` entry in `disabledProviders` in the same directory's `config.yml`
  (or `config.yaml` only when `config.yml` is absent).
  Each YAML read is capped at 256 KiB and accept only regular files, including
  symlinks to regular files. Special files fail closed without waiting for a
  FIFO writer. YAML aliases and merge keys are unsupported and rejected before
  expansion; unused anchors and quoted literal text remain supported.
  A present empty `config.yml` takes precedence over `config.yaml`. Missing both config filenames means default
  settings; unreadable, malformed, oversized or non-mapping config, or a
  `disabledProviders` value other than a flat list of strings, makes the row
  unusable with a sanitized reason. Missing, unreadable, malformed or oversized
  models produce no OpenAI row. Missing omp also produces no OpenAI row.

  The default agent directory is `~/.omp/agent`; `PI_CONFIG_DIR` changes `.omp`.
  `OMP_PROFILE` (`PI_PROFILE` fallback only when unset) selects
  `~/<config-root>/profiles/<name>/agent` for a non-default profile and takes
  precedence over `PI_CODING_AGENT_DIR`. Otherwise `PI_CODING_AGENT_DIR` resolves
  relative to cwd without expanding a literal `~`, like Node `path.resolve`.
  An explicitly empty or `default` `OMP_PROFILE` discards an inherited agent
  directory exactly equal to the valid legacy `PI_PROFILE` directory; a genuinely
  custom override remains honored. Invalid active profile names produce no OpenAI row,
  including when an explicit models override is set.
  `AIUSE_OMP_MODELS_YML` overrides the models path; its parent also supplies
  `config.yml` / `config.yaml`, keeping reads in one directory. Automatic `models.yaml`
  fallback and `models.json` migration are unobserved; use `AIUSE_OMP_MODELS_YML`
  to select an existing models file explicitly.
  Directory behavior was checked against omp v18.18.0 `packages/utils/src/dirs.ts`
  on 2026-11-07.

  omp is never invoked and no credential is resolved, executed or emitted.
  This is an advertisement signal, not enforcement or authentication: project
  overlays, CLI/runtime flags, extensions and `PI_CONFIG_FILES` overlays are
  not observed. Failing key commands and unset environment references still
  count by presence; credit balance and inference success are unverified.
  Custom `baseUrl` retains `openai_api` and may spend at a proxy.
  Explicit `[usage_sources] omp` pins suppress the independent OpenAI row,
  preserving source-pin behavior. Without a pin the OpenAI row coexists with
  the selected Claude/Anthropic row. Its pool key remains `omp_openai` and its
  matrix scope `openai-api`.
  A CodexBar Claude grant row still outranks the
  Anthropic key fallback whatever its age; operator overrides and Admin API
  readings replace only Claude/Anthropic credit rows and drop their
  `api_key_pool`; the OpenAI route remains a separate row. These presence-only
  rows take no part in cross-source checks, and the Claude shared-window
  `rate_gated_by` latch never applies to the OpenAI route.

#### Additive (2026-11-03, schema stays 1.5)

- New provider `pi` (`cli_binary` `pi`): OpenAI API accounting from CodexBar's
  `openai` source, independent of Codex subscription windows
  ([`pi-openai-credits.md`](pi-openai-credits.md)). The id `openai` canonicalizes
  to `pi`. At introduction (2026-11-03), the board showed display `pi` with
  `SCOPE` `codex-api` (internal pool key `pi_codex_api`) and `omp` with
  `SCOPE` `claude-api` (JSON `pool_family` `claude`); since Schema 1.6 (see
  above), `pi` displays `POOL` `openai-api`, `SCOPE` `api-spend` (the
  organization spend meter) and `omp` displays `POOL=claude-api, SCOPE=—`. The
  Codex CLI prepaid credit balance is a separate row, `POOL` `openai-api`,
  `SCOPE` `api-balance`, shown right under the spend row when there is one of
  each (display only; renamed from `org-payg` / `api-credits` 2026-12-19).
- A pay-as-you-go `pi` meter (`billing_kind: "payg_api"`, no windows) now carries
  `spent_usd` (the organization's API spend) and `usage_credits.used`;
  `balance_usd` stays null until the operator records a verified grant.
  `spent_usd` is therefore no longer only on `omp`.
- Once a `pi` grant is recorded, its credits window gets
  `pool_family: "codex_api"` (`_FAMILY_RULES["pi"]`) and a `models_hint`.
- `accounts[].source` can be `admin-api` (alongside `codexbar` and
  `operator-override`) on `pi` as well as `omp`; `set-credits` and
  `refresh-credits` accept `pi`. `semantics.source`, `semantics.spent_usd` and
  `semantics.credits_label` now describe `pi` too.

#### Additive (2026-11-01, schema stays 1.5)

- `accounts[].bedrock_billing.since_month` (`YYYY-MM` | null): earliest month with
  Cost Explorer records in the window behind the Bedrock total. `billing_month`
  is the UTC month that was read; the total now covers up to 13 earlier months
  ([`bedrock-quota.md`](bedrock-quota.md)).

#### Additive (2026-10-15, schema stays 1.3)

- `accounts[].expires_at` (ISO string | omitted): when an expiring dollar grant (`omp`)
  lapses; also on its `--available` entry.
- `accounts[].source` / `observed_at` (omp): the reading carried, `codexbar` or
  `operator-override` (`aiuse set-credits`), and its time; `superseded_reading`
  (`{source, observed_at, balance_usd}`) when an override replaced a CodexBar reading;
  `reading_expired: true` when a CodexBar reading older than 24 h has no override, so the
  balance is dropped and the pool is `unknown`. An override lasts 7 days and ends at
  `expires_at`; malformed ones are ignored.
- `available[].burn_before_reset` (object | omitted): `{expires_at, days_left,
remaining_percent, remaining_usd, suggestion}` when an expiring grant lapses within 21
  days with more left than a bar that slides from 50% (10+ days out) toward 0.

- `accounts[].spent_usd` (number | omitted): dollars already spent from an
  expiring dollar grant (`omp`, Claude cloud-session
  credits). Omitted when not reported. See
  [`omp` — an expiring dollar grant](#omp--an-expiring-dollar-grant).
- `omp` windows get `pool_family: "claude"` and a `models_hint`; its
  `--available` routing entry carries `spent_usd` and `balance_usd`; its
  summary line states spent / left / grant size and says `expires` instead of
  `resets`. New `semantics.spent_usd`.
- **Operator gate.** `accounts[].requires_operator_approval` (bool | omitted)
  and `accounts[].ai_notice` (string | omitted), present only when true —
  today only on `omp`. The same pair is on that account's `--available` routing
  entries and on any `alerts[]` raised for it (whose `message` then ends with
  `— AI: Do not use without asking operator`); its summary line ends the same
  way. New `semantics.requires_operator_approval` and `semantics.ai_notice`.
  **Agents must not spend, route work to, or recommend burning a gated pool
  without asking the operator first.** See
  [`omp` — an expiring dollar grant](#omp--an-expiring-dollar-grant).

#### Additive (2026-10-14, schema stays 1.3)

- `pace.exhaustion_lead_seconds` (number | null): lead time between projected
  exhaustion and the window reset. New optional key per the stability policy; no
  version bump.

#### Schema 1.3 (2026-10-14)

- Bump `schema_version` to **1.3** (additive).
- Top-level **`hidden_pools`**: operator display-only hides applied at collection.
- Window fields: **`role`** (`ceiling` | `breakdown`), **`effective_left_percent`**,
  **`ceiling_binding`**, **`ceiling_headroom_percent`**, **`ceiling_window_id`**.
- Cursor **`pool_family` values**: `total`, `auto`, `third_party`, `on_demand`,
  `grok_bot` (legacy config keys such as `cursor/cursor_grok` still match).
- **`overall_pace_percent` meaning**: excludes breakdown rows (e.g. Cursor auto /
  third-party); only headline windows drive account pace and exit codes.
- **`learned_burn_rates` keys**: `provider:pool:duration` (per window series).

#### 2026-10-14: `suggestion` skips a burn the board's pool collapse hides (schema stays 1.2)

Same shape, tightened meaning. The board collapses a pool onto its most attention-grabbing
alert, so a burn next to a stronger sibling in the same pool (a Codex 5h burn behind its
weekly conserve, say) renders as the pool's `slow` row. `suggestion` is now the
highest-ranked burn the board actually shows, so it is `null` where it previously named that
hidden burn. Replaying 3300 cached snapshots, 24 (0.73%) change, all to `null`; no suggestion
is pool-masked after the change (`aiuse-57n`).

#### 2026-10-13: `suggestion` follows board order (schema stays 1.2)

A meaning change, not a shape change: no field was added, renamed or removed, so under the
[stability policy](#stability-policy) the schema version does not move. `suggestion` used to be the
burn alert with the highest analyzer `score`; it is now the burn alert the `aiuse` board ranks
highest (see [`suggestion`](#suggestion-optional-top-level)). A consumer that treats
`suggestion.score` as the reason the window won should read `alerts[].pace.projected_waste_usd`
instead.

#### Schema 1.2 (2026-10-12)

- Added `pace_percent` (`int | null`), `pace_ratio` (`float | null`), and `pace_early` (`bool`) to `windows[]` (`QuotaWindow`).
- Added `overall_pace_percent` (`int | null`) and `overall_pace_early` (`bool`) to `accounts[]` (`AccountUsage`).
- Added `pace_percent`, `pace_ratio`, `pace_early`, `overall_pace_percent`, and `overall_pace_early` to the top-level `semantics` object.
- Included window pace (marked with `~` when early) in `summary_lines` and `aiuse --available` human summaries and JSON outputs.

## What's new in schema 1.1 (additive; nothing renamed or removed)

- Every window: `state`, `headroom_percent`, and on split vendors
  `pool_family` + `models_hint`.
- Claude windows also carry `quota_scope` (`shared` or `model_sublimit`).
  Model caps carry `shared_pool_family: "default"`; Fable additionally carries
  `max_share_of_parent_percent: 50`. Their raw percentages are relative to
  their own caps, never percentages of an additional pool.
  Claude account `usable_now`, `binding_window` and `available_at` describe
  the shared quota, not an individual model restriction.
  Model routing entries include both shared windows and their cap, so
  `usable_now` requires shared headroom as well as model headroom.
  Fable routing `headroom_percent` scales its cap's remaining percent by
  0.5 before taking the minimum with shared-window headroom
  (`headroom_basis: "shared_weekly"`). For example, overall 15% left and
  Fable 20% of its cap left gives at most 10% of the shared weekly budget
  usable by Fable. Shared session limits can constrain it further.
- Every account: `usable_now`, `binding_window`, `binding_headroom_percent`,
  `available_at`, `age_seconds`, and `collected_at` when the source itself
  reports a measurement time (CodexBar rows do, via `usage.updatedAt`).
- Top level: `summary_lines` (one line per pool, used AND left always),
  `semantics` (field-name → meaning), `agent_notes` (active agent-reported
  exhaustion overrides), `age_seconds`, `fresh`.
- On-disk snapshots additionally mirror the live envelope under a top-level
  `snapshot` key (see below), so `.snapshot.accounts[]` works on both the
  cache file and `aiuse --json`.
- `config_fingerprint` (string, omitted when absent) identifies the disable
  list, collector switches, and `[usage_sources]` pins that produced the
  snapshot. Schema stays 1.1. `aiuse watch` and `aiuse serve` will not reuse
  a snapshot whose fingerprint differs.
- New commands: `aiuse --available [--json] [--live]` and
  `aiuse note-exhausted <provider> [--family F] --resets-in 4h53m|--resets-at
ISO [--reason TEXT]`.

## Top-level payload

Default `aiuse --json` stdout:

```json
{
  "schema_version": "1.10",
  "aiuse_version": "5.1.3",   // 1.7: the build that COLLECTED this data (null/absent = unknown)
  "contract_url": "https://github.com/frdminc/aiuse/blob/main/docs/json-contract.md",
  "contract_command": "aiuse schema",

  // New in 3.0.12+ for on-disk snapshots:
  "complete": true,
  "collection_id": "2026-08-11T133605.800315Z-12345",
  "started_at": "2026-08-11T13:36:00.000000+00:00",
  "completed_at": "2026-08-11T13:36:05.800315+00:00",
  "collector_success_count": 4,
  "collector_failure_count": 0,
  "account_count": 8,

  "snapshot": { ... },
  "alerts": [ ... ],
  "suggestion": { ... } | null,
  "history": { ... },

  // New in schema 1.1:
  "age_seconds": 0.0,
  "fresh": true,
  "summary_lines": [ "codex: Codex 5-hour quota (1): EXHAUSTED (100% used / 0% left, resets 3:42pm); … -> NOT usable now" ],
  "semantics": { "used_percent": "share CONSUMED; 100 means exhausted, 0 means untouched", "...": "..." },
  "agent_notes": [ { "provider": "codex", "pool_family": null, "resets_at": "...", "reason": "429", "source": "agent-reported" } ]
}
```

Live `--json` is by definition fresh (`age_seconds: 0`); the same keys appear
with real values in `aiuse --available` output and in `aiuse serve`'s
`/v1/snapshot` response when it serves a cached read.

`aiuse --json --flatten` stdout:

```json
{
  "aiuse_version": "5.1.3",
  "collected_at": "2026-08-02T12:00:00+00:00",
  "accounts": [ ... ],
  "alerts": [ ... ]
}
```

`--flatten` omits the live envelope's `snapshot`, `suggestion`, and `history`
keys so callers get the same flat shape used by on-disk cached snapshots
(`aiuse_version`, `collected_at`, `accounts`, `alerts`).

## On-Disk Snapshots (Launchd/Hourly Mode)

If `analysis.persist_snapshots` is enabled (e.g. via macOS LaunchAgent), `aiuse` writes a history of payloads to `~/.cache/aiuse/snapshots/`.

Starting in **3.0.12**, these files are written atomically, guaranteeing that no consumer can observe a partial/torn snapshot during creation. A stable copy named `latest.json` is atomically updated so consumers can immediately locate the most recent valid snapshot without performing filename parsing or sorting.

Consumers reading these files should verify the `"complete": true` field before relying on them, though the atomic implementation prevents torn reads natively. Do not rely on lexicographical sorting of timestamps for the "latest" file, as older formats used colon-separated timestamps which sort differently than the newer compact ones. Use `latest.json` or sort by `mtime`.

Files in `~/.cache/aiuse/snapshots/*.json` are flat at the top level (that is
the shape `--flatten` mirrors), and since **schema 1.1** they ALSO carry a
top-level `snapshot` key mirroring the live envelope (`snapshot.accounts[]`,
`snapshot.collected_at`, …), so one consumer code path —
`.snapshot.accounts[]` — works on both the cache file and `aiuse --json`.
The flat `.accounts[]` path keeps working unchanged (the `aiuse-pools`
operator script reads it). Enriched fields (`state`, `usable_now`,
`summary_lines`, `semantics`, …) are present in both spellings.

`aiuse --json --alerts-only`:

```json
{
  "schema_version": "1.10",
  "aiuse_version": "5.1.3",
  "contract_url": "https://github.com/frdminc/aiuse/blob/main/docs/json-contract.md",
  "contract_command": "aiuse schema",
  "alerts": [ ... ],
  "cross_check_warnings": [ ... ],
  "suggestion": { ... } | null
}
```

(`history` is omitted from `--alerts-only` to keep that payload small.)

(`cross_check_warnings` is only the subset of `snapshot.cross_checks` with
`status == "warning"`.)

### `suggestion` (optional top-level)

Single best **burn** window to use next, or `null` when there is nothing
urgent. Prefer this over re-ranking `alerts[]` in scripts. Also available via
`aiuse suggest` (human one-liner) / `aiuse suggest --json`.

**Which window wins** (changed 2026-10-13; the shape below is unchanged). The winner is the burn
alert the board ranks highest: the table's bottom row among those a burn alert backs, not the alert
with the highest `score`. That is the highest band first (`use`, then `mid`), then the most
dollars per day projected to expire unspent (`pace.projected_waste_fraction` × the value of one full refill
of that window, priced per account like `value_at_risk_usd`; an alert with no pace ranks by the
dollars it still holds; divide either by days until reset, with a one-day floor and
a 30-day horizon for unknown or already-passed deadlines). Multiply by
`1 + 0.75 × (1 − hours_left / 18)²` within the last 18 hours of a live reset.
Ties use the analyzer `score`, then the remaining percent, then the sooner reset. Eligibility is unchanged: only `burn` alerts with urgency above `info` qualify, so
conserve, info and prepaid alerts never win. A burn a stronger alert in its own pool hides —
the board's pool collapse (2026-10-14) — is skipped as well, so `suggestion` can be `null`
even while a `burn` alert exists. `score` stays the analysis score; it no longer picks
the winner.

| Field               | Type           | Notes                       |
| ------------------- | -------------- | --------------------------- |
| `provider`          | string         |                             |
| `account`           | string \| null |                             |
| `window_label`      | string         |                             |
| `kind`              | string         | always `burn` when non-null |
| `urgency`           | string         |                             |
| `remaining_percent` | number         |                             |
| `days_until_reset`  | number \| null |                             |
| `score`             | number         | analysis score              |
| `reason`            | string         | human message               |
| `source`            | string         |                             |
| `plan`              | string \| null |                             |

### `history` (top-level on full `--json`)

Snapshot learning insights (additive). Empty-ish when learning is off or thin.

| Field                          | Type   | Notes                                                             |
| ------------------------------ | ------ | ----------------------------------------------------------------- |
| `snapshot_count`               | int    | Retained files under cache                                        |
| `learning_active`              | bool   | Whether history influences scoring this run                       |
| `retention_days`               | int    | From config                                                       |
| `learned_burn_rates`           | object | Map `provider:pool:duration` → `{fraction_per_day, sample_count}` |
| `chronic_underuse`             | array  | Short windows with high avg remaining across ≥2 cycles            |
| `usually_left_late_cycle`      | array  | Avg remaining when observed ≥70% into a window                    |
| `burn_candidates_from_history` | array  | Subset of late-cycle leftovers (≥40% left avg) as burn hints      |

Every `provider` in this section — including the `provider:duration` keys of
`learned_burn_rates` — is the **canonical** provider id used everywhere else in
the payload (`antigravity`, `opencode-go`), never the `[plans]` config key
(`gemini`, `opencode`). Sorting or joining history rows against `accounts[]`
rows by provider is therefore safe.

`chronic_underuse` entries carry:

| Field               | Type        | Notes                                                                  |
| ------------------- | ----------- | ---------------------------------------------------------------------- |
| `provider`          | string      | Canonical provider id                                                  |
| `account`           | string∣null | Account of the matching live window, when that series is still present |
| `label`             | string      | Window label, preferring the live row's spelling                       |
| `window_key`        | string      | `provider:pool:duration` — stable across collectors and relabelling    |
| `avg_remaining_pct` | number      | Mean remaining across the sampled reset cycles                         |
| `sample_count`      | int         | Distinct reset cycles sampled                                          |

`window_key` identifies one recurring allotment independently of which
collector observed it: collectors label the same window differently (CodexBar
`Gemini 5-hour` vs OpenUsage `Antigravity Gemini 5-hour`), so it is the field to
group or deduplicate on, not `label`. It is **not** unique on its own — a
provider with two subscriptions yields one row per account under the same
`window_key`. The row identity is the `(window_key, account)` pair.

## Exit codes (collect runs)

- **0** — Data collected (or deliberately skipped), producing valid output.
- **1** — Hard failure. The tool could not run or all configured collectors failed. No usable data.
- **2** — (Only in human-readable/TTY mode) Success, but there is at least one active use-or-lose alert. In `--json` mode, this returns 0 since the JSON itself is usable.
- **3** — (`--available` only) The run succeeded but zero pools are `usable_now` — everything measured is exhausted or unknown. Distinct from 1: the data is fine, the quota is not.

Cross-check disagreements alone do **not** change the exit code.

## `aiuse --available [--json] [--live]` — the routing shortlist

The command an orchestrator should call instead of parsing windows. Prints
only pools with `usable_now: true`, one entry per `(account, pool_family)`,
sorted by headroom (most left first), each with `models_hint` and the local
`cli_binary` that spends the quota:

```json
{
  "schema_version": "1.10",
  "aiuse_version": "5.1.3",   // the build that COLLECTED the readings (a cache keeps its collector's); null for an old cache
  "generated_at": "2026-10-03T23:05:00+00:00",
  "source": "cache",
  "age_seconds": 412.0,
  "fresh": true,
  "stale_pools": [],
  "unavailable": [],
  "available": [
    {
      "provider": "antigravity",
      "account": null,
      "pool_family": "gemini",
      "cli_binary": "agy",
      "usable_now": true,
      "binding_window": "Gemini weekly",
      "headroom_percent": 70.6,
      "floor_percent": 5.0,
      "floor_basis": "reserve_usd",
      "headroom_above_floor_percent": 65.6,
      "available_at": null,
      "models_hint": "agy models — gemini-* models draw this pool",
      "age_seconds": 412.0,
      "windows": [ ... ]
    }
  ],
  "semantics": { ... }
}
```

`age_seconds` is the snapshot's age; `fresh` (2026-11-12) is `true` only when
that age is within the global limit AND no entry in `available` is past its
own pool's fresh limit. When `fresh` is `false` because of per-pool staleness,
`stale_pools` carries one compact row per offending pool —
`{provider, account, pool_family, age_seconds, stale_reason?, refreshable_at?,
refresh_blocked_by_gate?, gate_remaining_seconds?}` — so a
dispatcher can re-collect just those (`--live`) instead of distrusting the
whole envelope.

Reads the snapshot cache (`latest.json`, kept fresh by `aiuse watch` and the
hourly LaunchAgent) by default — a fast answer in well under a second.
`--live` forces a fresh collect (27–60 s). Exit 3 when nothing is usable.

Pools the operator has ruled out in `analysis.excluded_pools` (`"provider"` or
`"provider/pool_family"` → reason) are dropped from `available` and listed in a
top-level `excluded` array — `provider`, `account`, `pool_family`,
`cli_binary`, `headroom_percent`, `reason` — so a reader can tell "ruled out"
from "exhausted". Text mode prints one `excluded by operator: …` line per pool
on stderr. The exit code counts only `available`.

### `unavailable[]` — the pools that are not in `available` (schema 1.8)

`available` lists only `usable_now` pools and `excluded` only the usable pools the
operator ruled out, so an exhausted, near-empty or rate-gated pool appeared in
neither: a consumer could not tell "empty until Monday" from "not reported".
The top-level `unavailable` array has one item per routing entry (one per
account and pool family, the same unit as `available`) whose `usable_now` is
false, except entries the operator excluded (`analysis.excluded_pools`,
`[disabled_services]`: `excluded` holds only usable pools, so an excluded pool that
is also unusable is listed in neither array) and hidden ceiling rows (the
Cursor `total` pool unless `analysis.show_total_rows`). It is `[]` when every
pool is usable. Items are sorted by `available_at`, soonest first, unknown
last. `available`, `excluded`, `fresh` and `stale_pools` are unchanged.

- `provider`, `account`, `pool_family`: exactly as the same entry shows in
  `available`.
- `pool_id`: canonical `<vendor>:<pool_family>` id; omitted when the entry has none.
- `reason`: why the pool is out, the first that holds of `rate_gated`,
  `exhausted`, `projected_empty` (every depleted window is under 5% only by its
  read-time projection, 2026-12-19), `near_empty`, `no_reading` (below).
- `binding_window` (string | null): label of the window that decides when the
  pool is usable again. Not the same as `binding_window` on `available[]` entries and
  `accounts[]`, which is the window with the LEAST headroom (an exhausted monthly
  window can bind here while a smaller weekly one binds there): the depleted window with the LATEST reset (the rate
  gate's window when it resets later); with no reset known, the depleted window
  with the least left; for `no_reading`, the least-left window, if any.
- `available_at` (string | null): ISO time the whole pool is usable again, the
  latest reset among its depleted windows ("What's new in schema 1.8"); null when
  any depleted window has no reset time (read `recovery` for what that means).
- `recovery` (string, schema 1.9): what a null `available_at` means, a closed set:
  `reset` (`available_at` names the time), `top_up` (every undated depleted window
  is a prepaid balance, `pool_family` `openai_api` or a prepaid account such as
  Venice: it never resets by itself, only adding funds restores it, and `--live`
  changes nothing), `operator` (a blocked pool only the operator clears) or
  `unknown` (no reset time and no prepaid basis: re-collect with `--live`).
- `headroom_percent` (number | null): smallest remaining percent across the
  entry's applicable windows (Fable's cap scaled to shared-weekly units); null
  when no window has a reading.
- `state` (`"blocked"`), `refusal_kind`, `operator_action_required` (`true`): only
  on a blocked pool (a spend limit or another refusal that needs the operator),
  copied from the routing entry; its `reason` is `exhausted`, `available_at` is null,
  and re-collecting (`--live`) cannot clear it, only the operator can.
- `floor_percent`, `floor_basis`, `headroom_above_floor_percent`: the entry's
  advisory floor (see "Headroom floors" below).
- `refreshable_at`, `refresh_blocked_by_gate`, `gate_remaining_seconds`: only
  when the reading is stale and its provider has a query gate (antigravity):
  when a re-collect may refresh it, whether that is still blocked, and the
  seconds left. Retry at `refreshable_at` instead of looping on `--live`.
- `rate_gated_by`: only when set (omp while the shared Claude window is
  exhausted): `{provider, account, window_label, resets_at, evidence}`.

`reason` values (a closed set; `semantics.unavailable_reason` repeats them):

- `rate_gated`: the pool is held by something other than its own windows: omp
  while the shared Claude weekly/monthly window is exhausted (`rate_gated_by`
  names it), or an API-key pool whose keys are all blocked until a known time.
  `available_at` is that reset, or a later own reset.
- `exhausted`: a window has 1% or less left, or is marked exhausted or blocked
  (an agent note, a spend limit), including a spent Cursor monthly ceiling.
- `near_empty`: a window has under 5% left but none is exhausted (work cannot
  finish on it, so `usable_now` is false).
- `no_reading`: nothing to route on. Every window is unknown, the family has no
  data, or the reading is frozen (`measurement_frozen`). A named account whose
  collector reports an error without quota windows also appears here, with null
  headroom and reset. The full `aiuse --json` account row carries the collector
  error.

```json
{
  "provider": "opencode-go",
  "account": "t-e",
  "pool_family": null,
  "pool_id": "opencode:go",
  "reason": "exhausted",
  "binding_window": "Monthly",
  "available_at": "2026-11-27T00:00:00+00:00",
  "headroom_percent": 0.0
}
```

### Headroom floors (schema 1.8)

Every entry of `available[]` and `unavailable[]` carries an advisory floor, how
much headroom a consumer should leave unspent on that pool:

- `floor_percent` (number): `clamp(reserve_usd / plan_monthly_price * 100,
min_percent, max_percent)`, rounded to 1 decimal. `plan_monthly_price` is the
  entry's `monthly_price` (the account's `[plans.<provider>] monthly_price`,
  honoring per-account prices and phases). Defaults: `reserve_usd` 10.0,
  `min_percent` 2.0, `max_percent` 20.0, so a $199.99 plan gives 5.0, a $20 plan
  gives 50 capped to 20.0, a $1000 plan gives 1.0 raised to 2.0.
- `floor_basis` (enum `reserve_usd` | `config` | `default`): `reserve_usd` = the
  formula gave the number (default reserve, or the provider's own
  `reserve_usd`); `config` = a `[floors.providers.<provider>] percent` fixed it;
  `default` = no positive numeric plan price is known (none, a 0 USD free plan, or a
  non-numeric value), or the pool is prepaid (`openai_api`) and has no
  override, so `default_percent` (10.0) applies.
- `headroom_above_floor_percent` (number | null): `headroom_percent -
floor_percent`; negative when below the floor, null when `headroom_percent` is
  null.

`headroom_percent`, `usable_now` and the 5% near-empty rule are unchanged. A
pool below its floor is still `usable_now`; the floor is advice, and the
consumer's own policy decides. Configure it with the `[floors]` table
(`reserve_usd`, `min_percent`, `max_percent`, `default_percent`, and per-provider
`[floors.providers.<provider>]` and `[floors.pool_families.<family>]` with `percent`
or `reserve_usd`); each setting
is explained in `config/config.example.toml`. The same fields are documented in
`semantics.floor_percent`, `semantics.floor_basis` and
`semantics.headroom_above_floor_percent`. `min_percent` must not exceed
`max_percent`; `validate_config` checks the effective pair (the unset one at its
default 2.0 / 20.0), so `min_percent = 50` alone or `max_percent = 1` alone warns
that the bounds are swapped (floors run 20..50 / 1..2) instead of passing silently.

Per-pool-family floors (schema 1.8): one provider can run pools of very different
cost. The Codex plan price buys the subscription windows, not the prepaid OpenAI API
credits (`pool_family: "openai_api"`, a dollar balance), so a prepaid pool is not
priced by the plan: `openai_api` takes `default_percent` with `floor_basis: "default"`
whatever `[plans.codex]` says. `[floors.pool_families.<family>]` (`percent` or
`reserve_usd`) overrides it, and any other family, and beats the provider override.
Precedence: pool-family override, built-in prepaid default, provider override,
plan-price formula, `default_percent`. So a `[floors.providers.codex]` (or `omp`) override
never reaches the `openai_api` pool; `aiuse doctor` warns about that until
`[floors.pool_families.openai_api]` is set. An account whose pools include such a family
carries `floor_by_pool_family` (`{family: {floor_percent, floor_basis}}`), which the
routing entries read; the account's own `floor_percent` keeps describing its other
pools.

An expiring dollar grant (`omp`) adds `spent_usd` and `balance_usd` to its
routing entry, and any prepaid account with a balance (`rfab`, etc.) also
exposes optional `balance_usd` on its routing entry so a reader sees the
dollars without opening the account.

A routing entry for an operator-gated account carries
`requires_operator_approval: true` and `ai_notice`, and its summary line ends
with `— AI: Do not use without asking operator`. Operators can configure gates
via `[collectors.<name>]` (`operator_gated = true` or
`requires_operator_approval = true`), top-level `[operator_gated]`, or
`[plans.<provider>]` (`operator_gated = true` or
`requires_operator_approval = true`). Top-level `[operator_gated]` and
`[plans.<provider>]` accept either the canonical provider id (`rfab`,
`antigravity`, `codex`, `claude`, `omp`, `opencode-go`, …) or any registered
provider alias (`rfab.ai`, `reality-fabricator`, `gemini`, `chatgpt`,
`claude-api`, `opencode`, …), normalized via `canonical_provider` using one
shared effective-gate calculation for both runtime enforcement and
`config_fingerprint` (so a gate under an alias table is never shadowed by a
built-in default plan table). Current config gates are also applied when
serving cached `--available` snapshots and watch partial-sample overlays
(without clearing independently recorded gates). A gated pool is still listed
when usable — aiuse itself does not enforce the gate; the agent toolchain's
dispatchers refuse gated slices without operator approval — so an agent must
ask the operator before spending or routing work to it.

Providers in top-level `[disabled_services]` (the stronger, overall disable)
are also never listed: their rows are filtered at collection, and the view
additionally drops them from any cache that still carries them — so they can
appear in `excluded` with the disabled reason too. The payload carries a
top-level `disabled_services` object (`provider` → reason, `{}` when none)
mirroring the snapshot field, plus its `semantics` entry.

## `aiuse note-exhausted` — agent-reported exhaustion overrides

```
aiuse note-exhausted antigravity --family claude_gpt --resets-in 4h53m --reason "RESOURCE_EXHAUSTED"
aiuse note-exhausted codex --resets-at 2026-10-03T23:42:00+00:00
```

A 429 seen by one agent should be visible to the next agent without waiting
for a collector pass. The note is a small JSON file under
`~/.cache/aiuse/agent-notes/` that expires at its own reset time. While
active it flips matching windows to `state: "exhausted"` with
`state_source: "agent-reported"`, forces `usable_now: false`, and appears in
the top-level `agent_notes` list — so `--json` and `--available` honour it and
label it. Advisory by design: the note never edits numbers, and once it
expires a live collector reading `ok` wins. Match scope is provider-wide, or
provider + `--family` for split vendors.

### `client_limits` — a client is failing although the quota has headroom

Added 2026-10-09 for [#33](https://github.com/frdminc/aiuse/issues/33).
Additive and optional: present only while a limit is active. An account and
each of its routing entries (`--available`, `snapshot.accounts[]`) may carry:

```json
"client_limits": [
  {
    "client": "cli",
    "cli_binary": "agy",
    "state": "limited",
    "source": "agy-cli-log",
    "last_limited_at": "2026-10-06T10:31:01.100236+00:00",
    "failed_attempts": 8,
    "runs": 1,
    "lookback_minutes": 60.0,
    "error": "RESOURCE_EXHAUSTED (code 429)",
    "evidence": "~/.gemini/antigravity-cli/log/cli-20261006_062848.log",
    "message": "agy CLI got RESOURCE_EXHAUSTED (429) on 8 attempts in 1 run, ..."
  }
]
```

It is read **passively** at report time from the client's own logs (today:
the agy CLI's `Run: attempt N failed (RESOURCE_EXHAUSTED (code 429) …` retry
lines within `analysis.agy_cli_lockout_minutes`, default 60, 0 disables; and
since 2026-11-12 the Paseo daemon's per-agent error files
(`~/.paseo/agents/...`, source `paseo-agent-error`): a recent Pi z.ai 429
(`code 1302`, "Rate limit reached for requests") puts a `client: "paseo-agent"`
entry on the `pi` account with a short `cooldown_until` (10 min) — a short
rate limit, never an exhausted pool). No
request is sent. `usable_now` stays quota-based; a client lockout is separate
from the shared subscription quota. Use the configured native provider only
after fresh quota and client-availability checks, or wait while the CLI entry
is `limited`. No client path bypasses the subscription quota. The summary line
gains `[agy cli rate-limited: 429 xN, last Mm ago; native provider requires
fresh quota and client checks]`, and the board's antigravity row gets the
message as a note. The CLI logs have no positive success marker, so the entry
clears only when the 429s age out of the window.

The same Paseo error files also carry **multi-day** vendor refusals. Since
2026-11-12, `Individual quota reached … Resets in XhYmZs` recorded by a Paseo
agent is persisted as an exhaustion note (the same `agent-reported` note shape
as `aiuse note-exhausted`, anchored to the error's `updatedAt`, reset parsed
from the text, ≥20 h horizon) so the pool fails closed right after the first
refusal — antigravity `claude-*`/`gpt-*` map to the `claude_gpt` family and
`gemini-4-argon*` to `gemini_argon`, other providers to their residual pool.
The refusal beats a stale or optimistic reading until its reset; a note whose
Paseo evidence file no longer shows the refusal (the agent's next run
succeeded — a fresh successful probe) is pruned even before its reset.
Pi models named `openai/*` are the metered OpenAI API platform: the refusal
`Your organization has reached its configured enforced spend limit` marks the
`pi` provider's `openai_api` pool exhausted (never codex). That refusal text
has no reset; the note carries a bounded 24 h fallback and clears as soon as
a fresh probe succeeds. `openai_api` exhaustion is **refusal-driven only**:
aiuse's OpenAI organization view is CodexBar's spend meter (`spent_usd`, no
limit — a budget/limit is deliberately never prepaid balance), the OpenAI
public API exposes usage/costs but no enforced-limit endpoint (dashboard-only
setting), so nothing can read the limit before an agent hits it.
A z.ai `429` code **1308** (`Usage limit reached for 5 hour. Your limit will
reset at YYYY-MM-DD HH:MM:SS`) is quota exhaustion too, unlike code 1302: the
`zai` 5-hour pool (`pool_family: "5h"`) is marked exhausted until the stated
reset. The stamp carries no timezone and is z.ai local time (UTC+8) — the
2026-11-12 evidence `06:14:11` parses to `2026-11-12T22:14:11Z`, exactly the
reset CodexBar reports for the same window.

## `aiuse attribute --json` — quota burned beside tokens spent

Schema `1.0`, separate from the collect envelope. Guide:
[`attribution.md`](attribution.md).

| Field                     | Meaning                                                                                                                                                                                                                                                               |
| ------------------------- | --------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `since`, `until`          | The range, ISO 8601.                                                                                                                                                                                                                                                  |
| `aiuse_version`           | The build that computed this report (1.7 additive; the envelope's `schema_version` stays `1.0`).                                                                                                                                                                      |
| `coverage`                | `collected_by` (1.7: quota samples in range per collecting build, `"unknown"` = no recorded build), `quota_samples`, `burst_samples`, `ledger_samples`, `ledger_span` (`[start, end]` of the session-file ledger, or `null`), `litellm` (`on`, `off`, or `error: …`). |
| `providers[].windows[]`   | `label`, `account`, `start_used`, `end_used`, `burned_points` (can exceed 100 across resets), `resets`, `samples`.                                                                                                                                                    |
| `providers[].tokscale[]`  | Per `client` and `model`: `input`, `output`, `cache_read`, `cache_write`, `reasoning`, `messages`, `cost`, `share` (0–1).                                                                                                                                             |
| `providers[].litellm[]`   | Per `client` (virtual-key alias) and `model`: `requests`, `failures`, `input`, `output`, `reasoning`, `share`.                                                                                                                                                        |
| `providers[].per_point`   | Tokens per burned point of the longest window that moved, per ledger, over the span that ledger covers. Absent when nothing qualifies.                                                                                                                                |
| `providers[].intervals[]` | `start`, `end`, `burned` (label → points), and per-client `tokscale` / `litellm` totals in that interval.                                                                                                                                                             |
| `unmapped`                | Token rows with no quota provider mapped.                                                                                                                                                                                                                             |

Burned points and tokens are different units; the report never converts one
into the other.

## `snapshot` object

| Field                | Type              | Notes                                                                                                                                                                                      |
| -------------------- | ----------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------ |
| `collected_at`       | string (ISO-8601) | UTC collection time                                                                                                                                                                        |
| `aiuse_version`      | string \| omitted | 1.7 — the aiuse build that collected this snapshot; omitted when unknown (records by 5.1.3 or earlier). See [data-corrections.md](data-corrections.md)                                     |
| `accounts`           | array             | Selected live rows (see below)                                                                                                                                                             |
| `cross_checks`       | array             | Informational tool comparisons                                                                                                                                                             |
| `collector_errors`   | string[]          | Per-source failures (`"cswap: …"`)                                                                                                                                                         |
| `disabled_services`  | object            | provider → reason from top-level `[disabled_services]` (1.1; `{}` = none). Rows for these providers are not collected — do not route to or spend them until the operator removes the entry |
| `hidden_pools`       | object            | provider[/pool_family] → reason from `[hidden_pools]` (1.3; `{}` = none). Display-only hide applied at collection                                                                          |
| `config_fingerprint` | string \| omitted | short id of the disable list, collector switches, and `[usage_sources]` pins this snapshot was collected under. Omitted on older snapshots. Additive (schema 1.1+)                         |

### `accounts[]` (`AccountUsage`)

| Field                                                                 | Type                 | Stable?                                                                                                                                                                                                                                                                                                                                                                                                        |
| --------------------------------------------------------------------- | -------------------- | -------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `source`                                                              | string               | yes — `cswap` \| `codexbar` \| `caut` \| `caam` \| `openusage_ai` \| `openusage_sh` \| `tokscale` \| `clinepass` \| `hermes` \| `openrouter` \| `deepseek` \| `rfab` \| `muse` \| `qwencloud` \| `bailian` \| `grok_billing` \| `acp`; grows as collectors are added                                                                                                                                           |
| `provider`                                                            | string               | yes — collector id (e.g. `claude`, `codex`, `antigravity`)                                                                                                                                                                                                                                                                                                                                                     |
| `cli_binary`                                                          | string \| null       | local CLI binary that spends this quota; `null` = API-only / cloud-run (see below)                                                                                                                                                                                                                                                                                                                             |
| `account`                                                             | string \| null       | email or label when known                                                                                                                                                                                                                                                                                                                                                                                      |
| `plan`                                                                | string \| null       | plan name if reported                                                                                                                                                                                                                                                                                                                                                                                          |
| `billing_kind`                                                        | string               | `subscription_window` \| `prepaid_balance` \| `payg_api` \| `unknown`                                                                                                                                                                                                                                                                                                                                          |
| `windows`                                                             | array                | quota windows                                                                                                                                                                                                                                                                                                                                                                                                  |
| `balance_usd`                                                         | number \| null       | prepaid balance                                                                                                                                                                                                                                                                                                                                                                                                |
| `credits_remaining`                                                   | number \| null       | legacy credits field                                                                                                                                                                                                                                                                                                                                                                                           |
| `spent_usd`                                                           | number \| omitted    | 2026-10-15 — dollars already spent from an expiring dollar grant (`omp`), or (2026-11-03) the organization API spend on a pay-as-you-go `pi` meter; pairs with `balance_usd` (left) when a balance is known. Not `usage_credits`. Omitted when not reported                                                                                                                                                    |
| `requires_operator_approval`                                          | bool \| omitted      | 2026-10-15 — `true` when the operator gated this account (configurable via `[collectors.<name>]`, `[operator_gated]`, or `[plans.<provider>]`): an agent must not spend it, route work to it, or recommend burning it without asking the operator first. aiuse only reports it; the agent toolchain's dispatchers enforce it. Omitted when false                                                               |
| `ai_notice`                                                           | string \| omitted    | 2026-10-15 — the gate in words, `AI: Do not use without asking operator`; present exactly when `requires_operator_approval` is true                                                                                                                                                                                                                                                                            |
| `usage_credits`                                                       | object \| omitted    | extra/pay-as-you-go wallet when present                                                                                                                                                                                                                                                                                                                                                                        |
| `error`                                                               | string \| null       | row-level error                                                                                                                                                                                                                                                                                                                                                                                                |
| `notes`                                                               | string[]             | human notes (age, hydrate, etc.)                                                                                                                                                                                                                                                                                                                                                                               |
| `provider_id`                                                         | string               | canonical provider id used for matching/history (equals `provider` unless the row carries an alias spelling)                                                                                                                                                                                                                                                                                                   |
| `service_id`                                                          | string \| null       | reserved per-service split within a provider; always `null` today                                                                                                                                                                                                                                                                                                                                              |
| `collector_id`                                                        | string               | collector that produced the row (equals `source` unless a collector overrides it)                                                                                                                                                                                                                                                                                                                              |
| `collected_at`                                                        | string \| omitted    | 1.1 — the source's own measurement time for this row (CodexBar `usage.updatedAt`); older than the snapshot's `collected_at` means the row was a cached read. Omitted when the source reports none                                                                                                                                                                                                              |
| `context_usage`                                                       | object \| omitted    | ACP context-window fill and this turn's tokens, when a recent acp-run log has them. Not a plan window. See [`acp-usage.md`](acp-usage.md). Omitted when there is no reading.                                                                                                                                                                                                                                   |
| `usable_now`                                                          | bool                 | 1.1 — false if any applicable window is exhausted or no window has data. For Claude, only shared limits affect account usability; model caps affect their routing family in `--available`                                                                                                                                                                                                                      |
| `binding_window`                                                      | string \| null       | 1.1 — label of the applicable window with the least remaining; Claude model caps do not bind the shared account                                                                                                                                                                                                                                                                                                |
| `binding_headroom_percent`                                            | number \| null       | 1.1 — that window's remaining share                                                                                                                                                                                                                                                                                                                                                                            |
| `available_at`                                                        | string \| null       | 1.1 — LATEST `resets_at` among applicable depleted windows (exhausted, or under 5% left), the time the whole pool is usable again (1.1-1.7 reported the earliest, which could name a reset after which the pool was still out; fixed in 1.8); Claude model caps are excluded from the shared account. Null when nothing applicable is depleted, or any depleted window has no reset time (return time unknown) |
| `floor_percent`, `floor_basis`                                        | number, string       | 1.8 — the account's advisory headroom floor and where it came from (see "Headroom floors"); `floor_by_pool_family` (`{family: {floor_percent, floor_basis}}`) only when a pool family has its own floor rule                                                                                                                                                                                                   |
| `refreshable_at`, `refresh_blocked_by_gate`, `gate_remaining_seconds` | string, bool, number | 1.8 — only on a stale reading whose provider has a query gate: when a re-collect may refresh it, whether that is still blocked, and the seconds left (same fields as on `stale_pools` rows)                                                                                                                                                                                                                    |
| `age_seconds`                                                         | number \| null       | 1.1 — seconds since this account's `collected_at`, computed at read time                                                                                                                                                                                                                                                                                                                                       |
| `overall_pace_percent`                                                | int \| null          | 1.2 — highest non-null window `pace_percent`; null when no window has pace or any window in the account is exhausted                                                                                                                                                                                                                                                                                           |
| `overall_pace_early`                                                  | bool                 | 1.2 — true when the window that supplied `overall_pace_percent` is early (<10% elapsed); false when null or not early                                                                                                                                                                                                                                                                                          |

`raw` is **not** included in JSON (internal only).

`cli_binary` names the local CLI that _spends_ the provider's quota — the
coding TUI you launch to burn the allotment (`agy`, `zcode`, `cursor-agent`,
`opencode`, `qwen`, …) — resolved through provider aliases (`gemini` → `agy`).
It is deliberately **not** the quota-measurement tool a collector shells out to
(`qwencloud`, `bl`, `caut`, `tokscale`, `openusage`, `cswap`, `codexbar`
report quota but do not consume it). Providers with no local CLI — API-only or
cloud-run, e.g. `openrouter`, `deepseek`, `rfab` — emit `null`. Added in **3.0.40**;
additive per the stability policy below.

### `windows[]` (`QuotaWindow`)

| Field                         | Type                 |
| ----------------------------- | -------------------- |
| `label`                       | string               |
| `used_percent`                | number \| null       |
| `remaining_percent`           | number \| null       |
| `resets_at`                   | string (ISO) \| null |
| `window_minutes`              | int \| null          |
| `reset_description`           | string \| null       |
| `refill_capacity`             | number \| null       |
| `refill_capacity_unit`        | string \| null       |
| `internal_throttle`           | bool                 |
| `state`                       | string               | 1.1 — `exhausted` (≤1% left) \| `tight` (<15% left) \| `ok` \| `unknown` (no data); computed so you never have to                                                                                                                                                           |
| `headroom_percent`            | number \| null       | 1.1 — alias of `remaining_percent`, spelled for humans                                                                                                                                                                                                                      |
| `pool_family`                 | string \| omitted    | 1.1 — routing family: `antigravity` → independent `gemini` (Flash) / `gemini_argon` (1.5) / `claude_gpt`; `claude` → shared `default` with model caps such as `fable`; `cursor` → `total`/`auto`/`third_party`/`on_demand`/`grok_bot`; `omp` → `claude`; `pi` → `codex_api` |
| `role`                        | string \| omitted    | 1.3 — `ceiling` (total umbrella) or `breakdown` (sub-row of a ceiling)                                                                                                                                                                                                      |
| `effective_left_percent`      | number \| omitted    | 1.3 — breakdown headroom after ceiling cap: min(own, ceiling)                                                                                                                                                                                                               |
| `ceiling_binding`             | bool \| omitted      | 1.3 — true when the ceiling row binds the sub-row                                                                                                                                                                                                                           |
| `ceiling_headroom_percent`    | number \| omitted    | 1.3 — remaining on the ceiling window                                                                                                                                                                                                                                       |
| `ceiling_window_id`           | string \| omitted    | 1.3 — window_id of the ceiling row                                                                                                                                                                                                                                          |
| `quota_scope`                 | string \| omitted    | Claude: `shared` or `model_sublimit`. Copilot Free inline completions: `informational`, which is excluded from agent-pool headroom and routing.                                                                                                                             |
| `shared_pool_family`          | string \| omitted    | Claude model caps: `default`, the shared parent whose windows also constrain model availability                                                                                                                                                                             |
| `max_share_of_parent_percent` | number \| omitted    | Fable: `50`, its maximum share of the shared weekly budget                                                                                                                                                                                                                  |
| `models_hint`                 | string \| omitted    | 1.1 — which models draw this pool, when cheap to say (e.g. `agy models — gemini-* models draw this pool`)                                                                                                                                                                   |
| `state_source`                | string \| omitted    | 1.1 — `agent-reported` when an active `note-exhausted` override flipped this window                                                                                                                                                                                         |
| `agent_reported`              | object \| omitted    | 1.1 — `{resets_at, reason}` from the active override, when present                                                                                                                                                                                                          |
| `pace_percent`                | int \| null          | 1.2 — `round((pace_ratio - 1) * 100)`; positive ahead, negative behind even spend; null when exhausted or unclocked                                                                                                                                                         |
| `pace_ratio`                  | number \| null       | 1.2 — unblended `used_fraction / elapsed_fraction` (elapsed floored at 0.05); null when exhausted or unclocked                                                                                                                                                              |
| `pace_early`                  | bool                 | 1.2 — true when window elapsed fraction is below 0.10; false when pace is null or not early                                                                                                                                                                                 |
| `resets_at_carried_from`      | object \| omitted    | 2026-10-13 — `{source, collected_at}` of the earlier reading whose `resets_at` was carried forward because the source dropped it; an estimate (see below)                                                                                                                   |

#### `resets_at_carried_from` — a reset the selected source dropped

Added 2026-10-13. Additive and optional (schema stays 1.2): present only on a
window whose `resets_at` was **not measured by this collection**.

Sources disagree on what a window reports — OpenUsage sends the reset of an
Antigravity 5-hour window, CodexBar does not — and selection keeps one
source's rows, so whenever CodexBar wins, an in-use window used to lose its
countdown. `aiuse` now keeps the last reset an earlier reading measured for
that window (same provider, pool, duration and account, whichever source
reported it) and marks it:

```json
"resets_at": "2026-10-13T17:37:26+00:00",
"resets_at_carried_from": { "source": "openusage_ai", "collected_at": "2026-10-13T14:27:47.224836+00:00" }
```

`source` is the collector that measured the reset and `collected_at` is when
that reading was collected; a reset passed along through several collections
keeps naming the reading that measured it. Treat `resets_at` as an
**estimate**: the board renders it with `~`, and an alert on it has
`deadline_is_estimated: true`. It is carried only when all of these hold;
otherwise `resets_at` stays `null`:

- the window has no `resets_at`, is in use (`used_percent` > 0) and has a
  known duration (any duration: 5-hour, weekly, monthly, …);
- the newest earlier reading of the same window that knew a reset is no older
  than the window's own length, and that reset is still in the future at this
  collection's `collected_at`;
- that reading was in use too (`used_percent` > 0): an unused window's reset
  is only "now plus the window length" and slides with every query;
- `used_percent` has not fallen since, in that reading or any between (by
  more than 1 point of source rounding): a fall means the window reset;
- a named account never borrows from a differently named account. An
  anonymous reading (OpenUsage's envelope is provider-scoped) is adopted only
  when exactly one live account holds that window, and a named reading is
  adopted by a sole anonymous live window (a collector that stopped naming the
  account).

### `omp` — an expiring dollar grant

Added 2026-10-15. Legacy provider ID `omp` identifies the Claude Platform API
credit that ships with Max. The grant displays as `claude-api` and advertises
`cli_binary: "pi"`. Pi spends it through the Claude API. It is separate from the Claude 5h/weekly plan. Max
20x deposits $200 and Max 5x deposits $100 each billing cycle; unused dollars
expire at that reset. Source: CodexBar's Claude row
([`omp-cloud-credits.md`](omp-cloud-credits.md)); with no readable grant the
optional legacy collector can describe oh-my-pi credential stores instead
(`api_key_pool`, no balance, `cli_binary: "omp"`). Display counts spent dollars
up (`↑ $`) and the remainder down (`↓ $… plan`). It is a plan grant, not
pay-as-you-go.

```json
{
  "provider": "omp",
  "cli_binary": "pi",
  "billing_kind": "subscription_window",
  "balance_usd": 249.269521,
  "spent_usd": 0.730479,
  "requires_operator_approval": true,
  "ai_notice": "AI: Do not use without asking operator",
  "windows": [
    {
      "label": "credits",
      "window_id": "claude-cloud-credits",
      "used_percent": 0.29,
      "remaining_percent": 99.71,
      "resets_at": "2026-11-05T07:59:00+00:00",
      "window_minutes": null,
      "refill_capacity": 250.0,
      "refill_capacity_unit": "usd",
      "pool_family": "claude"
    }
  ]
}
```

| Field                        | Meaning                                                                                                                                                                                                                                                                    |
| ---------------------------- | -------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `balance_usd`                | dollars left of the plan grant (counts down)                                                                                                                                                                                                                               |
| `spent_usd`                  | dollars of that grant already used (counts up)                                                                                                                                                                                                                             |
| `windows[0].refill_capacity` | grant size in dollars (`refill_capacity_unit: "usd"`)                                                                                                                                                                                                                      |
| `windows[0].resets_at`       | the grant's **expiry**, not a refill                                                                                                                                                                                                                                       |
| `windows[0].window_minutes`  | 43800: one nominal month ending at the reset, so pace is ahead or behind even spend of that month                                                                                                                                                                          |
| `windows[0].pool_family`     | `claude` (JSON value; since Schema 1.6, `POOL=claude-api` and `SCOPE=—`; pre-Schema 1.6 `SCOPE` was `claude-api`; internal pool key `omp_claude`); `anthropic_api` on the key-pool row from `omp_agent_db`, which has no grant fields (see the 2026-11-07 changelog entry) |
| `rate_gated_by`              | present while every observed Claude account's shared weekly/monthly window is exhausted with a future reset: credits cannot be spent until `resets_at` (see schema 1.4 above)                                                                                              |

Without a grant total the row falls back to `billing_kind: "prepaid_balance"`
with no window, still carrying `balance_usd` (and `spent_usd` when CodexBar
reports it). Summary line:
`omp claude: credits: ok (<1% used / 100% left, ↑ $0.73 spent · ↓ $249.27 left of $250.00 plan, expires Thu Nov 5 2:59am) — AI: Do not use without asking operator`.

**Operator gate (historical; lifted 2026-10-19).** Between 2026-10-15 and
2026-10-19 `omp` carried `requires_operator_approval: true` and `ai_notice`
on the account, its `--available` routing entry, and its alerts, and the
agent toolchain refused an omp slice unless `ACP_OPERATOR_APPROVED=omp` was
set for that call. The operator lifted the gate on 2026-10-19 (commit
8a9dc43): the Claude Max plan's API credits are a normal tier, and no account
carries the flag today. Current delegation approval and launch admission are
the configured toolchain's responsibility; aiuse reports requirements and
quota, and does not grant permission to launch.

### `rfab` — prepaid token balance

Provider `rfab` (Reality Fabricator, `rfab.ai`; `source: "rfab"`,
`vendor: "rfab"`, `pool_id: "rfab:default"`, `cli_binary: null`,
`billing_kind: "prepaid_balance"`) reads `GET https://api.rfab.ai/api/tokens/balance`
with `X-API-Key` (redirects disabled). Because prepaid tokens do not expire and
have no billing-cycle cap, its single `rfab-token-balance` window uses binary
funded/exhausted headroom: `remaining_percent: 100.0` (`state: "ok"`,
`usable_now: true`) when `tokenBalance > 0`, and `remaining_percent: 0.0`
(`state: "exhausted"`, `usable_now: false`, listed under `unavailable[]` with
`reason: "exhausted"`) when `tokenBalance <= 0`.

- `balance_usd` stores the exact unrounded conversion `max(0.0, tokenBalance) / 50000.0`
  (50,000 tokens = $1.00 USD) and is also surfaced as optional `balance_usd` on
  its `--available` routing entry.
- `credits_remaining` stores the clamped token count (`float`).
- `windows[0].reset_description` formats the rounded USD display and exact token
  count, e.g. `↓ $12.66 prepaid (633,020 tokens; no reset)`.
- Operator gates configured via `[collectors.rfab]`, `[operator_gated]`, or
  `[plans.rfab]` set `requires_operator_approval: true` and `ai_notice` on the
  account, `--available` routing entry (including cached reads), and alerts.

### `usage_credits` (optional)

| Field          | Type                     |
| -------------- | ------------------------ |
| `used`         | number \| null           |
| `limit`        | number \| null           |
| `remaining`    | number \| null           |
| `currency`     | string                   |
| `used_percent` | number \| null           |
| `resets_at`    | string (ISO) \| optional |

Direction is display-only (no new field). `balance_usd` and a prepaid
`usage_credits.remaining` count down. `usage_credits.used` on
`billing_kind: payg_api` (Muse, Bedrock) counts up. Bedrock's total AWS
Cost Explorer spend (13 months of history plus the current month) is that `used`, with `limit` set only when a budget is
configured, and `balance_usd` left null. `spent_usd` stays the expiring plan
grant already consumed (`omp`), paired with `balance_usd` still left. It is
not the Bedrock meter.

### `cross_checks[]`

| Field      | Type                                       |
| ---------- | ------------------------------------------ |
| `provider` | string                                     |
| `account`  | string \| null                             |
| `status`   | `consistent` \| `warning` \| `unavailable` |
| `sources`  | string[]                                   |
| `message`  | string                                     |

## `alerts[]` (`UseOrLoseAlert`)

| Field                        | Type              | Notes                                                                                                                          |
| ---------------------------- | ----------------- | ------------------------------------------------------------------------------------------------------------------------------ |
| `urgency`                    | string            | `critical` \| `high` \| `medium` \| `low` \| `info` \| `none`                                                                  |
| `provider`                   | string            |                                                                                                                                |
| `account`                    | string \| null    |                                                                                                                                |
| `window_label`               | string            |                                                                                                                                |
| `remaining_percent`          | number            | share of the window still available                                                                                            |
| `used_percent`               | number \| null    | share already consumed; null when the source reports neither                                                                   |
| `days_until_reset`           | number \| null    |                                                                                                                                |
| `deadline_is_estimated`      | bool              | true when the reset is a date alone or was carried forward                                                                     |
| `plan`                       | string \| null    |                                                                                                                                |
| `message`                    | string            | human sentence                                                                                                                 |
| `source`                     | string            | data source for the window                                                                                                     |
| `score`                      | number            | sort priority (higher = more important)                                                                                        |
| `window_minutes`             | int \| null       |                                                                                                                                |
| `kind`                       | string            | `burn` \| `conserve` \| `prepaid` (non-expiring API balance)                                                                   |
| `consumption_analysis`       | object \| omitted | flexibility profile when present                                                                                               |
| `pace`                       | object \| omitted | pace profile when present                                                                                                      |
| `requires_operator_approval` | bool \| omitted   | 2026-10-15 — `true` for an alert on an operator-gated account (`omp`); `message` then ends with the notice. Omitted when false |
| `ai_notice`                  | string \| omitted | 2026-10-15 — `AI: Do not use without asking operator`, with the flag above                                                     |

### `consumption_analysis` (optional)

| Field                     | Type           |
| ------------------------- | -------------- |
| `flexibility_class`       | string         |
| `consumption_flexibility` | number         |
| `value_at_risk_usd`       | number \| null |
| `cycles_needed`           | int \| null    |
| `earliest_start_calendar` | string \| null |
| `effective_burn_minutes`  | number \| null |
| `burn_estimate`           | string \| null |

### `pace` (optional)

| Field                      | Type                        |
| -------------------------- | --------------------------- |
| `elapsed_fraction`         | number \| null              |
| `used_fraction`            | number                      |
| `pace_ratio`               | number \| null              |
| `projected_used_fraction`  | number \| null              |
| `projected_waste_fraction` | number \| null              |
| `projected_waste_usd`      | number \| null              |
| `projected_exhaust_at`     | string \| null              |
| `governing`                | bool                        |
| `gated_by`                 | string \| null              |
| `confidence`               | string                      |
| `learned_sample_count`     | int (0 if no history blend) |
| `has_overage`              | bool                        |
| `exhaustion_lead_seconds`  | number \| null              |

`exhaustion_lead_seconds` is how far ahead of the window's reset the projected
exhaustion lands (`resets_at - projected_exhaust_at`, in seconds). It is set only
when exhaustion is projected strictly before the reset, else `null`. Human
outputs render it scaled to hours, days or weeks — e.g. `locked out ~Sat 3:00pm,
3 days before reset`.

`has_overage` is `true` when the account has a real (`AccountUsage.usage_credits`) or config-confirmed (`provider_overrides.<provider>.overage_state: "enabled"`) overage/extra-usage wallet. It qualifies, never suppresses, a `conserve`/`burn` verdict — `true` means the real risk is unplanned $ spend (soft ceiling), not lockout (hard ceiling). See `docs/shared-quota-semantics/formulas/pace.md`'s rule O1.

## Stability policy

- **Additive fields** may appear without a major version bump (new optional keys).
- **Renames / removals** of listed stable keys require a major version bump and README note.
- **Meaning changes** that leave a field's shape alone (such as which window `suggestion` names) keep
  the schema version and are recorded in the Changelog.
- `aiuse_version` (1.7) is provenance, not behaviour: never branch on it for parsing (the schema is self-describing); use it to find data a known-buggy build collected ([data-corrections.md](data-corrections.md)).
- Message strings and pretty report layout are **not** a contract — use structured fields.
- Provider id strings may gain new values as collectors expand; treat unknown providers as pass-through.

## Scripting examples

```bash
# Fail cron only on hard errors; treat alerts as notify-worthy
ai -q --json > /tmp/ai.json
code=$?
if [ "$code" -eq 1 ]; then exit 1; fi
if [ "$code" -eq 2 ]; then
  jq -r '.alerts[] | "[\(.urgency)] \(.message)"' /tmp/ai.json
fi
```

```bash
# Actionable alerts only (still full alert objects)
ai -q --json --alerts-only | jq '.alerts | map(select(.kind == "burn" or .kind == "conserve"))'
```

```bash
# The one call an orchestrator needs: what can I use right now?
aiuse --available --json | jq -r '.available[] | "\(.provider)/\(.pool_family // "default") via \(.cli_binary): \(.headroom_percent)% left"'
```

```bash
# Report an exhaustion you just hit, so the next agent sees it immediately
aiuse note-exhausted antigravity --family claude_gpt --resets-in 4h53m --reason "RESOURCE_EXHAUSTED"
```

## OpenAI Costs estimates and cash authority

Pi `admin-api` readings, including cached/manual legacy readings, report
`credit_estimate` on accounts. Its `authority` is `estimate_only`;
`estimated_remaining_usd` is the existing conservative estimate,
`costs_observed_at` is the Costs fetch time, `console_observed_at` is the
verified cash anchor time when known, and `coverage` states the lag uncertainty.
Costs does not measure current cash. Numeric `balance_usd`, credit windows,
and binding headroom are withheld and the account is not usable in
`--available`. Cash freshness cannot be renewed by another Costs fetch.
Unknown legacy provenance is stale. A newer verified operator cash observation
may restore measured evidence; estimate-use routing needs a separate policy.

Estimate provenance timestamps must be valid and no later than the observation
clock. Missing, malformed or future console provenance is unknown and uses the
stale fallback; it cannot become fresh through clock clamping. Invalid estimate
amounts (including negative, non-finite and boolean values) are unknown, never
substituted with zero. Valid recorded timestamps retain their original time.
