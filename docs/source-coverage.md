# Live source coverage

`aiuse` deliberately keeps every successful live reading for cross-checking,
then selects one source for the priority ladder. A provider having two source
names does **not** necessarily mean two independent upstream authorities:
tools can share a browser session, an OAuth endpoint, or a billing API.

ACP logs are a further reading, not another plan meter. See
[`acp-usage.md`](acp-usage.md). `aiuse usage-sources` lists the quota tools
and the ACP reading for each service. `[usage_sources]` can pin one of them;
the default stays the blend in `collectors/runner.py`.

## Shipped collector modules on `main`

This table lists every collector module dispatched by
`src/aiuse/collectors/runner.py` on `main`. It reflects repository code, not a
new live audit.

| Module                | Source id(s)                     | Kind                                                                     | Docs                                                                               |
| --------------------- | -------------------------------- | ------------------------------------------------------------------------ | ---------------------------------------------------------------------------------- |
| `acp_usage.py`        | `acp`                            | Local logs (`acp-run` JSONL context/turn readings)                       | [`acp-usage.md`](acp-usage.md)                                                     |
| `bailian.py`          | `bailian`                        | Native CLI (`bl` / `bailian`, Alibaba Cloud Bailian)                     | [`qwencloud-quota.md`](qwencloud-quota.md)                                         |
| `caam.py`             | `caam`                           | External aggregator CLI (`caam` vault profiles; deprecated)              | [`caam.md`](caam.md)                                                               |
| `caut.py`             | `caut`                           | External aggregator CLI (`caut`; deprecated)                             | [`collectors-caut-openusage.md`](collectors-caut-openusage.md)                     |
| `clinepass.py`        | `clinepass`                      | Native HTTP API (`api.cline.bot`)                                        | [`clinepass-quota.md`](clinepass-quota.md)                                         |
| `codexbar.py`         | `codexbar`                       | External aggregator CLI / loopback HTTP (`codexbar`)                     | [`codexbar-debugging.md`](codexbar-debugging.md)                                   |
| `copilot.py`          | `copilot`                        | Native CLI (`gh api copilot_internal/user`, Free plan)                   | [`copilot-quota.md`](copilot-quota.md)                                             |
| `cswap.py`            | `cswap`                          | External CLI + local cache (`cswap`, multi-account Claude Code)          | [`cswap-reliability.md`](cswap-reliability.md)                                     |
| `deepseek.py`         | `deepseek`                       | Native HTTP API (`api.deepseek.com/user/balance`)                        | —                                                                                  |
| `google_developer.py` | `google_developer`               | Native HTTP (`me.developers.google.com` via browser cookies)             | [`googledeveloper-quota.md`](googledeveloper-quota.md)                             |
| `grok.py`             | `grok_billing`                   | Native HTTP API (`cli-chat-proxy.grok.com/v1/billing`)                   | [`grok-quota.md`](grok-quota.md)                                                   |
| `hermes.py`           | `hermes`                         | Local logs (`~/.local/state/hermes/*/latest-usage.json`)                 | —                                                                                  |
| `muse.py`             | `muse`                           | Native HTTP API (`api.meta.ai` Bearer / `dev.meta.ai` cookie GraphQL)    | [`muse-quota.md`](muse-quota.md)                                                   |
| `omp_agent_db.py`     | `omp_agent_db`, `omp_models_yml` | Local SQLite/YAML metadata (`~/.omp/agent/`; deprecated, off by default) | [`omp-cloud-credits.md`](omp-cloud-credits.md)                                     |
| `opencode_go.py`      | `opencode_go`                    | Native HTTP API (`opencode.ai/zen/go/v1/usage`, console fallback)        | [`opencode-go-quota.md`](opencode-go-quota.md)                                     |
| `opencode_zen.py`     | `opencode_zen`                   | Native HTTP API (`opencode.ai/console/api/billing/status`)               | [`opencode-zen-balance.md`](opencode-zen-balance.md)                               |
| `openrouter.py`       | `openrouter_api`                 | Native HTTP API (`openrouter.ai/api/v1/credits`)                         | —                                                                                  |
| `openusage.py`        | `openusage_ai`                   | External aggregator CLI / loopback HTTP (`openusage`; deprecated)        | [`collectors-caut-openusage.md`](collectors-caut-openusage.md)                     |
| `openusage_sh.py`     | `openusage_sh`                   | External aggregator CLI (`openusage-sh`; deprecated)                     | [`collectors-caut-openusage.md`](collectors-caut-openusage.md)                     |
| `paseo.py`            | `paseo`                          | Local daemon CLI (`paseo usage ls --json`)                               | [`paseo.md`](paseo.md)                                                             |
| `qwencloud.py`        | `qwencloud`                      | Native CLI (`qwencloud`)                                                 | [`qwencloud-quota.md`](qwencloud-quota.md)                                         |
| `rfab.py`             | `rfab`                           | Native HTTP API (`api.rfab.ai/api/tokens/balance`)                       | —                                                                                  |
| `sipb.py`             | `sipb`                           | Native HTTP API (`llms-dev-1.mit.edu/api`)                               | [`sipb-quota.md`](sipb-quota.md)                                                   |
| `tokscale.py`         | `tokscale`                       | External aggregator CLI (`tokscale`)                                     | [`tokscale-per-provider-investigation.md`](tokscale-per-provider-investigation.md) |

