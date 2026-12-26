"""CLI entrypoint for the `aiuse` command.

Default output is a pretty human-readable report on stdout.
Use --json / --format json for machine-readable output.
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import threading
from pathlib import Path
from typing import Any, Callable

from aiuse.__init__ import __version__
from aiuse.analysis.history import history_insights, save_snapshot, should_persist_snapshots
from aiuse.analysis.local_runtimes import maybe_local_runtime_alerts
from aiuse.analysis.suggest import format_suggestion_line, pick_suggestion, suggestion_to_dict
from aiuse.analysis.use_or_lose import analyze_use_or_lose
from aiuse.buildinfo import is_test_build
from aiuse.collectors.base import which
from aiuse.collectors.runner import run_collectors
from aiuse.config import (
    DEFAULT_SUBPROCESS_TIMEOUT,
    DEPRECATED_COLLECTORS,
    canonical_disabled_services,
    collector_health_url,
    default_config_dir,
    default_config_path,
    generate_user_config,
    legacy_services_config_path,
    load_config,
    requested_providers,
    routing_policy_errors,
    timeout_for,
    unknown_top_level_config_warnings,
    validate_config,
)
from aiuse.models import OPERATOR_APPROVAL_NOTICE, Snapshot, Urgency, UseOrLoseAlert, provider_display_name
from aiuse.provider_select import (
    blocked_reason,
    reenabled_providers,
    selection_active,
    selection_warnings,
    set_selection,
    split_known,
    split_patterns,
    unmatched_patterns,
    with_include,
)
from aiuse.report import render_report, render_status_line, render_stderr_meta
from aiuse.tty import restore_stdin_tty, save_stdin_tty

# External CLIs this project shells out to (must already be installed/auth'd).
# Version argv is a light probe only (no usage/auth API).
_EXTERNAL_TOOLS: tuple[tuple[str, str, list[str]], ...] = (
    ("cswap", "cswap", ["--version"]),
    ("codexbar", "codexbar", ["-V"]),
    ("caut", "caut", ["--version"]),
    ("caam", "caam", ["--version"]),
    ("openusage_ai", "openusage", ["--help"]),
    ("openusage_sh", "openusage-sh", ["version"]),
    ("tokscale", "tokscale", ["--version"]),
)
_PROBE_TIMEOUT_S = 5.0
_COMPLETIONS_DIR = Path(__file__).resolve().parents[2] / "completions"

# Exit codes for collect runs (doctor / generate-config use their own rules).
# 0 = ok, no actionable alerts · 1 = hard failure · 2 = ok, actionable alerts
EXIT_OK = 0
EXIT_FAILURE = 1
EXIT_ALERTS = 2
# --available ran fine but zero pools are usable right now (distinct from 1 = error)
EXIT_NO_POOLS = 3

_HELP_EPILOG = f"""\
config & setup:
  aiuse --generate-config     write defaults under ~/.config/aiuse/ (never overwrites)
  aiuse --show-config-path    print config.toml and legacy YAML paths
  aiuse doctor                PATH tools, version probe, config validation, timeouts
  aiuse trust …               macOS codesign / Keychain trust for caut (docs/macos-keychain-trust.md)
  aiuse credential refresh …  validate a browser session and save it through SecretSpec
  aiuse sync-cookies …        push/ingest CodexBar grok cookies for a headless box (docs/sync-cookies.md)
  aiuse status / prompt       one-line status for shell prompts / status bars
  aiuse suggest               single best pool to burn next (or nothing urgent)
  aiuse serve                 loopback HTTP API for agents (127.0.0.1 only)
  aiuse mcp                   read-only MCP stdio server (optional extra: aiuse[mcp])
  aiuse watch                 full-screen board (q/esc quit · u now · a all; screen-only sweep; default 10m)
  aiuse sample                scheduled entry point: collects hourly when idle, every 15m when a
                           window moved, every 3m in a burst (docs/attribution.md)
  aiuse attribute             quota burned beside the tokens each client spent (--since 24h,
                           --provider ID, --intervals, --json)
  aiuse usage-sources         which quota and ACP context sources are active for each vendor
  aiuse pool-of ROUTE...      map a harness route or [seats] role to its pool id (--distinct, --seat, --json)
  aiuse schema                print the machine-readable JSON contract (markdown) for AI agents
  aiuse -t / --timeout SEC    force subprocess timeout for all tools this run
                           (default {DEFAULT_SUBPROCESS_TIMEOUT:g}s; also [timeouts] in config.toml)
  aiuse -q / --quiet          no progress on stderr (JSON stdout stays clean either way)
  aiuse --brief               alias of the default usage table
  aiuse --full                long pretty report (per-provider, tips, detailed plan)
  aiuse --no-tui              classic plain-text report (skip Rich styling)
  aiuse --print-completion bash|zsh   shell completion script to stdout

matrix: ## POOL ACCT SCOPE PACE 5H WEEK MONTH OTHER. One legend line:
  u/l = percent used / percent left · + ahead / - behind · PACE = highest ·
  ~ = early · ↑$ PAYG counts up · ↓$ plan or prepaid counts down (omp plan
  grant, grok prepaid wallet, Fable cap). A row gated for AI (omp) shows
  `({OPERATOR_APPROVAL_NOTICE})` across 5H/WEEK; JSON
  requires_operator_approval / ai_notice.

exit codes (collect runs):
  0  success, no burn/conserve alerts
  1  hard failure (collectors failed and no accounts)
  2  success, but at least one burn/conserve alert

