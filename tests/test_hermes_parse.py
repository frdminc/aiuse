import json
import math
from pathlib import Path
from typing import Any

from aiuse.collectors.hermes import _non_negative_finite_float, collect_hermes


def test_collect_hermes_empty(tmp_path: Path, monkeypatch: Any) -> None:
    monkeypatch.setattr("aiuse.collectors.hermes.Path.home", lambda: tmp_path)
    # The ~/.local/state/hermes/ doesn't exist
    accounts = collect_hermes()
    assert accounts == []


def test_collect_hermes_success(tmp_path: Path, monkeypatch: Any) -> None:
    monkeypatch.setattr("aiuse.collectors.hermes.Path.home", lambda: tmp_path)

    hermes_dir = tmp_path / ".local" / "state" / "hermes" / "ai-frontier-weekly-research"
    hermes_dir.mkdir(parents=True)
    history_path = hermes_dir / "latest-usage.json"

    # We will put one success case and one failure case
    history_path.write_text(
        json.dumps(
            {
                "estimated_cost_usd": 0.05,
                "input_tokens": 300,
                "output_tokens": 200,
                "total_tokens": 500,
                "api_calls": 5,
                "model": "claude-3-5-sonnet",
                "provider": "anthropic",
                "failed": False,
            }
        ),
        encoding="utf-8",
    )

    hermes_dir2 = tmp_path / ".local" / "state" / "hermes" / "another-session"
    hermes_dir2.mkdir(parents=True)
    history_path2 = hermes_dir2 / "latest-usage.json"
    history_path2.write_text(
        json.dumps(
            {
                "estimated_cost_usd": 0.01,
                "input_tokens": 100,
                "output_tokens": 50,
                "total_tokens": 150,
                "api_calls": 2,
                "model": "gpt-4o",
                "provider": "openai",
                "failed": True,
                "failure": "Codex provider quota exhausted (429); retry after 482396s. Credentials are still valid.",
            }
        ),
        encoding="utf-8",
    )

    # Add a fallback test
    hermes_dir3 = tmp_path / ".local" / "state" / "hermes" / "fallback-session"
    hermes_dir3.mkdir(parents=True)
    history_path3 = hermes_dir3 / "latest-usage.json"
    history_path3.write_text(
        json.dumps(
            {
                "estimated_cost_usd": None,
                "input_tokens": None,
                "output_tokens": None,
                "total_tokens": None,
                "api_calls": None,
                "model": None,
                "provider": None,
                "failed": True,
                "failure": "Anthropic connection error.",
            }
        ),
        encoding="utf-8",
    )

    accounts = collect_hermes()
    assert len(accounts) == 2

    # Ensure accounts are separated by canonical provider IDs
    claude = next(a for a in accounts if a.provider == "claude")
    assert claude.source == "hermes"
    assert claude.billing_kind.value == "payg_api"
    assert claude.usage_credits is not None
    assert claude.usage_credits.used == 0.05
    assert claude.notes == [
        "Live data fetched from local Hermes session logs.",
        "Tokens: 300 in / 200 out",
        "Recorded failures: 1",
    ]
    assert claude.error == "Anthropic connection error."

    codex = next(a for a in accounts if a.provider == "codex")
    assert codex.source == "hermes"
    assert codex.billing_kind.value == "payg_api"
    assert codex.usage_credits is not None
    assert codex.usage_credits.used == 0.01
    assert "Tokens: 100 in / 50 out" in codex.notes
    assert codex.error == "Codex provider quota exhausted (429); retry after 482396s. Credentials are still valid."


def _write_session(base_dir: Path, name: str, raw: str | bytes) -> Path:
    session_dir = base_dir / name
    session_dir.mkdir(parents=True, exist_ok=True)
    path = session_dir / "latest-usage.json"
    if isinstance(raw, bytes):
        path.write_bytes(raw)
    else:
        path.write_text(raw, encoding="utf-8")
    return path


