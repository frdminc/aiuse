# Agent API (loopback HTTP and MCP stdio)

**Issue #5 (MVP, shipped):** `aiuse serve` exposes read-only ranking JSON on
**127.0.0.1 only** for multi-step agents. It is not a model proxy and does not
emit credentials. **Issue #11:** `aiuse mcp` serves the same payloads (plus
`available`) as read-only MCP tools over stdio for hosts that speak MCP; see
[MCP stdio](#mcp-stdio-aiuse-mcp) below.

## Start

```bash
aiuse serve                 # http://127.0.0.1:28787/v1/
aiuse serve --port 28787 --max-age 3600
```

Stop with Ctrl-C.

### Default port and collision behaviour

The default port is **28787** (it was 8787 before the change). 8787 is held
by other loopback apps on this class of machine — on the operator's Mac it is
the registered `collie-bridge` port, whose web app answers **every** path with
HTML 200, so a client hitting `http://127.0.0.1:8787/v1/snapshot` while aiuse
serve was not running got plausible-looking HTML and no way to tell it was not
talking to aiuse.

Two guards address that:

1. **`aiuse serve` fails loudly instead of serving behind an imposter.**
   Before binding, it probes the target port. If a responder is already
   listening there it exits 1 with an error naming the situation — whether the
   responder identifies as aiuse ("already running") or not ("held by a
   non-aiuse server"; with an `lsof` hint and `--port` escape hatch). A bind
   failure races the same way into a clear error, not a traceback.
2. **Clients can identity-check the listener.** `GET /v1/health` returns
   `{"ok": true, "service": "aiuse", "version": "<x.y.z>"}` — a client should
   verify `service == "aiuse"` (and may pin a minimum `version`) before
   trusting any other endpoint, so an unrelated app on a reused port cannot be
   mistaken for aiuse.

## Endpoints

| Method | Path           | Notes                                                                                                                               |
| ------ | -------------- | ----------------------------------------------------------------------------------------------------------------------------------- |
| GET    | `/v1/health`   | Liveness + identity (`service: "aiuse"`, version)                                                                                   |
| GET    | `/v1/snapshot` | Latest snapshot object (schema 1.2: enriched windows/accounts), plus `source`, `age_seconds`, `fresh`, `summary_lines`, `semantics` |
| GET    | `/v1/ladder`   | Ranked `alerts[]`                                                                                                                   |
| GET    | `/v1/suggest`  | Single burn winner or null                                                                                                          |
| GET    | `/v1/status`   | One-line status string                                                                                                              |

Query:

| Param       | Default | Effect                                   |
| ----------- | ------- | ---------------------------------------- |
| `refresh=1` | off     | Force live collect (same as CLI collect) |
| `refresh=0` | on      | Prefer cache if younger than `--max-age` |

## Caching

1. Newest file under `~/.cache/aiuse/snapshots/` if age ≤ `--max-age`
2. Else in-process cache from last live collect
3. Else live collect (and persist when config allows)

## Examples

```bash
curl -sS 'http://127.0.0.1:28787/v1/health' | jq -e '.service == "aiuse"'   # identity check first
curl -sS 'http://127.0.0.1:28787/v1/suggest' | jq .
curl -sS 'http://127.0.0.1:28787/v1/ladder?refresh=1' | jq '.alerts[0]'
```

## MCP stdio (`aiuse mcp`)

[Issue #11](https://github.com/frdminc/aiuse/issues/11). `aiuse mcp` is a thin,
read-only [MCP](https://modelcontextprotocol.io/) server over stdin/stdout built
on the optional official `mcp` Python SDK:

```bash
pip install 'aiuse[mcp]'      # or: uv pip install -e '.[mcp]'
```

The SDK is imported lazily so every other `aiuse` command works without it.
`aiuse mcp` reuses `serve._ServeState` and the same payload builders as
`aiuse serve` (plus `selfdescribe` helpers for `available`), so there is no
second scoring path, no routing, no leases, no credentials in output, and no
listening port.

| Tool        | Matches                    | Arguments                       |
| ----------- | -------------------------- | ------------------------------- |
| `health`    | `GET /v1/health`           | none                            |
| `suggest`   | `GET /v1/suggest`          | `refresh` (bool, default false) |
| `ladder`    | `GET /v1/ladder`           | `refresh` (bool, default false) |
| `status`    | `GET /v1/status`           | `refresh` (bool, default false) |
| `snapshot`  | `GET /v1/snapshot`         | `refresh` (bool, default false) |
| `available` | `aiuse --available --json` | `refresh` (bool, default false) |

Each successful result returns both `structuredContent` and the same JSON as
text in `content[0].text`. Failed collects or invalid arguments return a tool
result with `isError: true` rather than a protocol error.

**Cache vs live collect:** every tool except `health` follows the
[Caching](#caching) order above (`--max-age`, default 3600 s). When the cache
is stale or `refresh: true` is passed, the tool runs a blocking live collect
(external CLI subprocesses, network requests, and snapshot persistence when
config allows). `--config` and `--timeout` apply as usual. While serving,
`stdin` (fd 0) is redirected to `/dev/null` and `stdout` (fd 1) is redirected to
`stderr` so collector subprocesses and stray prints cannot steal input from or
corrupt the JSON-RPC stream.

### Host configuration

Use the absolute path from `command -v aiuse` (GUI hosts often do not inherit
your shell `PATH`).

**Claude Desktop** (`~/Library/Application Support/Claude/claude_desktop_config.json`)
and **Cursor** (`~/.cursor/mcp.json` or `.cursor/mcp.json` in a project):

```json
{
  "mcpServers": {
    "aiuse": {
      "command": "/path/to/aiuse",
      "args": ["mcp"]
    }
  }
}
```

Pass `["mcp", "--max-age", "3600"]` (or `["mcp", "--config", "/path/to/config.toml"]`)
if you want explicit cache bounds or config selection.

**Claude Code:**

```bash
claude mcp add aiuse -- "$(command -v aiuse)" mcp
```

## Non-goals

- Request routing, model registry, task budgets, LiteLLM leases (quotabot territory)
- Binding non-loopback interfaces; MCP over HTTP (stdio only for now)
- Auth / multi-user serving
- Replacing `aiuse serve`

## Related

- [`json-contract.md`](json-contract.md) — field shapes for alerts/suggestion/history
- [`companion-stack.md`](companion-stack.md) — ambient vs rank
- [`next-options.md`](next-options.md) — whether MCP stdio is worth starting
