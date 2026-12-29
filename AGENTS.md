# Agent entry point

This file is where an AI agent working in this repository should start. It
exists specifically so a fresh agent session — with no prior context — can
find what it needs in one hop instead of re-discovering the repo's shape.

**Mutual links:** this file, [`README.md`](./README.md), and
[`docs/fix-implementation-plan.md`](docs/fix-implementation-plan.md) all link
to each other, each near the top of the file, so landing on any one of the
three gets you to the other two immediately.

## Active priorities (what to do next)

**Start every session by syncing with GitHub:** `git fetch origin && git pull --ff-only`
(a rebase instead of `--ff-only` only when the tree already carries your own unpushed
commits). Parallel sessions land features and releases here between handoffs, so a stale
checkout is the most common cause of a confusing session — that is how the 3.5.0 release
and the Cursor-pools batch arrived after a handoff written against 3.4.3 (djbclark,
2026-10-14). Check `git log --oneline -6` and `git branch -r --no-merged origin/main`
before assuming the tree is what the handoff describes.

**Status:** Package/CLI **`aiuse`**; the current version is in `pyproject.toml`
and `aiuse --version`, release history in [`CHANGELOG.md`](CHANGELOG.md), so
no version number is kept here to go stale (PyPI/GitHub/Homebrew; 3.9.4 made the omp gate a durable fail-closed latch —
evidence persisted in `~/.local/state/aiuse/rate-gates.json`, Anthropic 429
retry-after ingested from omp's own logs, `aiuse gate status|clear`, and the
watch `a` sweep leaves deprecated collectors at their configured state;
[`docs/omp-cloud-credits.md`](docs/omp-cloud-credits.md); codex-astra
reviewed 2026-10-22; 3.7.0 added the `omp` row, OTHER column, and
PACE-after-SCOPE layout; 3.7.1 reworded the gate's JSON semantics). Fix-plan
Steps **1–34** and product issues **#1–#9**
done. JSON schema **1.10** (introduced in 5.11.0) adds measured monthly budgets and
pool-specific operator gates ([JSON contract](docs/json-contract.md#whats-new-in-schema-110)).
Schema **1.9**, introduced in 5.8.0, added `unavailable[].recovery` to explain a
null `available_at`, and made the account headline ignore spent prepaid balances
when it has subscription windows.
Schema 1.8, in 5.4.0, added `unavailable[]` in `--available --json`, advisory per-service floors, the latest-reset `available_at`, refresh-gate fields and the evidence-gated Argon fold; 1.7 added `aiuse_version`, the collecting build, on every envelope and persisted record: [`docs/data-corrections.md`](docs/data-corrections.md); self-describing output, `aiuse --available`,
`aiuse note-exhausted`; 1.5 gives Gemini 4 Argon its own `gemini_argon` pool family,
publishes the model-to-family map, and reports omp's OpenAI API-key route as
`pool_family: openai_api`; 1.4 added the omp `rate_gated_by` shared-Claude-window
gate; 1.3 added ceiling/hidden-pool fields and per-pool learned burn rates;
1.2 added per-window pace and the matrix PACE column,
early readings marked `~`); 22 registered collectors (including passive `acp`
context logs and the opt-in `sipb` MIT status probe; `aiuse usage-sources`);
scheduled sampling +
`aiuse attribute`. **No mandatory numbered step.** Open-ended "what next?" →
[`docs/next-options.md`](docs/next-options.md) +
[`docs/handoffs/`](docs/handoffs/) — **do not restart at Step 1**. Full status
(collectors, schema 1.1 details, attribution, watch/live-collect rules):
[`docs/current-status.md`](docs/current-status.md).

1. **Session handoff:** [`docs/handoffs/`](docs/handoffs/) — newest file wins.
   [`docs/handoff.md`](docs/handoff.md) (singular) is the pre-3.0.13 archive.
2. **What next / gap map:** [`docs/next-options.md`](docs/next-options.md)
   (announce → densify history; optional #11–#15 only if pain).
3. **Operator-only:** announce 3.0.0 via [#10](https://github.com/frdminc/aiuse/issues/10)
   when ready; leave the sampling agent collecting.
4. **Optional expansion / polish (not default):** [#16](https://github.com/frdminc/aiuse/issues/16)
   DeepSeek second source, [#17](https://github.com/frdminc/aiuse/issues/17)
   OpenRouter second source, [#18](https://github.com/frdminc/aiuse/issues/18)
   two Groq client sources; then [#11](https://github.com/frdminc/aiuse/issues/11)
   MCP · [#13](https://github.com/frdminc/aiuse/issues/13) History ·
   [#14](https://github.com/frdminc/aiuse/issues/14) watch ·
   [#15](https://github.com/frdminc/aiuse/issues/15) fixtures ·
   [#12](https://github.com/frdminc/aiuse/issues/12) peer outreach (last).
5. **Parked:** Step **35** (ccusage ≠ plan %) —
   [`docs/claude-local-usage.md`](docs/claude-local-usage.md).
6. **Historical:** [`docs/fix-implementation-plan.md`](docs/fix-implementation-plan.md),
   [`docs/code-review-2026-07-23.html`](docs/code-review-2026-07-23.html),
   [`docs/copilot-value-2026-10.md`](docs/copilot-value-2026-10.md)
   (Copilot Pro+ value check: three-cycle burn, downgrade verdict).

## Persistence policy: durable project knowledge goes in this git repo

**If you are an AI agent — any tool, not just Claude Code — and you produce
something about this project that a _future_ agent session or a _different_
tool should be able to find, put it under version control here, not in your
own tool's private local state.** That means not Claude Code's per-machine
memory store, not `.cursor/`, not `.aider.chat.history.md`, not `.copilot/`,
not any other tool-specific cache/history/rules directory. Concretely:

- Findings, designs, plans, decisions → a file under `docs/`, linked from
  this file and from `README.md`'s "Related reading".
- A reusable script/tool config that produced a checked-in doc → check the
  script in next to what it produced (see `docs/review-workflow.js`).
- Claude / vendor memory is fine as a _working_ scratchpad inside one session;
  before ending a task, promote anything durable into a repo-tracked file.
  Prefer **not** duplicating long essays under `docs/memory/` when
  `AGENTS.md` or another doc already states the rule (token cost for agents
  that load both).

### Claude memory symlink (this project)

`~/.claude/projects/-Users-djbclark-src-aiuse/memory` is a **symlink** to
[`docs/memory/`](docs/memory/) in this repo (older `-src-ai` path may still
exist as a leftover). Keep that directory thin
([`MEMORY.md`](docs/memory/MEMORY.md) index only unless a short pointer is
truly needed). Writing a Claude memory for this project _is_ writing into this
git tree — commit it if it should persist.

### Generic / private memory (sibling ops repo — not a symlink from here)

Cross-project private notes live in `~/ops/site-private` (Claude home-scoped
memory symlinks there). From this repo, **document** both forms — do not add
an in-repo symlink:

- Filesystem: `~/ops/site-private/memory/` and
  `~/ops/site-private/AGENTS.md`
- HTTPS:
  [memory/MEMORY.md](https://github.com/djbclark/site-private/blob/master/memory/MEMORY.md),
  [AGENTS.md](https://github.com/djbclark/site-private/blob/master/AGENTS.md)

Broader three-way ops policy (stayturgid / site-`<name>` / site-private) starts
at
[stayturgid AGENTS.md](https://github.com/djbclark/stayturgid/blob/master/AGENTS.md)
(`~/ops/stayturgid/AGENTS.md`). Independent projects like this one keep
project knowledge in **their own** repo.

**Never commit passwords or secrets.** IPs/hostnames are fine.

## What this project is

`aiuse` is a CLI that aggregates live AI-subscription quota data (Claude, Codex,
Copilot, Grok, Gemini/Antigravity, OpenCode Go, prepaid balances, …) from
**external data sources** (`cswap`, `CodexBar`, `tokscale`, `paseo`, and the
native provider collectors — PATH tools; `paseo` is the Paseo agent daemon's
cached usage report), then tells the user what to burn before it resets unused.
See `README.md` for the full description, install steps, CLI flags, and config.
Install helpers: `packaging/install-deps.sh` and site `just install-aiuse-deps`.
caut, caam, OpenUsage.ai, and OpenUsage.sh are deprecated (2026-10-22) for
overlap with cswap, CodexBar, tokscale, and paseo: the code and install
functions stay and still run when the binary is present and the collector is
enabled, the default install no longer installs them, and the maintainer is
happy to restore first-class support on request
([`docs/collectors-caut-openusage.md`](docs/collectors-caut-openusage.md)).

## Where things live

Full path-by-path map with "read when" hints:
[`docs/agent-doc-map.md`](docs/agent-doc-map.md); human grouping:
[`docs/index.md`](docs/index.md). The ones you will need most:

1. `README.md` — install, usage, CLI flags, config, output format.
2. `docs/handoffs/` — per-session handoffs; **newest file is the resume point**.
3. `docs/next-options.md` — what to do next; open issue index.
4. `docs/json-contract.md` — stable `--json` fields and exit codes.
5. `docs/provider-identity.md` — provider ids, history keys, display names.
6. `src/aiuse/` source; `tests/` pytest suite (`.venv/bin/python -m pytest -q`
   before and after any change); `config/config.example.toml` stays in sync
   with `config.py`'s `DEFAULT_CONFIG`.
7. `docs/<provider>-quota.md` — one note per provider's quota quirks.

## If you were asked to fix a bug or implement a feature here

1. Check **Active priorities** and the newest file in [`docs/handoffs/`](docs/handoffs/).
   Open-ended “what next?” → summarize status and offer choices (Step 33 when
   unblocked, operator-picked polish, or parked Step 35). Do **not** restart
   completed Steps 1–32.
2. For remaining optional plan work (33, 35), read the matching section in
   `docs/fix-implementation-plan.md` and any linked issue (ai#1 for 33).
3. If the task is not in the plan, check `docs/code-review-2026-07-23.html` and
   existing `docs/` before starting fresh analysis.
4. When implementing: full pytest before and after (`.venv/bin/python -m pytest
-q`); one coherent change at a time; commit early and push (see
   Conventions).

## Conventions

- **`CLAUDE.md` is a symlink to this file** — edit `AGENTS.md` only. Never
  recreate `CLAUDE.md` as a regular file (tools that "initialise" one, e.g.
  `bd setup claude`, `/init`, must be re-pointed at `AGENTS.md`).
- Run `uv run --extra dev ruff format` on changed Python files before
  committing: the pre-commit ruff-format hook otherwise rewrites them and aborts
  the first commit (re-stage and commit again). Also run
  `uv run --extra dev mypy <changed files>`: the pre-commit mypy hook rejects
  the commit otherwise (2026-10-12: an untyped tuple unpack in a delegated
  slice). Markdown is the same trap with prettier, which only _checks_ (it never
  rewrites): run `node_modules/.bin/prettier --write <changed .md>` first, or the
  first commit fails with "Code style issues found" (2026-10-14: a new handoff).
  The `typos` hook _rewrites_ files too and fails the first commit, including a
  deliberately clipped or misspelled test literal (it "corrected" one and voided
  the assertion, 2026-10-15): never assert on a misspelled string, and after a
  failed commit check `git diff` before re-staging.
- **Cursor pool vocabulary:** display labels `total` / `auto` / `3rd-party` /
  `on-demand` / `grok-bot`; JSON/config `pool_family` keys `total`, `auto`,
  `third_party`, `on_demand`, `grok_bot`; the string `grokbot` (no separator) is
  banned in code. Total rows are ceilings (hidden by default), not routable pools.
- Search with `rg -n <pattern>` (`-n` = line numbers). `rg -r` is _replace_, not
  recursive grep: `rg -rn "foo"` silently substitutes `n` for every `foo` in the
  output, which reads like plausible data (2026-10-14: mangled `widget-snapshot`
  hits twice before it was caught; plain `grep` also rejects `--glob`, which is
  an `rg` flag).
- Python 3.14, `src/` layout, dependencies via `pyproject.toml` + `.venv`.
- Run tests with `.venv/bin/python -m pytest -q`. The all-files quality gate runs
  on GitHub Actions (`test.yml`, plus `semgrep.yml`) on every push; nothing runs locally at push
  time (djbclark, 2026-11-01: the pre-push `ci-all-files` hook put 8 prettier
  processes, mypy and semgrep on the Mac for every agent push). So after every
  push, watch that push's run (`gh run watch` on it) and fix a red one at once:
  2026-10-17, before the hook existed, two pushes went out with a red test nobody
  saw. `.beads/hooks/pre-push` (tracked, `core.hooksPath` points at `.beads/hooks`)
  still runs beads and pre-commit's pre-push stage, which is empty now. Read the
  test summary line, never a wrapper's or a background task's exit code.
- This repo shells out to external tools that must already be
  installed/authenticated (`cswap`, `codexbar`, `tokscale`) — do not attempt to install, configure, or
  authenticate them as part of a normal feature change. Operators install via
  `packaging/install-deps.sh` or site `just install-aiuse-deps`.
- **`aiuse watch --all-providers` (and watch's `a` key) is operator-only**
  (2026-10-10): AI agents must never run it without specific permission from
  djbclark in the current session. It sweeps every provider, overriding
  `[disabled_services]` and collector disable flags — those exist for vendor
  rate limits, cost, and opt-outs. Output is screen-only (no snapshot, ledger,
  or sampler writes; the cross-process query throttle still applies). Document
  this restriction in any doc or integration that exposes the flag.
- **`aiuse --include LIST` that overrides `[disabled_services]` is operator-only**
  for AI agents, like `watch --all-providers`: never use it to bring back a
  provider the config disables without the operator's explicit permission in
  the current session. `--exclude`, `--show-included` and `--show-excluded` only
  narrow or print, so agents may use them. The flags keep a run's partial
  rows out of `latest.json` (they are filed as a partial sample); document the
  restriction wherever `--include` is exposed.
- **`omp` operator gate: LIFTED 2026-10-19** (commit 8a9dc43) — the Claude
  Max plan's API credits are a normal tier; no account carries
  `requires_operator_approval` today, and spending omp no longer needs prior
  approval (it is still subject to the shared Claude rate-window gate in
  schema 1.4). Historical rule (2026-10-15 through 2026-10-19): the omp
  cloud-session credit pool carried `requires_operator_approval: true` and
  `ai_notice` ("AI: Do not use without asking operator"); spending or routing
  work to it required operator approval. aiuse reported that requirement;
  the delegation toolchain enforced it
  ([`docs/omp-cloud-credits.md`](docs/omp-cloud-credits.md)). Current delegation
  follows the configured native provider and its approval policy, with fresh
  quota and client-availability checks. An aiuse reading alone does not grant
  launch admission. Existing ACP logs remain passive accounting inputs;
  do not start a retired launcher to refresh them.
- **Changes to non-aiuse code go upstream as PRs** (operator rule, 2026-10-05).
  If a fix or feature needs a change in a tool aiuse depends on (CodexBar,
  OpenUsage, cswap, caut, tokscale, …), open a pull request against that
  project's upstream repo (fork if needed) rather than patching a local copy
  or leaving the change only here. Link the PR from the relevant `docs/` note
  or bead. Workarounds inside aiuse are fine meanwhile.
- **Commit early and often; push after every commit.** Prefer a commit at any
  opportune moment (green tests after a coherent change, end of a plan step,
  finished investigation docs) over holding a large uncommitted pile. More
  commits are better than fewer. After each commit, `git push` to the remote
  unless there is a concrete reason not to (e.g. the operator said not to, or
  the branch is deliberately local-only). Do not wait for separate push
  authorization.
- **Smoke-test the working tree with `AIUSE_SKIP_HOMEBREW_FORMULA=1`.** The
  console entry (`.venv/bin/aiuse`, `aiuse-test.sh`) re-execs into the installed
  Homebrew release (`prefer_homebrew_formula`), so without it a smoke run shows
  the released code, not your change (2026-10-13: the `↻` marker looked absent
  until set). Prefer `./aiuse-test.sh`: it adds the `chrome-refresh` extra
  that a plain `.venv` lacks, and an agent under Paseo cannot read Chrome
  at all ([`docs/googledeveloper-quota.md`](docs/googledeveloper-quota.md)).
  For a display or collector change, run
  `./aiuse-test.sh watch --once` before a normal `./aiuse-test.sh` and before
  any other test. Watch reuses a snapshot younger than its interval, so a
  normal run first rewrites that file and hides a bug that shows up only when
  watch is the first collect (2026-10-29: Bedrock `??` / `[UNKNOWN]`). Do not
  pass `--all-providers` or press `a` unless djbclark asked for that sweep in
  this session.
- For fixture-based CLI smoke tests, disable snapshot persistence and patch
  `aiuse.analysis.history.snapshot_dir` to a temporary directory.
  `XDG_CACHE_HOME` alone does not isolate aiuse's live snapshot directory.
- **Always run `aiuse` and `aiuse --json` after making a fix to make sure it
  took** (with `AIUSE_SKIP_HOMEBREW_FORMULA=1` when testing working-tree code),
  and verify the affected row(s) are no longer errored or empty.
- **Beads profile: this repo opts in to team-maintainer behavior.** Agents may
  close beads, run quality gates, commit, and push, and should sync beads
  proactively — `bd dolt pull` then `bd dolt push` — after creating, updating,
  or closing issues and at session close, without waiting for authorization.
  This overrides the "Conservative (default)" wording in the generated Beads
  block above. An explicit current "do not commit / push / sync" from the
  operator still wins. (Rationale: single-operator repo, work is reversible,
  and unsynced beads are exactly the kind of state that gets lost.)
- **Full releases (PyPI + Homebrew) only when the operator explicitly asks,**
  and then only through `just release X.Y.Z`
  ([`docs/packaging.md`](docs/packaging.md)). One explicit ask or brief
  authorization covers **one** release and **one** version number: a second
  version — including a follow-up patch for work that merged after the version
  bump — needs a fresh explicit ask from the operator. Start the version bump
  only after the last merge meant to ship in that release has landed on `main`,
  never alongside an in-flight PR. Do not cut a release for routine
  doc/collector work.
- Release versions are plain numeric `X.Y.Z`; never use a Homebrew `revision`
  or underscore suffix to ship a change. Increment exactly one component,
  normally patch (`Z`). Minor (`Y`) is an agent judgment call; major (`X`)
  requires explicit operator approval. `just release` enforces this policy.

<!-- BEGIN BEADS INTEGRATION v:1 profile:minimal hash:970c3bf2 -->

## Beads Issue Tracker

This project uses **bd (beads)** for issue tracking. Run `bd prime` to see full workflow context and commands.

### Quick Reference

```bash
bd ready              # Find available work
bd show <id>          # View issue details
bd update <id> --claim  # Claim work
bd close <id>         # Complete work
```

### Rules

- Use `bd` for ALL task tracking — do NOT use TodoWrite, TaskCreate, or markdown TODO lists
- Run `bd prime` for detailed command reference and session close protocol
- Use `bd remember` for persistent knowledge — do NOT use MEMORY.md files

**Architecture in one line:** issues live in a local Dolt DB; sync uses `refs/dolt/data` on your git remote; `.beads/issues.jsonl` is a passive export. See https://github.com/gastownhall/beads/blob/main/docs/SYNC_CONCEPTS.md for details and anti-patterns.

## Agent Context Profiles

The managed Beads block is task-tracking guidance, not permission to override repository, user, or orchestrator instructions.

- **Conservative (default)**: Use `bd` for task tracking. Do not run git commits, git pushes, or Dolt remote sync unless explicitly asked. At handoff, report changed files, validation, and suggested next commands.
- **Minimal**: Keep tool instruction files as pointers to `bd prime`; use the same conservative git policy unless active instructions say otherwise.
- **Team-maintainer**: Only when the repository explicitly opts in, agents may close beads, run quality gates, commit, and push as part of session close. A current "do not commit" or "do not push" instruction still wins.

## Session Completion

This protocol applies when ending a Beads implementation workflow. It is subordinate to explicit user, repository, and orchestrator instructions.

1. **File issues for remaining work** - Create beads for anything that needs follow-up
2. **Run quality gates** (if code changed) - Tests, linters, builds
3. **Update issue status** - Close finished work, update in-progress items
4. **Handle git/sync by active profile**:
   ```bash
   # Conservative/minimal/default: report status and proposed commands; wait for approval.
   git status

   # Team-maintainer opt-in only, unless current instructions forbid it:
   git pull --rebase
   bd dolt push
   git push
   git status
   ```
5. **Hand off** - Summarize changes, validation, issue status, and any blocked sync/commit/push step

**Critical rules:**

- Explicit user or orchestrator instructions override this Beads block.
- Do not commit or push without clear authority from the active profile or the current user request.
- If a required sync or push is blocked, stop and report the exact command and error.

<!-- END BEADS INTEGRATION -->

<!-- graft:start -->

## Graft — repo context graph

This repo is indexed in `graft/`: small linked markdown nodes that explain each
system and carry exact file:line spans, kept in sync with the code through git.

For ANY task here — understanding how something works, finding where code lives,
or scoping a change — get context from the graph before grepping or opening
source files. Re-ask freely (it's cheap) and reuse literal identifiers you
already have (symbol, error string, file name) as the query. New to this repo?
Run `graft map` first — a token-budgeted orientation (dir clusters, hubs,
hotspots), no LLM, no key.

- Run `graft ask "<your question>" --source` → ranked nodes with the relevant
  code spans inlined (each hit's ≤8-line crux by default; `--full` for whole
  definitions when the crux isn't enough). Match the tool to the task shape:
  for understanding or editing, the top node IS the answer — cite its
  `covers:` file:line spans and edit straight from `--source`. For
  exhaustive tasks ("every occurrence / every caller of this pattern"), ranked
  results are top-N, not complete — run `graft grep "<literal>"` instead
  (exhaustive over indexed files, grouped by enclosing symbol), falling back
  to raw `grep -rn` only for unindexed files.
- `graft skeleton <file>` → every definition's signature + span, ~10× cheaper
  than reading the file; use it to skim an API surface.
- `graft callers <symbol>` gives precomputed, exact edges — who calls this.
  Add `--direction out` for what it calls, or `--depth N` to walk
  transitively for the full blast radius. For structural questions, skip
  ranking and use this directly.
- Or browse: `graft/INDEX.md` lists every node; follow the links.
- Monorepos and folders of multiple repos rank fairly across sub-projects —
  hits carry `[scope/]` labels naming which one they're from. Narrow with
  `graft ask "<task>" --in <scope>/` once you know where you're working.

If a returned span is truncated ("+N more lines"), open the file at that exact
range before finalizing. Only open source files when a node genuinely lacks a
needed detail, and then at the exact file:line the node points to — never
re-read whole files.

After big code changes, refresh the graph with `graft build` (deterministic,
no API key, $0).
<!-- graft:end -->
