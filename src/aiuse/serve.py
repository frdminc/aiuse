"""Loopback HTTP query surface for agents (issue #5).

Bind **127.0.0.1 only**. Read-only JSON endpoints; no credentials in responses.
Default path uses the newest on-disk snapshot when fresh enough; ``?refresh=1``
forces a live collect.
"""

from __future__ import annotations

import json
import socket
import sys
import threading
import time
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any
from urllib.parse import parse_qs, urlparse

from aiuse.analysis.history import (
    history_insights,
    load_latest_snapshot,
    load_recent_snapshots,
    save_snapshot,
    should_persist_snapshots,
)
from aiuse.analysis.local_runtimes import maybe_local_runtime_alerts
from aiuse.analysis.suggest import pick_suggestion, suggestion_to_dict
from aiuse.analysis.use_or_lose import analyze_use_or_lose
from aiuse.collectors.runner import run_collectors
from aiuse.config import load_config, routing_policy_errors, snapshot_matches_policy
from aiuse.credits_override import overrides_signature
from aiuse.models import (
    AccountUsage,
    BillingKind,
    PaceProfile,
    QuotaWindow,
    Snapshot,
    Urgency,
    UsageCredits,
    UseOrLoseAlert,
    claude_model_scope,
    parse_dt,
    utcnow,
)

DEFAULT_HOST = "127.0.0.1"
# 28787, not 8787: 8787 is commonly held by other loopback apps (on the
# operator's machine it is the registered collie-bridge port, which answers
# every path with HTML 200 — indistinguishable from aiuse for a client that
# doesn't check /v1/health). run_serve refuses to start when the port is
# already held by a non-aiuse responder.
DEFAULT_PORT = 28787
DEFAULT_MAX_AGE_SECONDS = 3600.0
_PROBE_TIMEOUT_SECONDS = 1.5


class _SkipConfigReload:
    """Marker: this server state keeps the config it was given.

    ``run_serve`` passes a real path (``None`` means the default config.toml).
    Unit tests omit it so they can pin a config without reading a file.
    """


_SKIP_CONFIG_RELOAD = _SkipConfigReload()


def probe_port_holder(host: str, port: int) -> str | None:
    """Return who holds (host, port): ``"aiuse"``, ``"other"``, or None (free).

    A TCP connect that nothing accepts counts as free; a responder whose
    /v1/health body names ``"service": "aiuse"`` counts as aiuse; anything
    else — including HTML, empty replies, or connection resets — counts as
    other. Never raises.
    """
    try:
        with socket.create_connection((host, port), timeout=_PROBE_TIMEOUT_SECONDS) as sock:
            sock.settimeout(_PROBE_TIMEOUT_SECONDS)
            sock.sendall(b"GET /v1/health HTTP/1.1\r\nHost: aiuse-probe\r\nConnection: close\r\n\r\n")
            chunks: list[bytes] = []
            while sum(len(c) for c in chunks) < 4096:
                chunk = sock.recv(1024)
                if not chunk:
                    break
                chunks.append(chunk)
    except OSError:
        return None
    raw = b"".join(chunks)
    body = raw.split(b"\r\n\r\n", 1)[-1] if b"\r\n\r\n" in raw else raw
    try:
        parsed = json.loads(body.decode("utf-8", "replace"))
    except ValueError:
        return "other"
    if isinstance(parsed, dict) and parsed.get("service") == "aiuse":
        return "aiuse"
    return "other"


