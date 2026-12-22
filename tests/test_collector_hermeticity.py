"""Contract tests keeping collector lists in tests aligned with the runner and config."""

from __future__ import annotations

import ast
from pathlib import Path
from typing import Any

import pytest

from aiuse.collectors import runner
from aiuse.config import KNOWN_COLLECTOR_KEYS

_TESTS_DIR = Path(__file__).resolve().parent
_RUNNER_PATH = _TESTS_DIR.parent / "src" / "aiuse" / "collectors" / "runner.py"
_STALE_LIST_NAMES = frozenset({"_COLLECTORS", "_ALL_COLLECTORS"})
_HERMETIC_TEST_FILES = ("test_reset_carry_forward.py", "test_aiuse_version.py")


def _runner_enabled_collector_names() -> set[str]:
    tree = ast.parse(_RUNNER_PATH.read_text(encoding="utf-8"), filename=str(_RUNNER_PATH))
    names: set[str] = set()
    for node in tree.body:
        if not (isinstance(node, ast.FunctionDef) and node.name in {"run_collectors", "_run_collectors"}):
            continue
        for child in ast.walk(node):
            if isinstance(child, ast.Call) and isinstance(child.func, ast.Name) and child.func.id == "_enabled":
                assert len(child.args) >= 2, f"_enabled() call at line {child.lineno} missing collector name argument"
                arg = child.args[1]
                assert isinstance(arg, ast.Constant) and isinstance(arg.value, str), (
                    f"expected string literal collector name in _enabled() at line {child.lineno}"
                )
                names.add(arg.value)
    return names


def _module_level_assigned_names(tree: ast.Module) -> set[str]:
    assigned: set[str] = set()
    for node in tree.body:
        if isinstance(node, ast.Assign):
            for target in node.targets:
                if isinstance(target, ast.Name):
                    assigned.add(target.id)
        elif isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name):
            assigned.add(node.target.id)
    return assigned


def _imports_known_collector_keys(tree: ast.Module) -> bool:
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and node.module == "aiuse.config":
            if any(alias.name == "KNOWN_COLLECTOR_KEYS" for alias in node.names):
                return True
    return False


def test_every_runner_enabled_collector_is_in_known_collector_keys() -> None:
    enabled_names = _runner_enabled_collector_names()
    assert enabled_names, "expected at least one _enabled() collector check in runner.py"
    missing = enabled_names - KNOWN_COLLECTOR_KEYS
    assert not missing, f"runner.py _enabled() collectors missing from KNOWN_COLLECTOR_KEYS: {sorted(missing)}"


def test_disabling_known_collector_keys_starts_no_real_collectors(monkeypatch: pytest.MonkeyPatch) -> None:
    collect_attrs = [
        name for name in sorted(vars(runner)) if name.startswith("collect_") and callable(getattr(runner, name))
    ]
    assert collect_attrs, "expected collect_* callables on aiuse.collectors.runner"
    for attr in collect_attrs:

        def _fail(*_args: Any, _attr: str = attr, **_kwargs: Any) -> list[Any]:
            pytest.fail(f"collector {_attr} must not run when disabled")

        monkeypatch.setattr(runner, attr, _fail)

    snapshot = runner.run_collectors({"collectors": {name: {"enabled": False} for name in KNOWN_COLLECTOR_KEYS}})
    assert snapshot.accounts == []
    assert snapshot.collector_errors == []
    assert snapshot.uninstalled_tools == []


def test_no_stale_test_collector_lists() -> None:
    for filename in _HERMETIC_TEST_FILES:
        path = _TESTS_DIR / filename
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        stale = _module_level_assigned_names(tree) & _STALE_LIST_NAMES
        assert not stale, f"{filename} must not define hardcoded collector list constant(s): {sorted(stale)}"
        assert _imports_known_collector_keys(tree), f"{filename} must import KNOWN_COLLECTOR_KEYS from aiuse.config"