def test_collect_hermes_coerces_invalid_costs_without_poisoning_siblings(tmp_path: Path, monkeypatch: Any) -> None:
    monkeypatch.setattr("aiuse.collectors.hermes.Path.home", lambda: tmp_path)
    base_dir = tmp_path / ".local" / "state" / "hermes"

    bad_cost_payloads = [
        ("bool-true", '{"provider": "anthropic", "estimated_cost_usd": true}'),
        ("bool-false", '{"provider": "anthropic", "estimated_cost_usd": false}'),
        ("nan", '{"provider": "anthropic", "estimated_cost_usd": NaN}'),
        ("inf", '{"provider": "anthropic", "estimated_cost_usd": Infinity}'),
        ("neg-inf", '{"provider": "anthropic", "estimated_cost_usd": -Infinity}'),
        ("neg-float", '{"provider": "anthropic", "estimated_cost_usd": -1.5}'),
        ("neg-int", '{"provider": "anthropic", "estimated_cost_usd": -3}'),
        ("str-cost", '{"provider": "anthropic", "estimated_cost_usd": "9.99"}'),
    ]
    for name, payload in bad_cost_payloads:
        _write_session(base_dir, name, payload)

    _write_session(
        base_dir,
        "valid-sibling",
        json.dumps({"provider": "anthropic", "estimated_cost_usd": 0.25}),
    )

    accounts = collect_hermes()
    assert len(accounts) == 1
    claude = accounts[0]
    assert claude.provider == "claude"
    assert claude.usage_credits is not None
    assert claude.usage_credits.used == 0.25


def test_collect_hermes_coerces_invalid_tokens(tmp_path: Path, monkeypatch: Any) -> None:
    monkeypatch.setattr("aiuse.collectors.hermes.Path.home", lambda: tmp_path)
    base_dir = tmp_path / ".local" / "state" / "hermes"

    bad_token_payloads = [
        (
            "bool-tokens",
            {"provider": "openai", "estimated_cost_usd": 0.0, "input_tokens": True, "output_tokens": False},
        ),
        ("neg-tokens", {"provider": "openai", "estimated_cost_usd": 0.0, "input_tokens": -10, "output_tokens": -5}),
        (
            "bool-false-in",
            {"provider": "openai", "estimated_cost_usd": 0.0, "input_tokens": False, "output_tokens": True},
        ),
        ("float-tokens", {"provider": "openai", "estimated_cost_usd": 0.0, "input_tokens": 12.5, "output_tokens": "4"}),
    ]
    for name, payload in bad_token_payloads:
        _write_session(base_dir, name, json.dumps(payload))

    # Before any valid tokens, no token note should be emitted
    accounts = collect_hermes()
    assert len(accounts) == 1
    assert all(not note.startswith("Tokens:") for note in accounts[0].notes)

    _write_session(
        base_dir,
        "valid-tokens",
        json.dumps({"provider": "openai", "estimated_cost_usd": 0.5, "input_tokens": 120, "output_tokens": 40}),
    )

    accounts = collect_hermes()
    assert len(accounts) == 1
    codex = accounts[0]
    assert codex.provider == "codex"
    assert codex.usage_credits is not None
    assert codex.usage_credits.used == 0.5
    assert "Tokens: 120 in / 40 out" in codex.notes


def test_collect_hermes_skips_corrupt_and_non_dict_files(tmp_path: Path, monkeypatch: Any) -> None:
    monkeypatch.setattr("aiuse.collectors.hermes.Path.home", lambda: tmp_path)
    base_dir = tmp_path / ".local" / "state" / "hermes"

    _write_session(base_dir, "bad-utf8", b"\xff\xfe\x00\x80")
    _write_session(base_dir, "malformed-json", "{not valid json")
    _write_session(base_dir, "json-list", "[1, 2, 3]")
    _write_session(base_dir, "json-scalar", "42")
    _write_session(base_dir, "json-null", "null")
    _write_session(base_dir, "deep-nesting", "[" * 2000 + "]" * 2000)
    recursion_path = _write_session(base_dir, "recursion-error", "{}")
    _write_session(
        base_dir,
        "valid-session",
        json.dumps(
            {
                "provider": "deepseek",
                "estimated_cost_usd": 1.25,
                "input_tokens": 50,
                "output_tokens": 25,
            }
        ),
    )

    orig_load = json.load

    def load_with_recursion_error(fp: Any, *args: Any, **kwargs: Any) -> Any:
        # Ensure RecursionError handling is exercised even on Python versions
        # whose JSON decoder handles deep nesting without raising RecursionError.
        if getattr(fp, "name", None) == str(recursion_path) or getattr(fp, "name", None) == recursion_path:
            raise RecursionError("maximum recursion depth exceeded")
        return orig_load(fp, *args, **kwargs)

    monkeypatch.setattr("aiuse.collectors.hermes.json.load", load_with_recursion_error)

    accounts = collect_hermes()
    assert len(accounts) == 1
    deepseek = accounts[0]
    assert deepseek.provider == "deepseek"
    assert deepseek.usage_credits is not None
    assert deepseek.usage_credits.used == 1.25
    assert "Tokens: 50 in / 25 out" in deepseek.notes


