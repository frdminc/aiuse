"""Tests for pool-family normalization, rule parsing, and matching guards."""

from __future__ import annotations

from types import MappingProxyType
from typing import Any

import pytest

from aiuse.analysis.pool_keys import (
    excluded_pool_rules,
    hidden_pool_rules,
    normalize_pool_family,
    parse_pool_rule_key,
    pool_rules,
    window_matches_rule,
)


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("cursor_grok", "grok_bot"),
        ("cursor-grok", "grok_bot"),
        ("  Cursor-Grok  ", "grok_bot"),
        ("included", "total"),
        ("INCLUDED", "total"),
        ("other", "third_party"),
        ("cursor_other_models", "third_party"),
        ("cursor-other-models", "third_party"),
        ("auto", "auto"),
        ("  My-Custom-Pool ", "my_custom_pool"),
    ],
)
def test_normalize_pool_family_aliases_hyphens_and_casefold(raw: str, expected: str) -> None:
    assert normalize_pool_family(raw) == expected


@pytest.mark.parametrize(
    "raw",
    [
        None,
        "",
        "   ",
        "auto\n",
        "auto\r\n",
        "\tauto",
        "auto\x00",
        "auto\x1b[31m",
        "auto\x7f",
        123,
        True,
        [],
        {"family": "auto"},
    ],
)
def test_normalize_pool_family_rejects_blank_control_and_non_str(raw: Any) -> None:
    assert normalize_pool_family(raw) is None


@pytest.mark.parametrize(
    ("key", "expected"),
    [
        ("cursor/auto", ("cursor", "auto")),
        ("cursor/included", ("cursor", "total")),
        ("github-copilot/Cursor-Grok", ("copilot", "grok_bot")),
        ("  cursor  /  other  ", ("cursor", "third_party")),
        ("cursor", ("cursor", None)),
        ("cursor/", ("cursor", None)),
        ("cursor/   ", ("cursor", None)),
        ("agy", ("antigravity", None)),
        ("", ("", None)),
        ("   ", ("", None)),
        ("/auto", ("", None)),
        ("   /auto", ("", None)),
        ("cursor/auto\n", ("", None)),
        ("cursor/\x1b[31m", ("", None)),
        ("cursor/\n", ("", None)),
        ("cursor/\t", ("", None)),
        ("cursor\n/auto", ("", None)),
        ("cursor\x7f", ("", None)),
        (123, ("", None)),
        (True, ("", None)),
        (None, ("", None)),
        ([], ("", None)),
    ],
)
def test_parse_pool_rule_key_and_fail_closed(key: Any, expected: tuple[str, str | None]) -> None:
    assert parse_pool_rule_key(key) == expected


def test_pool_rules_supports_top_level_nested_and_mapping_proxy() -> None:
    top_hidden = MappingProxyType(
        {
            "hidden_pools": MappingProxyType(
                {
                    "cursor/included": "  hide\tthis\nnow  ",
                    "cursor/auto\n": "must be skipped",
                    "agy": True,
                    "/bad": "missing provider",
                    123: "non-string key",
                    "codex": " \x00\n\x7f ",
                }
            )
        }
    )
    assert hidden_pool_rules(top_hidden) == [
        ("cursor", "total", "hide this now"),
        ("antigravity", None, "hidden by operator"),
        ("codex", None, "hidden by operator"),
    ]

    nested_excluded = MappingProxyType(
        {
            "excluded_pools": None,
            "analysis": MappingProxyType(
                {
                    "excluded_pools": MappingProxyType(
                        {
                            "github-copilot/cursor-grok": "skip\r\nfor\x1b[0mnow",
                            "codex/auto": 42,
                            "bad/pool\n": "fail closed",
                            False: "skip non-str key",
                        }
                    )
                }
            ),
        }
    )
    assert excluded_pool_rules(nested_excluded) == [
        ("copilot", "grok_bot", "skip for [0mnow"),
        ("codex", "auto", "excluded by operator"),
    ]

    top_excluded_precedence = MappingProxyType(
        {
            "excluded_pools": MappingProxyType({"cursor": "top level"}),
            "analysis": MappingProxyType({"excluded_pools": MappingProxyType({"codex": "nested"})}),
        }
    )
    assert excluded_pool_rules(top_excluded_precedence) == [("cursor", None, "top level")]

    empty_top_excluded = MappingProxyType(
        {
            "excluded_pools": MappingProxyType({}),
            "analysis": MappingProxyType({"excluded_pools": MappingProxyType({"codex": "nested"})}),
        }
    )
    assert excluded_pool_rules(empty_top_excluded) == []


@pytest.mark.parametrize(
    ("config", "section"),
    [
        (None, "hidden_pools"),
        (["cursor"], "hidden_pools"),
        ("hidden_pools", "hidden_pools"),
        ({"hidden_pools": ["cursor"]}, "hidden_pools"),
        ({"hidden_pools": {"cursor": "hide"}}, ""),
        ({"hidden_pools": {"cursor": "hide"}}, None),
        ({"hidden_pools": {"cursor": "hide"}}, 123),
        ({"analysis": ["excluded_pools"]}, "excluded_pools"),
        ({"analysis": {"excluded_pools": ["codex"]}}, "excluded_pools"),
    ],
)
def test_pool_rules_invalid_config_or_section(config: Any, section: Any) -> None:
    assert pool_rules(config, section) == []


def test_pool_rules_custom_section_defaults_to_excluded_reason() -> None:
    assert pool_rules({"custom_pools": {"cursor/other": ""}}, "custom_pools") == [
        ("cursor", "third_party", "excluded by operator")
    ]


@pytest.mark.parametrize(
    ("provider", "pool_family", "rule_provider", "rule_family", "expected"),
    [
        ("cursor", "auto", "cursor", "auto", True),
        ("cursor", "included", "cursor", "TOTAL", True),
        ("github-copilot", "Cursor-Grok", "copilot", "grok_bot", True),
        ("agy", "gemini", "antigravity", None, True),
        ("agy", None, "antigravity", None, True),
        ("cursor", "auto", "codex", "auto", False),
        ("cursor", "auto", "cursor", "total", False),
        ("cursor", None, "cursor", "auto", False),
        ("cursor", None, "cursor", "   ", False),
        ("cursor", "auto\n", "cursor", "auto", False),
        ("cursor", "auto", "cursor", "auto\n", False),
        ("cursor\n", "auto", "cursor", "auto", False),
        ("cursor", "auto", "cursor\x1b[31m", "auto", False),
        ("", "auto", "", "auto", False),
        ("   ", "auto", "cursor", "auto", False),
        (123, "auto", "cursor", "auto", False),
        ("cursor", "auto", 123, "auto", False),
        ("cursor", "auto", "cursor", 123, False),
        ("cursor", 123, "cursor", "auto", False),
        ("cursor", True, "cursor", "true", False),
        ("cursor", None, "cursor", [], False),
    ],
)
def test_window_matches_rule_and_fail_closed(
    provider: Any,
    pool_family: Any,
    rule_provider: Any,
    rule_family: Any,
    expected: bool,
) -> None:
    assert window_matches_rule(provider, pool_family, rule_provider, rule_family) is expected
