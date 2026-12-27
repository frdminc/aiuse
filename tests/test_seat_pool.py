"""``aiuse pool-of``: map a harness route (or configured seat) to its pool id."""

from __future__ import annotations

import json

import pytest

from aiuse.cli import main
from aiuse.config import validate_config
from aiuse.seat_pool import resolve_route, shared_pools


@pytest.mark.parametrize(
    ("route", "pool_id"),
    [
        ("pi/clinepass-work/cline-pass/some-model", "clinepass:default"),
        ("pi/clinepass/model", "clinepass:default"),
        ("cline/anthropic/claude-sonnet-4.6", "clinepass:default"),
        ("claude/claude-opus-5-5", "anthropic:subscription"),
        ("claude/claude-fable-5-2", "anthropic:subscription"),
        ("claude", "anthropic:subscription"),
        ("codex/gpt-5", "openai:codex"),
        ("pi/openai-api/gpt-5", "openai:openai_api"),
        ("pi/openai/gpt-6.1-sol", "openai:openai_api"),
        ("omp", "anthropic:claude_api"),
        ("omp/claude-sonnet-5-5", "anthropic:claude_api"),
        ("omp/anthropic/claude-sonnet-5-5", "anthropic:claude_api"),
        ("omp/anthropic-api", "anthropic:anthropic_api"),
        ("omp/openai/gpt-5", "openai:openai_api"),
        ("pi/anthropic/claude-sonnet-5-5", "anthropic:claude_api"),
        ("pi/anthropic-api/claude-opus-5", "anthropic:anthropic_api"),
        ("pi/xai-oauth/grok-4", "grok:default"),
        ("grok-bot", "grok:default"),
        ("grok-bot/grok-4", "grok:default"),
        ("pi/grok-bot/grok-4", "grok:default"),
        ("grok-build/grok-4", "grok:default"),
        ("bugbot", "grok:default"),
        ("pi/google/gemini-2.5-pro", "google:gemini"),
        ("pi/venice/llama-3.3", "venice:default"),
        ("venice", "venice:default"),
        ("cursor", "cursor:total"),
        ("cursor/auto", "cursor:auto"),
        ("cursor/default", "cursor:auto"),
        ("cursor/composer-2", "cursor:auto"),
        ("cursor/grok-bot", "grok:default"),
        ("cursor/claude-sonnet-4-5", "cursor:third_party"),
        ("pi/cursor/claude-sonnet-4-5", "cursor:third_party"),
        ("opencode/go/glm", "opencode:go"),
        ("pi/opencode-go-work/deepseek-v4.1-flash", "opencode:go"),
        ("opencode/zen/model", "opencode:zen"),
        ("agy/claude-sonnet-5", "google:claude_gpt"),
        ("agy/gemini-3-flash", "google:gemini"),
        ("agy/gemini-4-argon", "google:gemini"),
        ("clinepass", "clinepass:default"),
    ],
)
def test_routes_resolve_to_pool_ids(route, pool_id):
    res = resolve_route(route)
    assert res.resolved, res.reason
    assert res.pool_id == pool_id


@pytest.mark.parametrize(
    "route",
    [
        "",
        "   ",
        "nonesuch/model",
        "pi",
        "pi/mystery-provider/x",
        "pi/pi/llama3",
        "pi/pi-ollama/llama3",
        "pi/claude-proxy/x",
        "pi/openai-bogus/x",
        "pi/cursor",
        "claude-custom",
        "openai-bogus",
        "omp/bogus",
        "agy",
        "agy/not-a-model",
    ],
)
def test_unresolvable_routes_say_why(route):
    res = resolve_route(route)
    assert not res.resolved
    assert res.pool_id is None
    assert res.reason


def test_shared_pools_only_reports_collisions_and_gating_pools():
    results = [resolve_route("claude/a"), resolve_route("claude/b"), resolve_route("pi/clinepass-x/m")]
    assert shared_pools(results) == {"anthropic:subscription": ["claude/a", "claude/b"]}

    # Identical route string twice must still collide.
    dup = [resolve_route("claude/a"), resolve_route("claude/a")]
    assert shared_pools(dup) == {"anthropic:subscription": ["claude/a", "claude/a"]}

    # Coupled gating pools: Cursor monthly ceiling, unified Grok weekly pool, and omp shared-Claude rate gate.
    cursor_pair = [resolve_route("cursor/auto"), resolve_route("cursor/claude-sonnet-4-5")]
    assert shared_pools(cursor_pair) == {
        "cursor:total": ["cursor/auto", "cursor/claude-sonnet-4-5"],
        "grok:default": ["cursor/auto", "cursor/claude-sonnet-4-5"],
    }
    cursor_grok = [resolve_route("cursor/auto"), resolve_route("cursor/grok-bot")]
    assert shared_pools(cursor_grok) == {"grok:default": ["cursor/auto", "cursor/grok-bot"]}

    for peer in ("grok-bot", "bugbot", "cursor/grok-bot", "cursor/auto", "cursor/claude-sonnet-4-5", "cursor"):
        assert "grok:default" in shared_pools([resolve_route("grok/grok-4"), resolve_route(peer)])
    assert shared_pools([resolve_route("grok/grok-4"), resolve_route("claude/claude-opus-5-5")]) == {}

    omp_claude = [resolve_route("claude/claude-opus-5-5"), resolve_route("omp/anthropic/claude-sonnet-5-5")]
    assert shared_pools(omp_claude) == {
        "anthropic:subscription": ["claude/claude-opus-5-5", "omp/anthropic/claude-sonnet-5-5"]
    }
    omp_openai = [resolve_route("claude/claude-opus-5-5"), resolve_route("omp/openai/gpt-5")]
    assert shared_pools(omp_openai) == {}


