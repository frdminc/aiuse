"""Which pool does a route (or a named seat) spend? ``aiuse pool-of``.

Two long-lived agent seats must never share a pool: pool exhaustion takes both
down at once. aiuse already models pools; this module is the missing join from
a harness *route* (``pi/clinepass-work/cline-pass/...``, ``claude/claude-opus-5-5``)
to the pool id aiuse reports (``clinepass:default``, ``anthropic:subscription``),
so a script can assert the invariant instead of a human checking by eye.

Static and offline by design: no collector runs, no credential is read. The
answer is the pool a route *nominally* draws, from the same provider tables the
rest of aiuse uses. It says nothing about headroom (use ``--available`` for
that). ``--distinct`` compares each route's ``gating_pool_ids`` (its nominal
pool plus known hard-coupled ceilings or rate gates such as ``cursor:total`` and
``anthropic:subscription`` for omp Anthropic routes).

Exit codes: 0 every target resolved (and, with ``--distinct``, no two share a
pool); 1 ``--distinct`` and two targets share a pool; 2 a target could not be
resolved, config could not be loaded, or a usage error. An unresolvable target
is a finding, never silence.
"""

from __future__ import annotations

import argparse
import json
import sys
from collections.abc import Iterable, Mapping
from dataclasses import asdict, dataclass, field
from typing import Any

from aiuse.analysis.pace import collapse_gemini_family
from aiuse.models import (
    PROVIDER_CLI_BINARIES,
    PROVIDER_DISPLAY_NAMES,
    PROVIDER_VENDORS,
    canonical_provider,
    provider_pool_id,
)
from aiuse.quota_refusals import nominal_pool_family_for_acp_model

# Harnesses whose own name fixes the provider: the route's remaining segments
# are a model id (or nothing) and cannot change the pool.
_HARNESS_PROVIDER: dict[str, str] = {
    "claude": "claude",
    "codex": "codex",
    "grok": "grok",
    "copilot": "copilot",
    "cursor": "cursor",
    "cursor-agent": "cursor",
    "devin": "devin",
    "muse": "muse",
    "zcode": "zai",
    "codewhale": "deepseek",
    "qwen": "qwencloud",
    "cline": "clinepass",
    "agy": "antigravity",
    "antigravity": "antigravity",
    "gemini": "antigravity",
}

# Harnesses that front several providers: the route's second segment names the
# provider (or a provider-plus-account suffix such as ``clinepass-work``).
_MULTI_PROVIDER_HARNESSES = frozenset({"pi", "opencode", "hermes", "acp"})

# Harnesses / aliases that resolve to omp's API routes (Claude grant, Anthropic API key, OpenAI API key).
_OMP_HARNESSES = frozenset({"omp", "claude-api", "claudeplatform", "claude-platform", "anthropic-api"})

# Route-segment spellings that are not provider ids in the shared alias table.
_SEGMENT_ALIASES: dict[str, str] = {
    "go": "opencode-go",
    "zen": "opencode-zen",
    "cline-pass": "clinepass",
    "anthropic": "omp",
    "xai-oauth": "grok",
    "google": "antigravity",
}

# Providers that allow ``<provider>-<account>`` route segments (e.g. ``clinepass-work``,
# ``opencode-go-work``). Arbitrary suffixes on other providers (``pi-ollama``,
# ``claude-proxy``, ``openai-bogus``) stay unresolved rather than falsely matching.
_ACCOUNT_SUFFIX_PROVIDERS = frozenset(
    {
        "clinepass",
        "opencode-go",
        "opencode-zen",
        "zai",
        "deepseek",
        "openrouter",
        "venice",
        "rfab",
        "qwencloud",
        "alibaba",
        "grok",
    }
)

_EXTRA_KNOWN_PROVIDERS = frozenset({"venice"})


@dataclass(frozen=True)
class Resolution:
    name: str
    route: str | None
    resolved: bool
    provider: str | None = None
    pool_family: str | None = None
    pool_id: str | None = None
    gating_pool_ids: list[str] = field(default_factory=list)
    reason: str | None = None


