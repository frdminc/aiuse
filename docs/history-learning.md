# Snapshot history and learning

`aiuse` can persist each collect under `~/.cache/aiuse/snapshots/` and blend
that history into pace scoring / chronic-waste alerts once enough data exists.

## Config flags

In `~/.config/aiuse/config.toml`:

```toml
[analysis]
persist_snapshots = true
# true | false | auto (default)
learn_from_history = "auto"
snapshot_retention_days = 90
```

| Flag                 | Default | Effect                  |
| -------------------- | ------- | ----------------------- |
| `persist_snapshots`  | `false` | Save snapshots each run |
| `learn_from_history` | `auto`  | See below               |

### `learn_from_history`

| Value   | Behavior                                                               |
| ------- | ---------------------------------------------------------------------- |
| `auto`  | Learn once retained snapshot count ≥ **2** (same floor as the learner) |
| `true`  | Always attempt learning (still no-op if history is empty/thin)         |
| `false` | Never use history for scoring/alerts                                   |

With `auto`, learning turns on by itself as soon as it can be useful — no manual
flip after the LaunchAgent starts filling the cache. Set `false` to keep
persist-only forever.

Learning (when active) also implies snapshot persistence for that run.

## Status on `--full`

`aiuse --full` includes a **History** section with:

```text
## History
History: N snapshots in …/snapshots (learning auto/waiting|auto/on|on|off)
  span: Sat Oct 3 9:02pm → Tue Oct 13 5:37pm (…, N files)
  retention: 90d (config snapshot_retention_days)
  Learned burn rates (blended into pace when present):
    · Claude weekly: ~12%/day (5 samples)
  Usually left late in cycle (≥70% elapsed; proxy for waste at reset):
    · Codex weekly: ~45% left avg (4 late samples)
  History suggests burning these (often leftover late in window):
    · Codex weekly — usually ~45% left late
  Chronic underuse (short windows, multiple reset cycles):
    · Claude 5-hour: 85% left avg over 3 cycles
```

When learning is waiting or disabled, the section explains that instead of listing
rates. When pace uses learned rates (`pace.learned_sample_count > 0`), the live
renderer marks it differently by surface
([`src/aiuse/report.py`](../src/aiuse/report.py)):

- Action-plan burn lines (`_action_plan_line`, under `THIS WEEK`, `THIS WEEKEND`,
  and `LATER THIS MONTH`) append `(history-blended)` after the signed `pace`
  percentage.
- Action-plan conserve lines (`_conserve_line`, under `CONSERVE`) append
  `(history n=N)`.
- Non-compact forecast fragments (`_forecast_fragment(..., compact=False)`)
  append `hist n=N` (current headline and priority-ladder callers pass
  `compact=True`, so they omit it).

Full `aiuse --json` also includes a top-level `history` object (learned rates,
late-cycle leftovers, chronic underuse) — see [`json-contract.md`](json-contract.md).

## What learning does

When active ([`src/aiuse/analysis/history.py`](../src/aiuse/analysis/history.py)):

- **Learned burn rates** — blend into pace so early-window classification is less noisy
- **Learned flexibility** — light adjustment of flexibility scores
- **Chronic waste** — short windows that stay high-remaining across **multiple**
  reset cycles can surface as history-sourced alerts. When a short window is a
  child of a shared allotment, its history alert is suppressed in favor of the
  current governing weekly/monthly window, so stale short-window averages
  cannot contradict an exhausted pool.

## Reset carry-forward (not learning)

Persisted snapshots also let an in-use window keep its countdown when the
winning source drops the reset time (CodexBar sends none for Antigravity's
5-hour windows): the last reset an earlier snapshot measured is carried onto the
window and marked `~` / `resets_at_carried_from` (rules in
[`json-contract.md`](json-contract.md)). It reuses a measured value rather than
learning a rate, so it is **not** gated by `learn_from_history` (including
`false`); it only needs snapshots to exist. A collection that has no such window
reads no files; otherwise it opens only the newest snapshots inside the window's
own length, newest first, and stops at the first decision.

## Sampler cadence carry-forward

Since `5.11.3` (PR `#96`), when a full sampled collect skips a provider for
sampler cadence/backoff, `save_snapshot()` in
[`src/aiuse/analysis/history.py`](../src/aiuse/analysis/history.py) keeps the
provider visible without polluting history:

- `_carried_accounts()` copies the newest row per account from the previous
  `latest.json`, preferring any newer non-error burst-tier partial sample (with
  windows) recorded since that `latest.json`.
- Each carried row is written to `latest.json` with `carried_forward: true` and
  its original `collected_at`, so `age_seconds` and `fresh`/`stale` judge its
  real age. Rows older than `carry_max_age_seconds` (default `14400.0`s; the
  sampler passes `2 * sampling.max_empty_probe_interval`, default 4 hours) are
  dropped instead of carried.
- Timestamped snapshot files under `~/.cache/aiuse/snapshots/` strip every row
  with `carried_forward` (updating `account_count`, `accounts`, and
  `snapshot.accounts`). Because history readers date rows by the file's
  `collected_at`, carried rows never count as fresh measurements.

See [`json-contract.md`](json-contract.md) for the additive contract details.

## Scheduling

See [`scheduling.md`](scheduling.md). Site LaunchAgent enables `persist_snapshots`
and leaves learning on `auto`.

## Related

- [`json-contract.md`](json-contract.md) — exit codes + `history` object shape
- [`config/config.example.toml`](../config/config.example.toml) — example keys
- [`competitive-landscape.md`](competitive-landscape.md) — History vs onWatch BI
- [`scheduling.md`](scheduling.md) — LaunchAgent that densifies snapshots