def test_cli_distinct_exit_codes(capsys):
    assert main(["pool-of", "--distinct", "pi/clinepass-work/m", "claude/claude-opus-5-5"]) == 0
    capsys.readouterr()
    assert main(["pool-of", "--distinct", "claude/a", "claude/b"]) == 1
    assert "SHARED POOL anthropic:subscription" in capsys.readouterr().err
    assert main(["pool-of", "--distinct", "cursor/auto", "cursor/claude-sonnet-4-5"]) == 1
    assert "SHARED POOL cursor:total" in capsys.readouterr().err
    assert main(["pool-of", "--distinct", "claude/claude-opus-5-5", "omp/anthropic/claude-sonnet-5-5"]) == 1
    assert "SHARED POOL anthropic:subscription" in capsys.readouterr().err
    assert main(["pool-of", "--distinct", "cursor/auto", "cursor/grok-bot"]) == 1
    assert "SHARED POOL grok:default" in capsys.readouterr().err
    assert main(["pool-of", "--distinct", "grok/grok-4", "grok-bot"]) == 1
    assert "SHARED POOL grok:default" in capsys.readouterr().err
    assert main(["pool-of", "--distinct", "grok/grok-4", "bugbot"]) == 1
    assert "SHARED POOL grok:default" in capsys.readouterr().err
    assert main(["pool-of", "--distinct", "grok/grok-4", "claude/claude-opus-5-5"]) == 0
    capsys.readouterr()
    assert main(["pool-of", "--distinct", "claude/a", "nonesuch/b"]) == 2
    assert "UNRESOLVED" in capsys.readouterr().out
    # An unresolvable seat outranks a collision: it is a finding, not silence.
    assert main(["pool-of", "--distinct", "claude/a", "claude/b", "nonesuch"]) == 2


def test_cli_plain_resolution_and_json(capsys):
    assert main(["pool-of", "claude/claude-opus-5-5"]) == 0
    assert capsys.readouterr().out.strip() == "claude/claude-opus-5-5 -> anthropic:subscription"
    assert main(["pool-of", "--json", "pi/clinepass-work/m", "claude/x"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["ok"] is True
    assert [r["pool_id"] for r in payload["results"]] == ["clinepass:default", "anthropic:subscription"]
    assert payload["results"][0]["gating_pool_ids"] == ["clinepass:default"]


def test_seats_from_config(tmp_path, capsys):
    cfg = tmp_path / "c.toml"
    cfg.write_text(
        '[seats]\nthought-thread = "pi/clinepass-work/m"\nkeeper = "claude/claude-opus-5-5"\nghost = "nonesuch/x"\n',
        encoding="utf-8",
    )
    base = ["pool-of", "--config", str(cfg), "--distinct"]
    assert main([*base, "--seat", "thought-thread", "--seat", "keeper"]) == 0
    assert "seat:keeper (claude/claude-opus-5-5) -> anthropic:subscription" in capsys.readouterr().out
    assert main([*base, "--seat", "keeper", "--seat", "ghost"]) == 2
    capsys.readouterr()
    assert main([*base, "--seat", "keeper", "--seat", "absent"]) == 2
    assert "no route configured" in capsys.readouterr().out


def test_usage_errors_exit_2(capsys):
    with pytest.raises(SystemExit) as exc:
        main(["pool-of"])
    assert exc.value.code == 2
    with pytest.raises(SystemExit) as exc:
        main(["pool-of", "--distinct", "claude"])
    assert exc.value.code == 2


def test_seats_config_validation():
    assert not [i for i in validate_config({"seats": {"keeper": "claude/x"}}) if i.startswith(("error", "warning"))]
    assert any("seats.keeper" in i for i in validate_config({"seats": {"keeper": ""}}))
    assert any("cannot be resolved" in i for i in validate_config({"seats": {"keeper": "nonesuch/x"}}))
    assert any(
        "unknown seats.keeper key 'extra'" in i
        for i in validate_config({"seats": {"keeper": {"route": "claude/x", "extra": 1}}})
    )
    assert any("seats must be" in i for i in validate_config({"seats": ["x"]}))


def test_missing_config_for_seat_is_exit_2(tmp_path, capsys):
    missing = str(tmp_path / "nope.toml")
    assert main(["pool-of", "--config", missing, "--seat", "keeper"]) == 2
    assert "cannot load config" in capsys.readouterr().err
    assert main(["pool-of", "--json", "-c", missing, "--seat", "keeper"]) == 2
    captured = capsys.readouterr()
    assert "cannot load config" in captured.err
    payload = json.loads(captured.out)
    assert payload["ok"] is False
    assert "cannot load config" in payload["error"]
