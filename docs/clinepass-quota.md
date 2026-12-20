# ClinePass quota

ClinePass is a subscription with **three nested windows** — the same shape as
OpenCode Go, not a prepaid wallet.

Official [usage docs](https://docs.cline.bot/getting-started/clinepass):

| Window         | What it is                                |
| -------------- | ----------------------------------------- |
| 5-hour rolling | Burst cap                                 |
| Weekly         | Calendar week (docs) / rolling 7d (API)   |
| Monthly        | Calendar month (docs) / rolling 30d (API) |

Although the docs say calendar week/month, the live `usage-limits` API emits
rolling `resetsAt` timestamps (arbitrary time-of-day) and omits `resetsAt` when
`percentUsed` is `0`, so `aiuse` marks ClinePass windows as `rolling=True` and
renders an unused monthly window as `0u/100l/30d↻`.

Burning the 5-hour bar spends the same ClinePass allotment as weekly/monthly.
`analysis.provider_overrides.clinepass.shared_allotment` is **true**, so pace
scoring uses the longest window.

List price used for value-at-risk is **$10/mo** (promo first months exist;
override `[plans.clinepass]` if yours differs).

## What `aiuse` shows

- Labels: `ClinePass 5-hour` / `weekly` / `monthly` (CodexBar slots and the
  native `clinepass` collector).
- Sources: CodexBar `api` (preferred) and native `GET …/plan/usage-limits`
  when `AIUSE_CLINE_API_KEY` or `sudo-secretspec get CLINE_API_KEY` is set.
- An idle or freshly bought plan reads 0% on all three windows with no reset
  time, because the API omits `resetsAt` at 0%. That is a real, usable plan, and
  aiuse classes it as `subscription_window` (not `unknown`) from the provider
  name alone (`SUBSCRIPTION_WINDOW_PROVIDERS`, 2026-11-21).
- A fresh or lightly used month is `mid`/`slow` with all three clocks filled.
  Do not treat a low 5-hour % as a separate “burn this” pool.

Cline pay-as-you-go API balance is a different product and is not these rows.

## Several accounts

Each ClinePass account gets its own labelled row once both sources know about
it (2026-10-23):

- **CodexBar:** `[collectors.codexbar] all_accounts = ["clinepass"]` adds
  `--all-accounts`, so every CodexBar token account returns its own row
  (`account` is the token-account label). Those providers skip the widget
  snapshot, which holds only the active account, and are queried live. A
  provider with no token accounts ("No token accounts configured") or no
  usable rows falls back to the plain query.
- **Native:** one `[[collectors.clinepass.accounts]]` table per account, with
  `label` plus `env` and/or `secret`. The key comes from `env` first, then
  `secretspec get --file <aiuse manifest> <secret>`, then
  `sudo-secretspec get <secret>`. One account's failure is an error row for
  that label; the others still report. With no tables, the single unlabelled
  `AIUSE_CLINE_API_KEY` / `CLINE_API_KEY` path is unchanged.

Use the CodexBar token-account names as native labels. Selection then runs per
account (an account only native reports keeps its row), and the cross-check
compares only rows whose labels match case-insensitively; an account one source
lacks is noted as unavailable, not as a disagreement.

A key whose Cline user has no ClinePass plan gets HTTP 404 with
`"error": "no plan history found for user"`, even when that user had a plan
until its last renewal. The native row says `ClinePass: no active plan on this
account (HTTP 404)`. aiuse then reads `GET /api/v1/users/me` for each configured
key, only when some account has no plan. When two labels belong to the same
Cline user, the row adds `same Cline user as <label> (one of these keys is
wrong)`. User ids are compared, never printed.

2026-12-20 on mac: the `djbclark` plan lapsed at its 2026-12-16 renewal.
`CLINE_PASS_KEY_2_TE` in mac's `sudo-secretspec` store held a second key of
that same user instead of the `t-e` user's key that vps-hub holds. Both rows
showed a bare `HTTP 404`.

## Live check (2026-11-21)

An idle account (t-e, 0% on all windows) answered a chat completion with HTTP
200, and the reset clocks filled in afterwards. A drained account (djbclark,
weekly 100%) refused with HTTP 429 `INFERENCE_CAP_ERROR` "You have reached your
weekly Clinepass limit. The limit resets in 2d 9h", exactly aiuse's weekly
reset. A tiny `max_tokens` (8) on the reasoning model returns a misleading 500
`empty response content` while the reasoning spends the budget: it is not a
quota signal, so probe with 64 or more.
