"""--include / --exclude: per-run provider selection overriding config.toml."""

import pytest

from aiuse import cli
from aiuse.collectors.runner import run_collectors
from aiuse.config import canonical_disabled_services, collection_policy_fingerprint
from aiuse.models import AccountUsage, BillingKind, QuotaWindow
from aiuse.provider_select import (
    SELECTION_KEY,
    blocked_reason,
    get_selection,
    known_providers,
    matches,
    reenabled_providers,
    set_selection,
    split_known,
    split_patterns,
    with_include,
)


def _account(provider: str) -> AccountUsage:
    return AccountUsage(
        source="tokscale",
        provider=provider,
        billing_kind=BillingKind.SUBSCRIPTION_WINDOW,
        windows=[QuotaWindow(label="quota", used_percent=10)],
    )


def _selected(include=(), exclude=(), **config):
    config = dict(config)
    set_selection(config, split_patterns(include), split_patterns(exclude))
    return config


def test_split_patterns_flattens_repeats_and_commas():
    assert split_patterns(["Claude, codex", "oc-*,claude", ""]) == ["claude", "codex", "oc-*"]


def test_literals_match_ids_aliases_and_display_names():
    assert matches("antigravity", "agy")
    assert matches("opencode-go", "oc-go")
    assert matches("opencode-go", "opencode-go")
    assert not matches("opencode-go", "oc-zen")


def test_globs_match_id_or_display_name_but_not_aliases():
    assert matches("antigravity", "anti*")
    assert matches("opencode-zen", "opencode-*")
    assert matches("claude", "CLAUDE*")
    # "oc-zen" and "chatgpt" are aliases: a glob must not reach providers through them.
    assert not matches("opencode-zen", "oc-*")
    assert not matches("codex", "chat*")


def test_include_overrides_config_disable_and_exclude_wins():
    config = _selected(
        include=["grok", "claude"],
        exclude=["claude"],
        disabled_services={"grok": "vendor shelved", "copilot": "unused"},
    )
    assert canonical_disabled_services(config) == {"copilot": "unused"}
    assert blocked_reason(config, "grok") is None
    assert blocked_reason(config, "claude") is not None
    # --include adds; it never drops a provider it does not name.
    assert blocked_reason(config, "codex") is None


def test_exclude_adds_to_config_disables_without_replacing_them():
    config = _selected(exclude=["cursor"], disabled_services={"grok": "vendor shelved"})
    included, excluded = split_known(config)
    assert {"grok", "cursor"} <= set(excluded)
    assert "claude" in included


def test_fingerprint_changes_only_when_a_flag_is_given():
    plain = {"disabled_services": {"grok": "x"}}
    assert collection_policy_fingerprint(plain) == collection_policy_fingerprint(_selected(**plain))
    assert collection_policy_fingerprint(plain) != collection_policy_fingerprint(_selected(exclude=["claude"], **plain))


def _run_only(monkeypatch, *names, **config):
    """run_collectors with exactly these collectors on (a real collector must never run in a test)."""
    import aiuse.collectors.runner as runner

    monkeypatch.setattr(runner, "_enabled", lambda _cfg, name: name in names)
    return run_collectors(config)


def test_run_collectors_include_adds_and_exclude_removes_even_unregistered_providers(monkeypatch):
    import aiuse.collectors.runner as runner

    monkeypatch.setattr(
        runner,
        "collect_tokscale",
        lambda **_kw: [_account("claude"), _account("codex"), _account("newvendor")],
    )
    added = _run_only(monkeypatch, "tokscale", **_selected(include=["claude"]))
    assert [a.provider for a in added.accounts] == ["claude", "codex", "newvendor"]
    removed = _run_only(monkeypatch, "tokscale", **_selected(exclude=["new*"]))
    assert [a.provider for a in removed.accounts] == ["claude", "codex"]
    # The flags are not operator disables: they are not reported as such.
    assert removed.disabled_services == {}


def test_include_runs_collector_the_config_disabled(monkeypatch):
    import aiuse.collectors.runner as runner

    monkeypatch.setattr(runner, "collect_grok", lambda **_kw: [_account("grok")])
    shelved = {"disabled_services": {"grok": "shelved"}}
    assert _run_only(monkeypatch, "grok_billing", **shelved).accounts == []
    revived = _run_only(monkeypatch, "grok_billing", **_selected(include=["grok"], **shelved))
    assert [a.provider for a in revived.accounts] == ["grok"]
    assert revived.disabled_services == {}


def _write_config(tmp_path, monkeypatch, text):
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))
    path = tmp_path / "aiuse" / "config.toml"
    path.parent.mkdir()
    path.write_text(text, encoding="utf-8")


def _no_collect(monkeypatch):
    def fail(_config):
        raise AssertionError("collectors should not run")

    monkeypatch.setattr(cli, "run_collectors", fail)


def test_show_flags_print_comma_lists_without_collecting(monkeypatch, tmp_path, capsys):
    _write_config(tmp_path, monkeypatch, '[disabled_services]\ngrok = "shelved"\n')
    _no_collect(monkeypatch)
    assert cli.main(["--show-excluded"]) == 0
    assert "grok" in capsys.readouterr().out.strip().split(",")
    assert cli.main(["--exclude", "claude", "--show-included"]) == 0
    included = capsys.readouterr().out.strip().split(",")
    assert "codex" in included
    assert "claude" not in included and "grok" not in included