Internal helper and infrastructure modules under `src/aiuse/collectors/` (not
standalone collectors dispatched in `runner.py`):

- `__init__.py` — package docstring.
- `base.py` — shared subprocess execution and error helpers (`run_json`, `which`, `CollectorError`, `CollectorTimeout`, `CollectorNotInstalled`).
- `runner.py` — orchestrator (`run_collectors`, source priority, selection, and cross-checks).
- `throttle.py` — cross-process minimum query interval gate and timeout backoff (`QueryGate`, `TimeoutBackoff`).
- `bedrock_cost.py` — AWS Cost Explorer total-spend helper used by `codexbar.py` (see [`bedrock-quota.md`](bedrock-quota.md)).
- `bedrock_gate.py` — read-frequency and spend-movement gate for `bedrock_cost.py` and `codexbar.py` (see [`bedrock-quota.md`](bedrock-quota.md)).
- `opencode_keys.py` — shared OpenCode API-key resolver used by `opencode_go.py` and `opencode_zen.py` (and `_KEY_LABELS` in `src/aiuse/report.py`).

## Historical local audit (2026-08-02)

Historical snapshot preserved as recorded on 2026-08-02 (no newer live audit
has been run for the module table above). This was collected with
`aiuse -q --json` and the snapshot's cross-checks, without recording account
names or credentials. Availability remains machine- and login-dependent.
Refreshed from the 2026-07-30 audit below while triaging issues #16-#18 (source
expansion); see [`next-options.md`](next-options.md) and
[`handoff.md`](handoff.md).