def test_collect_hermes_deterministic_failure_ordering(tmp_path: Path, monkeypatch: Any) -> None:
    monkeypatch.setattr("aiuse.collectors.hermes.Path.home", lambda: tmp_path)
    base_dir = tmp_path / ".local" / "state" / "hermes"

    paths = [
        _write_session(
            base_dir,
            "session-c",
            json.dumps({"provider": "anthropic", "estimated_cost_usd": 0.25, "failed": True, "failure": "failure-c"}),
        ),
        _write_session(
            base_dir,
            "session-a",
            json.dumps({"provider": "anthropic", "estimated_cost_usd": 0.5, "failed": True, "failure": "failure-a"}),
        ),
        _write_session(
            base_dir,
            "session-b",
            json.dumps({"provider": "anthropic", "estimated_cost_usd": 0.25, "failed": True, "failure": "failure-b"}),
        ),
    ]

    orig_glob = Path.glob

    def unsorted_glob(self: Path, pattern: str) -> Any:
        if self == base_dir and pattern == "*/latest-usage.json":
            return iter([paths[0], paths[2], paths[1]])
        return orig_glob(self, pattern)

    monkeypatch.setattr(Path, "glob", unsorted_glob)

    accounts = collect_hermes()
    assert len(accounts) == 1
    claude = accounts[0]
    assert claude.provider == "claude"
    assert claude.usage_credits is not None
    assert claude.usage_credits.used == 1.0
    assert claude.error == "failure-c"
    assert "Recorded failures: 3" in claude.notes


def test_collect_hermes_handles_huge_int_and_negative_zero(tmp_path: Path, monkeypatch: Any) -> None:
    monkeypatch.setattr("aiuse.collectors.hermes.Path.home", lambda: tmp_path)
    base_dir = tmp_path / ".local" / "state" / "hermes"

    huge_val = _non_negative_finite_float(10**400)
    assert huge_val == 0.0
    assert math.copysign(1.0, huge_val) == 1.0

    neg_zero_val = _non_negative_finite_float(-0.0)
    assert neg_zero_val == 0.0
    assert math.copysign(1.0, neg_zero_val) == 1.0

    _write_session(base_dir, "huge-int", f'{{"provider": "anthropic", "estimated_cost_usd": {10**400}}}')
    _write_session(base_dir, "neg-zero", '{"provider": "openai", "estimated_cost_usd": -0.0}')

    accounts = collect_hermes()
    assert len(accounts) == 2

    claude = next(a for a in accounts if a.provider == "claude")
    assert claude.usage_credits is not None
    assert claude.usage_credits.used == 0.0
    assert math.copysign(1.0, claude.usage_credits.used) == 1.0

    codex = next(a for a in accounts if a.provider == "codex")
    assert codex.usage_credits is not None
    assert codex.usage_credits.used == 0.0
    assert math.copysign(1.0, codex.usage_credits.used) == 1.0

    _write_session(
        base_dir,
        "valid-sibling",
        json.dumps({"provider": "anthropic", "estimated_cost_usd": 0.25}),
    )

    accounts = collect_hermes()
    claude = next(a for a in accounts if a.provider == "claude")
    assert claude.usage_credits is not None
    assert claude.usage_credits.used == 0.25


def test_collect_hermes_skips_int_max_str_digits_value_error(tmp_path: Path, monkeypatch: Any) -> None:
    monkeypatch.setattr("aiuse.collectors.hermes.Path.home", lambda: tmp_path)
    base_dir = tmp_path / ".local" / "state" / "hermes"

    _write_session(base_dir, "too-many-digits", f'{{"provider": "grok", "estimated_cost_usd": {"9" * 5000}}}')
    _write_session(
        base_dir,
        "valid-sibling",
        json.dumps({"provider": "deepseek", "estimated_cost_usd": 1.25}),
    )

    accounts = collect_hermes()
    assert len(accounts) == 1
    deepseek = accounts[0]
    assert deepseek.provider == "deepseek"
    assert deepseek.usage_credits is not None
    assert deepseek.usage_credits.used == 1.25
