"""``aiuse pool-of``: map a harness route (or configured seat) to its pool id."""

from __future__ import annotations

import json
from types import MappingProxyType

import pytest

from aiuse.cli import main
from aiuse.config import validate_config
from aiuse.seat_pool import Resolution, _seat_route, resolve_all, resolve_route, run_pool_of, shared_pools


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
        ("pi/google/gemini-2.5-pro", "google:gemini"),
        ("pi/venice/llama-3.3", "venice:default"),
        ("venice", "venice:default"),
        ("cursor", "cursor:total"),
        ("cursor/auto", "cursor:auto"),
        ("cursor/default", "cursor:auto"),
        ("cursor/composer-2", "cursor:auto"),
        ("cursor/grok-bot", "cursor:grok_bot"),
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

    # Coupled gating pools: Cursor monthly ceiling and omp shared-Claude rate gate.
    cursor_pair = [resolve_route("cursor/auto"), resolve_route("cursor/claude-sonnet-4-5")]
    assert shared_pools(cursor_pair) == {"cursor:total": ["cursor/auto", "cursor/claude-sonnet-4-5"]}
    cursor_grok = [resolve_route("cursor/auto"), resolve_route("cursor/grok-bot")]
    assert shared_pools(cursor_grok) == {}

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
    assert main(["pool-of", "--distinct", "cursor/auto", "cursor/grok-bot"]) == 0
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


@pytest.mark.parametrize("bad_route", [None, 123, ["claude/opus"], {"route": "claude/opus"}])
def test_resolve_route_rejects_non_str_route(bad_route):
    res = resolve_route(bad_route)
    assert not res.resolved
    assert res.name == "<invalid>"
    assert res.route is None
    assert res.reason == "invalid route"

    named = resolve_route(bad_route, name="seat:keeper")
    assert not named.resolved
    assert named.name == "seat:keeper"
    assert named.route is None
    assert named.reason == "invalid route"


@pytest.mark.parametrize(
    "route",
    [
        "claude/opus\n",
        "claude/\x1b[31mopus",
        "claude/\x00opus",
        "claude/\x7fopus",
    ],
)
def test_resolve_route_rejects_control_chars(route):
    res = resolve_route(route)
    assert not res.resolved
    assert res.route == route
    assert res.pool_id is None
    assert res.reason == "route contains control characters"


@pytest.mark.parametrize("bad_name", [123, object(), ["seat"]])
def test_resolve_route_ignores_non_str_name(bad_name):
    res = resolve_route("claude/claude-opus-5-5", name=bad_name)
    assert res.resolved
    assert res.name == "claude/claude-opus-5-5"
    assert res.pool_id == "anthropic:subscription"

    invalid = resolve_route(None, name=bad_name)
    assert not invalid.resolved
    assert invalid.name == "<invalid>"
    assert invalid.reason == "invalid route"


@pytest.mark.parametrize(
    "bad_targets",
    [
        None,
        "claude/opus",
        b"claude/opus",
        bytearray(b"claude/opus"),
        memoryview(b"claude/opus"),
        {"claude/opus": "claude/opus"},
        MappingProxyType({"a": "b"}),
        42,
    ],
)
def test_resolve_all_rejects_invalid_containers(bad_targets):
    assert resolve_all(bad_targets) == []


def test_resolve_all_handles_malformed_entries_and_valid_entries():
    results = resolve_all(
        [
            "bad",
            ("only-one",),
            ("a", "b", "c"),
            (123, "claude/opus"),
            ("good", "claude/opus"),
            ["list-entry", "codex/gpt-5"],
            ("empty-route", None),
            ("bad-route", 999),
        ]
    )
    assert results[:4] == [Resolution("<invalid>", None, False, reason="invalid target entry")] * 4
    assert results[4].resolved
    assert results[4].name == "good"
    assert results[4].pool_id == "anthropic:subscription"
    assert results[5].resolved
    assert results[5].name == "list-entry"
    assert results[5].pool_id == "openai:codex"
    assert results[6] == Resolution("empty-route", None, False, reason="no route configured")
    assert results[7] == Resolution("bad-route", None, False, reason="invalid route")


@pytest.mark.parametrize(
    "bad_results",
    [
        None,
        "claude/opus",
        b"claude/opus",
        {"anthropic:subscription": ["a", "b"]},
        MappingProxyType({}),
        99,
    ],
)
def test_shared_pools_rejects_invalid_containers(bad_results):
    assert shared_pools(bad_results) == {}


def test_shared_pools_skips_non_resolution_items():
    items = [
        "junk",
        123,
        None,
        {"pool_id": "anthropic:subscription"},
        resolve_route("claude/a"),
        resolve_route("claude/b"),
    ]
    assert shared_pools(items) == {"anthropic:subscription": ["claude/a", "claude/b"]}


