# Session handoff archive: releases 2.1.16 → 3.0.12

> **This file is not the current handoff.** It stopped being updated at
> **3.0.12 / 2026-08-11**. Per-session handoffs now live in
> [`handoffs/`](handoffs/) — the newest file there is the resume point.
>
> Kept because it is the only in-repo record of releases 2.1.16 through
> 3.0.12 (PyPI OIDC workflow run IDs, Homebrew formula and tap commit SHAs,
> the reasoning behind the Cursor pool split) and the repo has no
> `CHANGELOG.md`. **Every state claim below is as of 2026-08-11** — the
> version, test counts, and "unfinished work" lists are all superseded.

**Date:** 2026-08-11
**Branch:** `main`  
**Local tree:** `~/src/aiuse`  
**Remote:** https://github.com/frdminc/aiuse  
**Tests:** `uv run --extra dev pytest -q`

**Package version at the time of writing:** **3.0.12** on GitHub + PyPI +
Homebrew tap

Fresh agents: start at [`AGENTS.md`](../AGENTS.md).  
Open-ended “what next?” → [`next-options.md`](next-options.md) (not Step 1 of the fix plan).

## Done 2026-08-11: OpenRouter, atomic snapshots, chat compression (3.0.12)

Shipped a number of fixes and features in `3.0.12`:

- **OpenRouter Support**: Added a new collector for tracking OpenRouter API prepaid balances.
- **Snapshot Atomicity / launchd**: Replaced the non-atomic file writing in `history.py` with an atomic `tempfile` creation and `os.rename()` plus `os.fsync()`, fixing partial JSON reads by downstream consumers.
- **Exit Codes in launchd**: Fixed the `aiuse --json` exit code in non-TTY environments. It now correctly exits `0` on success so that `launchd` and cron jobs don't falsely report failures.
- **Compact Chat Format**: Compressed the `--for-chat` string output significantly to fit inside messenger limits like Telegram. Removed redundant text, padded blank lines, and compacted the API balances section.
- **CI / Prettier Maintenance**: Re-enabled and stabilized Prettier formatting for markdown table alignment that was previously blocking `pre-commit` and `git push`.
- All tests (454) pass locally and in CI.

## Done 2026-08-04: Rich chat format renderer (#29)

Rewrote `--for-chat` / `--format chat` output from a flat dump to a full
structured report with emoji status markers, pacing language, governing-window
warnings, and action recommendations. New module: `src/aiuse/chat_format.py`.

Key design decisions (from the spec author's answers to 10 questions):

- **Status emoji**: severity aggregation — worst-of(remaining-% band, pace band)
- **Sections**: subscription windows → prepaid/API → monthly/long-cycle (derived
  highlight, _repeats_ windows) → monthly pacing note → action → errors
- **Governing-window warning**: on the exhausted governing row, not on children;
  children stay visible in the main list
- **Account labels**: always show email when known; omit `(default)` when no
  real identity exists
- **Action section**: deterministic, max 5 items, priority-ordered, deduplicated
  by provider+account pool; the 25% stability threshold is Hermes's routing
  policy, not hardcoded in aiuse
- **No ANSI codes, no hard wraps, ↳ continuation markers**

67 new tests across 8 test classes (436 total). Old `report.py` renderer
replaced with a thin shim. Commit `d81710c`.

## Done 2026-08-03: JSON contract and chat format

Implemented JSON schema versioning and `--for-chat` flag:

- Added `provider_id`, `service_id`, `collector_id`, and `window_id` to models to decouple stable IDs from human-readable labels.
- Added `schema_version` (1.0) and `contract_url` to JSON output.
- Added `--schema` (and `aiuse schema` subcommand) to dump the markdown contract directly to stdout, enabling agents to self-discover the contract without finding the file.
- Added `--format chat` and `--for-chat` options which yield a deterministic, LLM-friendly text output of active quotas and limits.
- Suppressed redundant CLI help flags (`--doctor`, `--status`, etc.) in the main help output to declutter it while keeping epilog subcommands visible.
- CI/CD passed. This resolves the feature requests from the two tickets discussed.

## Done 2026-08-03: Cursor third-party rename (3.0.6)

CodexBar tertiary slot display label is **third-party** (legacy “Cursor API” /
“Cursor other models”), not “API”. Pool key `cursor_third_party`; legacy labels
still match. Documented in [`cursor-quota.md`](cursor-quota.md). Billing
remains `subscription_window` (monthly reset / use-or-lose) — not prepaid
`n/a`. Release: https://github.com/frdminc/aiuse/releases/tag/v3.0.6

## Immediate unfinished work (do this first)

1. Operator: announce issue #10 is refreshed (title/body/links now say
   **3.0.7**, updated 2026-08-03) and ready to post — still **operator
   action, do not auto-post**. Draft copy itself untouched, only versions
   and links.