def test_show_included_list_previews_it_as_an_include(monkeypatch, tmp_path, capsys):
    _write_config(tmp_path, monkeypatch, '[disabled_services]\ngrok = "shelved"\n')
    _no_collect(monkeypatch)
    assert cli.main(["--exclude", "codex", "--show-included", "grok,cod*"]) == 0
    shown = capsys.readouterr().out.strip().split(",")
    assert "grok" in shown  # added by the LIST
    assert "claude" in shown  # still there: the LIST adds, it does not replace
    assert "codex" not in shown  # --exclude still wins


def test_both_show_flags_are_labelled(monkeypatch, tmp_path, capsys):
    _write_config(tmp_path, monkeypatch, '[disabled_services]\ngrok = "shelved"\n')
    _no_collect(monkeypatch)
    assert cli.main(["--include", "grok", "--exclude", "claude", "--show-included", "--show-excluded"]) == 0
    lines = capsys.readouterr().out.splitlines()
    included = lines[0].removeprefix("included: ").split(",")
    excluded = lines[1].removeprefix("excluded: ").split(",")
    assert lines[0].startswith("included: ") and lines[1].startswith("excluded: ")
    assert "grok" in included and "grok" not in excluded
    assert "claude" in excluded and "claude" not in included


def test_unmatched_pattern_warns_and_empty_list_is_an_error(monkeypatch, tmp_path, capsys):
    _write_config(tmp_path, monkeypatch, "")
    _no_collect(monkeypatch)
    assert cli.main(["--include", "claud", "--show-included"]) == 0
    assert "matches no known provider" in capsys.readouterr().err
    with pytest.raises(SystemExit):
        cli.main(["--include", " , ", "--show-included"])


def test_serve_and_sample_reject_selection(monkeypatch, tmp_path, capsys):
    _write_config(tmp_path, monkeypatch, "")
    assert cli.main(["--include", "claude", "--sample"]) == 2
    assert "do not apply" in capsys.readouterr().err


def test_watch_frame_with_a_selection_neither_reads_nor_writes_disk(monkeypatch):
    from aiuse import watch
    from aiuse.models import Snapshot, utcnow

    def touched(*_a, **_kw):
        raise AssertionError("a narrowed watch frame must stay screen-only")

    monkeypatch.setattr(watch, "_frame_from_disk", touched)
    monkeypatch.setattr(watch, "save_snapshot", touched)
    monkeypatch.setattr(watch.sampler, "collect_with_ledger", touched)
    monkeypatch.setattr(
        watch, "run_collectors", lambda _cfg: Snapshot(collected_at=utcnow(), accounts=[_account("claude")])
    )
    config = _selected(include=["claude"], analysis={"persist_snapshots": True})
    snapshot, _alerts = watch.collect_watch_frame(config, max_age=600)
    assert [a.provider for a in snapshot.accounts] == ["claude"]


def test_watch_all_providers_sweep_ignores_the_selection():
    from aiuse.watch import all_providers_config

    config = _selected(include=["claude"], exclude=["codex"], disabled_services={"grok": "shelved"})
    sweep = all_providers_config(config)
    assert "provider_selection" not in sweep and "disabled_services" not in sweep
    assert config["provider_selection"]["include"] == ["claude"]  # the live config is untouched


def test_split_patterns_handles_bare_strings_and_rejects_invalid_types():
    assert split_patterns(None) == []
    assert split_patterns("claude,codex") == ["claude", "codex"]
    assert split_patterns(b"claude,codex") == []
    assert split_patterns(bytearray(b"ab")) == []
    assert split_patterns(memoryview(b"ab")) == []
    assert split_patterns({"claude": 1}) == []
    assert split_patterns(123) == []


@pytest.mark.parametrize(
    ("provider", "pattern"),
    [
        ("", "claude"),
        ("", "*"),
        ("   ", "claude"),
        ("   ", "*"),
        ("claude", ""),
        ("claude", "   "),
        (None, "claude"),
        (123, "claude"),
        ("claude", None),
        ("claude", 123),
    ],
)
def test_matches_rejects_empty_whitespace_and_non_string_inputs(provider, pattern):
    assert not matches(provider, pattern)


@pytest.mark.parametrize("config", [[], 123, True])
def test_get_selection_rejects_non_mapping_config(config):
    assert get_selection(config) == ([], [])


@pytest.mark.parametrize(
    ("selection", "expected"),
    [
        ({"include": "claude", "exclude": "codex"}, ([], [])),
        ({"include": 123, "exclude": True}, ([], [])),
        ({"include": {"a": 1}, "exclude": b"claude"}, ([], [])),
        (
            {"include": ["claude", True, False, None, "   ", "codex"], "exclude": ("grok", None)},
            (["claude", "codex"], ["grok"]),
        ),
        (
            {"include": [b"codex", {"a": 1}, 123, "claude"], "exclude": ()},
            (["claude"], []),
        ),
        ("invalid", ([], [])),
    ],
)
def test_get_selection_coerces_only_pattern_sequences(selection, expected):
    assert get_selection({SELECTION_KEY: selection}) == expected


@pytest.mark.parametrize("config", [[], 123, True, "bad", None])
def test_config_helpers_handle_non_mapping_config(config):
    assert reenabled_providers(config) == []
    assert known_providers(config) == known_providers()
    assert split_known(config) == split_known({})
    assert with_include(config, ["grok"]) == {SELECTION_KEY: {"include": ["grok"], "exclude": []}}
