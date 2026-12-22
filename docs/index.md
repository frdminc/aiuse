# Documentation index

Use this page when you need more than the quick-start README. It groups the
project's guides by the job they help you do; most people only need one or two.

## Automation and agents

- [`json-contract.md`](json-contract.md) — stable `aiuse --json` fields and exit codes for scripts, cron, and agents.
- [`data-corrections.md`](data-corrections.md) — which aiuse build collected a record (`aiuse_version`), and how to find and correct history from a buggy build.
- [`agent-api.md`](agent-api.md) — `aiuse serve` loopback HTTP API for long-lived local agents.
- [`seat-pools.md`](seat-pools.md) — `aiuse pool-of` maps a harness route or `[seats]` role to its pool id; `--distinct` checks that nominal pools and conservative shared-ceiling/rate-gate groups differ.
- [`shared-quota-semantics/`](shared-quota-semantics/) — language-neutral schemas, enums, pace formulas, and golden fixtures that another project can reuse without importing `aiuse`.
- [`shared-quota-semantics.md`](shared-quota-semantics.md) — rationale and design notes for the shared semantics package.
- [`companion-stack.md`](companion-stack.md) — menu-bar companions and `aiuse status` / `prompt` integrations.
- [`scheduling.md`](scheduling.md) — macOS LaunchAgent setup for hourly snapshots.
- [`attribution.md`](attribution.md) — what spent the quota: token ledgers, adaptive sampling (`aiuse sample`), `aiuse attribute`.
- [`history-learning.md`](history-learning.md) — snapshot retention and history-based learning.
- [`collector-concurrency.md`](collector-concurrency.md) — parallel collection and timeout behavior.

## Install, configuration, and trust

- [`packaging.md`](packaging.md) — installation channels and maintainer release flow.
- [`../packaging/install-deps.sh`](../packaging/install-deps.sh) — install/check optional source tools.
- [`collectors-caut-openusage.md`](collectors-caut-openusage.md) — caut, caam, OpenUsage.ai, and OpenUsage.sh are deprecated (overlap); happy to re-add them.
- [`macos-keychain-trust.md`](macos-keychain-trust.md) — `aiuse trust` and macOS Keychain prompts.
- [`macos-keychain-trust-plan.md`](macos-keychain-trust-plan.md) — implemented plan for `aiuse trust` (stable codesign for `caut`, `aiuse doctor` warning, and CodexBar status/grant-guide with read-only prefs peek).
- [`sync-cookies.md`](sync-cookies.md) — `aiuse sync-cookies` for syncing macOS Cursor/Grok sessions to a headless Linux box.
- [`../config/config.example.toml`](../config/config.example.toml) — annotated configuration example.
- [`../completions/`](../completions/) — bash and zsh completions.

## Provider and collector notes

- [`provider-identity.md`](provider-identity.md) — canonical provider id vs config key, and window identity across collectors that label the same window differently.
- [`cswap-reliability.md`](cswap-reliability.md) — Claude multi-account source reliability.
- [`codexbar-debugging.md`](codexbar-debugging.md) — CodexBar file log, levels, Debug-screen sections, stale widget snapshot.
- [`opencode-go-quota.md`](opencode-go-quota.md) — authoritative OpenCode Go web data and shared quota behavior.
- [`opencode-zen-balance.md`](opencode-zen-balance.md) — Zen-balance source audit, SecretSpec setup, and Chrome credential refresh.
- [`openai-credits-expiry.md`](openai-credits-expiry.md) — why the `api-balance` row has no reset (OpenAI credits expire 12 months after purchase, not monthly) and `[credits.codex] expires_at` for a countdown.
- [`omp-cloud-credits.md`](omp-cloud-credits.md) — Claude cloud-session credits (an expiring dollar grant) reported as the `omp` provider, in the board, `--json` and `--for-chat`.
- [`pi-openai-credits.md`](pi-openai-credits.md) — OpenAI API spend and verified grants (`POOL` `openai-api`, legacy `pi` provider), independent of Codex subscription windows (`POOL` `openai`, `SCOPE` `codex`).
- [`paseo.md`](paseo.md) — Paseo daemon `paseo usage ls` as a second source for claude, codex, copilot, grok, and antigravity.
- [`source-coverage.md`](source-coverage.md) — which services currently have multiple live client sources and which do not.
- [`acp-usage.md`](acp-usage.md) — ACP context fill and per-turn tokens from acp-run logs; `aiuse usage-sources` and `[usage_sources]` pins.
- [`caam.md`](caam.md) — caam vault-profile limits (claude/codex/grok/cursor), last-resort cross-check peer.
- [`cursor-quota.md`](cursor-quota.md) — Cursor total, auto, third-party, on-demand, and grok-bot pools.
- [`copilot-quota.md`](copilot-quota.md) — GitHub Copilot monthly premium requests and Copilot Free allowances (`gh`) vs reactive rolling 7-day and 5-hour rate limits.
- [`copilot-value-2026-10.md`](copilot-value-2026-10.md) — 2026-10-21 value check of Copilot Pro+ AI-credit burn from snapshots; recommends Pro ($10) for bursty use alongside other pools.
- [`clinepass-quota.md`](clinepass-quota.md) — ClinePass 5h / weekly / monthly shared allotment.
- [`zai-quota.md`](zai-quota.md) — z.ai GLM coding-plan 5h / weekly credits.
- [`grok-quota.md`](grok-quota.md) — Grok weekly pool + Extra Usage Credits (`grok_billing` native collector).

