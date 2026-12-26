"""Read-only MCP stdio server exposing ``aiuse serve`` payloads (issue #11).

Speaks the Model Context Protocol over stdin/stdout using the official ``mcp``
Python SDK (optional extra: ``aiuse[mcp]``). The SDK is imported lazily so
other ``aiuse`` commands keep working when it is not installed.

Tools mirror ``aiuse serve``'s ``/v1/*`` endpoints plus ``available`` over the
same ``_ServeState`` cache/collect path — no duplicate scoring, no routing, no
leases, no credentials, and no listening port.

Note: every tool except ``health`` prefers the fresh cache (bounded by
``--max-age``, default 3600 s) and may run a blocking live collect (external
CLI subprocesses, network requests, and snapshot persistence when config
allows) when the cache is stale or ``refresh=true``.
"""

from __future__ import annotations

import io
import json
import math
import os
import sys
from dataclasses import dataclass
from typing import Any

from aiuse.config import canonical_disabled_services, load_config, requested_providers, routing_policy_errors
from aiuse.serve import (
    _SKIP_CONFIG_RELOAD,
    DEFAULT_MAX_AGE_SECONDS,
    _alerts_from_payload,
    _ServeState,
    _snapshot_from_payload,
    _version,
)

MCP_INSTALL_HINT = "optional dependency 'mcp' is not installed; install it with: pip install 'aiuse[mcp]'"

SERVER_NAME = "aiuse"
SERVER_INSTRUCTIONS = (
    "Read-only advisor exposing aiuse serve ranking payloads over MCP stdio "
    "(no routing, leases, credentials, or listening port). "
    "Every tool except health prefers the fresh cache (--max-age, default 3600s) "
    "and may run a blocking live collect (external CLI subprocesses, network requests, "
    "and snapshot writes when config allows) when the cache is stale or refresh=true."
)

_REFRESH_NOTE = (
    "Reads the cached snapshot when younger than --max-age; otherwise (or when refresh=true) "
    "runs a blocking live collect (subprocesses, network, and snapshot write when config allows)."
)

_REFRESH_INPUT_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "refresh": {
            "type": "boolean",
            "default": False,
            "description": (
                "Force a blocking live collect (external CLI subprocesses, network requests, "
                "and snapshot write when config allows) instead of reading the cache."
            ),
        }
    },
    "additionalProperties": False,
}

_EMPTY_INPUT_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {},
    "additionalProperties": False,
}


@dataclass(frozen=True)
class _ToolSpec:
    name: str
    title: str
    description: str
    takes_refresh: bool
    open_world: bool


TOOL_SPECS: tuple[_ToolSpec, ...] = (
    _ToolSpec(
        name="health",
        title="Health",
        description="Liveness and identity check (same body as GET /v1/health). Never collects or touches cache.",
        takes_refresh=False,
        open_world=False,
    ),
    _ToolSpec(
        name="suggest",
        title="Suggest",
        description=f"Single best pool to burn next or null (same body as GET /v1/suggest). {_REFRESH_NOTE}",
        takes_refresh=True,
        open_world=True,
    ),
    _ToolSpec(
        name="ladder",
        title="Ladder",
        description=f"Ranked use-or-lose alerts[] (same body as GET /v1/ladder). {_REFRESH_NOTE}",
        takes_refresh=True,
        open_world=True,
    ),
    _ToolSpec(
        name="status",
        title="Status",
        description=f"One-line status summary string (same body as GET /v1/status). {_REFRESH_NOTE}",
        takes_refresh=True,
        open_world=True,
    ),
    _ToolSpec(
        name="snapshot",
        title="Snapshot",
        description=(
            f"Latest enriched snapshot with freshness, summary_lines, and semantics "
            f"(same body as GET /v1/snapshot). {_REFRESH_NOTE}"
        ),
        takes_refresh=True,
        open_world=True,
    ),
    _ToolSpec(
        name="available",
        title="Available pools",
        description=(
            f"Usable pools sorted by headroom plus excluded/unavailable lists "
            f"(same shape as `aiuse --available --json`). {_REFRESH_NOTE}"
        ),
        takes_refresh=True,
        open_world=True,
    ),
)

TOOL_NAMES: tuple[str, ...] = tuple(spec.name for spec in TOOL_SPECS)
_TOOL_BY_NAME: dict[str, _ToolSpec] = {spec.name: spec for spec in TOOL_SPECS}


