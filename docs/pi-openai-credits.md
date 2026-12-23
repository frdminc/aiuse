# Pi: OpenAI API credit accounting

OpenAI API is provider `pi`, displayed as `POOL` `openai-api` (`SCOPE` `api-spend`). It is independent of
Codex CLI subscription windows (`POOL` `openai`, `SCOPE` `codex`). Claude API (`omp`) displays as `POOL` `claude-api` (`SCOPE` `—`).
This configuration describes Pi's OpenAI API funding, not every model Pi can run.

## Verified figures, not invented capacity

CodexBar's `openai` provider supplies an organization API spend meter, displayed
as `openai-api` (`pi`) with `SCOPE` `api-spend`. Existing CodexBar authentication is sufficient;
aiuse does not read its credential store. `aiuse --providers pi` queries CodexBar's
`openai` source, never the `codex` OAuth subscription source. Spend counts upward;
no remaining balance is fabricated, even if a spending limit is reported.

Because CodexBar's `codex` (ChatGPT / Codex CLI subscription) and `openai`
(OpenAI Platform API spend) are separate providers, disabling `openai` in
CodexBar leaves `codex` subscription windows unaffected; it only stops `aiuse`
from collecting the `pi` OpenAI API spend meter (which has no other collector).
If you do not track OpenAI API spend in `aiuse` (or have `pi` disabled in
`aiuse`), disabling `openai` in CodexBar is safe.

No balance is inferred from Pi credentials, conversation token totals, a Codex
subscription, or an unverified spending limit. A Pi **balance** appears only after
the operator records a verified grant and console balance. Missing data is not
an unlimited allowance. Hidden/disabled providers stay hidden.

For a real prepaid/promotional grant, record the console's figures and grant
start using `aiuse set-credits pi --remaining USD --total USD --granted DATE`.
Add `--expires DATE` only when an actual expiry exists. Dates accept ISO dates
or timestamps. Do not substitute a pay-as-you-go spending limit for a grant.
The console reading expires after seven days; stored API estimates expire after 24 hours.
Costs never measures remaining cash. Both explicit manual refresh and automatic
refresh now expose `credit_estimate` metadata rather than numeric machine cash:
`authority: estimate_only`, `estimated_remaining_usd`, `costs_observed_at`,
`console_observed_at`, and unknown cost coverage. `balance_usd`, numeric credit
windows and routable headroom are withheld, with a cash UNKNOWN diagnostic.
Cash freshness uses the console observation time (unknown legacy provenance is
stale), never the Costs fetch time. A newer verified console observation can
restore measured cash evidence; no estimate-use policy is implicitly granted.
This deliberately tightens legacy/manual machine output too; the explicit
refresh command still prints and saves the same conservative estimate.
A newer verified Pi entry without `--expires` means **non-expiring**; it does not
inherit an earlier promotion's expiry. Equal or older entries cannot replace an
established reading or its grant clock.

Funding is currently provider-scoped, not bound to an account or organization.
If a snapshot contains multiple Pi rows, aiuse withholds the unbound balance from
**all** of them, including duplicate credentials for the same organization. It
never copies one grant into independently spendable pools. Use a single verified
funding context; multi-account grant binding is not supported by this format.

## Optional organization Costs API

Declare `OPENAI_ADMIN_KEY` through the managed credential setup, never in chat,
argv, a tracked file, or shell history. With an organization Admin API key and
verified grant parameters, refresh through managed environment injection:

```sh
sudo-secretspec run --reason "aiuse OpenAI cost report" -- aiuse refresh-credits pi
```

The launchd wrapper `packaging/launchd/aiuse-credits-refresh` refreshes both `claude-api` and `openai-api` hourly when installed.

The [official Costs endpoint](https://developers.openai.com/api/reference/resources/admin/subresources/organization/subresources/usage/methods/costs)
reports organization costs, **not remaining prepaid cash**. The displayed figure
is explicitly a conservative grant-derived estimate: the smaller of grant minus
reported costs and console balance minus costs in buckets ending after that
console reading. Overlapping daily buckets count in full; costs may also lag.
This can underestimate available credit and is not an exact live balance.
Other API clients spending the same organization's credit affect this estimate.

If funding is pay-as-you-go, the grant model does not apply. The CodexBar cost
meter still reports measured spend, but remaining capacity stays unknown until
an organizational budget cap is declared. Declare `monthly_spend_limit` under
`[plans.pi]` in `~/.config/aiuse/config.toml`:

```toml
[plans.pi]
monthly_spend_limit = 100
```

This anchors a cost meter whose period is a calendar or billing month against a
monthly budget ceiling, displaying in the `MONTH` matrix column with percentage
and pace. It does **not** apply to CodexBar's rolling "Last 30 days" meter (the only
spend source for `pi` today): that row stays spend-only with unknown headroom, so a
truly spent-out account shows no exhaustion signal (see the next section).
When both a monthly spend limit and a verified credit grant are present, the spend
limit tracks the monthly budget in the `MONTH` column, while the credit grant tracks
remaining cash liquidity in the `OTHER` column.

### Rolling 30-day spend is not billing-month spend