def _known_providers() -> frozenset[str]:
    return (
        frozenset(PROVIDER_VENDORS)
        | frozenset(PROVIDER_DISPLAY_NAMES)
        | frozenset(PROVIDER_CLI_BINARIES)
        | _EXTRA_KNOWN_PROVIDERS
    )


def _provider_from_segment(segment: str, *, in_multi_harness: bool = False) -> str | None:
    """Resolve a provider segment, allowing account suffixes only on multi-account providers."""
    known = _known_providers()
    clean = segment.strip().lower()
    if not clean:
        return None
    if in_multi_harness and clean == "pi":
        return None
    canon = canonical_provider(_SEGMENT_ALIASES.get(clean, clean))
    if canon in known:
        return canon

    parts = clean.split("-")
    for end in range(len(parts) - 1, 0, -1):
        candidate = "-".join(parts[:end])
        if in_multi_harness and candidate == "pi":
            continue
        if not "-".join(parts[end:]).strip():
            continue
        canon = canonical_provider(_SEGMENT_ALIASES.get(candidate, candidate))
        if canon in _ACCOUNT_SUFFIX_PROVIDERS:
            return canon
    return None


def _resolve_omp_family(segment: str | None, *, from_harness: str | None = None) -> str | None:
    """Map an omp sub-route to its pool_family (``claude``, ``anthropic_api``, ``openai_api``)."""
    if from_harness == "anthropic-api":
        if (
            segment is None
            or segment in ("claude", "anthropic", "anthropic_api", "anthropic-api")
            or segment.startswith("claude-")
        ):
            return "anthropic_api"
        return None
    if segment is None:
        return "claude"
    if segment in ("anthropic_api", "anthropic-api"):
        return "anthropic_api"
    if segment in ("openai", "openai-api", "openai_api") or segment.startswith("openai-"):
        return "openai_api"
    if segment in ("claude", "anthropic", "claude-api") or segment.startswith("claude-"):
        return "claude"
    return None


def _resolve_cursor_family(rest: list[str], *, from_multi_harness: bool) -> tuple[str | None, str | None]:
    """Return ``(pool_family, error_reason)`` for a Cursor route."""
    if not rest:
        if from_multi_harness:
            return None, "cursor under multi-provider harness needs a model segment"
        return "total", None
    sub = rest[-1].strip().lower()
    if sub in ("auto", "default", "composer") or sub.startswith("composer-"):
        return "auto", None
    if sub in ("grok_bot", "grok-bot") or sub.startswith(("grok-bot", "grok_bot")):
        return "grok_bot", None
    if sub == "total":
        return "total", None
    return "third_party", None


def _gating_pool_ids(provider: str, family: str | None, pool_id: str, rest: list[str]) -> list[str]:
    """Return ``pool_id`` plus any hard-coupled ceiling or rate-gate pools."""
    gating = [pool_id]
    if provider == "cursor" and family in ("auto", "third_party"):
        gating.append("cursor:total")
    elif provider == "omp" and family in ("claude", "anthropic_api"):
        gating.append("anthropic:subscription")
    elif provider == "claude" and any("fable" in seg.casefold() for seg in rest):
        gating.append("anthropic:fable")
    return list(dict.fromkeys(gating))


def _has_control_chars(value: str) -> bool:
    return any(ord(c) < 32 or ord(c) == 127 for c in value)


def _clean_text(value: object) -> str:
    raw = value if isinstance(value, str) else str(value)
    replaced = "".join(" " if ord(c) < 32 or ord(c) == 127 else c for c in raw)
    return " ".join(replaced.split())


def _safe_iterable(value: object) -> Iterable[object] | None:
    if value is None or isinstance(value, (str, bytes, bytearray, memoryview, Mapping)):
        return None
    if not isinstance(value, Iterable):
        return None
    return value


def _unpack_target(entry: object) -> tuple[str, object] | None:
    if not isinstance(entry, (tuple, list)) or len(entry) != 2 or not isinstance(entry[0], str):
        return None
    return entry[0], entry[1]