class _McpServeState(_ServeState):
    """``_ServeState`` subclass that preserves CLI ``--timeout`` across ``_reload_config()``."""

    def __init__(
        self,
        *,
        config: dict[str, Any],
        max_age_seconds: float,
        config_path: Any = _SKIP_CONFIG_RELOAD,
        timeout_override: float | None = None,
    ) -> None:
        super().__init__(config=config, max_age_seconds=max_age_seconds, config_path=config_path)
        self._timeout_override = float(timeout_override) if timeout_override is not None else None
        self._apply_timeout_override()

    def _apply_timeout_override(self) -> None:
        if self._timeout_override is None:
            return
        existing = self.config.get("timeouts")
        timeouts = dict(existing) if isinstance(existing, dict) else {}
        timeouts["force"] = self._timeout_override
        timeouts["default"] = self._timeout_override
        self.config["timeouts"] = timeouts

    def _reload_config(self) -> None:
        super()._reload_config()
        self._apply_timeout_override()


def _import_mcp() -> tuple[Any, Any, Any]:
    """Import the optional official ``mcp`` SDK lazily."""
    try:
        from mcp import types
        from mcp.server.lowlevel import Server
        from mcp.server.stdio import stdio_server
    except ImportError as exc:
        raise RuntimeError(MCP_INSTALL_HINT) from exc
    return Server, stdio_server, types


def _build_available_body(payload: dict[str, Any], *, config: dict[str, Any]) -> dict[str, Any]:
    """Build the ``available`` tool payload from a ``_ServeState`` payload.

    Reuses ``selfdescribe``'s enrichment/filter helpers so no scoring or
    availability rule is duplicated.
    """
    from aiuse.agent_notes import load_active_notes
    from aiuse.analysis.selfdescribe import (
        FRESH_THRESHOLD_SECONDS_DEFAULT,
        SCHEMA_VERSION,
        SEMANTICS,
        apply_exclusions,
        apply_hidden_pools_dict,
        available_pools,
        enrich_snapshot,
        envelope_freshness,
        filter_ceiling_pools,
        unavailable_pools,
    )
    from aiuse.client_limits import load_client_limits
    from aiuse.credits_override import load_overrides
    from aiuse.models import canonical_provider, utcnow
    from aiuse.provider_select import blocked_reason, selection_active

    requested = requested_providers(config)
    filtered = requested is not None or selection_active(config)

    def _wanted(provider: str) -> bool:
        key = canonical_provider(provider)
        return (requested is None or key in requested) and blocked_reason(config, key) is None

    analysis_value = config.get("analysis")
    analysis_cfg = analysis_value if isinstance(analysis_value, dict) else {}
    try:
        threshold = float(analysis_cfg.get("fresh_threshold_seconds") or FRESH_THRESHOLD_SECONDS_DEFAULT)
    except (TypeError, ValueError):
        threshold = FRESH_THRESHOLD_SECONDS_DEFAULT

    raw_snap = payload["snapshot"]
    snap_dict: dict[str, Any] = {
        **raw_snap,
        "accounts": [
            {
                **row,
                **(
                    {"windows": [dict(w) for w in row["windows"] if isinstance(w, dict)]}
                    if isinstance(row.get("windows"), list)
                    else {}
                ),
            }
            for row in raw_snap.get("accounts") or []
            if isinstance(row, dict)
        ],
    }
    recorded_version = snap_dict.get("aiuse_version")
    collected_by = recorded_version if isinstance(recorded_version, str) and recorded_version else None
    source = str(payload["source"])

    burst_overlay: list[str] = []
    if source == "cache":
        from aiuse.watch import overlay_burst_samples_dict

        burst_overlay = overlay_burst_samples_dict(snap_dict)

    if filtered:
        snap_dict["accounts"] = [
            a for a in snap_dict.get("accounts", []) if isinstance(a, dict) and _wanted(str(a.get("provider") or ""))
        ]
    apply_hidden_pools_dict(snap_dict, config)
    enrich_snapshot(
        snap_dict,
        notes=load_active_notes(),
        client_limits=load_client_limits(config),
        threshold_seconds=threshold,
        check_frozen=True,
        credit_overrides=load_overrides(config),
        config=config,
    )

    exclusions = {**canonical_disabled_services(config), **(analysis_cfg.get("excluded_pools") or {})}
    show_total = bool(analysis_cfg.get("show_total_rows", False))
    candidates = filter_ceiling_pools(available_pools(snap_dict), show_total_rows=show_total)
    if filtered:
        candidates = [p for p in candidates if _wanted(str(p.get("provider") or ""))]
    pools, excluded = apply_exclusions(candidates, exclusions)
    unavailable = unavailable_pools(
        snap_dict,
        show_total_rows=show_total,
        exclusions=exclusions,
        wanted=(lambda pool: _wanted(str(pool.get("provider") or ""))) if filtered else None,
    )
    fresh = envelope_freshness(snap_dict.get("collected_at"), pools, threshold_seconds=threshold)

    return {
        "schema_version": SCHEMA_VERSION,
        "aiuse_version": collected_by,
        "contract_url": "https://github.com/frdminc/aiuse/blob/main/docs/json-contract.md",
        "contract_command": "aiuse schema",
        "generated_at": utcnow().isoformat(),
        "source": source,
        "burst_overlay": burst_overlay,
        **fresh,
        "available": pools,
        "excluded": excluded,
        "unavailable": unavailable,
        "hidden_pools": snap_dict.get("hidden_pools") or {},
        "disabled_services": snap_dict.get("disabled_services") or {},
        "agent_notes": snap_dict.get("agent_notes", []),
        "semantics": dict(SEMANTICS),
    }