def run_serve(
    *,
    host: str = DEFAULT_HOST,
    port: int = DEFAULT_PORT,
    config_path: str | None = None,
    max_age_seconds: float = DEFAULT_MAX_AGE_SECONDS,
) -> int:
    """Block serving until KeyboardInterrupt. Returns process exit code."""
    if host not in ("127.0.0.1", "localhost", "::1"):
        print(
            f"error: refuse to bind non-loopback host {host!r} (pass 127.0.0.1 / localhost only)",
            flush=True,
        )
        return 1

    holder = probe_port_holder(host, port)
    if holder == "aiuse":
        print(
            f"error: an aiuse serve is already listening on {host}:{port} — not starting a second one",
            flush=True,
        )
        return 1
    if holder == "other":
        print(
            f"error: {host}:{port} is already held by a non-aiuse server; refusing to start "
            f"(verify with `lsof -nP -iTCP:{port} -sTCP:LISTEN`, or pass --port; clients can "
            f'identity-check any listener via GET /v1/health -> {{"service": "aiuse"}})',
            flush=True,
        )
        return 1

    config = load_config(config_path)
    state = _ServeState(config=config, max_age_seconds=max_age_seconds, config_path=config_path)

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, fmt: str, *args: Any) -> None:  # noqa: A003
            # Quiet default access log noise; still useful for debugging.
            print(f"[aiuse serve] {self.address_string()} {fmt % args}", flush=True)

        def do_GET(self) -> None:  # noqa: N802
            parsed = urlparse(self.path)
            path = parsed.path.rstrip("/") or "/"
            qs = parse_qs(parsed.query)
            refresh = _truthy(qs.get("refresh", ["0"])[0])

            try:
                if path in ("/v1/health", "/health", "/"):
                    body = {"ok": True, "service": "aiuse", "version": _version()}
                    self._json(200, body)
                    return
                if path == "/v1/snapshot":
                    payload = state.get_payload(refresh=refresh)
                    snap = payload["snapshot"]
                    from aiuse.analysis.selfdescribe import envelope_freshness, pool_entries

                    usable = [p for p in pool_entries(snap) if p.get("usable_now")]
                    self._json(
                        200,
                        {
                            "aiuse_version": snap.get("aiuse_version"),
                            "snapshot": snap,
                            "source": payload["source"],
                            # Top-level fresh is honest per pool: usable entries
                            # past their own pool's fresh limit (per-provider
                            # thresholds) make it false and name themselves.
                            **envelope_freshness(snap.get("collected_at"), usable),
                            "summary_lines": snap.get("summary_lines", []),
                            "semantics": snap.get("semantics", {}),
                        },
                    )
                    return
                if path == "/v1/suggest":
                    payload = state.get_payload(refresh=refresh)
                    self._json(
                        200,
                        {
                            "suggestion": payload["suggestion"],
                            "source": payload["source"],
                            "collected_at": payload["snapshot"].get("collected_at"),
                        },
                    )
                    return
                if path == "/v1/ladder":
                    payload = state.get_payload(refresh=refresh)
                    self._json(
                        200,
                        {
                            "alerts": payload["alerts"],
                            "source": payload["source"],
                            "collected_at": payload["snapshot"].get("collected_at"),
                        },
                    )
                    return
                if path == "/v1/status":
                    payload = state.get_payload(refresh=refresh)
                    # Human one-liner from cached/live alerts when possible.
                    from aiuse.report import render_status_line

                    snap = _snapshot_from_payload(payload)
                    alerts = _alerts_from_payload(payload)
                    line = render_status_line(snap, alerts, config=state.config)
                    self._json(200, {"status": line, "source": payload["source"]})
                    return
                self._json(404, {"error": "not found", "path": path})
            except Exception as exc:  # noqa: BLE001 — surface as JSON error
                self._json(500, {"error": str(exc)})

        def _json(self, code: int, obj: dict[str, Any]) -> None:
            data = json.dumps(obj, indent=2, default=str).encode("utf-8") + b"\n"
            self.send_response(code)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(data)

    try:
        server = ThreadingHTTPServer((host, port), Handler)
    except OSError as exc:
        print(
            f"error: cannot bind {host}:{port} ({exc}); verify with "
            f"`lsof -nP -iTCP:{port} -sTCP:LISTEN` or pass --port",
            flush=True,
        )
        return 1
    print(
        f"aiuse serve  http://{host}:{port}/v1/  (loopback only; max_age={max_age_seconds:g}s; Ctrl-C to stop)",
        flush=True,
    )
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\naiuse serve stopped", flush=True)
    finally:
        server.server_close()
    return 0


def _clock() -> float:
    return time.time()