Normal collection reuses credentials from cswap / CodexBar / caut / OpenUsage / tokscale.
Only explicit ``aiuse credential`` commands can validate and save a credential through SecretSpec.
See docs/json-contract.md for machine-readable JSON field stability.
"""


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="aiuse",
        description=(
            "Aggregate live AI subscription and API usage from cswap, "
            "codexbar, caut, OpenUsage, and tokscale; flag allotments that will reset unused. "
            "Default output is a pretty human-readable report; pass --json "
            "for machine-readable JSON."
        ),
        epilog=_HELP_EPILOG,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    p.add_argument(
        "--config",
        "-c",
        help=("Path to TOML/YAML/JSON config (default: $XDG_CONFIG_HOME/aiuse/config.toml)"),
    )
    p.add_argument(
        "--show-config-path",
        action="store_true",
        help="Print canonical config.toml and retired services.yaml paths, then exit",
    )
    p.add_argument(
        "--generate-config",
        action="store_true",
        help=(
            "Create default config files under ~/.config/aiuse/ (or $XDG_CONFIG_HOME/aiuse/). "
            "Creates missing directories; refuses to overwrite existing files"
        ),
    )
    p.add_argument(
        "--doctor",
        action="store_true",
        help=argparse.SUPPRESS,
    )
    p.add_argument(
        "--status",
        action="store_true",
        help=argparse.SUPPRESS,
    )
    p.add_argument(
        "--suggest",
        action="store_true",
        help=argparse.SUPPRESS,
    )
    p.add_argument(
        "--schema",
        action="store_true",
        help=argparse.SUPPRESS,
    )
    p.add_argument(
        "--routing-context",
        help="JSON string with Hermes routing context (primary_model, primary_provider, fallback_model, fallback_provider)",
    )
    p.add_argument(
        "--serve",
        action="store_true",
        help=argparse.SUPPRESS,
    )
    p.add_argument(
        "--mcp",
        action="store_true",
        help=argparse.SUPPRESS,
    )
    p.add_argument(
        "--watch",
        action="store_true",
        help=argparse.SUPPRESS,
    )
    p.add_argument("--sample", action="store_true", help=argparse.SUPPRESS)
    p.add_argument("--attribute", action="store_true", help=argparse.SUPPRESS)
    p.add_argument(
        "--force",
        action="store_true",
        help="aiuse sample: collect now even if the current tier's interval has not elapsed",
    )
    p.add_argument(
        "--since",
        default="24h",
        metavar="WHEN",
        help="aiuse attribute: start of the range (24h / 90m / 7d ago, or an ISO date/datetime; default 24h)",
    )
    p.add_argument("--until", metavar="WHEN", help="aiuse attribute: end of the range (default now)")
    p.add_argument("--provider", metavar="ID", help="aiuse attribute: only this provider (e.g. clinepass)")
    p.add_argument(
        "--intervals",
        action="store_true",
        help="aiuse attribute: also list each sample interval in which a window moved",
    )
    p.add_argument(
        "-i",
        "--interval",
        default="600",
        metavar="SECONDS",
        help="aiuse watch refresh interval (seconds, or 90s / 10m / 1h; default 600)",
    )
    p.add_argument(
        "--once",
        action="store_true",
        help="aiuse watch: collect and print one frame, then exit",
    )
    p.add_argument(
        "--all-providers",
        action="store_true",
        help=(
            "aiuse watch: live board of EVERY provider — ignores [disabled_services], "
            "[hidden_pools], analysis.excluded_pools, hidden ceiling rows, and collector disable "
            "flags. Nothing is written to snapshots, ledger, or sampler state "
            "(screen only). OPERATOR-ONLY: AI agents and automation must NOT use "
            "this without explicit permission from the human operator; providers are disabled "
            "for reasons (rate limits, cost, opt-outs) that a sweep deliberately overrides. "
            "Add --once to print one frame and exit."
        ),
    )
    p.add_argument(
        "--port",
        type=int,
        default=28787,
        help="Port for aiuse serve (default 28787 — moved off 8787, which other loopback apps commonly hold; 127.0.0.1 only)",
    )
    p.add_argument(
        "--max-age",
        type=float,
        default=3600.0,
        metavar="SECONDS",
        help="Max age of cached snapshot for serve / mcp without a refresh (default 3600)",
    )
    p.add_argument(
        "--print-completion",
        choices=("bash", "zsh"),
        metavar="SHELL",
        help="Print shell completion script for bash or zsh and exit",
    )
    p.add_argument(
        "-t",
        "--timeout",
        type=float,
        metavar="SECONDS",
        help=(
            f"Default subprocess timeout in seconds for external tools "
            f"(default: {DEFAULT_SUBPROCESS_TIMEOUT:g}; also set in config.toml [timeouts])"
        ),
    )
    fmt = p.add_mutually_exclusive_group()
    fmt.add_argument(
        "--format",
        choices=("pretty", "json", "chat"),
        default="pretty",
        help="Output format (default: pretty human-readable report)",
    )
    fmt.add_argument(
        "--for-chat",
        action="store_const",
        dest="format",
        const="chat",
        help="Shorthand for --format chat (deterministic bulleted chat output)",
    )
    fmt.add_argument(
        "--json",
        action="store_true",
        help="Shorthand for --format json (full snapshot + alerts)",
    )
    p.add_argument(
        "--flatten",
        action="store_true",
        help="With --json, emit the cached snapshot shape instead of the live envelope",
    )
    p.add_argument(
        "--available",
        action="store_true",
        help=(
            "List only pools usable right now, grouped by vendor and pool family, sorted by headroom "
            "(reads the snapshot cache by default; --live forces a fresh collect)"
        ),
    )
    p.add_argument(
        "--live",
        action="store_true",
        help="With --available, force a live collect instead of reading the snapshot cache",
    )
    p.add_argument(
        "--usage-sources",
        action="store_true",
        help=(
            "List every usage source for each vendor: quota tools (no TUI required) and ACP "
            "context from existing acp-run logs. Does not collect and does not start a turn. "
            "Honours [usage_sources] pins."
        ),
    )
    p.add_argument(
        "--update-cache",
        action="store_true",
        help=(
            "Read Chrome now and refresh the cached Google Developer Program credits "
            "(parsed rows only, no cookies). Run it from a terminal with Full Disk Access, "
            "not inside a Paseo agent. Writes no snapshot; honours [disabled_services]."
        ),
    )
    p.add_argument(
        "--no-color",
        action="store_true",
        help="Disable ANSI colors in pretty output (classic string path)",
    )
    p.add_argument(
        "--no-tui",
        action="store_true",
        help="Force classic plain-text pretty report instead of Rich styling",
    )
    p.add_argument(
        "-q",
        "--quiet",
        action="store_true",
        help="Suppress progress messages on stderr (collecting…, snapshot saved, wrote path)",
    )
    p.add_argument(
        "--alerts-only",
        action="store_true",
        help="Only print use-or-lose recommendations (pretty text, unless --json)",
    )
    detail = p.add_mutually_exclusive_group()
    detail.add_argument(
        "--full",
        action="store_true",
        help=(
            "Pretty report: per-provider detail, cross-checks, tips, and detailed action plan (default is glance-first)"
        ),
    )
    detail.add_argument(
        "--brief",
        action="store_true",
        help="Alias of the default pretty report (kept for compatibility)",
    )
    p.add_argument(
        "--no-tokscale",
        action="store_true",
        help="Skip tokscale collector",
    )
    p.add_argument(
        "--no-cswap",
        action="store_true",
        help="Skip cswap collector",
    )
    p.add_argument(
        "--no-codexbar",
        action="store_true",
        help="Skip codexbar collector",
    )
    p.add_argument(
        "--no-caut",
        action="store_true",
        help="Skip caut collector",
    )
    p.add_argument(
        "--no-openusage-ai",
        "--no-openusage",
        action="store_true",
        help="Skip OpenUsage.ai collector (legacy --no-openusage alias)",
    )
    p.add_argument(
        "--no-openusage-sh",
        action="store_true",
        help="Skip OpenUsage.sh collector",
    )
    p.add_argument(
        "--no-muse",
        action="store_true",
        help="Skip Muse collector",
    )
    p.add_argument(
        "--no-qwencloud",
        action="store_true",
        help="Skip QwenCloud collector",
    )
    p.add_argument(
        "--no-bailian",
        action="store_true",
        help="Skip Alibaba Cloud (bailian-cli) collector",
    )
    p.add_argument(
        "--no-paseo",
        action="store_true",
        help="Skip Paseo daemon collector",
    )
    p.add_argument(
        "--providers",
        help=(
            "CodexBar providers: 'enabled' (default), 'all', or a comma-separated list queried one provider at a time"
        ),
    )
    p.add_argument(
        "--include",
        action="append",
        metavar="LIST",
        help=(
            "Add these providers for this run (comma-separated ids, display names or globs such as 'oc-*'; "
            "repeatable): a match that [disabled_services] disables is re-enabled, everything else stays as "
            "config.toml has it. Operator-only for AI agents. A run adjusted by this or --exclude "
            "is never saved as the latest snapshot"
        ),
    )
    p.add_argument(
        "--exclude",
        action="append",
        metavar="LIST",
        help=(
            "Remove these providers for this run from those config.toml would collect (same LIST syntax as "
            "--include; wins when a provider matches both)"
        ),
    )
    p.add_argument(
        "--show-included",
        nargs="?",
        const="",
        metavar="LIST",
        help=(
            "Print the providers this run would include (comma-separated), then exit. With LIST: the set "
            "if LIST were added by --include, after config.toml and --exclude"
        ),
    )
    p.add_argument(
        "--show-excluded",
        action="store_true",
        help="Print the providers this run would exclude (config.toml disables plus --exclude/--include), then exit",
    )
    p.add_argument(
        "--codexbar-live",
        action="store_true",
        help="Bypass CodexBar widget-snapshot cache and force live CLI queries",
    )
    p.add_argument(
        "--min-remaining",
        type=float,
        help="Override min remaining %% to flag (default 40)",
    )
    p.add_argument(
        "--max-days",
        type=float,
        help="Override max days-until-reset to flag (default 14)",
    )
    p.add_argument(
        "--save",
        metavar="PATH",
        help="Also write JSON snapshot to PATH (independent of stdout format)",
    )
    p.add_argument(
        "--traditional-summary",
        action="store_true",
        help="Use legacy flat summary format instead of the unified action plan",
    )
    p.add_argument(
        "--version",
        action="version",
        version=f"%(prog)s {__version__}" + (" (test build)" if is_test_build(__version__) else ""),
    )
    return p


def _normalize_argv(argv: list[str] | None) -> list[str] | None:
    """Allow bare subcommand synonyms (``doctor``, ``status``, ``prompt``, …)."""
    if argv is None:
        # Mutate a copy of sys.argv[1:] so argparse still sees full process argv
        # only through parse_args; we pass an explicit list instead.
        raw = sys.argv[1:]
    else:
        raw = list(argv)
    if not raw:
        return raw if argv is not None else raw
    head = raw[0]
    if head == "doctor":
        return ["--doctor", *raw[1:]]
    if head in ("status", "prompt"):
        return ["--status", *raw[1:]]
    if head == "suggest":
        return ["--suggest", *raw[1:]]
    if head == "serve":
        return ["--serve", *raw[1:]]
    if head == "mcp":
        return ["--mcp", *raw[1:]]
    if head == "schema":
        return ["--schema", *raw[1:]]
    if head == "watch":
        return ["--watch", *raw[1:]]
    if head == "sample":
        return ["--sample", *raw[1:]]
    if head == "attribute":
        return ["--attribute", *raw[1:]]
    if head == "usage-sources":
        return ["--usage-sources", *raw[1:]]
    return raw if argv is not None else raw


def main(argv: list[str] | None = None) -> int:
    # Real console-script entry. Tests pass argv and must not be replaced by
    # the Homebrew formula. Delegation no-ops while that install lacks caam.
    if argv is None:
        from aiuse.homebrew_formula import prefer_homebrew_formula

        prefer_homebrew_formula()
    # Collectors may leave stdin without echo if a child TTY-mutates and dies;
    # always restore attrs we observed at entry (see aiuse.tty / run_json).
    saved_tty = save_stdin_tty()
    interrupted = False
    try:
        return _main_inner(argv)
    except KeyboardInterrupt:
        interrupted = True
        return 130
    finally:
        restore_stdin_tty(saved_tty)
        if interrupted and argv is None:
            # Abandoned ThreadPoolExecutor workers (non-daemon) would otherwise
            # block in concurrent.futures.thread._python_exit at interpreter exit.
            sys.stdout.flush()
            sys.stderr.write("\n")
            sys.stderr.flush()
            if any(t is not threading.main_thread() and t.is_alive() for t in threading.enumerate()):
                os._exit(130)


def _main_inner(argv: list[str] | None = None) -> int:
    # ``aiuse trust …`` has its own subcommands; handle before argparse.
    raw = list(argv) if argv is not None else sys.argv[1:]
    if raw and raw[0] == "trust":
        return _run_trust(raw[1:], config_path=None)
    if raw and raw[0] == "credential":
        from aiuse.credentials import run_credential_command

        return run_credential_command(raw[1:])
    if raw and raw[0] == "sync-cookies":
        from aiuse.cookie_sync import run_sync_cookies_command

        return run_sync_cookies_command(raw[1:])
    if raw and raw[0] == "refresh-credits":
        from aiuse.anthropic_cost import run_refresh_credits

        return run_refresh_credits(raw[1:])
    if raw and raw[0] == "set-credits":
        from aiuse.credits_override import run_set_credits

        return run_set_credits(raw[1:])
    if raw and raw[0] == "note-exhausted":
        from aiuse.agent_notes import run_note_exhausted

        return run_note_exhausted(raw[1:])
    if raw and raw[0] == "gate":
        from aiuse.rate_gates import run_gate_command

        return run_gate_command(raw[1:])
    if raw and raw[0] == "pool-of":
        from aiuse.seat_pool import run_pool_of

        return run_pool_of(raw[1:])

    args = build_parser().parse_args(_normalize_argv(argv))
    if getattr(args, "schema", False):
        local_path = Path(__file__).resolve().parents[2] / "docs" / "json-contract.md"
        if local_path.is_file():
            print(local_path.read_text("utf-8"))
            return 0

        url = "https://raw.githubusercontent.com/frdminc/aiuse/main/docs/json-contract.md"
        try:
            import requests

            response = requests.get(url, timeout=5.0)
            response.raise_for_status()
            print(response.text)
            return 0
        except Exception as e:
            print(
                f"Error: Could not load local docs/json-contract.md and failed to fetch from GitHub: {e}",
                file=sys.stderr,
            )
            return 1

    if args.show_config_path:
        print(f"config: {default_config_path()}")
        print(f"legacy services: {legacy_services_config_path()}")
        return 0
    if args.generate_config:
        return _run_generate_config()
    if args.print_completion:
        return _print_completion(args.print_completion)
    if args.doctor:
        return _run_doctor(config_path=args.config, timeout_override=args.timeout)
    if (args.include or args.exclude or args.providers) and (
        getattr(args, "serve", False) or getattr(args, "mcp", False) or getattr(args, "sample", False)
    ):
        print(
            "error: --include/--exclude/--providers do not apply to serve, mcp, or sample (they would record partial data)",
            file=sys.stderr,
        )
        return 2
    if getattr(args, "serve", False):
        from aiuse.serve import run_serve

        return run_serve(
            port=int(args.port),
            config_path=args.config,
            max_age_seconds=float(args.max_age),
        )
    if getattr(args, "mcp", False):
        from aiuse.mcp_server import run_mcp_stdio

        return run_mcp_stdio(
            config_path=args.config,
            max_age_seconds=float(args.max_age),
            timeout_override=args.timeout,
        )
    if args.show_included is not None or args.show_excluded:
        return _run_show_selection(args)
    if getattr(args, "available", False):
        return _run_available(args)
    if getattr(args, "usage_sources", False):
        return _run_usage_sources(args)
    if getattr(args, "update_cache", False):
        return _run_update_cache(args)
    config = _load_cli_config(args)

    if getattr(args, "watch", False):
        return _run_watch(args, config)
    if getattr(args, "sample", False):
        from aiuse.sampler import run_sample

        return run_sample(config, force=bool(args.force), quiet=bool(args.quiet))
    if getattr(args, "attribute", False):
        return _run_attribute(args, config)

    as_json = bool(args.json) or args.format == "json"
    as_chat = args.format == "chat"
    status_mode = bool(getattr(args, "status", False))
    suggest_mode = bool(getattr(args, "suggest", False))
    quiet = bool(args.quiet) or status_mode or suggest_mode or as_chat

    def _progress(msg: str) -> None:
        if not quiet:
            print(msg, file=sys.stderr)

    # Progress stays on stderr so --json stdout is clean for piping
    _progress("Collecting usage from local tools…")

    # Fail early if configured dependencies are completely missing from PATH
    missing = check_dependencies(config)
    if missing:
        print(f"Error: Required collector tools are missing from PATH: {', '.join(missing)}", file=sys.stderr)
        print(
            "Please install them (e.g. via packaging/install-deps.sh) or disable them in config.toml.", file=sys.stderr
        )
        return 1

    analysis_value = config.get("analysis")
    analysis_cfg = analysis_value if isinstance(analysis_value, dict) else {}
    ledger_sample = None
    if should_persist_snapshots(analysis_cfg):
        # A token-ledger reading taken beside the snapshot (see aiuse.ledger).
        from aiuse.sampler import collect_with_ledger

        snapshot, ledger_sample, _ledger_error = collect_with_ledger(config, run_collectors)
    else:
        snapshot = run_collectors(config)
    alerts = analyze_use_or_lose(snapshot, config)
    alerts.extend(maybe_local_runtime_alerts(snapshot, config=config))

    if should_persist_snapshots(analysis_cfg):
        try:
            if ledger_sample is not None:
                from aiuse.ledger import save_ledger

                save_ledger(
                    ledger_sample,
                    collected_at=snapshot.collected_at,
                    retention_days=int(analysis_cfg.get("snapshot_retention_days") or 90),
                )
            partial = _partial_providers(config, requested_providers(config) if args.providers else None)
            snapshot_path = save_snapshot(
                snapshot,
                alerts,
                retention_days=int(analysis_cfg.get("snapshot_retention_days") or 90),
                partial_providers=partial,
                config=config,
            )
            _progress(f"Saved snapshot to {snapshot_path}")
        except OSError as exc:
            # Errors still surface even in quiet mode
            print(f"Warning: could not save snapshot: {exc}", file=sys.stderr)

    from aiuse.agent_notes import load_active_notes
    from aiuse.analysis.selfdescribe import SCHEMA_VERSION, enrich_snapshot
    from aiuse.client_limits import load_client_limits
    from aiuse.credits_override import apply_credit_overrides_to_snapshot, load_overrides

    credit_overrides = load_overrides(config)
    snap_dict = enrich_snapshot(
        snapshot.to_dict(),
        notes=load_active_notes(config=config),
        client_limits=load_client_limits(config),
        check_frozen=True,
        credit_overrides=credit_overrides,
        config=config,
    )
    if apply_credit_overrides_to_snapshot(snapshot, config, overrides=credit_overrides):
        alerts = analyze_use_or_lose(snapshot, config)
        alerts.extend(maybe_local_runtime_alerts(snapshot, config=config))
    from aiuse.analysis.selfdescribe import apply_shared_rate_gate_to_snapshot

    apply_shared_rate_gate_to_snapshot(snapshot)
    suggestion_alert = pick_suggestion(alerts, config)
    suggestion = suggestion_to_dict(suggestion_alert)
    insights = history_insights(snapshot, analysis_cfg=analysis_cfg)
    payload = {
        "schema_version": SCHEMA_VERSION,
        # The build that collected this data (here: this process, which just collected it).
        "aiuse_version": snap_dict.get("aiuse_version"),
        "contract_url": "https://github.com/frdminc/aiuse/blob/main/docs/json-contract.md",
        "contract_command": "aiuse schema",
        "snapshot": snap_dict,
        "alerts": [a.to_dict() for a in alerts],
        "suggestion": suggestion,
        "history": insights,
        "age_seconds": 0.0,
        "fresh": True,
        "summary_lines": snap_dict["summary_lines"],
        "semantics": snap_dict["semantics"],
    }
    if "agent_notes" in snap_dict:
        payload["agent_notes"] = snap_dict["agent_notes"]
    cross_check_warnings = [check.to_dict() for check in snapshot.cross_checks if check.status == "warning"]

    if args.save:
        path = Path(args.save).expanduser()
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(
            json.dumps(payload, indent=2, default=str) + "\n",
            encoding="utf-8",
        )
        _progress(f"Wrote {path}")

    exit_code = collect_exit_code(snapshot, alerts)

    if status_mode:
        print(render_status_line(snapshot, alerts, config=config))
        return exit_code

    if suggest_mode and not as_json:
        print(format_suggestion_line(suggestion_alert))
        return exit_code

    if as_json:
        if args.alerts_only:
            print(
                json.dumps(
                    {
                        "schema_version": SCHEMA_VERSION,
                        "aiuse_version": payload["aiuse_version"],
                        "contract_url": "https://github.com/frdminc/aiuse/blob/main/docs/json-contract.md",
                        "contract_command": "aiuse schema",
                        "alerts": payload["alerts"],
                        "cross_check_warnings": cross_check_warnings,
                        "suggestion": suggestion,
                    },
                    indent=2,
                    default=str,
                )
            )
        else:
            json_payload = payload
            if args.flatten:
                json_payload = {
                    "aiuse_version": payload["aiuse_version"],
                    "collected_at": snapshot.collected_at.isoformat(),
                    "accounts": snap_dict["accounts"],
                    "alerts": payload["alerts"],
                }
            print(json.dumps(json_payload, indent=2, default=str))
        if exit_code == EXIT_FAILURE:
            return EXIT_FAILURE
        return 0

    # Pretty human-readable (default)
    color = False if args.no_color else None
    if args.alerts_only:
        for warning in cross_check_warnings:
            account = f" · account={warning['account']}" if warning["account"] else ""
            sources = " versus ".join(warning["sources"])
            print(
                f"[cross-check] {provider_display_name(str(warning['provider']))}"
                f"{account} · "
                f"{sources}: {warning['message']}"
            )
        for a in alerts:
            print(f"[{a.urgency.value}] {a.message}")
        if not alerts and not cross_check_warnings:
            print("No use-or-lose alerts or cross-check notes.")
        return exit_code

    if as_chat:
        from aiuse.chat_format import render_chat_report

        routing_context = None
        if getattr(args, "routing_context", None):
            try:
                r_dict = json.loads(args.routing_context)
                from aiuse.models import RoutingContext

                routing_context = RoutingContext(
                    primary_model=r_dict["primary_model"],
                    primary_provider=r_dict["primary_provider"],
                    fallback_model=r_dict.get("fallback_model"),
                    fallback_provider=r_dict.get("fallback_provider"),
                )
            except Exception as e:
                print(f"Warning: could not parse --routing-context: {e}", file=sys.stderr)

        print(render_chat_report(snapshot, alerts, routing_context=routing_context, config=config))
        return exit_code

    from aiuse.tui import run_inline_report, should_use_tui

    if should_use_tui(
        as_json=False,
        alerts_only=False,
        no_tui=bool(args.no_tui),
    ):
        try:
            run_inline_report(
                snapshot,
                alerts,
                config=config,
                full=bool(args.full),
                brief=bool(args.brief),
                traditional_summary=args.traditional_summary,
                quiet=bool(args.quiet),
                color=color,
            )
            return exit_code
        except Exception as exc:  # noqa: BLE001 — fall back to classic text
            if not args.quiet:
                print(f"Warning: styled display failed ({exc}); using plain text.", file=sys.stderr)

    if not args.full and not args.quiet:
        print(
            render_stderr_meta(snapshot, alerts, color=color),
            file=sys.stderr,
        )
    print(
        render_report(
            snapshot,
            alerts,
            config=config,
            color=color,
            traditional_summary=args.traditional_summary,
            full=bool(args.full),
            brief=bool(args.brief),
            # The stderr meta above already led with the AI line; -q keeps it
            # under the table instead.
            ai_note=bool(args.quiet),
        )
    )
    return exit_code


def collect_exit_code(snapshot: Snapshot, alerts: list[UseOrLoseAlert]) -> int:
    """Exit code for a completed collect + analyze run.

    * **0** — data collected (or empty without errors); no actionable alerts
    * **1** — hard failure: collectors reported errors and produced no accounts
    * **2** — success with at least one burn/conserve alert (not INFO/NONE)

    Cross-check disagreements alone do **not** change the exit code.
    """
    if snapshot.collector_errors and not snapshot.accounts:
        return EXIT_FAILURE
    if any(a.urgency not in (Urgency.INFO, Urgency.NONE) for a in alerts):
        return EXIT_ALERTS
    return EXIT_OK


def _run_generate_config() -> int:
    """Write default configs; never overwrite. Exit 1 if any path was skipped or errored."""
    result = generate_user_config()
    for path in result["created"]:
        print(f"created: {path}")
    for path in result["skipped"]:
        print(f"exists (not overwritten): {path}", file=sys.stderr)
    for msg in result["errors"]:
        print(f"error: {msg}", file=sys.stderr)

    if result["created"] and not result["skipped"] and not result["errors"]:
        print(
            f"Config directory ready: {default_config_path().parent}",
            file=sys.stderr,
        )
        return 0
    if result["created"] and result["skipped"] and not result["errors"]:
        print(
            "Some files already existed and were left unchanged. Remove or rename them if you want fresh defaults.",
            file=sys.stderr,
        )
        return 1
    if result["skipped"] and not result["created"] and not result["errors"]:
        print(
            "All default config files already exist; nothing written.",
            file=sys.stderr,
        )
        return 1
    if result["errors"]:
        return 1
    # No files defined edge case
    return 0


def _collector_enabled(config: dict[str, Any], name: str) -> bool:
    """Whether a collector is enabled (default True if omitted)."""
    collectors = config.get("collectors")
    if not isinstance(collectors, dict):
        return True
    entry = collectors.get(name)
    if entry is None:
        return True
    if isinstance(entry, bool):
        return entry
    if isinstance(entry, dict):
        return bool(entry.get("enabled", True))
    return True


def _path_status(path: Path) -> str:
    if path.is_file():
        return "present"
    if path.exists():
        return "exists but is not a regular file"
    return "missing (built-in defaults apply)"


def _http_probe_ok(url: str, *, timeout: float = 2.0) -> bool:
    """True when GET url returns 2xx (doctor / health_path preflight)."""
    try:
        import urllib.parse
        import urllib.request

        parsed = urllib.parse.urlsplit(url)
        if parsed.scheme not in ("http", "https") or not parsed.hostname:
            return False
        req = urllib.request.Request(url, headers={"Accept": "application/json, */*"})
        # The scheme and host are validated immediately above.
        with urllib.request.urlopen(req, timeout=timeout) as resp:  # nosec B310  # nosemgrep
            return 200 <= getattr(resp, "status", 200) < 300
    except Exception:  # noqa: BLE001 — doctor probe only
        return False


def _openusage_http_ok(
    *,
    timeout: float = 2.0,
    config: dict[str, Any] | None = None,
) -> bool:
    """True when OpenUsage health probe (or default /v1/limits) answers."""
    url = collector_health_url(config, "openusage_ai") or "http://127.0.0.1:6736/v1/limits"
    return _http_probe_ok(url, timeout=timeout)


def probe_tool_version(
    cmd: str,
    version_argv: list[str],
    *,
    timeout: float = _PROBE_TIMEOUT_S,
    run_fn: Callable[..., Any] | None = None,
) -> tuple[bool, str]:
    """Run a light non-usage version probe. Returns (ok, summary)."""
    run = run_fn or subprocess.run
    try:
        proc = run(
            [cmd, *version_argv],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
    except FileNotFoundError:
        return False, "not found"
    except subprocess.TimeoutExpired:
        return False, f"timed out after {timeout:g}s"
    except OSError as exc:
        return False, str(exc)

    text = ((proc.stdout or "") + "\n" + (proc.stderr or "")).strip()
    first = text.splitlines()[0].strip() if text else ""
    if proc.returncode != 0 and not first:
        return False, f"exit {proc.returncode}"
    if not first:
        first = f"exit {proc.returncode}"
    # Truncate noisy banners
    if len(first) > 80:
        first = first[:77] + "..."
    ok = proc.returncode == 0 or bool(text)
    return ok, first


def check_dependencies(config: dict[str, Any]) -> list[str]:
    """Return missing CLI commands for enabled, supported collectors."""
    from aiuse.collectors.base import which

    missing = []
    for key, cmd, _ in _EXTERNAL_TOOLS:
        # Deprecated sources are collected when installed. Their absence
        # should leave the supported sources free to return their readings.
        if key in DEPRECATED_COLLECTORS:
            continue
        if _collector_enabled(config, key):
            if not which(cmd):
                missing.append(cmd)
    return missing


def diagnose(
    config: dict[str, Any],
    *,
    which_fn=None,
    probe: bool = True,
    run_fn: Callable[..., Any] | None = None,
) -> tuple[int, list[str]]:
    """Build doctor report lines and exit code (0 ok, 1 problems).

    Pure enough for tests: pass ``which_fn`` / ``run_fn`` to stub PATH and probes.
    Does not collect usage. Version probe is optional and non-auth.
    """
    lookup = which_fn if which_fn is not None else which
    from aiuse.homebrew_formula import formula_status_line

    lines: list[str] = [f"aiuse doctor  (v{__version__})", formula_status_line(), ""]
    problems = 0

    config_path = default_config_path()
    legacy_path = legacy_services_config_path()
    lines.append("Config files")
    lines.append(f"  directory: {default_config_dir()}")
    lines.append(f"  config.toml:      {_path_status(config_path)} — {config_path}")
    lines.append(f"  services.yaml:    {_path_status(legacy_path)} — {legacy_path} (legacy; remove after migration)")
    lines.append("")

    issues = validate_config(config)
    lines.append("Config validation")
    if not issues:
        lines.append("  ok — no unknown keys or invalid timeouts")
    else:
        for issue in issues:
            lines.append(f"  {issue}")
            if issue.startswith("error:"):
                problems += 1
    lines.append("")

    lines.append("Timeouts (seconds)")
    timeouts_value = config.get("timeouts")
    timeouts = timeouts_value if isinstance(timeouts_value, dict) else {}
    force = timeouts.get("force")
    lines.append(f"  default: {timeout_for(config, 'default'):g}")
    lines.append(f"  force:   {force if force is not None else '(none)'}")
    for tool_key, _cmd, _va in _EXTERNAL_TOOLS:
        lines.append(f"  {tool_key}: {timeout_for(config, tool_key):g}")
    lines.append("")

    lines.append("External tools (PATH + light version probe; no usage/auth)")
    for collector_key, cmd, version_argv in _EXTERNAL_TOOLS:
        enabled = _collector_enabled(config, collector_key)
        path = lookup(cmd)
        if collector_key == "openusage_ai" and probe:
            # Two products ship an ``openusage`` binary; only OpenUsage.app's
            # prints JSON. Report the one the collector will actually run and
            # warn about any same-named binary it had to skip.
            from aiuse.collectors.openusage import resolve_app_cli

            path, foreign = resolve_app_cli(which_fn=lookup)
            if foreign:
                used = f"using {path}" if path else "no OpenUsage.app CLI found, loopback HTTP only"
                lines.append(
                    f"  warning  {', '.join(foreign)} is not OpenUsage.app's CLI "
                    f"(openusage.sh's terminal dashboard?) — {used}"
                )
        if path:
            status = "ok"
            detail = path
            # openusage CLI --help can be heavy; skip version probe for it.
            if probe and collector_key != "openusage_ai":
                ok, summary = probe_tool_version(cmd, version_argv, timeout=_PROBE_TIMEOUT_S, run_fn=run_fn)
                if ok:
                    detail = f"{path} · {summary}"
                else:
                    detail = f"{path} · probe failed: {summary}"
                    # Probe failure is a warning, not a hard PATH problem
            # Optional health_path / probe_url when CLI is present too.
            health = collector_health_url(config, collector_key)
            if health and probe:
                if _http_probe_ok(health, timeout=_PROBE_TIMEOUT_S):
                    detail = f"{detail} · health ok ({health})"
                else:
                    detail = f"{detail} · health failed ({health})"
        else:
            status = "MISSING"
            detail = "not found on PATH"
            # OpenUsage can serve loopback HTTP without a PATH CLI.
            if collector_key == "openusage_ai" and enabled:
                health = collector_health_url(config, "openusage_ai") or "http://127.0.0.1:6736/v1/limits"
                if _openusage_http_ok(config=config):
                    status = "ok"
                    detail = f"CLI missing; HTTP probe ok ({health})"
                else:
                    detail = (
                        f"CLI not on PATH and HTTP probe failed ({health}) "
                        "(install OpenUsage.app + Settings→Command Line, or leave app running)"
                    )
            if enabled and collector_key in DEPRECATED_COLLECTORS and status == "MISSING":
                detail += " (optional collector)"
            elif enabled and status == "MISSING":
                problems += 1
        flag = "enabled" if enabled else "disabled in config"
        lines.append(f"  {collector_key:<14} {status:<8} {detail}  [{flag}]")
    lines.append("")

    # macOS codesign: warn when enabled caut is adhoc (Keychain Always Allow).
    # Soft warning only — does not increment problems / exit 1.
    if sys.platform == "darwin":
        try:
            from aiuse.macos_trust import doctor_caut_codesign_lines

            trust_lines = doctor_caut_codesign_lines(
                config,
                which_fn=lookup,
                run_fn=run_fn,
                collector_enabled=_collector_enabled(config, "caut"),
            )
            if trust_lines:
                lines.append("")
                lines.extend(trust_lines)
        except Exception:  # noqa: BLE001 — doctor must not crash on trust helpers
            lines.append("")
            lines.append("macOS codesign (caut)")
            lines.append("  note     could not inspect codesign status")

    if problems:
        lines.append(f"Problems: {problems} issue(s) (missing tools and/or config errors).")
        lines.append("Install/authenticate tools, fix timeouts, or disable collectors in config.toml.")
        exit_code = 1
    else:
        lines.append("No hard problems detected for enabled collectors.")
        exit_code = 0

    lines.append("")
    lines.append("Hints")
    lines.append("  aiuse --generate-config   # create ~/.config/aiuse defaults (no overwrite)")
    lines.append("  aiuse --show-config-path  # print config file paths")
    lines.append("  aiuse trust setup         # macOS: stable codesign for caut / Keychain Always Allow")
    lines.append("  aiuse --full              # long report (per-provider + detailed plan)")
    lines.append("  aiuse --brief             # same as default glance-first report")
    lines.append("  aiuse watch               # full-screen board (q/esc quit · u now · a all; screen-only sweep)")
    lines.append("  aiuse watch --all-providers  # OPERATOR-ONLY live board: every provider, screen only")
    lines.append("  aiuse --no-tui            # classic plain-text pretty report")
    lines.append("  aiuse -t 45               # force all tool timeouts for one run")
    lines.append("  aiuse --help              # full flag list + setup epilog")
    lines.append("  docs/json-contract.md  # stable JSON fields for scripts")
    return exit_code, lines


def _run_watch(args: argparse.Namespace, config: dict[str, Any]) -> int:
    """Dispatch ``aiuse watch`` after argparse + config load."""
    from aiuse.watch import WatchError, parse_interval, run_watch

    as_json = bool(args.json) or args.format == "json"
    as_chat = args.format == "chat"
    if as_json or as_chat or args.alerts_only or args.flatten:
        print(
            "aiuse watch cannot be combined with --json / --for-chat / --alerts-only / --flatten",
            file=sys.stderr,
        )
        return EXIT_ALERTS
    if args.no_tui:
        print("aiuse watch requires the styled board; --no-tui is incompatible", file=sys.stderr)
        return EXIT_ALERTS
    try:
        interval = parse_interval(args.interval)
    except WatchError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return EXIT_ALERTS
    one_shot = bool(args.once)
    if interval < 30 and not one_shot:
        print(
            f"warning: watch interval {interval:g}s is below 30s; collectors may not keep up",
            file=sys.stderr,
        )
    if args.all_providers:
        print(
            "warning: --all-providers polls every provider including operator-disabled ones; "
            "output is screen-only and nothing is recorded. Operator-only: AI agents must not "
            "run this without explicit permission.",
            file=sys.stderr,
        )
    missing = check_dependencies(config)
    if missing:
        print(f"Error: Required collector tools are missing from PATH: {', '.join(missing)}", file=sys.stderr)
        return EXIT_FAILURE

    def _reload_watch_config() -> dict[str, Any]:
        fresh = load_config(args.config)
        _apply_cli_overrides(fresh, args)
        return fresh

    return run_watch(
        config,
        interval=interval,
        once=bool(args.once),
        all_providers=bool(args.all_providers),
        quiet=bool(args.quiet),
        no_color=bool(args.no_color),
        config_loader=_reload_watch_config,
    )


def _run_usage_sources(args: argparse.Namespace) -> int:
    """`aiuse --usage-sources` — which sources can report each vendor, without collecting."""
    from aiuse.usage_sources import render_usage_sources, usage_source_report

    config = load_config(args.config)
    report = usage_source_report(config)
    if bool(args.json) or args.format == "json":
        print(json.dumps(report, indent=2, default=str))
        return 0
    print(render_usage_sources(report), end="")
    return 0


def _run_update_cache(args: argparse.Namespace) -> int:
    """`aiuse --update-cache` — refresh the cache-backed collectors from a terminal that can read Chrome."""
    from aiuse.collectors.google_developer import cache_path, update_cache
    from aiuse.collectors.runner import _enabled

    config = load_config(args.config)
    collectors_cfg = config.get("collectors") or {}
    if "googledeveloper" in canonical_disabled_services(config) or not _enabled(collectors_cfg, "google_developer"):
        print(
            "error: the Google Developer Program collector is disabled "
            "([disabled_services] or [collectors.google_developer]); nothing to update",
            file=sys.stderr,
        )
        return 1
    notes: list[str] = []
    accounts, error = update_cache(timeout=timeout_for(config, "google_developer"), notes=notes)
    if notes:
        # Profile and account outcomes (never cookie values), so an empty read
        # shows which profile or account was missed and why.
        print("Chrome profiles read:", file=sys.stderr)
        for line in notes:
            print(f"  {line}", file=sys.stderr)
    if error is not None:
        print(f"error: could not refresh the Google Developer Program cache: {error}", file=sys.stderr)
        print(
            "Run `aiuse --update-cache` from Terminal or iTerm with Full Disk Access, "
            "not inside a Paseo agent or other daemon-run process.",
            file=sys.stderr,
        )
        return 1
    if not accounts:
        print(
            "error: Chrome was readable but no Google Developer Program credit was found; cache not changed",
            file=sys.stderr,
        )
        return 1
    print(f"Google Developer Program credits cached ({len(accounts)} account(s)) in {cache_path()}:")
    for item in accounts:
        expiry = item.expires_at.date().isoformat() if item.expires_at else "no expiry"
        print(f"  {item.account}: expires {expiry}")
    return 0


def _run_attribute(args: argparse.Namespace, config: dict[str, Any]) -> int:
    """`aiuse attribute` — quota burned beside the tokens each client spent."""
    from aiuse.attribute import AttributeArgError, build_report, parse_when
    from aiuse.attribute import render_report as render_attribution
    from aiuse.models import utcnow

    now = utcnow()
    try:
        since = parse_when(args.since, now)
        until = parse_when(args.until, now) if args.until else now
        report = build_report(config, since, until, provider=args.provider)
    except AttributeArgError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 2
    if bool(args.json) or args.format == "json":
        print(json.dumps(report, indent=2, default=str))
    else:
        print(render_attribution(report, intervals=bool(args.intervals)))
    return 0


def _run_available(args: argparse.Namespace) -> int:
    """`aiuse --available [--json] [--live]` — the routing shortlist for orchestrators.

    Reads the snapshot cache by default (~/.cache/aiuse/snapshots/latest.json,
    kept fresh by `aiuse watch` and the hourly LaunchAgent); `--live` forces a
    collect (27-60 s). Exit 0 with at least one usable pool, 3 when none.
    """
    from aiuse.agent_notes import load_active_notes
    from aiuse.analysis.history import snapshot_dir
    from aiuse.analysis.selfdescribe import (
        FRESH_THRESHOLD_SECONDS_DEFAULT,
        SCHEMA_VERSION,
        SEMANTICS,
        apply_exclusions,
        available_pools,
        enrich_snapshot,
        envelope_freshness,
        model_cap_line,
        sibling_pool_line,
        summary_line,
        unavailable_pools,
    )
    from aiuse.models import canonical_provider, parse_dt, utcnow
    from aiuse.timefmt import format_as_of

    config = _load_cli_config(args)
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

    notes = load_active_notes(config=config)
    source = "cache"
    snap_dict: dict[str, Any] | None = None
    latest = snapshot_dir() / "latest.json"
    # The cache was collected without a provider [disabled_services] disables, so an
    # --include that re-enables one cannot be answered from it.
    if not args.live and not reenabled_providers(config) and latest.is_file():
        try:
            snap_dict = json.loads(latest.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, OSError):
            snap_dict = None
    if snap_dict is None:
        missing = check_dependencies(config)
        if missing:
            print(
                f"Error: Required collector tools are missing from PATH: {', '.join(missing)}",
                file=sys.stderr,
            )
            return EXIT_FAILURE
        if not args.quiet:
            print("Collecting usage from local tools…", file=sys.stderr)
        snapshot = run_collectors(config)
        if filtered:
            snapshot.accounts = [a for a in snapshot.accounts if _wanted(a.provider)]
        if should_persist_snapshots(analysis_cfg):
            try:
                partial = _partial_providers(config, requested)
                save_snapshot(
                    snapshot,
                    [],
                    retention_days=int(analysis_cfg.get("snapshot_retention_days") or 90),
                    partial_providers=partial,
                    config=config,
                )
            except OSError:
                pass
        snap_dict = snapshot.to_dict()
        source = "live"

    from aiuse.analysis.selfdescribe import apply_hidden_pools_dict, filter_ceiling_pools
    from aiuse.client_limits import load_client_limits

    recorded_version = snap_dict.get("aiuse_version")
    collected_by = recorded_version if isinstance(recorded_version, str) and recorded_version else None
    # latest.json is a full sample; during a burst the sampler reads the
    # burning providers every few minutes into partial samples that never
    # replace it. Route on those newer readings, as an open watch board does
    # (2026-12-19: an 11-minute-old 47% reading routed opencode-go/dclark
    # minutes before its 5-hour window ran out).
    burst_overlay: list[str] = []
    if source == "cache":
        from aiuse.watch import overlay_burst_samples_dict

        burst_overlay = overlay_burst_samples_dict(snap_dict)

    # A shared cache can contain every provider, even for a restricted request.
    # Filter before enrichment so unrelated subscription capacity cannot enter
    # this routing view (Pi API spend is never Codex subscription allowance).
    if filtered:
        snap_dict["accounts"] = [
            a for a in snap_dict.get("accounts", []) if isinstance(a, dict) and _wanted(str(a.get("provider") or ""))
        ]
    apply_hidden_pools_dict(snap_dict, config)
    from aiuse.credits_override import load_overrides

    enrich_snapshot(
        snap_dict,
        notes=notes,
        client_limits=load_client_limits(config),
        threshold_seconds=threshold,
        check_frozen=True,
        credit_overrides=load_overrides(config),
        config=config,
    )
    # [disabled_services] is the stronger, overall disable: rows are normally
    # filtered at collection, but a cache written by an older build (or with
    # the entry added after the snapshot) can still carry the pools — so the
    # view applies it on top of the routing-only excluded_pools rules.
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
    hidden_pools = snap_dict.get("hidden_pools") or {}
    # Top-level fresh is honest per pool: it is true only when the snapshot
    # itself is within the global limit AND every reported usable entry is
    # within its own pool's limit (fast-draining pools ship shorter defaults).
    fresh = envelope_freshness(snap_dict.get("collected_at"), pools, threshold_seconds=threshold)

    if args.json or args.format == "json":
        print(
            json.dumps(
                {
                    "schema_version": SCHEMA_VERSION,
                    # The build that COLLECTED the readings (a cache file keeps its
                    # collector's version); null when the cache was written by 5.1.3 or earlier.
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
                    "collector_errors": snap_dict.get("collector_errors") or [],
                    "hidden_pools": hidden_pools,
                    "disabled_services": snap_dict.get("disabled_services") or {},
                    "agent_notes": snap_dict.get("agent_notes", []),
                    "semantics": dict(SEMANTICS),
                },
                indent=2,
                default=str,
            )
        )
        return EXIT_OK if pools else EXIT_NO_POOLS

    printed_siblings: set[tuple[Any, Any, Any]] = set()
    for pool in pools:
        line = summary_line(pool)
        if pool.get("models_hint"):
            line += f"  [{pool['models_hint']}]"
        print(line)
        for cap in pool.get("model_sublimits") or []:
            if cap.get("usable_now") is False:
                print(f"  {model_cap_line(str(pool['provider']), cap)}")
        for sibling in pool.get("sibling_pools") or []:
            # One line per unusable sibling per account (not under every entry),
            # and the on-demand cap only when it is actually spent.
            seen_key = (pool.get("provider"), pool.get("account"), sibling.get("pool_family"))
            if sibling.get("usable_now") is False and seen_key not in printed_siblings:
                if sibling.get("pool_family") == "on_demand" and sibling.get("state") != "exhausted":
                    continue
                printed_siblings.add(seen_key)
                print(f"  {sibling_pool_line(str(pool['provider']), sibling)}")
        if pool.get("burn_before_reset"):
            print(f"  burn before reset: {pool['burn_before_reset']['suggestion']}")
    for entry in excluded:
        family = f" {entry['pool_family']}" if entry.get("pool_family") else ""
        print(f"excluded by operator: {entry['provider']}{family} ({entry['reason']})", file=sys.stderr)
    for key, reason in sorted(hidden_pools.items()):
        print(f"hidden by operator: {key} ({reason})", file=sys.stderr)
    if not pools:
        print(
            "no usable pools right now — everything measured is exhausted or unknown",
            file=sys.stderr,
        )
    age_note = "age unknown"
    if fresh["age_seconds"] is not None:
        taken = parse_dt(snap_dict.get("collected_at") if isinstance(snap_dict.get("collected_at"), str) else None)
        if fresh["fresh"]:
            age_note = f"age {fresh['age_seconds']:.0f}s, fresh"
        elif fresh["stale_pools"]:
            names = ", ".join(
                f"{entry['provider']}/{entry['pool_family'] or 'default'}" for entry in fresh["stale_pools"]
            )
            age_note = f"age {fresh['age_seconds']:.0f}s, stale pools: {names} (--live re-collects)"
        elif taken is not None:
            age_note = format_as_of(taken)
        else:
            age_note = f"age {fresh['age_seconds']:.0f}s"
    print(
        f"(source: {source} · {age_note} · collected by aiuse {collected_by or '?'} · --live forces a collect)",
        file=sys.stderr,
    )
    return EXIT_OK if pools else EXIT_NO_POOLS


def _run_trust(trust_argv: list[str], *, config_path: str | None) -> int:
    """Dispatch ``aiuse trust`` subcommands (macOS collector codesign helpers)."""
    from aiuse.macos_trust import run_trust_command

    try:
        config = load_config(config_path)
    except SystemExit:
        config = {}
    return run_trust_command(trust_argv, config=config)


def _print_completion(shell: str) -> int:
    path = _COMPLETIONS_DIR / f"aiuse.{shell}"
    if not path.is_file():
        print(f"error: completion file not found: {path}", file=sys.stderr)
        return 1
    text = path.read_text(encoding="utf-8")
    sys.stdout.write(text if text.endswith("\n") else text + "\n")
    return 0


def _run_doctor(*, config_path: str | None, timeout_override: float | None) -> int:
    """Print environment diagnosis; do not collect usage."""
    config = load_config(config_path)
    if timeout_override is not None:
        if timeout_override <= 0:
            print("--timeout / -t must be a positive number of seconds", file=sys.stderr)
            return 2
        timeouts = config.setdefault("timeouts", {})
        timeouts["force"] = float(timeout_override)
        timeouts["default"] = float(timeout_override)
    code, lines = diagnose(config)
    print("\n".join(lines))
    return code


def _partial_providers(config: dict[str, Any], requested: frozenset[str] | None) -> list[str] | None:
    """The providers a run was narrowed to, or ``None`` for a full collection.

    A narrowed run (``--providers``, ``--include``, ``--exclude``) is filed as a
    partial sample, so it never becomes ``latest.json``.
    """
    if not selection_active(config):
        return sorted(requested) if requested is not None else None
    chosen = set(split_known(config)[0])
    if requested is not None:
        chosen &= requested
    return sorted(chosen)


def _run_show_selection(args: argparse.Namespace) -> int:
    """`aiuse --show-included [LIST] / --show-excluded`: print the provider selection and exit.

    Collects nothing. The sets cover every known provider id after
    ``[disabled_services]``, ``--include`` and ``--exclude``. A ``LIST`` on
    ``--show-included`` previews that list as the ``--include`` (replacing any
    given): the set with it added, still honouring ``--exclude`` and the config.
    """
    config = _load_cli_config(args)
    shown: list[tuple[str, list[str]]] = []
    if args.show_included is not None:
        view = config
        preview = split_patterns([args.show_included])
        if preview:
            for pattern in unmatched_patterns(config, preview):
                print(f"warning: --show-included {pattern!r} matches no known provider", file=sys.stderr)
            view = with_include(config, preview)
        shown.append(("included", split_known(view)[0]))
    if args.show_excluded:
        shown.append(("excluded", split_known(config)[1]))
    for label, names in shown:
        print((f"{label}: " if len(shown) > 1 else "") + ",".join(names))
    return EXIT_OK


def _load_cli_config(args: argparse.Namespace) -> dict[str, Any]:
    config = load_config(args.config)
    errors = routing_policy_errors(config)
    if errors:
        raise SystemExit("\n".join(errors))
    warnings = unknown_top_level_config_warnings(config)
    _apply_cli_overrides(config, args)
    for warning in warnings + selection_warnings(config):
        print(warning, file=sys.stderr)
    return config


def _apply_cli_overrides(config: dict[str, Any], args: argparse.Namespace) -> None:
    collectors = config.setdefault("collectors", {})
    if args.no_tokscale:
        collectors["tokscale"] = {"enabled": False}
    if args.no_cswap:
        collectors["cswap"] = {"enabled": False}
    if args.no_codexbar:
        collectors["codexbar"] = {"enabled": False}
    if getattr(args, "no_caut", False):
        collectors["caut"] = {"enabled": False}
    if getattr(args, "no_openusage_ai", False):
        collectors["openusage_ai"] = {"enabled": False}
    if getattr(args, "no_openusage_sh", False):
        collectors["openusage_sh"] = {"enabled": False}
    if getattr(args, "no_muse", False):
        collectors["muse"] = {"enabled": False}
    if getattr(args, "no_qwencloud", False):
        collectors["qwencloud"] = {"enabled": False}
    if getattr(args, "no_bailian", False):
        collectors["bailian"] = {"enabled": False}
    if getattr(args, "no_paseo", False):
        collectors["paseo"] = {"enabled": False}
    if args.providers:
        collectors.setdefault("codexbar", {})["providers"] = args.providers
    for flag, given in (("--include", args.include), ("--exclude", args.exclude)):
        if given is not None and not split_patterns(given):
            raise SystemExit(f"{flag} needs at least one provider id or glob")
    set_selection(config, split_patterns(args.include), split_patterns(args.exclude))
    if getattr(args, "codexbar_live", False):
        collectors.setdefault("codexbar", {})["use_cache"] = False
    analysis = config.setdefault("analysis", {})
    if args.min_remaining is not None:
        analysis["min_remaining_percent"] = args.min_remaining
    if args.max_days is not None:
        analysis["max_days_until_reset"] = args.max_days
    if getattr(args, "timeout", None) is not None:
        if args.timeout <= 0:
            raise SystemExit("--timeout / -t must be a positive number of seconds")
        timeouts = config.setdefault("timeouts", {})
        # CLI wins over config.toml per-tool keys (see timeout_for precedence).
        timeouts["force"] = float(args.timeout)
        timeouts["default"] = float(args.timeout)


if __name__ == "__main__":
    raise SystemExit(main())