| Service                 | Successful local client sources                                                     | Interpretation                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                         |
| ----------------------- | ----------------------------------------------------------------------------------- | -------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| Claude Code             | cswap, OpenUsage.ai, tokscale                                                       | Multiple live measurements; cswap remains the multi-account authority.                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                 |
| Codex                   | CodexBar, OpenUsage.ai, OpenUsage.sh, tokscale                                      | Four agreeing live client sources.                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                     |
| GitHub Copilot          | CodexBar, OpenUsage.ai, tokscale                                                    | Multiple live measurements; tokscale remains the selection priority.                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                   |
| Cursor                  | CodexBar, OpenUsage.ai                                                              | Down from 3 to 2, confirmed persistent (not a single-poll fluke) — diagnosed root cause: OpenUsage.sh's telemetry daemon serves a stale cached `UNKNOWN` for `cursor` even after a Homebrew upgrade (0.24.0→0.24.1) and a daemon restart, while a one-shot `openusage-sh export --source direct` succeeds immediately with correct live data. Filed upstream: [janekbaraniewski/openusage#293](https://github.com/janekbaraniewski/openusage/issues/293). No `aiuse`-side code change — Cursor's real quota tracking runs through CodexBar (already authoritative here) with OpenUsage.ai corroborating on-demand; losing OpenUsage.sh's third cross-check reading doesn't change any alert or verdict. Revisit only if upstream ships a fix and we want the extra corroboration back. |
| Grok                    | CodexBar, OpenUsage.ai, tokscale + native `grok_billing` (Extra Usage Credits only) | **Changed from 0 to 3** since 2026-07-30 — confirmed on two independent runs, not a fluke. Issue [#18](https://github.com/frdminc/aiuse/issues/18) closed as already resolved upstream, no `aiuse`-side code needed. Added 2026-09-27: native `grok_billing` supplements the weekly pool with purchased Extra Usage Credits, which CodexBar's `grok-cli-proxy` export cannot see; see [`grok-quota.md`](grok-quota.md).                                                                                                                                                                                                                                                                                                                                                                |
| Google Antigravity      | CodexBar, OpenUsage.ai                                                              | Two live client sources.                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                               |
| OpenCode Go             | CodexBar, OpenUsage.ai                                                              | Two readings, but billing-web data and local estimates may disagree; prefer CodexBar web data.                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                         |
| OpenCode Zen            | native `opencode_zen`                                                               | Down from 2 to 1, confirmed persistent and diagnosed — root cause found in CodexBar's own Swift source (`OpenCodeGoUsageFetcher.swift`): a 250ms race (`optionalZenBalanceJoinGrace`) between the OpenCode Go subscription fetch and the Zen balance fetch silently drops Zen's data whenever the Zen request is the slower of the two, which is common under normal network conditions. Filed upstream: [steipete/CodexBar#2581](https://github.com/steipete/CodexBar/issues/2581). No `aiuse`-side code change — the native `opencode_zen` collector remains the authoritative source for this service regardless.                                                                                                                                                                   |
| DeepSeek prepaid        | CodexBar only                                                                       | Unchanged as of 2026-08-02 — one successful client source in that audit. Superseded on `main` by the 2026-10-09 (#16) native `src/aiuse/collectors/deepseek.py` collector (unverified live here; see [Update 2026-10-09 (#16)](#practical-implication)).                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                               |
| OpenRouter prepaid      | CodexBar, native `openrouter`                                                       | Two successful client sources. Issue #17 resolved.                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                     |
| QwenCloud               | native `qwencloud` (CLI, OAuth)                                                     | Added 2026-08-22. CodexBar also ships a `qwen-cloud` provider (Chrome cookies) reporting the same canonical id; a potential cross-check peer, not required. See [`qwencloud-quota.md`](qwencloud-quota.md).                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                            |
| Alibaba Cloud (Bailian) | native `bailian` (bl CLI, console OAuth)                                            | Added 2026-08-22. Same gateway CodexBar's alibaba-*-plan providers wrap; see [`qwencloud-quota.md`](qwencloud-quota.md).                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                               |

## Practical implication

**Cursor's missing third source is a diagnosed upstream bug, not an `aiuse`
gap.** OpenUsage.sh's telemetry daemon (not its direct-poll path) serves a
stale, day-old `UNKNOWN` snapshot for `cursor` regardless of binary version
or daemon restart — filed as
[janekbaraniewski/openusage#293](https://github.com/janekbaraniewski/openusage/issues/293).
No action needed here: Cursor's burn/conserve scoring is unaffected since
CodexBar (already authoritative) and OpenUsage.ai both still work.

**OpenCode Zen's missing second source is also a diagnosed upstream bug.**
CodexBar's own Go-subscription-vs-Zen-balance fetch race silently drops Zen
data under normal network timing — filed as
[steipete/CodexBar#2581](https://github.com/steipete/CodexBar/issues/2581).
No action needed: the native `opencode_zen` collector remains authoritative.

As of the 2026-08-02 audit, DeepSeek was the only prepaid service with one
client source on this machine (OpenRouter resolved via #17). See the
2026-10-09 (#16) update immediately below for the native collector shipped on
`main`.

**Update 2026-10-09 (#16):** aiuse now has a native `deepseek` collector
(`src/aiuse/collectors/deepseek.py`) that reads DeepSeek's documented
read-only `GET https://api.deepseek.com/user/balance` with an ordinary API key
(no tokens spent). It is quiet until `AIUSE_DEEPSEEK_API_KEY` or SecretSpec
`DEEPSEEK_API_KEY` is supplied, and it is preferred over CodexBar for the
`deepseek` provider, with CodexBar cross-checking. A CNY balance stays in
`credits_remaining` (never converted to `balance_usd`). Not yet verified live
here: DeepSeek is under the operator's `[disabled_services]` and no key is
configured, so this machine still shows one source until both change.
**Groq was the one that changed materially**: confirmed across two
independent live runs, it went from a hard CodexBar fetch error (zero usable
sources — the entire premise of issue #18) to three agreeing live sources.
Closed #18 as already resolved upstream without implementing anything.
DeepSeek/OpenRouter prepaid balances are marked `n/a` and never drive
use-it-or-lose-it ranking, so their single-source status does not change
burn recommendations.

## Previous audit (2026-07-30)

| Service            | Successful local client sources                | Interpretation                                                                                                 |
| ------------------ | ---------------------------------------------- | -------------------------------------------------------------------------------------------------------------- |
| Claude Code        | cswap, OpenUsage.ai, tokscale                  | Multiple live measurements; cswap remains the multi-account authority.                                         |
| Codex              | CodexBar, OpenUsage.ai, OpenUsage.sh, tokscale | Four agreeing live client sources.                                                                             |
| GitHub Copilot     | CodexBar, OpenUsage.ai, tokscale               | Multiple live measurements; tokscale remains the selection priority.                                           |
| Cursor             | CodexBar, OpenUsage.ai, OpenUsage.sh           | Multiple readings; the on-demand metric may differ by tool.                                                    |
| Grok               | CodexBar, OpenUsage.ai, tokscale               | Multiple live measurements.                                                                                    |
| Google Antigravity | CodexBar, OpenUsage.ai                         | Two live client sources.                                                                                       |
| OpenCode Go        | CodexBar, OpenUsage.ai                         | Two readings, but billing-web data and local estimates may disagree; prefer CodexBar web data.                 |
| OpenCode Zen       | CodexBar, native `opencode_zen`                | Two independent client implementations of the **same** OpenCode billing service, not two upstream authorities. |
| DeepSeek prepaid   | CodexBar only                                  | One successful client source.                                                                                  |
| OpenRouter prepaid | CodexBar only                                  | One successful client source.                                                                                  |
| Groq               | none (CodexBar fetch error)                    | No usable live reading in this audit.                                                                          |

For a fresh audit, run:

```bash
aiuse -q --json > /tmp/aiuse.json
```

Look at `snapshot.cross_checks`: an `unavailable` check names a service with
only one successful source in that run. The complete JSON shape is documented
in [`json-contract.md`](json-contract.md).