- [`devin-quota.md`](devin-quota.md) — Devin Free/Pro/Max daily + weekly included quota.
- [`venice-quota.md`](venice-quota.md) — Venice API USD/DIEM balance; "Balance unavailable" means `canConsume: false` (below Venice's spend buffer), not a fetch failure.
- [`muse-quota.md`](muse-quota.md) — Muse Code pay-as-you-go spend, plus the 5 h / weekly plan percent when `subs_usage` is present.
- [`muse-investigation.md`](muse-investigation.md) — superseded 2026-08-21 Muse support investigation (endpoint guess is stale; see [`muse-quota.md`](muse-quota.md) for the live collector).
- [`bedrock-quota.md`](bedrock-quota.md) — AWS account total spend from Cost Explorer (not CodexBar's Bedrock row), one read per 6h and only after other usage moves.
- [`qwencloud-quota.md`](qwencloud-quota.md) — QwenCloud plans + PAYG limit via `qwencloud` CLI; Alibaba Cloud (Bailian) `alibaba` via `bl`.
- [`googledeveloper-quota.md`](googledeveloper-quota.md) — Google Developer Program monthly credits (Chrome cookies, DBSC rotation, `aiuse --update-cache`), Cloud Billing welcome credits, and CodexBar fallback notes.
- [`sipb-quota.md`](sipb-quota.md) — opt-in MIT SIPB self-hosted LLM endpoint (`sipb` collector, `UNKNOWN` billing kind, 120s timeout, trusted TLS required, MITnet-only).
- [`antigravity-pools.md`](antigravity-pools.md) — independent Gemini and Claude/GPT pools.
- [`tokscale-per-provider-investigation.md`](tokscale-per-provider-investigation.md) — current tokscale per-provider limitation.
- [`claude-local-usage.md`](claude-local-usage.md) — why local Claude activity is distinct from subscription quota.

## Product and implementation background

- [`pretty-display.md`](pretty-display.md) — terminal rendering choices.
- [`watch-mode.md`](watch-mode.md) — design for opt-in `aiuse watch` (Issue #14).
- [`competitive-landscape.md`](competitive-landscape.md) — product positioning and comparable tools.
- [`next-options.md`](next-options.md) — optional future work and issue map.
- [`consumption-flexibility-plan.md`](consumption-flexibility-plan.md) — original scoring-design background.
- [`taxonomy-migration-plan.md`](taxonomy-migration-plan.md) — migration plan from TUI-centric display to the 4-axis taxonomy (Phase 2 / Schema 1.6 `POOL` / `SCOPE` alignment and additive fields shipped; Phases 3–4 pending).

## Maintainers and contributors

- [`../AGENTS.md`](../AGENTS.md) — repository orientation and current priorities.
- [`agent-doc-map.md`](agent-doc-map.md) — agent-oriented doc map moved out of `AGENTS.md` (path, what it is, and when to read it).
- [`current-status.md`](current-status.md) — long-form project status moved out of `AGENTS.md` (schema notes, registered and deprecated collectors, CodexBar HTTP, attribution, watch timing, and `omp`).
- [`../CHANGELOG.md`](../CHANGELOG.md) — what changed in each release; add an entry before every `just release`.
- [`handoffs/`](handoffs/) — per-session handoffs; the newest file is the resume point.
- [`ralph-orchestrator-phase1-pilot.md`](ralph-orchestrator-phase1-pilot.md) — parked Phase 1 ralph-orchestrator PRD (`aiuse-juk`).
- [`handoff.md`](handoff.md) — archive of releases 2.1.16–3.0.12, superseded by `handoffs/`.
- [`fix-implementation-plan.md`](fix-implementation-plan.md) — completed review-derived implementation plan.
- [`quota-algorithm-audit-2026-08-01.md`](quota-algorithm-audit-2026-08-01.md) — pending implementation plan for issues #19–#22 (Cursor pool split, overage awareness, dual-debit investigation), with a full verified vendor-quota-structure appendix.
- [`code-review-2026-07-23.html`](code-review-2026-07-23.html) — adversarial review source material.
- [`review-workflow.js`](review-workflow.js) — reproducible review workflow.
- [`generate-readme-demo.py`](generate-readme-demo.py) — generates the README's synthetic output demo.
- [`memory/`](memory/) — thin project-memory index for compatible agent tooling.
