# Which pool does a seat spend? (`aiuse pool-of`)

Two long-lived agent seats must never share a pool: pool exhaustion takes both
down at once. They may share a _model_; they must not share a _pool_. aiuse
models every pool already; `aiuse pool-of` is the missing join from a harness
**route** to the pool id aiuse reports, so a script can assert the invariant.

```bash
aiuse pool-of pi/clinepass-work/cline-pass/some-model    # -> clinepass:default
aiuse pool-of --distinct "$THOUGHT_ROUTE" "$KEEPER_ROUTE"
aiuse pool-of --json --seat thought-thread --seat keeper --distinct
```

Exit codes: **0** every target resolved (and, with `--distinct`, no two share a
pool); **1** `--distinct` and two targets share a pool (also printed on stderr
as `SHARED POOL <id>: a, b`); **2** a target could not be resolved, config could
not be loaded, or a usage error. An unresolvable target outranks a collision: it
is a finding, never silence.

## Route grammar

`harness[/provider-or-account[/...]]`, the shape agent harnesses already print.

- **Harness fixes the provider** (`claude`, `codex`, `grok`, `grok-bot`,
  `grok_bot`, `grok-build`, `bugbot`, `copilot`, `devin`, `muse`, `zcode`,
  `codewhale`, `qwen`, `cline`): the rest is a model id and cannot change the
  pool. `grok-bot`, `grok-build`, and `bugbot` all resolve to `grok:default`
  (the unified Grok / The X Subscription weekly pool). `claude/claude-opus-5-5`
  is `anthropic:subscription` whatever the model, because Claude model caps are
  sublimits of one shared pool (`gating_pool_ids` also records
  `anthropic:fable` for Fable models).
- **Cursor** (`cursor`, `cursor-agent`) maps sub-pools explicitly: `auto` /
  `default` / `composer*` is `cursor:auto`, `grok-bot` / `grok_bot` is
  `grok:default` (unified Grok / The X Subscription weekly pool), any other
  model is `cursor:third_party`, and bare `cursor` is the conservative umbrella
  `cursor:total`. `cursor:auto` and `cursor:third_party` include both
  `cursor:total` and `grok:default` in `gating_pool_ids`, and `cursor:total`
  includes `grok:default`, because The X Subscription shares one weekly pool
  across Grok Bot, Grok Build, legacy Cursor, Bugbot, and Grok Chat.
- **omp** (`omp`, `claude-api`, `claudeplatform`, `anthropic-api`): `omp`,
  `omp/claude-*`, and `omp/anthropic/...` resolve to `anthropic:claude_api`,
  `omp/anthropic-api` to `anthropic:anthropic_api`, and `omp/openai/...` to
  `openai:openai_api`. Unknown `omp` segments exit 2.
- **Antigravity** (`agy`, `antigravity`, `gemini`) has two independent pools, so
  the model picks one: `claude-*`/`gpt-*` is `google:claude_gpt`, `gemini-*` is
  `google:gemini` (Gemini frontier models fold into `google:gemini` since Ultra
  shares one Gemini pool and a static route cannot know the plan). A bare `agy`
  is unresolved.
- **Multi-provider harnesses** (`pi`, `opencode`, `hermes`, `acp`): the second
  segment names the provider (`pi/openai-api/...` -> `openai:openai_api`,
  `pi/xai-oauth/...` -> `grok:default`, `pi/google/gemini-...` ->
  `google:gemini`, `pi/venice/...` -> `venice:default`, `pi/anthropic/...` ->
  `anthropic:claude_api`). Account suffixes such as `clinepass-work` or
  `opencode-go-work` are accepted only on multi-account providers; arbitrary
  hyphenated unknowns (`pi/pi-ollama/llama3`, `pi/claude-proxy/x`,
  `claude-custom`) stay unresolved.
- A bare provider id is a fair route (`clinepass`, `venice`).

The ids are the same `<vendor>:<pool_family>` strings `--available --json`
carries as `pool_id`.

## Named seats

Declare roles in the config and ask by name:

```toml
[seats]
thought-thread = "pi/clinepass-work/cline-pass/some-model"
keeper = "claude/claude-opus-5-5"
```

`aiuse pool-of --seat thought-thread --seat keeper --distinct` then fails when
the two collide, or when either is missing from `[seats]` or does not resolve.
`aiuse doctor` validates the table, including route resolvability.

## What it does not tell you

- It is static and offline: the pool a route **nominally** draws. No collector
  runs, and it says nothing about headroom (use `--available`).
- `--distinct` compares each route's `gating_pool_ids` (nominal pool plus
  conservative hard-coupled ceilings and rate gates): `cursor:auto` and
  `cursor:third_party` collide on `cursor:total` (and `grok:default`), all
  `cursor` / `grok-bot` / `bugbot` routes collide with `grok` on
  `grok:default`, and `omp` Anthropic routes collide with `claude` on
  `anthropic:subscription` (`rate_gated_by` in
  [`json-contract.md`](json-contract.md)), while `omp/openai/...` does not.
  Separate sub-accounts on one provider (`clinepass-work` vs
  `clinepass-personal`) still share one nominal `pool_id` (`clinepass:default`).
- It does not read a running harness; the route string is the input. Reading
  live agent lists (`--seats`) is left to the orchestrator that owns them.
