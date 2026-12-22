# Companion stack: ambient glance + ranked decision

`aiuse` is a **Layer 2** ranking CLI (“which pool next?”). It is not a menu-bar
quota monitor. Pair it with tools that already own **ambient** % bars.

## Recommended split

| Role                      | Tool                                             | What you use it for                                                          |
| ------------------------- | ------------------------------------------------ | ---------------------------------------------------------------------------- |
| **Ambient** (always-on %) | [CodexBar](https://github.com/steipete/CodexBar) | Live bars in the menu bar; spot lockouts at a glance (reads via cached JSON) |
| **Rank / burn**           | **`aiuse`**                                      | Ordered ladder of expiring allotments; `aiuse suggest` for a single winner   |
| **Multi-account Claude**  | [cswap](https://github.com/realiti4/claude-swap) | Canonical Claude Code rows for every configured email                        |
| **Hourly history**        | LaunchAgent (`docs/scheduling.md`)               | Persist snapshots + optional `learn_from_history`                            |
| **In-terminal board**     | **`aiuse watch`**                                | Opt-in full-screen matrix; compose with CodexBar                             |

Install data sources: [`packaging/install-deps.sh`](../packaging/install-deps.sh)
or site `just install-aiuse-deps`.

## Typical operator loop

1. **Glance** CodexBar when switching tasks.
2. **Decide** with `aiuse` (default clock matrix) or a one-liner:

   ```bash
   aiuse status          # one line for prompts / status bars
   aiuse prompt          # synonym of status
   aiuse suggest         # single best burn pool (or nothing urgent)
   aiuse suggest --json  # + top-level suggestion field
   aiuse --no-tui -q     # full ladder, quiet stderr meta
   ```

3. **Leave running** the hourly LaunchAgent so history densifies:

   ```bash
   just -f ~/ops/site-djbclark/justfile site-agents-status
   # or see docs/scheduling.md
   ```

## One-line status (`aiuse status` / `aiuse prompt`)

Stdout is a **single line**, suitable for shell prompts and status bars:

- Actionable burn/conserve: `use: Claude Code weekly 91% · 2 burn alerts`
- Nothing urgent: `ok: nothing urgent under current thresholds`
- Collect hard-fail: `error: no accounts (collectors failed)` (exit 1)

Does not start a menu-bar app. Uses the same collectors and exit codes as a
normal collect run (0 / 1 / 2).

## In-terminal board (`aiuse watch`)

Opt-in full-screen alternate-screen monitor (Rich `Live(screen=True)`). Compose
with CodexBar or another Layer 1 menubar for ambient single-provider %; use
`aiuse watch` when you want the full multi-provider ranking board in a terminal.
See [`watch-mode.md`](watch-mode.md) for architecture, snapshot reuse, and
throttling details.

Flags:

- `-i` / `--interval SECONDS` — refresh cadence (seconds, or `90s` / `10m` / `1h`; default `10m` / `600s`; hard floor `5s`, warns below `30s` unless `--once`).
- `--once` — collect (or reuse a fresh snapshot within the interval) and print one frame, then exit.
- `--all-providers` — **operator-only**: screen-only sweep of every provider (ignores `[disabled_services]`, `[hidden_pools]`, `analysis.excluded_pools`, hidden ceiling rows, and collector disable flags; deprecated collectors keep their configured state; `openai_cost` is forced off; nothing written to snapshots, ledger, or sampler state). AI agents and automation must not run it without explicit permission.
- `-q` / `--quiet` — suppress the footer meta block (collection time, build version, account/alert counts, collector errors, and optional uninstalled tools) inside the board.
- `--no-color` — disable ANSI colors in the board (also honors `NO_COLOR`).
- `-t` / `--timeout SECONDS` — positive subprocess timeout override in seconds for external tools (default `45s`; also set in `config.toml` `[timeouts]`).

Interactive keys (shown in the top bar as `q/esc quit · u now · a all`):

- `q` / `Esc` (also `Q`, `Ctrl-C`) — stop any in-flight collection, restore the terminal, and exit `0`.
- `u` (or `U`) — refresh now, passing `max_age=0` to bypass fresh-cache snapshot reuse (runs through the normal pipeline and persists when snapshot persistence is enabled; screen-only when launched with `--all-providers`).
- `a` (or `A`) — **operator-only**: toggle a screen-only all-providers sweep (`persist=False`, nothing written to disk; header shows `ALL · hidden+total · screen only` until toggled back or replaced by the next regular frame).

Manual keys (`u` / `a`) never overlap another collect (`a` queues behind an
in-flight refresh), share a 2-minute minimum cooldown, and deny `u` within `90s`
of an `a` sweep with a short board note.

## What not to expect from `aiuse`

- No Swift/macOS menu-bar binary (`status` is a **pull** one-liner, not a widget)
- No request routing / proxy / LiteLLM leases (stay Layer 2; use `suggest` / `serve` for ranked advice only)
- Ambient % for a single provider is better in CodexBar
- Full history charts / anomaly BI — use onWatch-class tools; `aiuse` History is operational

## Collector posture recommendations

| Collector          | Posture         | Rationale                                                                                                           |
| :----------------- | :-------------- | :------------------------------------------------------------------------------------------------------------------ |
| **`codexbar`**     | **Recommended** | Primary multi-provider source; instantaneous (<2ms) via group container `widget-snapshot.json` cache.               |
| **`cswap`**        | **Recommended** | Canonical source for Claude Code multi-account quota windows.                                                       |
| **`tokscale`**     | **Recommended** | Fast, lightweight token quotas for Copilot and Cursor.                                                              |
| **`openusage_ai`** | **Deprecated**  | Overlaps CodexBar, cswap, tokscale, and native OpenCode Go. Removed from the default install on 2026-10-22.         |
| **`openusage_sh`** | **Deprecated**  | Heavy CLI export (`openusage-sh export` takes ~40s CPU scanning all local session logs) and yields few rate limits. |
| **`caut`**         | **Deprecated**  | Overlaps cswap and CodexBar. Ad-hoc cargo binary triggers modal macOS Keychain prompts.                             |
| **`caam`**         | **Deprecated**  | Overlaps cswap, CodexBar, and tokscale. Requires a patched build to avoid browser consent popups.                   |

## Related product surfaces (shipped)

| Command                | Doc                                                                      |
| ---------------------- | ------------------------------------------------------------------------ |
| `aiuse suggest`        | Single burn winner; JSON field in [`json-contract.md`](json-contract.md) |
| `aiuse serve`          | Loopback HTTP [`agent-api.md`](agent-api.md)                             |
| `aiuse --full` History | [`history-learning.md`](history-learning.md)                             |
| `aiuse watch`          | Full-screen pull-refresh board [`watch-mode.md`](watch-mode.md)          |

## Related

- [`docs/competitive-landscape.md`](competitive-landscape.md) — Layer 1 vs Layer 2
- [`docs/scheduling.md`](scheduling.md) — LaunchAgent
- [`docs/collectors-caut-openusage.md`](collectors-caut-openusage.md) — deprecated caut, caam, and OpenUsage collectors