2. OpenCode Go is currently at 0%; its OpenUsage.sh telemetry integration is
   installed but has not been completion-tested. Recheck only after quota is
   available; do not spend a request merely to test telemetry. (Unchanged
   since 2026-07-30 — not reverified this session.)
3. Source expansion: [#16](https://github.com/frdminc/aiuse/issues/16)
   (DeepSeek second source) is still scoped, not started. [#17](https://github.com/frdminc/aiuse/issues/17)
   (OpenRouter second source) is resolved. Per
   [`source-coverage.md`](source-coverage.md)'s refresh, DeepSeek
   remains exactly one live source (CodexBar). These are the only
   non-optional backlog items left — #11–15 are explicitly "polish only if
   pain is real" per [`next-options.md`](next-options.md). [#18](https://github.com/frdminc/aiuse/issues/18)
   (Groq) is done — closed, confirmed on two independent live runs.

## Done 2026-08-01/02: quota-algorithm-audit (issues #19–23, all closed)

A Gemini-relayed cross-vendor quota-pacing instruction triggered a
source-level audit of `aiuse`'s own pace/burn architecture, cross-checked
via two rounds of independent AI research. Full writeup, vendor-quota
knowledge table, and phase-by-phase implementation plan:
[`quota-algorithm-audit-2026-08-01.md`](quota-algorithm-audit-2026-08-01.md).

| Issue                                             | Fix                                                                                                                                                                                                                                                                                                                                                  | Commit(s)            |
| ------------------------------------------------- | ---------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- | -------------------- |
| [#19](https://github.com/frdminc/aiuse/issues/19) | Stale `pace.py`/`use_or_lose.py` docstrings said pace scoring wasn't wired in yet — it's the live default.                                                                                                                                                                                                                                           | `96adf65`            |
| [#21](https://github.com/frdminc/aiuse/issues/21) | Cursor third-party pool is independent from total/auto (`independent_pool_key()`) — an exhausted third-party pool used to be silently suppressed as a child of a healthy total row. (Display label was later renamed from “Cursor API” → “third-party” in 3.0.6; schema 1.3 formalizes families.)                                                    | `a34dff8`, `4cbd710` |
| [#20](https://github.com/frdminc/aiuse/issues/20) | New `PaceProfile.has_overage` qualifies conserve/burn verdicts: real vs. config-confirmed overage wallet (Claude/Cursor `usage_credits`, or OpenCode Go's manual `overage_state: enabled` override) means the real risk is unplanned $ spend, not lockout.                                                                                           | `2144333`            |
| [#22](https://github.com/frdminc/aiuse/issues/22) | Investigated the "dual-debit" pattern (one action draining two meters at once). Confirmed real for both examples against primary vendor docs (GitHub's changelog; OpenAI's own pricing docs) — but no code change, since `aiuse` doesn't currently collect either dual-debited meter (GitHub Actions minutes, ChatGPT Desktop Voice minutes) at all. | `75f0512`            |

Full suite green throughout (364 passed); all pushed to `main`; all five
issues (#19–23) closed with commit-linked comments.

## Done 2026-08-02: release 3.0.4

Shipped the quota-algorithm-audit fixes (#19–22, see above), plus work done
the same session: every vendor's report line is now grep-able for its real
CLI name (`claude`, `codex`, `cursor-agent`, `copilot`, `grok`, `agy` —
`PROVIDER_DISPLAY_NAMES` in `models.py`); `packaging/release.py` now
survives SIGINT/SIGTERM interruption cleanly (reverts only the version-bump
files it touched, and the resume path pushes `main` before tagging —
`c1980ae`, `53ddcc5`, done by a Codex sub-agent via Herdr, independently
verified); Grok (#18) closed as resolved upstream; OpenCode Zen's missing
CodexBar source diagnosed to an exact root cause in CodexBar's own source
(a 250ms fetch race, `optionalZenBalanceJoinGrace`) and filed as
[steipete/CodexBar#2581](https://github.com/steipete/CodexBar/issues/2581)
(done by a Gemini/Antigravity sub-agent via Herdr). `just release 3.0.4`:
366 passed, `just ci` green, GitHub release + PyPI OIDC publish + Homebrew
formula/tap + `brew test` + pipx upgrade all succeeded. Post-release
verification (independent of the release script itself): `aiuse --version`
via pipx, Homebrew, and the dev venv all report 3.0.4; PyPI has 3.0.4; a
live `aiuse -q --json` run against the real installed binary confirms the
Cursor independent-pool fix and `has_overage` qualifier are both present
and correct in production, not just in tests.

## Done after 3.0.2 (2026-07-31): release 3.0.3

`just release 3.0.3`: fixed empty-ladder copy for fully spent shared
allotments, surfaced OpenCode local-estimate bugs across OpenUsage and
cross-checks, documented OpenCode Go/Zen as separate billing services, and
made TUI tty tests ignore ambient `FORCE_COLOR`. Homebrew formula updated
(`720e76b`). GitHub release: <https://github.com/frdminc/aiuse/releases/tag/v3.0.3>.

## Done after 3.0.0 (2026-07-30)

| Area                      | Notes                                                                                                                                                                                                                                                                                                                                                                             |
| ------------------------- | --------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| **OpenCode Zen refresh**  | `aiuse credential refresh opencode-zen --from chrome --profile Default` validates Chrome's OpenCode session before storing it through SecretSpec. Installed commands use `~/.config/aiuse/secretspec.toml`; normal collection never accesses Chrome or Keychain. Published `aiuse` was live-checked against that manifest and returned a native Zen balance.                      |
| **Source coverage audit** | [`source-coverage.md`](source-coverage.md) records current successful client sources. DeepSeek has one successful source; OpenRouter #17 resolved; Zen has two client implementations of one upstream billing service; Groq currently has no usable live source.                                                                                                                  |
| **3.0.1 release**         | `just release 3.0.1`: 356 tests and full local quality/security gate green; GitHub release, PyPI Trusted Publishing run `30584144267`, Homebrew formula/tap, Homebrew test, and default `aiuse` / `ai` upgrades all passed.                                                                                                                                                       |
| **3.0.2 release**         | Negative/zero prepaid balances now render as `empty` rather than neutral `n/a`; positive prepaid balances retain `n/a` semantics. `just release 3.0.2` completed GitHub release, PyPI Trusted Publishing run `30585192853`, Homebrew formula/tap, Homebrew test, and default `aiuse` / `ai` upgrades. A live post-upgrade ladder confirmed `empty OpenCode Zen · balance $-0.04`. |

## Reopen checklist (operator)

1. Open workspace at **`~/src/aiuse`**.
2. Confirm package: `.venv/bin/aiuse --version`, global `aiuse --version`, and
   `/opt/homebrew/bin/aiuse --version` → **3.0.12**.
3. `aiuse doctor` → enabled collectors green; disabled caut is not an error.
4. `aiuse trust status` only if caut is re-enabled later.
5. LaunchAgent: `just -f ~/ops/site-djbclark/justfile site-agents-status` — expect
   `com.djbclark.aiuse` loaded ([`scheduling.md`](scheduling.md)).
6. Data sources: `./packaging/install-deps.sh --check` or site
   `just aiuse-deps-status`.

## Done this stretch (2026-07-27 evening)

| Area                       | Notes                                                                                                                                                                                                                                                                              |
| -------------------------- | ---------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| **TTY / echo bug**         | After `aiuse`, shell typing invisible until `reset`. Cause: `caut usage --json` puts inherited stdin into raw mode; collector timeout leaves `ECHO`/`ICANON` off. Fix: `stdin=DEVNULL` in `run_json` (+ doctor probes / openusage `open`); `aiuse.tty` save/restore around `main`. |
| **`just release`**         | [`packaging/release.py`](../packaging/release.py) + `just release X.Y.Z` / `just release-dry`. Bump → pytest → commit/push → tag → `gh release` (OIDC PyPI) → Homebrew formula + `~/src/homebrew-aiuse` tap. Docs: [`packaging.md`](packaging.md).                                 |
| **2.1.16 release**         | Tag/GitHub/PyPI/Homebrew completed as end-to-end test of `just release`.                                                                                                                                                                                                           |
| **Wait-race fix & 2.1.17** | Fixed `_wait_for_pypi` to match `headBranch == vX.Y.Z` on publish workflow; shipped full release **v2.1.17** via `just release 2.1.17`.                                                                                                                                            |
| **Wait-race fix**          | In-tree (may be uncommitted): match publish run by tag, then confirm PyPI JSON for that version.                                                                                                                                                                                   |

## Done this release (2026-07-28)

| Area                       | Notes                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                 |
| -------------------------- | --------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| **Grok depleted band**     | A zero-capacity live subscription row now renders `empty`, rather than falling through to `mid`. Positive fractional capacity displays as `<1%` rather than a misleading `0%`. Regression coverage spans 0%, fractional, 1%, 50%, and 100%.                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                           |
| **2.1.18 release**         | `just release 2.1.18`: **303 passed**; fix commit `2c4694e`; bump `87f8f63`; tag/GitHub release/PyPI completed. PyPI OIDC workflow [30376489913](https://github.com/frdminc/aiuse/actions/runs/30376489913) succeeded. Canonical formula commit `61a27a9`; tap commit `be881f0`. `.venv/bin/aiuse doctor` reported all five collectors healthy.                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                       |
| **2.1.19 release**         | `just release 2.1.19`: **304 passed**; release automation commit `76e37d0`; bump `cd7f573`; tag/GitHub release/PyPI completed. PyPI OIDC workflow [30377524485](https://github.com/frdminc/aiuse/actions/runs/30377524485) succeeded. Canonical formula commit `fe4e692`; tap commit `041c191`. The workflow refreshed Homebrew, upgraded the explicit formula, checked `/opt/homebrew/opt/aiuse/bin/aiuse --version`, and ran `brew test`; direct verification confirmed **2.1.19**.                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                 |
| **Step 33 / cswap #170**   | cswap 0.24.0's official display-grade `lastGoodUsage` is now preferred when decision-grade `usage` is absent. Older cswap versions, absent fields, and malformed additive fields retain the established local-cache fallback. `cswap upgrade` updated this machine to 0.24.0; **306 tests** passed.                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                   |
| **2.1.20 release**         | `just release 2.1.20`: **307 passed**; Step 33 commit `13a9cb1`; release-doc automation `b12aabd`; bump `75dae95`; tag/GitHub release/PyPI completed. PyPI OIDC workflow [30539785430](https://github.com/frdminc/aiuse/actions/runs/30539785430) succeeded. Canonical formula commit `a3d3868`; tap commit `c25ff73`. The release script deterministically updated `docs/packaging.md`; Homebrew 2.1.20 and `brew test` both passed.                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                 |
| **2.1.21 / 2.1.22**        | 2.1.21 added pipx/default-PATH verification, exposing that Homebrew had retained a stale tap. `235adff` hardened the workflow: force-refresh Homebrew, fast-forward the named tap, then verify its requested formula before upgrading. `just release 2.1.22`: **308 passed**; bump `b57cfee`; PyPI OIDC workflow [30540504520](https://github.com/frdminc/aiuse/actions/runs/30540504520) succeeded; canonical formula `cbe9c4c`; tap `2a603e0`. It upgraded Homebrew to 2.1.22, passed `brew test`, upgraded pipx, and verified default `aiuse` and `ai` both report **2.1.22**.                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                     |
| **CI repair / 2.1.23**     | The macOS keychain dry-run no longer depends on a local keychain file; release downloads use validated HTTPS endpoints through `requests`; Semgrep is installed in the dev gate; stale docs were formatted. GitHub [test run 30541477590](https://github.com/frdminc/aiuse/actions/runs/30541477590) passed all tests and quality/security checks. `just release 2.1.23`: **309 passed**; bump `759b99f`; PyPI OIDC [30541595773](https://github.com/frdminc/aiuse/actions/runs/30541595773) succeeded; canonical formula `8929413`; tap `0d01d60`; Homebrew 2.1.23 and `brew test` passed; default-PATH `aiuse` and `ai` both report **2.1.23**.                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                     |
| **TOML config / 2.1.24**   | `config.toml` is now the single default user config; its sparse example focuses on overrides. Legacy `services.yaml` remains readable only on its own; coexistence is a migration error that instructs users to remove the YAML. Local configuration was migrated to a concise TOML and the YAML removed. `just release 2.1.24`: **313 passed**; bump `8f55887`; PyPI OIDC [30544120256](https://github.com/frdminc/aiuse/actions/runs/30544120256) succeeded; canonical formula `dd7146d`; tap `6dfd130`; Homebrew 2.1.24 and `brew test` passed; default-PATH `aiuse` and `ai` both report **2.1.24**.                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                              |
| **Site-agent TOML safety** | [site-djbclark PR #48](https://github.com/frdminc/site-djbclark/pull/48) now seeds TOML only for a fresh install, leaves a YAML-only legacy config untouched, and fails before mutation if both files exist. A dry-run confirmed this machine's TOML-only config and aiuse plist are unchanged. The scheduled command's exit 2 is a normal use-or-lose alert, not a LaunchAgent failure.                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                              |
| **2.1.25 release**         | `just release 2.1.25`: **313 passed**; bump `c726f85`; PyPI OIDC [30545248675](https://github.com/frdminc/aiuse/actions/runs/30545248675) succeeded; canonical formula `a52b20c`; tap `cf346b5`; Homebrew 2.1.25 and `brew test` passed; default-PATH `aiuse` and `ai` both report **2.1.25**. GitHub's full quality check [30545330121](https://github.com/frdminc/aiuse/actions/runs/30545330121) passed.                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                           |
| **2.1.26 release**         | Split the two unrelated OpenUsage products into distinct collectors: `openusage_ai` (the existing cask/loopback source) and `openusage_sh` (the Janek Baraniewski telemetry CLI). Enabled collectors default on whether installed now or later; users can disable any in TOML. The dependency installer now installs/checks OpenUsage.sh safely even when `openusage` is already occupied, and the LaunchAgent includes the user-local bin directory. Account aliases are automatic only for unambiguous one-account sources, otherwise TOML requires explicit mapping. Exact duplicate OpenUsage.sh metrics collapse without erasing distinct Cursor entitlement pools. `just release 2.1.26`: **325 passed**; PyPI OIDC [30552387004](https://github.com/frdminc/aiuse/actions/runs/30552387004) succeeded; canonical formula `b178a21`; Homebrew update and `brew test` passed; default-PATH `aiuse` and `ai` both report **2.1.26**. GitHub's post-release full check [30552481414](https://github.com/frdminc/aiuse/actions/runs/30552481414) passed. Live verification confirmed Claude and Codex telemetry events; OpenCode remained unverified because its quota was exhausted.                                                                               |
| **2.1.27 release**         | Copilot deadlines now show one decimal only when a reset time is known; date-only source values are explicitly approximate (for example, `~1 day`) and expose `deadline_is_estimated` in JSON. `just release 2.1.27`: **338 passed**; PyPI OIDC [30556061767](https://github.com/frdminc/aiuse/actions/runs/30556061767) succeeded; canonical formula `2963680`; tap `00a3ad4`; Homebrew, `brew test`, pipx, and default `aiuse` / `ai` report **2.1.27**. Local formatting is now CI-aligned: Ruff 0.15.21 is pinned, `just ci` mirrors the GitHub all-files gate, and pre-push runs it. GitHub's final quality check [30556849820](https://github.com/frdminc/aiuse/actions/runs/30556849820) passed.                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                               |
| **2.1.28 release**         | README's first-impression section rewritten: plain-language hook, a real colored `aiuse` output example (` ```diff ` fence — GitHub doesn't render ANSI in code blocks — green `+` for capacity to burn now, red `-` for lost capacity/fetch errors) generated by the new checked-in [`docs/generate-readme-demo.py`](generate-readme-demo.py) from synthetic demo data, badges, and a 3-line quick start ahead of the existing detailed sections. Also fixed `should_use_tui()` (found while building the demo): it only checked `stdout.isatty()`, so `FORCE_COLOR` had no effect on which renderer was chosen even though Rich's own `Console` and this project's classic-report `use_color()` already honor it — piped/captured runs silently fell back to plain text. Now mirrors Rich's own env-var precedence (`TTY_COMPATIBLE`, then `FORCE_COLOR`, then `isatty`). `just release 2.1.28`: **340 passed**; bump `c2ed3e7`; PyPI OIDC [30563847598](https://github.com/frdminc/aiuse/actions/runs/30563847598) succeeded; canonical formula `90718d2`; tap `a4ab02d`; Homebrew, `brew test`, pipx, and default `aiuse` / `ai` report **2.1.28**. GitHub's final quality check [30563973113](https://github.com/frdminc/aiuse/actions/runs/30563973113) passed. |
| **3.0.0 release**          | First advertised release: `pyproject.toml` moved to Production/Stable; the announcement issue was updated to match; `just release 3.0.0`: **340 passed**; bump `d963030`; PyPI OIDC [30566256950](https://github.com/frdminc/aiuse/actions/runs/30566256950) succeeded; canonical formula `822cd59`; tap synced; Homebrew, `brew test`, pipx, and default `aiuse` / `ai` report **3.0.0**. GitHub's formula update push [30566403020](https://github.com/frdminc/aiuse/actions/runs/30566403020) passed.                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                              |

### Issue estimates (scan)

| #                                                                                                   | Hours    | Norm. tok | Norm. $ | Title                                                                                                |
| --------------------------------------------------------------------------------------------------- | -------- | --------- | ------- | ---------------------------------------------------------------------------------------------------- |
| [#1](https://github.com/frdminc/aiuse/issues/1)                                                     | —        | —         | —       | **done** — official field + legacy fallback retained                                                 |
| [#2](https://github.com/frdminc/aiuse/issues/2)–[#9](https://github.com/frdminc/aiuse/issues/9)     | —        | —         | —       | **done**                                                                                             |
| [#10](https://github.com/frdminc/aiuse/issues/10)                                                   | 0.5–2h   | ~10k–100k | ~$0–2   | Announce **3.0.7** (operator; **do not auto-post**; refreshed 2026-08-03, ready)                     |
| [#11](https://github.com/frdminc/aiuse/issues/11)–[#15](https://github.com/frdminc/aiuse/issues/15) | optional | —         | —       | Polish; only if concrete pain                                                                        |
| [#16](https://github.com/frdminc/aiuse/issues/16)                                                   | 4–12h    | ~0.3–1M   | ~$3–20  | Source expansion (DeepSeek 2nd source) — real, unblocked, not optional polish                        |
| [#18](https://github.com/frdminc/aiuse/issues/18)                                                   | —        | —         | —       | **done, closed 2026-08-02** — Groq confirmed resolved upstream on 2 independent runs, no code needed |
| [#19](https://github.com/frdminc/aiuse/issues/19)–[#23](https://github.com/frdminc/aiuse/issues/23) | —        | —         | —       | **done, closed 2026-08-02** — see the quota-algorithm-audit section above                            |

Release: https://github.com/frdminc/aiuse/releases/tag/v3.0.7

PyPI: https://pypi.org/project/aiuse/3.0.7/

## Operator preferences (standing)

- Commit early/often; push after every commit.
- **Full releases only when explicitly requested** — now via `just release X.Y.Z`.
- Do not install/configure external collectors inside feature work.
- Durable project knowledge → git (`docs/`, `AGENTS.md`), not tool-private memory.

## Verify commands

```bash
cd ~/src/aiuse
.venv/bin/python -m pytest -q
aiuse --version          # expect 3.0.12
aiuse -q --timeout 15    # terminal echo must remain usable after exit
just ci                  # same all-files gate as GitHub Actions
```
