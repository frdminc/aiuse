# Design: Retire legacy `omp` internal provider ID (`#192`)

**Status:** Phase A implemented. Approved design for [issue #192](https://github.com/frdminc/aiuse/issues/192) (drafted 2026-12-20; decisions finalized 2026-12-26)

**Builds on:** [`taxonomy-migration-plan.md`](taxonomy-migration-plan.md) (Phase 2 shipped `vendor`, `pool_id: "anthropic:claude_api"`, `transports: ["pi"]`, and `POOL: claude-api`)

## 1. Context

The `omp` CLI executable is retired in favor of Pi (`pi` + `anthropic/*`), and
`omp_agent_db` is deprecated and disabled by default. However, `aiuse` still
emits `"provider": "omp"` (with `pool_family: "claude"` and
`pool_id: "anthropic:claude_api"`) for the Claude API credits pool
(`POOL: claude-api`), while `"provider": "pi"` currently represents the OpenAI
API spend pool (`POOL: openai-api`).

This doc inventories every verified `omp` reference across `aiuse` and its
downstream `djbclark-ade` consumers, records the four finalized operator design
decisions, and lays out the agreed three-phase migration path.

## 2. Verified touchpoint inventory

Counts are from `rg` / `graft grep` against `main` (`86a17f2`, 2026-12-20).

### 2.1 `aiuse` core, collectors, config, and docs

| Path                                   | Hits | What depends on `omp`                                                                                                                                                                                                                                                                                 |
| -------------------------------------- | ---- | ----------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `docs/json-contract.md`                | 59   | Schema examples and field descriptions referencing `provider: "omp"` and `omp/claude`                                                                                                                                                                                                                 |
| `src/aiuse/analysis/selfdescribe.py`   | 39   | `SEMANTICS`, `_FAMILY_RULES["omp"]`, `OMP_OPENAI_SOURCE`, shared Claude rate gate (`rate_gated_by`), `pool_id_map`                                                                                                                                                                                    |
| `src/aiuse/collectors/omp_agent_db.py` | 35   | Deprecated/disabled-by-default local `agent.db` / `models.yml` collector                                                                                                                                                                                                                              |
| `src/aiuse/collectors/codexbar.py`     | 31   | `_omp_from_claudeplatform_row` emitting `provider="omp"`, `omp → claudeplatform` skip logic, cached row org filter                                                                                                                                                                                    |
| `docs/omp-cloud-credits.md`            | 28   | Feature documentation (already updated in `#191` to describe Pi `anthropic/*` as active transport)                                                                                                                                                                                                    |
| `src/aiuse/credits_override.py`        | 23   | `OVERRIDE_PROVIDER = "omp"`, `[credits.omp]` expiry/org checks, `set-credits` persistence                                                                                                                                                                                                             |
| `src/aiuse/models.py`                  | 20   | `PROVIDER_DISPLAY_NAMES["omp"] = "claude-api"`, `PROVIDER_ID_ALIASES` (`claude-api`/`anthropic-api`/`claudeplatform` → `omp`), stale `PROVIDER_CLI_BINARIES["omp"] = "omp"`, `PROVIDER_TRANSPORTS["omp"] = ["pi"]`, `provider_vendor`/`provider_pool_id`, `AccountUsage` `source == "omp_models_yml"` |
| `src/aiuse/config.py`                  | 18   | `[credits.omp]`, `omp_organization_label`, `pi_anthropic_organization_name`                                                                                                                                                                                                                           |
| `docs/current-status.md`               | 18   | Status summary wording                                                                                                                                                                                                                                                                                |
| `src/aiuse/rate_gates.py`              | 14   | Durable rate-gate latch keyed under `omp`                                                                                                                                                                                                                                                             |
| `src/aiuse/omp_rate_events.py`         | 14   | Passive log ingestion for Anthropic 429 `retry-after` events                                                                                                                                                                                                                                          |
| `src/aiuse/collectors/runner.py`       | 13   | Collector dispatch and single-provider mapping                                                                                                                                                                                                                                                        |
| `src/aiuse/seat_pool.py`               | 10   | Role-to-pool mapping and distinct-pool checks                                                                                                                                                                                                                                                         |
| `src/aiuse/analysis/pace.py`           | 8    | Independent pool keys `omp_claude` and `omp_openai`                                                                                                                                                                                                                                                   |
| `config/config.example.toml`           | 6    | `[credits.omp]` and `[credits.pi]` examples                                                                                                                                                                                                                                                           |
| `docs/seat-pools.md`                   | 6    | Seat-pool examples                                                                                                                                                                                                                                                                                    |
| `docs/taxonomy-migration-plan.md`      | 5    | Prior Schema 1.6 → 2.0 plan                                                                                                                                                                                                                                                                           |
| `src/aiuse/analysis/history.py`        | 4    | `save_snapshot` `partial_providers` check for `"omp"` and `ingest_omp_log_evidence()`                                                                                                                                                                                                                 |
| `src/aiuse/report.py`                  | 4    | Matrix formatting / caveats                                                                                                                                                                                                                                                                           |
| `docs/provider-identity.md`            | 4    | Canonical ID table (`omp` → `claude-api`)                                                                                                                                                                                                                                                             |
| `src/aiuse/paseo_refusals.py`          | 3    | Pi `anthropic/*` org spend-limit refusal target `("omp", "claude")`                                                                                                                                                                                                                                   |
| `src/aiuse/usage_sources.py`           | 3    | `[usage_sources]` source listing                                                                                                                                                                                                                                                                      |

### 2.2 `djbclark-ade` downstream consumers

| Path                                                 | What depends on `omp`                                                                                                                                 |
| ---------------------------------------------------- | ----------------------------------------------------------------------------------------------------------------------------------------------------- |
| `/home/djbclark/src/djbclark-ade/config/ade.toml`    | `pool = ["omp", "claude"]` binding for Pi Anthropic API; `never_route` / `never_target` entries keeping retired `omp` CLI excluded                    |
| `/home/djbclark/src/djbclark-ade/bin/route_agent.py` | `("anthropic", "claude_api"): ("omp", "claude")`, legacy `omp_anthropic_ready()` (`~/.omp/agent/agent.db` probe), Pi `anthropic` refusal/pool mapping |
| `/home/djbclark/src/djbclark-ade/bin/ade-net-resume` | `aliases = {"pi": "openai:openai_api", "omp": "anthropic:claude_api"}` and `pool == "omp"` check                                                      |

`bin/quota_signals.py` has `0` `omp` references.

## 3. Design decisions (decided 2026-12-26)

1. **Canonical replacement `provider` ID — Decided: `claude-api`.**
   Matches the board `POOL` label, `PROVIDER_DISPLAY_NAMES`, and existing
   `PROVIDER_ID_ALIASES`, and pairs cleanly with `openai-api`. Rejected
   `anthropic-api` (diverges from the board `POOL: claude-api` label) and
   keeping `provider` frozen as `omp` in 1.x.
2. **Schema 2.0 scope — Decided: pair `"omp" → "claude-api"` with `"pi" → "openai-api"` in one Schema 2.0 bump.**
   Eliminates both retired/overloaded TUI names from `provider` at once.
   Rejected renaming `omp` alone and deferring `pi`.
3. **On-disk state and history continuity — Decided: keep legacy `"omp"` and `"pi"` aliases permanently.**
   Keep both in `PROVIDER_ID_ALIASES` as read/config/CLI aliases; accept
   `[credits.claude-api]` alongside `[credits.omp]` and `[credits.openai-api]`
   alongside `[credits.pi]`; accept both old and new agent-note filenames
   (`claude-api-claude.json` / `omp-claude.json` and OpenAI API equivalents);
   map history series keys across `omp_claude` and `omp_openai` so 90-day
   learned burn rates never split across multi-host fleets. Rejected a one-shot
   on-disk state migration script.
4. **Deprecated modules (`src/aiuse/collectors/omp_agent_db.py`, `src/aiuse/omp_rate_events.py`) — Decided: keep both disabled-by-default through Schema 2.0.**
   Preserves passive compatibility on hosts carrying historical logs or DBs.
   Rejected removing both modules outright in Schema 2.0.

## 4. Three-phase cutover plan

1. **Phase A — Non-breaking `aiuse` 1.x prep:**
   - Fix stale `PROVIDER_CLI_BINARIES["omp"]` (`"omp"` → `"pi"`).
   - Accept `[credits.claude-api]` alongside `[credits.omp]` and `[credits.openai-api]` alongside `[credits.pi]`, plus `claude-api` and `openai-api` in CLI commands (`set-credits`, `note-exhausted`, `gate`) and state loaders (agent notes, rate gates, credit overrides).
   - Update stale `omp TUI` wording in `models_hint`, `SEMANTICS`, and docs (retaining explicit legacy-alias notes).
   - If both credit table names exist, the legacy table takes precedence as a unit. State loaders
     accept both names and continue writing compatible `omp` / `pi` keys. Gate evidence and clear
     tombstones are shared across aliases. The automatic shared-Claude-window gate applies to the
     Claude API pool.
2. **Phase B — `djbclark-ade` consumer cutover:**
   - Update `config/ade.toml` and `bin/route_agent.py` to match by `pool_id` (`"anthropic:claude_api"` and `"openai:openai_api"`) with `claude-api`/`omp` and `openai-api`/`pi` fallbacks while fleet hosts upgrade.
   - Drop the dead `omp_anthropic_ready()` (`~/.omp/agent/agent.db`) readiness probe once confirmed unused on all hosts.
   - Confirm `bin/ade-net-resume` handles both old and new IDs (`claude-api`/`omp` and `openai-api`/`pi`).
3. **Phase C — `aiuse` Schema 2.0 cutover:**
   - Emit `"provider": "claude-api"` and `"provider": "openai-api"`, bump `SCHEMA_VERSION` to `"2.0"`, retain permanent `omp` and `pi` input/config/CLI/history aliases for continuity, keep `omp_agent_db.py` and `omp_rate_events.py` disabled-by-default, and verify all snapshots, history series, tests, and live routing consumers.