def resolve_route(route: str, *, name: str | None = None) -> Resolution:
    """Map one route string to the pool it nominally spends, or say why not."""
    return _resolve_route_obj(route, name=name)


def _resolve_route_obj(route: object, *, name: object = None) -> Resolution:
    label = name if isinstance(name, str) and name else (route if isinstance(route, str) else "<invalid>")
    if not isinstance(route, str):
        return Resolution(label, None, False, reason="invalid route")
    if _has_control_chars(route):
        return Resolution(label, route, False, reason="route contains control characters")
    text = route.strip()
    segments = [s for s in text.split("/") if s.strip()]
    if not segments:
        return Resolution(label, route, False, reason="empty route")
    harness = segments[0].strip().lower()
    rest = segments[1:]
    in_multi_harness = False
    omp_source: str | None = None

    if harness in _OMP_HARNESSES:
        provider = "omp"
        omp_source = harness
    elif harness in _HARNESS_PROVIDER:
        provider = _HARNESS_PROVIDER[harness]
    elif harness in _MULTI_PROVIDER_HARNESSES:
        in_multi_harness = True
        if not rest:
            return Resolution(
                label, route, False, reason=f"harness {harness!r} fronts several providers; route names none"
            )
        found = _provider_from_segment(rest[0], in_multi_harness=True)
        if found is None:
            return Resolution(
                label, route, False, reason=f"unknown provider segment {rest[0]!r} after harness {harness!r}"
            )
        if found == "omp":
            omp_source = rest[0].strip().lower()
        provider = found
        rest = rest[1:]
    else:
        # A bare provider id is a fair route too (``clinepass``, ``claude``).
        found = _provider_from_segment(harness)
        if found is None:
            return Resolution(label, route, False, reason=f"unknown harness or provider {harness!r}")
        provider = found

    family: str | None = None
    if provider == "antigravity":
        # Two independent pools (Claude/GPT vs Gemini): only the model picks one.
        model = rest[-1] if rest else None
        # Fold a Gemini frontier family (gemini_argon, ...) into the shared
        # ``gemini`` pool: a model draws its own pool only on plans that report a
        # per-model window (Pro did; Ultra shares one), and a static route cannot
        # know the plan. Folding errs toward "shared", the safe side of the
        # never-share invariant.
        family = collapse_gemini_family(nominal_pool_family_for_acp_model("antigravity", model), ())
        if family is None:
            return Resolution(
                label,
                route,
                False,
                provider=provider,
                reason="antigravity needs a claude-*/gpt-*/gemini-* model to pick its pool",
            )
    elif provider == "omp":
        sub = rest[0].strip().lower() if rest else None
        family = _resolve_omp_family(sub, from_harness=omp_source)
        if family is None:
            return Resolution(
                label,
                route,
                False,
                provider=provider,
                reason=f"unknown omp route segment {rest[0]!r}",
            )
    elif provider == "cursor":
        family, cursor_err = _resolve_cursor_family(rest, from_multi_harness=in_multi_harness)
        if cursor_err is not None:
            return Resolution(label, route, False, provider=provider, reason=cursor_err)

    pool_id = provider_pool_id(provider, family)
    gating = _gating_pool_ids(provider, family, pool_id, rest)
    return Resolution(
        label,
        route,
        True,
        provider=provider,
        pool_family=family,
        pool_id=pool_id,
        gating_pool_ids=gating,
    )


def resolve_all(targets: Iterable[tuple[str, str | None]]) -> list[Resolution]:
    items = _safe_iterable(targets)
    if items is None:
        return []
    out: list[Resolution] = []
    for entry in items:
        pair = _unpack_target(entry)
        if pair is None:
            out.append(Resolution("<invalid>", None, False, reason="invalid target entry"))
            continue
        name, route = pair
        if route is None:
            out.append(Resolution(name, None, False, reason="no route configured"))
        else:
            out.append(_resolve_route_obj(route, name=name))
    return out


