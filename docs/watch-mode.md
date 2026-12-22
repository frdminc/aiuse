# Watch mode: opt-in full-screen monitor

**Date:** 2026-08-18
**Status:** Shipped in v3.0.24 (interactive keys `u` / `a` shipped in v3.3.7; refines [Issue #14](https://github.com/frdminc/aiuse/issues/14)).
Library: **Rich `Live(screen=True)`** (2026-08-19).
**Related:** [`pretty-display.md`](pretty-display.md), [`collector-concurrency.md`](collector-concurrency.md), [`companion-stack.md`](companion-stack.md), [`scheduling.md`](scheduling.md), [Issue #14](https://github.com/frdminc/aiuse/issues/14)

## Summary

`aiuse watch` opens a **full-screen, alternate-screen** monitor (htop /
`cswap watch` style) that redraws the clock matrix on a CLI-settable interval
and exits on `q` / `Esc` / `Ctrl-C`. Beyond quit, the only interactivity
(added 2026-10-10) is two one-shot keys: `u` refreshes now, and `a` runs the
screen-only all-providers sweep. No menus, no selection, no cursor.

This refines Issue #14, which originally scoped a scrollback-preserving
clear-and-redraw TTY pull loop. The operator (2026-08-18) wants the
full-screen variant: an explicitly invoked, viewport-oriented surface, which is
a different beast from the default stdout report that
[`pretty-display.md`](pretty-display.md) keeps scrollback-safe.

## Requirements (operator-stated, 2026-08-18)

- Full-screen display (alternate screen; on quit, scrollback is untouched).
- Refresh interval is a CLI-settable frequency; **default 10 minutes** (600s).
- Non-interactive except: `q`, `Esc`, and `Ctrl-C` exit cleanly.
- Along the lines of `cswap watch` / `htop`, but no menus, no selection, no
  cursor — just a read-only auto-refreshing board.

## CLI surface

`aiuse watch` as a word command, matching `doctor` / `serve` / `trust` /
`suggest` / `status` / `schema`. Flags:

| Flag                       | Default         | Notes                                                                                                                                                                                                                                                                                                                                                                                                                                               |
| -------------------------- | --------------- | --------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `-i`, `--interval SECONDS` | `600`           | Refresh cadence; `>0` (hard floor `5s`, warns `< 30s` unless `--once`). Suffixes `90s` / `10m` / `1h` accepted.                                                                                                                                                                                                                                                                                                                                     |
| `--once`                   | off             | Collect + render a single frame and exit `0` (scripts / tmux status; no TTY required).                                                                                                                                                                                                                                                                                                                                                              |
| `--all-providers`          | off             | **Operator-only** one-shot sweep (the `a` key as a switch): every provider incl. `[disabled_services]`, `[hidden_pools]`, `analysis.excluded_pools`, non-deprecated collectors (`openai_cost` stays off; deprecated collectors keep their configured state), and ceiling/total rows (`show_total_rows`), refreshes with the watch interval, **nothing recorded**. Press `a` to return to the normal filtered view. Add `--once` for a single frame. |
| `-q` / `--quiet`           | off             | Suppress the `render_stderr_meta` block (collection time/build, capacity blurb, collector errors) inside the board; the AI line stays.                                                                                                                                                                                                                                                                                                              |
| `--no-color`               | off             | Honor `NO_COLOR` as everywhere.                                                                                                                                                                                                                                                                                                                                                                                                                     |
| `-t` / `--timeout`         | config (`45` s) | Per-collector timeout for the run (CLI overrides `[timeouts]`).                                                                                                                                                                                                                                                                                                                                                                                     |
| `--no-tui`                 | —               | Error (exit `2`): `aiuse watch requires the styled board; --no-tui is incompatible`.                                                                                                                                                                                                                                                                                                                                                                |

`--json` / `--format json` / `--for-chat` / `--format chat` / `--alerts-only` /
`--flatten` (and `--no-tui`) are incompatible with `watch` → exit `2` with a
clear message.

## Architecture

```
aiuse watch
 └─ enter alternate screen (Rich Live, screen=True, auto_refresh=False, transient=True)
     ├─ tick loop (interval)
     │    ├─ run_collectors (concurrent collectors, 45s default; 90s cswap/caam/openusage_sh)  ← cancellable child process
     │    ├─ render_clock_matrix_parts(alerts, snapshot=snapshot)  ← same table + legend as plain aiuse
     │    └─ redraw board (header, table, then footer block: AI line, legend, meta)
     ├─ key poll: q / Q / Esc / Ctrl-C → terminate collection group, restore, exit 0 (u now, a all)
     └─ SIGINT handler → same restore + exit 0
```

### Collection scheduling

Collect is **wall-clock 5–20s warm, up to 90s cold** (`cswap`, `caam`, and
`openusage_sh` use a 90s budget, the default for other collectors is 45s; see
[`collector-concurrency.md`](collector-concurrency.md)). Rules:

1. **Never overlap collections.** The next tick starts only after the previous
   collect + render finishes. If a collect runs longer than the interval, the
   next tick fires immediately (no skip, no queue).
2. **Background the collect.** The UI thread renders the last-good snapshot
   while an isolated worker process collects; the board shows the collection's
   elapsed seconds so the user knows it is not frozen. Process isolation is
   required: collector thread pools are non-daemon, so a background thread
   made `q` close the screen but left Python waiting for slow CodexBar calls.
3. **Staleness is shown.** The header is one line:
   `aiuse watch · now: 9:02:07pm · last: 9:02:07pm · next in M:SS · q/esc quit · u now · a all`.
4. **Floor the interval.** Warn if `< 30s` (unless `--once`; sub-collect-time
   intervals starve the external tools). Hard floor at `5s` to prevent abuse.
5. **Honor `persist_snapshots`.** If snapshot persistence is enabled in config,
   each watch tick also densifies History (same as the hourly LaunchAgent), so
   watching = denser history for free.

### Library choice (historical design fork — decided 2026-08-19)

| Option                                                   | New deps                         | Fit  | Notes                                                                                                                                                                                               |
| -------------------------------------------------------- | -------------------------------- | ---- | --------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| **Rich `Live(screen=True)` + non-blocking stdin reader** | **None** (rich is already a dep) | Good | Reuses `render_clock_matrix` directly as the Live renderable; `q`/`esc` via a tiny `termios` / `select` key poller in a thread. ~50–100 LoC for the loop. Honest fit for a _non-interactive_ board. |
| **Textual app**                                          | textual (new dep tree)           | Best | Matches `cswap watch` exactly (its `WatchScreen` uses `Binding("escape,q", "back")`); built-in timers + resize + alt-screen. Heavier; only worth it if interactivity grows later.                   |

**Chosen (2026-08-19):** **Rich `Live(screen=True)`**. Zero new dependencies,
reuses `render_clock_matrix`, and the feature is deliberately non-interactive.
Revisit Textual only if a later issue adds menus / selection. The no-Textual
rule in [`pretty-display.md`](pretty-display.md) stays scoped to the default
stdout report.

## Display policy

- Reuse the plain `aiuse` matrix (`aiuse.report.render_clock_matrix_parts`:
  same bands, clocks, width adaptation, color roles), stacked differently.
  Top to bottom: the single `aiuse watch · …` header bar (including the
  `sampler` schedule when active), the table immediately below it, and then one
  bottom block under the table (the AI line
  ``AI: Use `aiuse --json` for machine-readable output``, the legend lines,
  `Collected by aiuse X.Y.Z at …` with any collector errors, and any
  `collect error:` line). When the AI line and the `Collected by aiuse …` meta
  line both fit on the terminal they share one row right below the table: AI
  flush left, meta flush right at the table's width, or just far enough right
  to keep three spaces between them when the table (capped at 110 columns) is
  narrower than the two together (2026-11-21); on a narrower terminal they
  stack, each centered, and nothing is truncated. The version is the one
  recorded on the snapshot being shown (the build that collected it), so a
  frame reused from a sampler run by another build shows that build; `-q` drops
  the meta line and with it the version. Placing the AI line, legend, and
  footer below the table means a short terminal clips only that footer block at
  the bottom instead of cutting off account rows (plain `aiuse` terminal output
  keeps its header at the top).
- Columns: `## POOL ACCT SCOPE PACE 5H WEEK MONTH OTHER`. `OTHER` appears
  only when a row has a note for it: omp's `$left` grant, a wallet
  (`$1.64`), `Fable-cap`. A reading older than the freshness threshold follows
  it as a yellow stamp such as `10/29 9:02pm`.
- Claude's main WEEK cell is overall shared usage. Fable is its own scored
  row (`scope` `fable`) with the cap in the WEEK column and Fable-cap pace.
  The score is Fable's own and is not added into a cross-vendor total, and
  the row does not enter `suggest`. On Max and premium seats Fable can use at
  most half of the weekly limit, from that same weekly pool, and it burns the
  allowance faster than other models. The row's band uses that half-share,
  further limited by every shared clock: a spent shared window makes the row
  `empty` (score 0) even when the cap cell still shows percent left. A
  half-share at or under 5% of the weekly pool (a cap at 10% left, and a cap
  at 2% left in particular) is `slow`, with the score at the bottom of 25–49
  (2% of the cap is 27). More room is `mid`. When that dollar score would
  meet or beat the shared Claude row, Fable drops 12 points and stays in
  `mid`, because it burns the pool faster. A spent Fable cap does
  not change the shared row. Sonnet and Opus stay indented notes; they have
  no separate cap.
- An arrow in an empty clock cell points at the window that row has. `->`
  means the window is to the right. `<-` means it is to the left, including
  a hole between two windows, which points at the earlier one. Free text goes
  in the last column (`OTHER`, or an error row's note in that position) so
  the clock columns align. The one exception: a row the operator gated for AI
  (omp) shows `(AI: Do not use without asking operator)` centered across its
  empty 5H and WEEK cells instead of arrows
  ([`omp-cloud-credits.md`](omp-cloud-credits.md)).
- `render_stderr_meta` content (collection time and collecting build, capacity blurb, collector errors),
  the AI line, and the matrix legend go **inside the screen, below the table**, not to stderr (stderr would
  corrupt the alternate-screen layout). Only the top `aiuse watch` bar stays above the table, so a short
  terminal clips footer/legend lines at the bottom rather than account rows. `-q` suppresses the meta lines;
  the AI line stays, exactly once.
- Color is on by default. `NO_COLOR` / `--no-color`, `FORCE_COLOR=0`, or a
  terminal for which Rich detects no color system automatically select a
  monochrome board without disabling alternate-screen control. A nonzero
  `FORCE_COLOR` overrides failed color detection, but not explicit
  `NO_COLOR` / `--no-color`.
- On resize, Rich `Live` re-flows automatically; the matrix width logic already
  adapts to `terminal_width()`.

## Exit behavior

- `q`, `Q`, `Esc`, `Ctrl-C` (SIGINT) → terminate any active collection process
  group, restore terminal (disable raw mode, leave alternate screen), and exit
  `0`. Watch is a UI; it never returns collect exit codes.
- Non-TTY stdout (`!stdout.isatty()`, unless `--once`) → exit `2` with
  `aiuse watch requires an interactive terminal` on stderr. (Suggest
  `aiuse --json` or the hourly LaunchAgent for non-interactive monitoring.)
- A terminal Rich classifies as dumb (for example `TERM=dumb`) → exit `2` with
  an ANSI-compatibility error instead of opening a blank screen. Monochrome
  fallback cannot replace the cursor controls required by a full-screen board.
- Unknown flag → argparse default error path.

## Tests (pytest; mirror `tests/test_tui.py` style)

- interval parsing: `600`, `10m`, `90s`, `0` (reject), `5` (warn), negative
  (reject).
- `--once` collects once and exits without entering the loop (mock
  `run_collectors`).
- Non-TTY rejection path (monkeypatch `stdout.isatty`).
- incompatible-flags (`--json` + `watch`) → exit `2`.
- key dispatch: inject a fake key reader; `q` / `\x1b` / `\x03` all return the
  "quit" sentinel and the loop exits cleanly. Factor the key reader so it is
  injectable — do not call `termios` directly in the unit under test.
- background collect does not overlap (two rapid ticks with a slow mocked
  collect: assert the second waits).
- snapshot persists on tick when `persist_snapshots` enabled (mock the
  snapshot writer).

## Docs / acceptance (adapted from Issue #14)

- [ ] README: `aiuse watch` in the usage section + one screenshot / asciinema.
      (`aiuse watch` usage, flag table, and operator-only warning are on `main`;
      screenshot / asciinema capture remains open.)
- [ ] [`companion-stack.md`](companion-stack.md): "compose with CodexBar /
      OpenUsage for a true always-on menubar; `aiuse watch` is the in-terminal
      board." (Table row is on `main`; dedicated "In-terminal board" section is
      pending — open draft PR [#116](https://github.com/frdminc/aiuse/pull/116).)
- [x] [`pretty-display.md`](pretty-display.md): amended with the watch-mode
      exception (on `main`).
- [x] [`scheduling.md`](scheduling.md): note that watching densifies History
      when `persist_snapshots` is on (on `main`).
- [x] `completions/aiuse.bash` + `aiuse.zsh`: add `watch` and `--interval`
      (on `main`).
- [x] [`json-contract.md`](json-contract.md): `watch` does not emit JSON; note
      that scripts wanting data should use `aiuse --json` or `aiuse serve`
      (on `main`).

## Estimate

Rich `Live` path: **~4–8h** (the renderer exists; the work is the loop, key
polling, terminal restore, tests, docs, completions). Matches Issue #14's
`4–12h` band. The Textual path would push toward the high end / above.

## When this doc should change

- Library choice finalized (Rich Live vs Textual) → record under "Library
  choice" with the decided option and date.
- After implementation ships → flip Status to "Shipped in vX.Y.Z" and trim the
  design options to the chosen one.
- If interactivity is later added (selection, switch) → re-open the Textual
  question.

## Interactive keys (`u`, `a`) — added 2026-10-10

The board stays read-only except for three one-shot keys (header shows
`q/esc quit · u now · a all`):

1. **`u` — update now.** Starts a refresh immediately instead of waiting out
   the interval, and passes `max_age=0` so the on-disk snapshot is _not_
   reused — `u` always means a fresh collect. It runs through the normal
   pipeline, so like any watch refresh it records a sample (when persistence
   is on) and the scheduled sampler then skips its own. Denied with a board
   note while a refresh is already collecting (its result is about to land
   anyway).
2. **`a` — one-time all-providers sweep.** Collects **every** provider once —
   `[disabled_services]` cleared, every non-deprecated collector re-enabled
   (except `openai_cost`, kept off so a screen-only sweep does not save credit
   readings; deprecated collectors keep their configured state), CodexBar
   pointed at `all` of its providers (`all_providers_config()`). CodexBar's own
   disabled list is not the enabled widget cache: the sweep also live-queries
   a CodexBar provider aiuse knows when CodexBar has it turned off, so a
   service hidden by default (opencode) still appears here and stays hidden on
   the normal board. The sweep runs in a second worker process (queued behind
   any active refresh so no collects overlap). The result replaces the board
   with a header marker `ALL · hidden+total · screen only` until the next
   regular frame lands. **Nothing is recorded**: no snapshot, token ledger,
   sampler state, or burst partials (`collect_watch_frame(persist=False)`). The
   cross-process `QueryGate` / timeout-backoff throttle still applies — the
   sweep must not hammer a vendor the gate is protecting. Bedrock's Cost
   Explorer hold is not waived either ([`bedrock-quota.md`](bedrock-quota.md)).
3. **`q` / `Q` / Esc / Ctrl-C** — unchanged quit.

### Manual-command throttling (2026-10-10, same day)

`u` and `a` are **manual commands against every vendor**, so impatience must
not reach the vendors (operator rule). Three constraints, enforced in
`_gate_manual()`:

1. **No collect overlaps another — of any kind** (operator pick 2026-10-10:
   "block all overlap"). An `a` pressed while any refresh is collecting —
   manual or scheduled — is **queued** until it finishes (board note
   `a: queued behind the scheduled refresh (23s in)`), and a queued sweep
   fires the moment the board is idle. The scheduled tick likewise never
   starts beside a sweep (running or queued), and `u` waits for a queued
   sweep.
2. **`u` inside 90s of `a` is rolled into the sweep.** A sweep already
   queries every provider, which is a superset of what `u` would fetch, so
   the press is treated as impatience or a forgotten wait: denied with a
   board note (`u: rolled into the all-providers run (42s in)`, or
   `u: covered by the all-providers run (8s ago)` once it finished). Past 90s
   with the sweep still running, `u` still waits (no overlap).
3. **One firing per 2 minutes, shared across both keys** (ratified by the
   operator 2026-10-10). `_gate_manual` anchors a shared cooldown at the
   moment a manual command actually starts; a press inside the window is
   denied with `u: manual refresh ready in 87s (2min minimum)`. Denied
   presses show their note on the board for ~10s instead of silently doing
   nothing.

The sweep is **operator-only**: AI agents and automation must not trigger it
(`a` key or `aiuse watch --all-providers`) without explicit permission from
the human operator. Providers are disabled for reasons — vendor rate limits,
cost, opt-outs — that the sweep deliberately overrides. While the sweep is
active the header reads `ALL · hidden+total · screen only`; pressing `a`
again exits the sweep and restores the normal filtered
board (respecting `[hidden_pools]`, exclusions, and hidden ceiling rows). The
restriction is flagged in `--help`, the stderr warning, README, and AGENTS.md.

## One polling pipeline with `aiuse sample`

A refresh first looks for a snapshot on disk younger than the watch interval
and shows that; it collects only when there is none. When it does collect, it
records the result exactly as [`aiuse sample`](attribution.md) would
(snapshot, token ledger, sampler state), so the scheduled sampler sees a fresh
sample and skips its own. The board and the scheduler never poll the vendors
side by side. This needs snapshot persistence (the default); with
`learn_from_history = false` and no `persist_snapshots`, every refresh collects.

A refresh re-reads `config.toml` (command-line flags still win) about every two
seconds. It will not reuse a snapshot collected under a different disable list,
collector switch, or `[usage_sources]` pin, and a changed policy starts a new
refresh immediately instead of waiting out the interval. A snapshot written
before that fingerprint is reused only when its `disabled_services` map still
matches. `aiuse serve` does the same check on each request.

The header shows the current time, `last:` (when the data on the board was
collected, which can be earlier than the last redraw), and a `sampler` header
segment with the scheduled sampler's previous run, next due run and tier.

During a burst the sampler reads the burning providers every few minutes into
partial samples while full snapshots stay 15 minutes apart. The board overlays
those newer readings on the full snapshot, so the providers that are moving are
at most a few minutes old; the `sampler` header segment shows when the last one was taken.
