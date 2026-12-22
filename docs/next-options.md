# What next (post-3.0.0) and competitive gap difficulty

**Date:** 2026-08-02 (originally 2026-07-30; refreshed after 3.0.4 and the
quota-algorithm-audit issues #19–23, all closed — see
[`handoff.md`](handoff.md) for the detailed writeup; issue closed/open states
reconciled 2026-12-19 against `frdminc/aiuse`)
**Status:** Product issues **#1–#9** shipped; fix-plan Steps **1–34** done.
No mandatory numbered step.
**Related:** [`handoff.md`](handoff.md), [`competitive-landscape.md`](competitive-landscape.md),
[`AGENTS.md`](../AGENTS.md)

This note freezes the **recommended next actions** and an honest **effort map**
for remaining competitive gaps. Prefer this over re-deriving strategy from a
chat transcript.

---

## Product posture

`aiuse` is past “build the product.” Core ranking, five collectors, prepaid
`n/a`, shared allotment, suggest / status / serve, forecast fragments, History
learning, health probes, optional local-runtime notes, shared-semantics v0.1,
and packaging (**3.0.0**) are done.

High-ROI work is **distribution, data density, and input reliability** — not
cloning menubars, BI dashboards, or request routers.

---

## Recommended order (default)

| Priority             | Action                                                       | Why                                                                                                                    | Effort                          | Tracker                                                                                             |
| -------------------- | ------------------------------------------------------------ | ---------------------------------------------------------------------------------------------------------------------- | ------------------------------- | --------------------------------------------------------------------------------------------------- |
| **1**                | **Announce**                                                 | Best unpaid feedback channel; product ready enough                                                                     | Low (0.5–2h, **operator only**) | [#10](https://github.com/frdminc/aiuse/issues/10) (open; issue title says 3.0.7 — operator only)    |
| **2**                | **Let hourly LaunchAgent run**                               | History learning needs dense snapshots                                                                                 | None (already installed)        | Site `com.djbclark.aiuse`                                                                           |
| **3**                | **Source expansion (real, unblocked, not optional polish)**  | DeepSeek still has one live source; OpenRouter #17 resolved; #18 (Groq) closed 2026-08-02, confirmed resolved upstream | Medium (4–12h for #16)          | [#16](https://github.com/frdminc/aiuse/issues/16)                                                   |
| **4**                | **Optional polish only if pain is real**                     | MCP, History text, peer tickets, watch (`#15` fixtures closed 2026-08-07)                                              | See issues below                | [#11](https://github.com/frdminc/aiuse/issues/11)–[#14](https://github.com/frdminc/aiuse/issues/14) |
| **4b**               | **macOS collector trust (`aiuse trust`)**                    | **Shipped in 2.1.15** — caut codesign + `fix-codexbar-cache` (#679); operator may still run interactive probe/fix      | Done                            | [`macos-keychain-trust.md`](macos-keychain-trust.md) · release `v2.1.15`                            |
| **Avoid by default** | Menubar app, own scrapers, LiteLLM router, ccusage-as-plan-% | Wrong product identity / trust model                                                                                   | High                            | Do not open as default backlog                                                                      |

### Queue (end) — product constraints to keep honest

| Item                                                                           | Notes                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                        |
| ------------------------------------------------------------------------------ | ---------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| **Do not make normal interactive `aiuse` depend on the hourly snapshot cache** | Operator note (2026-07-27): treating the LaunchAgent’s hourly snapshots as the source of truth for a normal CLI run would be a mistake (stale quotas / wrong burn advice). **Current behavior is correct:** default CLI always live-collects via `run_collectors`; hourly only densifies History under `~/.cache/aiuse/snapshots`. **Exception:** `aiuse serve` may serve ≤`max_age` (default 3600s) disk/memory cache unless `?refresh=1` — keep that opt-in for agents, never silently make the main CLI path cache-first. |

**Zero-code coherent path:** post [#10](https://github.com/frdminc/aiuse/issues/10)
when ready and leave the agent collecting.

Open-ended “what next?” → **do not restart** fix plan at Step 1.

---

## Open / parked trackers

| Issue                                                                                               | State                 | Notes                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                |
| --------------------------------------------------------------------------------------------------- | --------------------- | -------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| [#1](https://github.com/frdminc/aiuse/issues/1)                                                     | **Done**              | Official cswap `lastGoodUsage` preferred; legacy cache fallback kept                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                 |
| [#2](https://github.com/frdminc/aiuse/issues/2)–[#9](https://github.com/frdminc/aiuse/issues/9)     | **Closed**            | Competitive-strategy pull shipped in 2.1.9 / 2.1.10                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                  |
| [#10](https://github.com/frdminc/aiuse/issues/10)                                                   | Open · operator       | Public announce draft (venues + copy); **do not auto-post**                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                          |
| [#11](https://github.com/frdminc/aiuse/issues/11)                                                   | Open · optional       | Thin MCP stdio over `aiuse serve` payloads                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                           |
| [#12](https://github.com/frdminc/aiuse/issues/12)                                                   | Open · optional       | Peer outreach for shared-quota-semantics (**last**)                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                  |
| [#13](https://github.com/frdminc/aiuse/issues/13)                                                   | Open · optional       | Richer History / operational insights (text, not BI)                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                 |
| [#14](https://github.com/frdminc/aiuse/issues/14)                                                   | Open · optional       | Optional `aiuse watch` pull refresh (not a menubar)                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                  |
| [#15](https://github.com/frdminc/aiuse/issues/15)                                                   | **Closed 2026-08-07** | More shared-quota-semantics fixtures (Antigravity, OpenCode Go, and Claude scoped-model weekly fixtures now present in `docs/shared-quota-semantics/fixtures/`)                                                                                                                                                                                                                                                                                                                                                                                                                                                      |
| [#16](https://github.com/frdminc/aiuse/issues/16)                                                   | Open · implemented    | DeepSeek 2nd prepaid-balance source: native `deepseek` collector landed 2026-10-09; needs a key + live check                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                         |
| [#17](https://github.com/frdminc/aiuse/issues/17)                                                   | **Closed 2026-08-21** | OpenRouter 2nd account-credit source (native collector added; CodexBar `Balance:$N` parity shipped in 3.0.27)                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                        |
| [#18](https://github.com/frdminc/aiuse/issues/18)                                                   | **Closed 2026-08-02** | Groq confirmed 3 agreeing live sources on 2 independent runs (was 0 on 2026-07-30) — resolved upstream, no code needed                                                                                                                                                                                                                                                                                                                                                                                                                                                                                               |
| [#19](https://github.com/frdminc/aiuse/issues/19)–[#23](https://github.com/frdminc/aiuse/issues/23) | **Closed 2026-08-02** | quota-algorithm-audit-2026-08-01.md — pace-scoring fixes, see [`handoff.md`](handoff.md)                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                             |
| [#30](https://github.com/frdminc/aiuse/issues/30)                                                   | Open                  | Research macOS Keychain access patterns for version-resilient security helpers                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                       |
| [#35](https://github.com/frdminc/aiuse/issues/35)                                                   | **Closed 2026-11-16** | `--generate-config` now emits all `KNOWN_COLLECTOR_KEYS` sections (verified in `1610089`)                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                            |
| [#36](https://github.com/frdminc/aiuse/issues/36)                                                   | **Closed 2026-11-16** | `clinepass` returns `[]` quietly when unconfigured and `sudo-secretspec` is absent (fixed in `1610089`)                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                              |
| [#61](https://github.com/frdminc/aiuse/issues/61)                                                   | Open                  | Consider renaming `openai`/`openai-api` human display to `codex`/`codex-api` (`SCOPE=openai`)                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                        |
| [#68](https://github.com/frdminc/aiuse/issues/68)                                                   | Open                  | Fresh `--available` reading can claim a pool is exhausted while it is serving requests (codex, 2026-11-29)                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                           |
| [#101](https://github.com/frdminc/aiuse/issues/101)                                                 | Open                  | Default availability check fails when deprecated collectors are absent                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                               |
| Other closed post-3.0.4 issues                                                                      | **Closed**            | [#24](https://github.com/frdminc/aiuse/issues/24) (2026-08-02), [#28](https://github.com/frdminc/aiuse/issues/28) (2026-08-15), [#29](https://github.com/frdminc/aiuse/issues/29) (2026-08-04), [#33](https://github.com/frdminc/aiuse/issues/33)/[#34](https://github.com/frdminc/aiuse/issues/34)/[#37](https://github.com/frdminc/aiuse/issues/37)/[#51](https://github.com/frdminc/aiuse/issues/51) (2026-11-16), [#52](https://github.com/frdminc/aiuse/issues/52) (2026-11-12), [#67](https://github.com/frdminc/aiuse/issues/67) (2026-12-14), [#69](https://github.com/frdminc/aiuse/issues/69) (2026-12-02) |
| Durable omp rate gate                                                                               | Shipped · 3.9.4       | Fail-closed latch + 429-log ingestion + `aiuse gate` (2026-10-22). Follow-ups: serve suggestions predate gate evaluation; spend-path (omp TUI) never consults aiuse — [oh-my-pi #10733](https://github.com/can1357/oh-my-pi/issues/10733) commented 2026-10-22. [`omp-cloud-credits.md`](omp-cloud-credits.md)                                                                                                                                                                                                                                                                                                       |
| Step **35**                                                                                         | Parked                | ccusage ≠ plan % — [`claude-local-usage.md`](claude-local-usage.md)                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                  |

---

## Competitive gaps: how hard to narrow further?

Remaining weaknesses vs quotabot / onWatch / Layer 1 (see
[`competitive-landscape.md`](competitive-landscape.md)) fall into three buckets.

### Easy wins (worth it _if_ you feel the pain)

| Gap                            | Reality                                                                 | Effort                        | Tracker                                                                |
| ------------------------------ | ----------------------------------------------------------------------- | ----------------------------- | ---------------------------------------------------------------------- |
| MCP stdio on `serve`           | Agents that only speak MCP can’t use loopback JSON easily               | Medium (~1–3 days thin tools) | [#11](https://github.com/frdminc/aiuse/issues/11)                      |
| Richer History text            | More narrative from existing snapshot data; no charts                   | Low–medium                    | [#13](https://github.com/frdminc/aiuse/issues/13)                      |
| More shared-semantics fixtures | Antigravity, OpenCode Go, and Claude scoped-model weekly fixtures added | Low                           | [#15](https://github.com/frdminc/aiuse/issues/15) (closed 2026-08-07)  |
| Collector reliability polish   | Prefer web over local estimate; clearer cross-check messages            | Low–medium                    | Incremental; preserve Step 33's official-field + legacy-cache fallback |

Closes “quotabot has MCP” only for **read-only ranking**, not leases/LiteLLM.
Do MCP **only** if you actually use MCP clients against ranking daily.

### Medium work (partial close; diminishing returns)

| Gap                 | Reality                                     | Effort                                                   | Tracker / policy                                                     |
| ------------------- | ------------------------------------------- | -------------------------------------------------------- | -------------------------------------------------------------------- |
| Ambient “always on” | `status` is pull; no menubar                | Medium for watch-mode CLI; **High** for native menubar   | [#14](https://github.com/frdminc/aiuse/issues/14); prefer companions |
| Agent routing depth | No leases, budgets, LiteLLM, model registry | **High**                                                 | Out of scope; stay advisor                                           |
| Local as capacity   | Probes are INFO only                        | Medium to rank when empty; High for hardware-fit routing | Keep advisory by default                                             |
| Forecast “loudness” | Fragments exist; no dashboard               | Low–medium text/JSON; High for charts                    | Lean pace + waste $, not sparklines                                  |

Best ambient strategy remains: **compose** CodexBar/OpenUsage + `aiuse`
([`companion-stack.md`](companion-stack.md)).

### Hard / don’t chase (wrong shape)

| Gap                               | Why hard                                           | Policy                         |
| --------------------------------- | -------------------------------------------------- | ------------------------------ |
| Own multi-provider scrape matrix  | Auth, ToS, drift, forever maintenance              | Stay PATH-aggregator           |
| Full history BI + anomaly product | Daemon + SQLite + dashboard = onWatch              | Compose, don’t rebuild         |
| Always-visible menubar parity     | Swift/macOS app lifecycle                          | Document companion stack; stop |
| ccusage as plan %                 | Category error (local burn ≠ subscription windows) | Step 35 parked                 |

---

## Strategic synthesis

Cheap Layer-2 gaps that matter for a **human portfolio** tool are closed
(suggest, status, serve, forecast copy, History, health_path, local note,
semantics). What’s left is mostly:

1. **Depth that isn’t this product’s job** (menubar, BI, request router), or
2. **Quality of inputs** (cswap last-good, collector honesty), or
3. **Distribution** (announce + real users).

Narrowing “gaps with quotabot/onWatch” further is **easy only while it stays a
thin CLI**. Each step toward _their_ product shape gets expensive and dilutes
the aggregator story.

### If we do one code thing

1. **Nothing code-related** until [#10](https://github.com/frdminc/aiuse/issues/10)
   ships — highest leverage.
2. **If agents need it:** thin MCP stdio ([#11](https://github.com/frdminc/aiuse/issues/11)).
3. **If humans need it:** richer History text ([#13](https://github.com/frdminc/aiuse/issues/13))
   or optional `watch` ([#14](https://github.com/frdminc/aiuse/issues/14)), not a dashboard.
4. **Never by default:** menubar, proxy, sixth collector from a decision peer.

---

## Better investment than more collectors

Reaffirmed from competitive strategy (do **not** add quotabot/onWatch/ccusage
as ranking inputs):

1. Collector reliability — preserve the cswap official-last-good + legacy-cache path.
2. Decision-layer polish — ladder edge cases, shared allotment, prepaid `n/a`, denser history.
3. Optional MCP stdio on top of `serve` — only if agents need native MCP.
4. Companion stack docs — keep composing ambient + rank.
5. Peer outreach for shared-quota-semantics — optional last ([#12](https://github.com/frdminc/aiuse/issues/12)).

---

## When this doc should change

- After [#10](https://github.com/frdminc/aiuse/issues/10) is posted (mark announce done).
- When a new collector-reliability gap emerges.
- When an optional issue (#11–#14; #15 closed 2026-08-07) is shipped or explicitly wontfix.
- If product identity shifts (e.g. operator decides router _is_ in scope) — update
  [`competitive-landscape.md`](competitive-landscape.md) first, then this file.