CodexBar's `openai` cost meter reports a **rolling** window (`period: "Last 30
days"`, the plan text of the row). That figure includes spend from before the
current grant or billing month began, so aiuse does not divide it by
`monthly_spend_limit`. On 2026-12-22 a $200.14 trailing figure against a $200 cap
(the ChatGPT Pro API grant size, renewed days earlier) read as `100u/0l` and
`↓$0.00 cap left` while $100+ remained.

When the period names a trailing window (`Last N days`, `Past N weeks`,
`N-day`, `rolling`), the row stays spend-only: `↑ $200.14 last 30d`, no percent,
no `MONTH` clock, no `cap left`, and a note saying the cap was not applied. In
`--json` and `--available` the pool has no window, so headroom is unknown (null
`binding_window`, no routable pool entry), never `0%` or exhausted. A cap that an
older snapshot already stamped onto such a row is removed when the snapshot is
re-read. `monthly_spend_limit` still applies unchanged when the period is a
calendar or billing month, or names no period.

To track real remaining dollars, record the console figures instead of a cap:

```sh
aiuse set-credits pi --remaining 140 --total 200 --granted 2026-12-16 --expires 2027-01-16
```

`--expires` is the lapse date of that grant (omit it for a non-expiring balance).
A recorded grant is shown as `↓ $140.00/$200.00 plan`; the trailing spend stays
informational.

### The `api-balance` row is the Codex login's credit count

The matrix `api-balance` row is CodexBar's `codex` credit count for the ChatGPT
login, not the OpenAI Platform wallet that the organization cost meter spends
from. A **zero** there therefore proves nothing about API funds (a Pro API grant
can sit beside it), and no collector or `set-credits` path verifies that wallet
for `codex`. A zero is rendered `credits unverified (Codex login shows 0)`, the
row sits in the `n/a` band instead of `empty`, and the pairing tag reads
`maybe same funds as api-spend`. A positive count is shown as reported, with the
plain `same funds` tag. The JSON `credits_remaining` and the window's routing
state for the Codex login are unchanged.

The reader follows all pages and rejects malformed/non-USD costs, negative
adjustments needing reconciliation, repeated buckets/cursors, empty reports,
and redirects. A failed refresh preserves the previous reading, which keeps
aging rather than being made fresh by the failure. Keys and response bodies are
never logged. Credit files are atomically updated under a lock so OMP and Pi
refreshes do not overwrite one another. The same lock protects operator updates
and rejects API results whose console anchor changed while the request ran.
Same-anchor refreshes cannot increase the last accepted balance, even when costs
regress or a bucket's results become empty. A genuinely newer operator console
anchor can reconcile the balance upward. For both Pi and OMP, operator updates
must have a strictly later observation timestamp: an equal timestamp is not a
new observation, regardless of write order or whether the balance rises or falls.
Old/equal writers return the already accepted reading without overwriting it,
and oversized updates are rejected before replacing either pool.
Legacy Pi API readings without anchor provenance require a refresh when an
operator anchor is present. OMP retains its purchased-credit calibration rules.

## Optional automatic refresh

Automatic refresh is off by default. To opt in, set:

```toml
[collectors.openai_cost]
enabled = true
```

Supply only `OPENAI_ADMIN_KEY` through an externally managed environment when
running collection. This hook never calls a credential broker or resolves keys.
It reuses `refresh-credits pi` validation, endpoint, conservative grant estimate,
and locked anchor checks. It does not spend model credits.

After ordinary sources finish, the hook skips hidden/disabled/excluded Pi,
provider filters that omit Pi, source pins other than `admin-api`, and multiple
Pi rows with ambiguous provider-scoped funding. A valid credit observation under
15 minutes old needs no refresh. Otherwise automatic callers share a nonblocking
query lock and a minimum 15-minute attempt interval, including failed attempts.
The reservation is durably written and synced before I/O; a write failure
prevents the request, and an uncertain or killed request retains its cooldown.
The automatic request sequence checks a cooperative 45-second deadline, with
at most 20 seconds of socket timeout per page and the existing 20-page limit.
A trickling response can exceed that time before the next deadline check, and
the credit-state save uses a blocking lock. This is not a hard wall-clock bound
on collection. ADE integrations needing one must supply an outer process
deadline; that containment is a separate deployment requirement. Explicit `refresh-credits` remains separate.
The existing snapshot overlay loads a successful saved estimate without
promoting it to measured cash. Anchors older than seven days are rejected. A failure or
throttled attempt leaves its original timestamp intact; notes and collector
errors distinguish refresh failure from fresh spend-only collection. Costs may
lag even after a successful refresh; this remains an estimate, not live cash.

A `--live` envelope describes collection, not balance freshness. CodexBar can
report fresh organization spend while the older operator balance remains stale
for routing. Seven-day console retention does not extend the 30-minute source
freshness limit. No key or unsupported funding context leaves remaining balance
unknown unless a still-valid recorded observation exists.

## Verification

The `test` GitHub Actions workflow supports manual Linux runs with
`workflow_dispatch`, in addition to main pushes and pull requests. The Pi tests
use injected responses only; live billing still requires credentials and verified
funding details. No Codex subscription quota is used by these tests.