def build_tool_payload(state: _ServeState, name: str, *, refresh: bool = False) -> dict[str, Any]:
    """Build the JSON dict returned by an MCP tool using ``serve._ServeState``.

    Field shapes for ``health``, ``suggest``, ``ladder``, ``status``, and
    ``snapshot`` match ``aiuse serve``'s ``GET /v1/<name>`` handlers directly;
    ``available`` matches ``aiuse --available --json``.
    """
    if name == "health":
        return {"ok": True, "service": "aiuse", "version": _version()}

    if name not in _TOOL_BY_NAME:
        raise ValueError(f"unknown tool: {name}")

    payload = state.get_payload(refresh=refresh)

    if name == "snapshot":
        from aiuse.analysis.selfdescribe import envelope_freshness, pool_entries

        snap = payload["snapshot"]
        usable = [p for p in pool_entries(snap) if p.get("usable_now")]
        return {
            "aiuse_version": snap.get("aiuse_version"),
            "snapshot": snap,
            "source": payload["source"],
            **envelope_freshness(snap.get("collected_at"), usable),
            "summary_lines": snap.get("summary_lines", []),
            "semantics": snap.get("semantics", {}),
        }

    if name == "suggest":
        return {
            "suggestion": payload["suggestion"],
            "source": payload["source"],
            "collected_at": payload["snapshot"].get("collected_at"),
        }

    if name == "ladder":
        return {
            "alerts": payload["alerts"],
            "source": payload["source"],
            "collected_at": payload["snapshot"].get("collected_at"),
        }

    if name == "status":
        from aiuse.report import render_status_line

        snap = _snapshot_from_payload(payload)
        alerts = _alerts_from_payload(payload)
        line = render_status_line(snap, alerts, config=state.config)
        return {"status": line, "source": payload["source"]}

    if name == "available":
        return _build_available_body(payload, config=state.config)

    raise ValueError(f"unknown tool: {name}")


def _normalize_json(obj: dict[str, Any]) -> dict[str, Any]:
    """Round-trip through JSON with ``default=str`` so text and structured outputs match."""
    return json.loads(json.dumps(obj, default=str))


def create_server(state: _ServeState) -> Any:
    """Create and configure the low-level MCP ``Server`` bound to ``state``."""
    import anyio

    Server, _stdio_server, types = _import_mcp()
    server = Server(
        name=SERVER_NAME,
        version=_version(),
        instructions=SERVER_INSTRUCTIONS,
    )

    @server.list_tools()
    async def list_tools() -> list[Any]:
        return [
            types.Tool(
                name=spec.name,
                title=spec.title,
                description=spec.description,
                inputSchema=_REFRESH_INPUT_SCHEMA if spec.takes_refresh else _EMPTY_INPUT_SCHEMA,
                annotations=types.ToolAnnotations(
                    title=spec.title,
                    readOnlyHint=True,
                    destructiveHint=False,
                    idempotentHint=True,
                    openWorldHint=spec.open_world,
                ),
            )
            for spec in TOOL_SPECS
        ]

    @server.call_tool(validate_input=True)
    async def call_tool(name: str, arguments: dict[str, Any]) -> Any:
        if name not in _TOOL_BY_NAME:
            return types.CallToolResult(
                content=[types.TextContent(type="text", text=json.dumps({"error": f"unknown tool: {name}"}, indent=2))],
                isError=True,
            )
        refresh = bool(arguments.get("refresh", False))
        try:
            body = await anyio.to_thread.run_sync(lambda: build_tool_payload(state, name, refresh=refresh))
        except Exception as exc:  # noqa: BLE001 — surface tool/collect errors as isError results
            return types.CallToolResult(
                content=[types.TextContent(type="text", text=json.dumps({"error": str(exc)}, indent=2))],
                isError=True,
            )
        normalized = _normalize_json(body)
        return types.CallToolResult(
            content=[types.TextContent(type="text", text=json.dumps(normalized, indent=2))],
            structuredContent=normalized,
            isError=False,
        )

    return server