def test_seat_route_accepts_mappings_and_rejects_invalid_inputs():
    cfg_nested = MappingProxyType({"seats": MappingProxyType({"keeper": MappingProxyType({"route": " claude/opus "})})})
    assert _seat_route(cfg_nested, "keeper") == "claude/opus"

    cfg_str = MappingProxyType({"seats": MappingProxyType({"keeper": "pi/clinepass-work/m"})})
    assert _seat_route(cfg_str, "keeper") == "pi/clinepass-work/m"

    assert _seat_route(None, "keeper") is None
    assert _seat_route(["seats"], "keeper") is None
    assert _seat_route("seats", "keeper") is None
    assert _seat_route({"seats": ["claude/opus"]}, "keeper") is None
    assert _seat_route({"seats": None}, "keeper") is None
    assert _seat_route(cfg_str, "") is None
    assert _seat_route(cfg_str, None) is None
    assert _seat_route(cfg_str, 123) is None
    assert _seat_route({"seats": {"keeper": "   "}}, "keeper") is None

    for bad in ("claude/opus\n", "claude/\x1b[31mopus", "claude/\x00opus", "\rclaude/opus"):
        assert _seat_route({"seats": {"keeper": bad}}, "keeper") is None
        assert _seat_route({"seats": {"keeper": {"route": bad}}}, "keeper") is None


@pytest.mark.parametrize("extra_args", [[], ["--json"]])
def test_run_pool_of_rejects_nul_config(extra_args, capsys):
    assert run_pool_of([*extra_args, "--config", "bad\x00.toml", "--seat", "keeper"]) == 2
    captured = capsys.readouterr()
    assert "cannot load config" in captured.err
    assert "\x00" not in captured.err
    if "--json" in extra_args:
        payload = json.loads(captured.out)
        assert payload["ok"] is False
        assert "cannot load config" in payload["error"]
        assert payload["results"] == []
        assert payload["shared_pools"] == {}
    assert run_pool_of([*extra_args, "--config", "bad\x00.toml", "claude/opus"]) == 2
    capsys.readouterr()


@pytest.mark.parametrize(
    "exc_type",
    [OSError, ValueError, TypeError, RuntimeError, RecursionError],
)
def test_run_pool_of_handles_load_config_errors(exc_type, monkeypatch, capsys):
    import aiuse.config

    def _boom(_path):
        raise exc_type("bad\x1b[31m\nconfig")

    monkeypatch.setattr(aiuse.config, "load_config", _boom)

    assert run_pool_of(["--seat", "keeper"]) == 2
    captured = capsys.readouterr()
    assert len(captured.err.splitlines()) == 1
    assert "\x1b" not in captured.err
    assert "cannot load config: bad [31m config" in captured.err

    assert run_pool_of(["--json", "--seat", "keeper"]) == 2
    captured_json = capsys.readouterr()
    assert "\x1b" not in captured_json.err
    payload = json.loads(captured_json.out)
    assert payload["ok"] is False
    assert payload["error"] == "cannot load config: bad [31m config"


def test_run_pool_of_keyboard_interrupt_returns_130(monkeypatch):
    import aiuse.config

    def _interrupt(_path):
        raise KeyboardInterrupt

    monkeypatch.setattr(aiuse.config, "load_config", _interrupt)
    assert run_pool_of(["--seat", "keeper"]) == 130


def test_run_pool_of_sanitizes_plain_text_stdout_and_stderr(monkeypatch, capsys):
    assert run_pool_of(["claude/opus\x1b[31m\nnext"]) == 2
    captured = capsys.readouterr()
    lines = captured.out.splitlines()
    assert len(lines) == 1
    assert "\x1b" not in lines[0]
    assert "claude/opus [31m next -> UNRESOLVED: route contains control characters" == lines[0]

    import aiuse.config
    import aiuse.seat_pool

    monkeypatch.setattr(
        aiuse.config,
        "load_config",
        lambda _path: {"seats": {"a\n1": "claude/a", "b\x1b[31m2": "claude/b"}},
    )
    assert run_pool_of(["--distinct", "--seat", "a\n1", "--seat", "b\x1b[31m2"]) == 1
    captured_shared = capsys.readouterr()
    assert len(captured_shared.out.splitlines()) == 2
    assert "\x1b" not in captured_shared.out
    assert "seat:a 1 (claude/a) -> anthropic:subscription" in captured_shared.out
    assert "seat:b [31m2 (claude/b) -> anthropic:subscription" in captured_shared.out
    err_lines = captured_shared.err.splitlines()
    assert len(err_lines) == 1
    assert "\x1b" not in err_lines[0]
    assert "SHARED POOL anthropic:subscription: seat:a 1, seat:b [31m2" in err_lines[0]

    monkeypatch.setattr(
        aiuse.seat_pool,
        "shared_pools",
        lambda _results: {"bad\x1b[31m\npool": ["one\tname", "two\r\nname"]},
    )
    assert run_pool_of(["--distinct", "claude/a", "claude/b"]) == 1
    captured_pool = capsys.readouterr()
    pool_err_lines = captured_pool.err.splitlines()
    assert len(pool_err_lines) == 1
    assert "\x1b" not in pool_err_lines[0]
    assert pool_err_lines[0] == "aiuse pool-of: SHARED POOL bad [31m pool: one name, two name"