def _cache_stamp() -> tuple[Any, ...]:
    """What the in-memory payload depends on besides collectors: the figure files and the minute.

    Grant expiry and the override age limits are evaluated against the clock, so a payload built
    before ``expires_at`` must not be served after it just because no file changed.
    """
    return (overrides_signature(), int(_clock() // 60))


class _ServeState:
    def __init__(
        self,
        *,
        config: dict[str, Any],
        max_age_seconds: float,
        config_path: str | None | _SkipConfigReload = _SKIP_CONFIG_RELOAD,
    ) -> None:
        self.config = config
        self.max_age_seconds = max_age_seconds
        self._config_path = config_path
        self._reload_error: str | None = None
        self._lock = threading.Lock()
        self._cache: dict[str, Any] | None = None
        self._cache_overrides_sig: tuple[Any, ...] | None = None

    def get_payload(self, *, refresh: bool) -> dict[str, Any]:
        with self._lock:
            self._reload_config()
            errors = routing_policy_errors(self.config)
            if errors:
                raise ValueError("\n".join(errors))
            if not refresh:
                cached = self._from_disk_if_fresh()
                if cached is not None:
                    return cached
                if (
                    self._cache is not None
                    and _payload_age_ok(self._cache, self.max_age_seconds)
                    and snapshot_matches_policy(self._cache, self.config)
                    # a set-credits or credit refresh since the cache was built must show now
                    and self._cache_overrides_sig == _cache_stamp()
                ):
                    from aiuse.analysis.selfdescribe import refresh_routing_policy

                    stored = self._cache["snapshot"]
                    snapshot = {**stored, "accounts": [dict(row) for row in stored.get("accounts") or []]}
                    refresh_routing_policy(snapshot, self.config)
                    return {**self._cache, "snapshot": snapshot}
            sig = _cache_stamp()
            live = self._collect_live()
            self._cache = live
            self._cache_overrides_sig = sig
            return live

    def _reload_config(self) -> None:
        if isinstance(self._config_path, _SkipConfigReload):
            return
        try:
            fresh = load_config(self._config_path)
        except (Exception, SystemExit) as exc:
            message = str(exc)
            if message != self._reload_error:
                print(
                    f"warning: config reload failed ({message}); keeping the previous config",
                    file=sys.stderr,
                )
                self._reload_error = message
            return
        self.config = fresh
        self._reload_error = None

    def _from_disk_if_fresh(self) -> dict[str, Any] | None:
        def usable(candidate: dict[str, Any] | None) -> bool:
            return (
                isinstance(candidate, dict)
                and isinstance(candidate.get("accounts"), list)
                and candidate.get("complete", True) is True
                and "partial_providers" not in candidate
                and _disk_row_age_ok(candidate, self.max_age_seconds)
                and snapshot_matches_policy(candidate, self.config)
            )

        row = load_latest_snapshot()
        if not usable(row):
            rows = load_recent_snapshots(retention_days=90, max_count=1)
            candidate = rows[0] if rows else None
            if not usable(candidate):
                return None
            row = candidate
        assert row is not None
        return _payload_from_disk_row(row, config=self.config)

    def _collect_live(self) -> dict[str, Any]:
        from aiuse.agent_notes import load_active_notes
        from aiuse.analysis.selfdescribe import enrich_snapshot
        from aiuse.client_limits import load_client_limits
        from aiuse.credits_override import load_overrides

        snapshot = run_collectors(self.config)
        alerts = analyze_use_or_lose(snapshot, self.config)
        alerts.extend(maybe_local_runtime_alerts(snapshot, config=self.config))
        analysis_cfg = self.config.get("analysis") if isinstance(self.config.get("analysis"), dict) else {}
        if should_persist_snapshots(analysis_cfg):
            try:
                save_snapshot(
                    snapshot,
                    alerts,
                    retention_days=int((analysis_cfg or {}).get("snapshot_retention_days") or 90),
                    config=self.config,
                )
            except OSError:
                pass
        suggestion = suggestion_to_dict(pick_suggestion(alerts, self.config))
        return {
            "snapshot": enrich_snapshot(
                snapshot.to_dict(),
                notes=load_active_notes(),
                client_limits=load_client_limits(self.config),
                check_frozen=True,
                credit_overrides=load_overrides(self.config),
                config=self.config,
            ),
            "alerts": [a.to_dict() for a in alerts],
            "suggestion": suggestion,
            "history": history_insights(snapshot, analysis_cfg=analysis_cfg),
            "source": "live",
        }


def _payload_from_disk_row(row: dict[str, Any], *, config: dict[str, Any]) -> dict[str, Any]:
    from aiuse.agent_notes import load_active_notes
    from aiuse.analysis.selfdescribe import enrich_snapshot
    from aiuse.client_limits import load_client_limits
    from aiuse.credits_override import load_overrides

    alerts_raw = row.get("alerts") or []
    # Re-pick suggestion from stored alerts (stable field set).
    alerts = _alerts_from_dicts(alerts_raw)
    suggestion = suggestion_to_dict(pick_suggestion(alerts, config))
    from aiuse.analysis.selfdescribe import apply_hidden_pools_dict

    snap = {
        "collected_at": row.get("collected_at"),
        "accounts": row.get("accounts") or [],
        "cross_checks": [],
        "collector_errors": [],
        "disabled_services": row.get("disabled_services") or {},
        "hidden_pools": row.get("hidden_pools") or {},
    }
    if isinstance(row.get("aiuse_version"), str) and row["aiuse_version"]:
        snap["aiuse_version"] = row["aiuse_version"]
    apply_hidden_pools_dict(snap, config)
    snap = enrich_snapshot(
        snap,
        notes=load_active_notes(),
        client_limits=load_client_limits(config),
        check_frozen=True,
        credit_overrides=load_overrides(config),
        config=config,
    )
    # Minimal history object without reloading learning (cheap path).
    analysis_cfg = config.get("analysis") if isinstance(config.get("analysis"), dict) else {}
    try:
        # Prefer full insights when learning is on (uses disk history).
        hist = history_insights(_snapshot_from_accounts_dict(snap), analysis_cfg=analysis_cfg)
    except Exception:  # noqa: BLE001
        hist = {"snapshot_count": 0, "learning_active": False}
    return {
        "snapshot": snap,
        "alerts": [a.to_dict() for a in alerts],
        "suggestion": suggestion,
        "history": hist,
        "source": "cache",
    }


def _disk_row_age_ok(row: dict[str, Any], max_age: float) -> bool:
    ts = row.get("collected_at")
    if not ts:
        return False
    try:
        dt = datetime.fromisoformat(str(ts))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
    except ValueError:
        return False
    age = (utcnow() - dt).total_seconds()
    return 0 <= age <= max_age


def _payload_age_ok(payload: dict[str, Any], max_age: float) -> bool:
    snap = payload.get("snapshot") or {}
    return _disk_row_age_ok({"collected_at": snap.get("collected_at")}, max_age)


def _truthy(value: str) -> bool:
    return str(value).strip().lower() in {"1", "true", "yes", "on"}


def _version() -> str:
    from aiuse import __version__

    return __version__


def _alerts_from_dicts(rows: list[Any]) -> list[UseOrLoseAlert]:
    out: list[UseOrLoseAlert] = []
    for row in rows:
        if not isinstance(row, dict):
            continue
        if row.get("provider") == "claude" and claude_model_scope(str(row.get("window_label") or "")):
            continue  # older snapshots incorrectly scored model caps as whole-account quota
        try:
            urgency = Urgency(str(row.get("urgency") or "info"))
        except ValueError:
            urgency = Urgency.INFO
        pace = None
        pace_raw = row.get("pace")
        if isinstance(pace_raw, dict):
            exhaust = parse_dt(pace_raw.get("projected_exhaust_at"))
            pace = PaceProfile(
                elapsed_fraction=pace_raw.get("elapsed_fraction"),
                used_fraction=float(pace_raw.get("used_fraction") or 0.0),
                pace_ratio=pace_raw.get("pace_ratio"),
                projected_used_fraction=pace_raw.get("projected_used_fraction"),
                projected_waste_fraction=pace_raw.get("projected_waste_fraction"),
                projected_waste_usd=pace_raw.get("projected_waste_usd"),
                projected_exhaust_at=exhaust,
                governing=bool(pace_raw.get("governing", True)),
                gated_by=pace_raw.get("gated_by"),
                confidence=str(pace_raw.get("confidence") or "measured"),
                learned_sample_count=int(pace_raw.get("learned_sample_count") or 0),
                exhaustion_lead_seconds=pace_raw.get("exhaustion_lead_seconds"),
            )
        out.append(
            UseOrLoseAlert(
                urgency=urgency,
                provider=str(row.get("provider") or "unknown"),
                account=row.get("account"),
                window_label=str(row.get("window_label") or ""),
                remaining_percent=float(row.get("remaining_percent") or 0.0),
                days_until_reset=row.get("days_until_reset"),
                plan=row.get("plan"),
                message=str(row.get("message") or ""),
                source=str(row.get("source") or "cache"),
                score=float(row.get("score") or 0.0),
                window_minutes=row.get("window_minutes"),
                kind=str(row.get("kind") or "burn"),
                pace=pace,
                deadline_is_estimated=bool(row.get("deadline_is_estimated", False)),
                requires_operator_approval=bool(row.get("requires_operator_approval", False)),
            )
        )
    return out


def _alerts_from_payload(payload: dict[str, Any]) -> list[UseOrLoseAlert]:
    return _alerts_from_dicts(payload.get("alerts") or [])


def _snapshot_from_accounts_dict(snap: dict[str, Any]) -> Snapshot:
    accounts: list[AccountUsage] = []
    for row in snap.get("accounts") or []:
        if not isinstance(row, dict):
            continue
        windows = []
        for w in row.get("windows") or []:
            if not isinstance(w, dict):
                continue
            carried_from = w.get("resets_at_carried_from")
            windows.append(
                QuotaWindow(
                    label=str(w.get("label") or ""),
                    used_percent=w.get("used_percent"),
                    remaining_percent=w.get("remaining_percent"),
                    resets_at=parse_dt(w.get("resets_at")),
                    window_minutes=w.get("window_minutes"),
                    reset_description=w.get("reset_description"),
                    # Grant size (omp's `$left of $total`) and the pool-key id.
                    refill_capacity=w.get("refill_capacity"),
                    refill_capacity_unit=w.get("refill_capacity_unit"),
                    window_id=w.get("window_id"),
                    # Dropping this would make a cached carried reset read as measured.
                    resets_at_carried_from=carried_from if isinstance(carried_from, dict) else None,
                    rolling=bool(w.get("rolling", False)),
                )
            )
        try:
            billing = BillingKind(str(row.get("billing_kind") or "unknown"))
        except ValueError:
            billing = BillingKind.UNKNOWN
        credits = row.get("usage_credits")
        usage_credits = None
        if isinstance(credits, dict):
            # Wallets (Grok extra usage, Cursor on-demand) ride in the matrix OTHER column.
            usage_credits = UsageCredits(
                used=credits.get("used"),
                limit=credits.get("limit"),
                remaining=credits.get("remaining"),
                currency=str(credits.get("currency") or "USD"),
                used_percent=credits.get("used_percent"),
                resets_at=parse_dt(credits.get("resets_at")),
            )
        accounts.append(
            AccountUsage(
                source=str(row.get("source") or "cache"),
                provider=str(row.get("provider") or "unknown"),
                account=row.get("account"),
                console_organization=(
                    row.get("console_organization") if isinstance(row.get("console_organization"), str) else None
                ),
                plan=row.get("plan"),
                billing_kind=billing,
                windows=windows,
                balance_usd=row.get("balance_usd"),
                credits_remaining=row.get("credits_remaining"),
                usage_credits=usage_credits,
                spent_usd=row.get("spent_usd"),
                expires_at=parse_dt(row.get("expires_at")),
                requires_operator_approval=bool(row.get("requires_operator_approval", False)),
                credits_label=row.get("credits_label"),
                rate_gated_by=row.get("rate_gated_by"),
                credit_estimate=row.get("credit_estimate") if isinstance(row.get("credit_estimate"), dict) else None,
                api_key_pool=row.get("api_key_pool") if isinstance(row.get("api_key_pool"), dict) else None,
                bedrock_billing=row.get("bedrock_billing"),
                error=row.get("error"),
                notes=list(row.get("notes") or []),
                collected_at=parse_dt(row.get("collected_at")),
            )
        )
    collected = parse_dt(snap.get("collected_at")) or utcnow()
    # The build that collected it, as recorded; absent in records written by 5.1.3 or earlier.
    recorded = snap.get("aiuse_version")
    return Snapshot(
        collected_at=collected,
        accounts=accounts,
        aiuse_version=recorded if isinstance(recorded, str) and recorded else None,
    )


def _snapshot_from_payload(payload: dict[str, Any]) -> Snapshot:
    return _snapshot_from_accounts_dict(payload.get("snapshot") or {})