def shared_pools(results: Iterable[Resolution]) -> dict[str, list[str]]:
    items = _safe_iterable(results)
    if items is None:
        return {}
    by_pool: dict[str, list[str]] = {}
    for res in items:
        if not isinstance(res, Resolution) or not res.resolved:
            continue
        pools = res.gating_pool_ids or ([res.pool_id] if res.pool_id else [])
        for pool in dict.fromkeys(pools):
            by_pool.setdefault(pool, []).append(res.name)
    return {pool: names for pool, names in by_pool.items() if len(names) > 1}


def _seat_route_obj(config: object, seat: object) -> str | None:
    if not isinstance(config, Mapping) or not isinstance(seat, str) or not seat:
        return None
    seats = config.get("seats")
    value = seats.get(seat) if isinstance(seats, Mapping) else None
    if isinstance(value, Mapping):
        value = value.get("route")
    if not isinstance(value, str) or _has_control_chars(value):
        return None
    return value.strip() or None


def _seat_route(config: Mapping[str, Any], seat: str) -> str | None:
    return _seat_route_obj(config, seat)


def _emit_config_error(message: str, *, as_json: bool) -> int:
    err = _clean_text(message)
    print(f"aiuse pool-of: {err}", file=sys.stderr)
    if as_json:
        print(
            json.dumps(
                {"ok": False, "error": err, "results": [], "shared_pools": {}},
                indent=1,
                sort_keys=True,
                allow_nan=False,
            )
        )
    return 2


def run_pool_of(argv: list[str] | None = None) -> int:
    try:
        parser = argparse.ArgumentParser(
            prog="aiuse pool-of",
            description="Print the pool id each route (or configured seat) spends. Exit 2 when one cannot be resolved.",
        )
        parser.add_argument("routes", nargs="*", metavar="ROUTE", help="harness route, e.g. claude/claude-opus-5-5")
        parser.add_argument(
            "--seat",
            action="append",
            default=[],
            metavar="NAME",
            help="a [seats] entry from the config (repeatable)",
        )
        parser.add_argument("--distinct", action="store_true", help="exit 1 if two targets resolve to the same pool")
        parser.add_argument("--json", action="store_true", help="machine-readable payload")
        parser.add_argument("-c", "--config", default=None, help="config file (only read for --seat)")
        args = parser.parse_args(argv)

        if args.config is not None and "\x00" in args.config:
            return _emit_config_error("cannot load config: config path contains NUL byte", as_json=args.json)

        targets: list[tuple[str, str | None]] = [(route, route) for route in args.routes]
        if args.seat:
            from aiuse.config import load_config

            try:
                config = load_config(args.config)
            except (SystemExit, OSError, ValueError, TypeError, RuntimeError, RecursionError) as exc:
                # missing/ambiguous/unreadable config: a finding, not a crash
                return _emit_config_error(f"cannot load config: {exc}", as_json=args.json)
            targets += [(f"seat:{seat}", _seat_route(config, seat)) for seat in args.seat]
        if not targets:
            parser.error("give at least one ROUTE or --seat NAME")
        if args.distinct and len(targets) < 2:
            parser.error("--distinct needs at least two targets")

        results = resolve_all(targets)
        shared = shared_pools(results) if args.distinct else {}
        unresolved = [r for r in results if not r.resolved]
        code = 2 if unresolved else 1 if shared else 0

        if args.json:
            payload = {
                "ok": code == 0,
                "results": [asdict(r) for r in results],
                "shared_pools": shared,
            }
            print(json.dumps(payload, indent=1, sort_keys=True, allow_nan=False))
            return code
        for res in results:
            name_text = _clean_text(res.name)
            route_text = _clean_text(res.route) if res.route is not None else ""
            detail = f" ({route_text})" if route_text and res.name != res.route else ""
            if res.resolved:
                print(f"{name_text}{detail} -> {_clean_text(res.pool_id)}")
            else:
                print(f"{name_text}{detail} -> UNRESOLVED: {_clean_text(res.reason)}")
        for pool, names in shared.items():
            clean_names = ", ".join(_clean_text(name) for name in names)
            print(f"aiuse pool-of: SHARED POOL {_clean_text(pool)}: {clean_names}", file=sys.stderr)
        return code
    except KeyboardInterrupt:
        return 130