async def _serve_async(
    server: Any,
    proto_in_text: io.TextIOWrapper | None = None,
    proto_text: io.TextIOWrapper | None = None,
) -> None:
    import anyio

    _Server, stdio_server, _types = _import_mcp()
    stdin_stream = anyio.wrap_file(proto_in_text) if proto_in_text is not None else None
    stdout_stream = anyio.wrap_file(proto_text) if proto_text is not None else None
    async with stdio_server(stdin=stdin_stream, stdout=stdout_stream) as (read_stream, write_stream):
        await server.run(read_stream, write_stream, server.create_initialization_options())


def run_mcp_stdio(
    *,
    config_path: str | None = None,
    max_age_seconds: float = DEFAULT_MAX_AGE_SECONDS,
    timeout_override: float | None = None,
) -> int:
    """Serve MCP over stdio until EOF or KeyboardInterrupt. Returns exit code."""
    if not (math.isfinite(max_age_seconds) and max_age_seconds >= 0):
        print("error: --max-age must be a finite non-negative number of seconds", file=sys.stderr, flush=True)
        return 2
    if timeout_override is not None and (not math.isfinite(timeout_override) or timeout_override <= 0):
        print("error: --timeout / -t must be a positive number of seconds", file=sys.stderr, flush=True)
        return 2

    try:
        _import_mcp()
    except RuntimeError as exc:
        print(f"error: {exc}", file=sys.stderr, flush=True)
        return 1

    import anyio

    config = load_config(config_path)
    if timeout_override is not None:
        timeouts = config.setdefault("timeouts", {})
        timeouts["force"] = float(timeout_override)
        timeouts["default"] = float(timeout_override)

    errors = routing_policy_errors(config)
    if errors:
        print("\n".join(errors), file=sys.stderr, flush=True)
        return 1

    state = _McpServeState(
        config=config,
        max_age_seconds=max_age_seconds,
        config_path=config_path,
        timeout_override=timeout_override,
    )
    server = create_server(state)

    # Isolate both fd 0 (stdin -> /dev/null) and fd 1 (stdout -> stderr) while
    # serving so collector subprocesses cannot read from or corrupt the live
    # MCP JSON-RPC stdio pipes.
    try:
        sys.stdout.flush()
    except OSError:
        pass
    proto_in_fd = os.dup(0)
    try:
        proto_fd = os.dup(1)
        try:
            devnull_fd = os.open(os.devnull, os.O_RDONLY)
            try:
                os.dup2(devnull_fd, 0)
            finally:
                os.close(devnull_fd)
            os.dup2(2, 1)

            proto_in_raw = os.fdopen(proto_in_fd, "rb", closefd=False)
            proto_in_text = io.TextIOWrapper(proto_in_raw, encoding="utf-8")
            proto_raw = os.fdopen(proto_fd, "wb", closefd=False)
            proto_text = io.TextIOWrapper(proto_raw, encoding="utf-8")
            try:
                anyio.run(_serve_async, server, proto_in_text, proto_text)
            except KeyboardInterrupt:
                return 0
            finally:
                try:
                    sys.stdout.flush()
                except OSError:
                    pass
                try:
                    proto_text.flush()
                except OSError:
                    pass
                try:
                    proto_text.detach()
                except (OSError, ValueError):
                    pass
                try:
                    proto_raw.close()
                except OSError:
                    pass
                try:
                    proto_in_text.detach()
                except (OSError, ValueError):
                    pass
                try:
                    proto_in_raw.close()
                except OSError:
                    pass
        finally:
            try:
                os.dup2(proto_fd, 1)
            except OSError:
                pass
            try:
                os.close(proto_fd)
            except OSError:
                pass
    finally:
        try:
            os.dup2(proto_in_fd, 0)
        except OSError:
            pass
        try:
            os.close(proto_in_fd)
        except OSError:
            pass
    return 0
