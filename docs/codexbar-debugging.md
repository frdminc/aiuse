# CodexBar debug logging and Debug screen

When a CodexBar row, widget file or refresh misbehaves, turn on its file log
before guessing. Found 2026-11-21 while diagnosing the 0.85.0 fork build.

- **Turn it on:** CodexBar > Settings > Debug > Logging > "Enable file logging".
  The log is `~/Library/Logs/CodexBar/CodexBar.log` (the "Open log file" button
  reveals it). Verbosity levels, quietest last: `trace`, `verbose` (the
  default), `debug`, `info`, `warning`, `error`, `critical`. Use `trace`
  only for a specific hunt; it is the noisiest.
- **CLI:** `codexbar usage --verbose` and `--log-level` give the same
  categories on stderr without the app.
- **Read it:** lines are `[time] [LEVEL] com.steipete.codexbar.<category>:`.
  Useful categories: `antigravity` (every request and parse attempt),
  `token-cost`, `keychain-preflight`, `cookie-cache`, `subprocess`,
  `openai-web`, `memory-pressure`, and `app` (refresh-cycle timing).
- **Stale `widget-snapshot.json` on a fork (ad-hoc) build:** the kernel log shows
  `Sandbox: System Policy: CodexBar deny file-write-create .../Group Containers/<team>.com.steipete.codexbar/widget-snapshot.json`
  and securityd says the `application-groups` entitlement "is ignored because of invalid application signature". A team-prefixed
  group is only valid when the app is signed by that team, and an ad-hoc signature has none, so every widget write is denied
  and CodexBar logs nothing (Trace adds nothing on this path). Find it with
  `log show --last 5m --predicate 'process == "kernel" AND eventMessage CONTAINS "CodexBar"'`.
  Fix (verified 2026-11-21): re-sign the built app with an Apple Development identity, using the signature's real team ID.
  The team ID is the `TeamIdentifier` from `codesign -dvv`, not the id in the certificate's name (`R7NDWQV585` in the
  name, team `XWZC8G497C`). Steps: set `CodexBarTeamID` in the app and widget Info.plist; sign Sparkle's XPC services,
  Updater, Autoupdate, the framework, the helpers, then the widget (entitlements: app-sandbox plus group
  `<team>.com.steipete.codexbar`), then the app (group only). The widget file then appears in a new
  `<team>.com.steipete.codexbar` container. aiuse does not read that file; it reads the CLI and HTTP server.
- **Other Debug screen sections that help:** Fetch strategy attempts (which
  source each provider tried and why it fell through), Probe logs (raw provider
  probe output), CLI paths (the `PATH` the app resolved), Caches (clear the
  cookie and cost caches), Keep CLI sessions alive / Reset CLI sessions.
  Error and notification simulation are for UI testing only.
- **CodexBar's own docs:** `docs/DEVELOPMENT.md` in the CodexBar repo covers the
  file log (lines 34-35 and 134).

Never paste the log or the Probe logs into an issue unreviewed: they can hold
account emails and paths.

## Proving a CodexBar change from an agent (2026-11-22)

What worked and what did not, from the PR 5142 and PR 5146 proof work:

- **Build on CI, not the Mac.** `gh workflow run fork-build-app.yml --repo frdminc/CodexBar --ref ci/fork-build-app -f ref=<branch>` builds an ad-hoc-signed app and CLI on a hosted macOS runner (about 32 minutes); `gh run download <id> -n codexbar-fork-build` fetches them. Check the run with a one-shot `gh run view` every minute or more, never `gh run watch`.
- **A plugin or CLI fix is provable without the GUI.** Run the downloaded `cli/codexbar usage --provider <id> --format json` next to the installed `codexbar` and show both outputs, with emails and IPs redacted. That is what ClawSweeper accepted as the proof shape for PR 5146.
- **Launch a second instance with `open-clean -n <app>`** (never bare `open`); the installed app keeps running. Quit the test instance by its pid with `kill <pid>`, found through System Events by application file path, never by a process-name pattern.
- **Driving Settings > Debug from an agent failed.** The status item menu works (`click menu bar item 1 of menu bar 2`, then the `Settings...` item), but the Settings window disappears as soon as another app, such as Paseo, takes focus, `entire contents` then finds no window, and neither a coordinate `click at`, a JXA CGEvent click nor an AXRow `select` changed the sidebar row. Every attempt also steals the operator's focus. Ask the operator for UI screenshots instead of retrying.

## Offline rows and a closed CodexBar.app

Two states look like "nothing wrong" and are not (2026-12-22):

- **Offline data only.** When CodexBar cannot reach a provider it answers
  `source: "offline"`, `loginMethod: "offline"`, windows marked
  `usageKnown: false` and a `diagnostic`. For antigravity on a signed-out agy
  CLI:
  `Live Antigravity usage is unavailable; showing offline data. Antigravity CLI is signed out. Run agy in a terminal to sign in, then retry.`
  aiuse treats such a row as an **error row**, never as an ok window with 0%
  used: the board shows `error ?? antigravity` with the reason (the "Live X
  usage is unavailable" lead-in dropped, `agy` in code style), `--json` carries
  it as the row's `error`, and `--available` never routes it. An offline answer
  also counts as "no usable data" for the antigravity empty-answer backoff
  ([antigravity-pools.md](antigravity-pools.md)). Fix the cause (for antigravity,
  run `agy` in a terminal and sign in). The row does not recover at once:
  each offline answer adds to the backoff streak, so after the third in a row
  the next live probe waits the stretched interval (up to 1h), and until then
  the stored offline answer is reused. Expect a stale error for up to an hour
  after signing in.
  A live Antigravity pool that CodexBar knows only the reset of (it sends
  `usageKnown: false`, `usedPercent: 100` and the reset time) is not offline
  data: aiuse keeps it as an exhausted window with its reset time, so routing
  still sees when it returns.
- **CodexBar.app not running.** The app holds browser cookies (grok.com,
  cursor) that `codexbar` and `CodexBarCLI serve` cannot read, so with it
  closed those rows come from the CLI and can be stale or missing. When the
  codexbar collector is enabled and installed, `/Applications/CodexBar.app`
  (or `~/Applications`) exists on macOS, `pgrep -x CodexBar` finds no process
  and the configured `[collectors.codexbar] http_url` (if any) fails `/health`,
  aiuse adds one entry to `collector_errors` (the `Collector errors:` block and
  `--json`): `codexbar: CodexBar.app is not running; launch it (rows that need
its browser cookies may be stale or missing)`. It never fires on Linux,
  headless hosts, a CLI-only install, or when the probe itself fails. The
  `/health` verdict is the one the collect already got, so no extra request is
  made. `pgrep` run inside a sandbox that hides other processes can find no
  `CodexBar` process even though the app is open, which gives a false "not
  running"; run aiuse outside such a sandbox, or ignore that entry there.
