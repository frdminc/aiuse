"""The module delegates to Homebrew only once that install has the caam collector."""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any

from aiuse import homebrew_formula as hf


def _formula(root: Path, *, with_caam: bool, command: str = "aiuse") -> Path:
    binary = root / "bin" / command
    binary.parent.mkdir(parents=True)
    binary.write_text("#!/bin/sh\n", encoding="utf-8")
    binary.chmod(0o755)
    if with_caam:
        module = root / "libexec/lib/python3.14/site-packages/aiuse/collectors"
        module.mkdir(parents=True)
        (module / "caam.py").write_text("# collector\n", encoding="utf-8")
    return binary


def test_formula_command_missing_when_collector_absent(tmp_path: Path):
    prefix = tmp_path / "opt" / "aiuse"
    _formula(prefix, with_caam=False)
    assert hf.formula_command(str(tmp_path / "aiuse"), (prefix,)) is None


def test_formula_command_present_when_collector_installed(tmp_path: Path):
    prefix = tmp_path / "opt" / "aiuse"
    binary = _formula(prefix, with_caam=True)
    assert hf.formula_command("/Users/someone/.local/bin/aiuse", (prefix,)) == binary


def test_formula_command_ignores_other_entrypoints(tmp_path: Path):
    prefix = tmp_path / "opt" / "aiuse"
    _formula(prefix, with_caam=True)
    assert hf.formula_command("python", (prefix,)) is None


def test_status_line_reports_each_state(tmp_path: Path):
    missing = tmp_path / "missing"
    assert hf.formula_status_line((missing,)) == "Homebrew formula: not installed"

    bare = tmp_path / "bare"
    _formula(bare, with_caam=False)
    assert "no caam collector" in hf.formula_status_line((bare,))

    full = tmp_path / "full"
    _formula(full, with_caam=True)
    assert "includes the caam collector" in hf.formula_status_line((full,))


def test_prefer_skips_under_pytest(monkeypatch, tmp_path: Path):
    prefix = tmp_path / "opt" / "aiuse"
    _formula(prefix, with_caam=True)
    monkeypatch.setattr(hf, "FORMULA_PREFIXES", (prefix,))
    monkeypatch.setenv("PYTEST_CURRENT_TEST", "tests/test_homebrew_formula.py::test")
    called: list[list[str]] = []
    monkeypatch.setattr(hf.os, "execv", lambda *_a: called.append(["exec"]))
    hf.prefer_homebrew_formula()
    assert called == []


def test_prefer_execs_formula_when_not_under_pytest(monkeypatch, tmp_path: Path):
    prefix = tmp_path / "opt" / "aiuse"
    binary = _formula(prefix, with_caam=True)
    monkeypatch.setattr(hf, "FORMULA_PREFIXES", (prefix,))
    monkeypatch.delenv("PYTEST_CURRENT_TEST", raising=False)
    monkeypatch.delenv("AIUSE_SKIP_HOMEBREW_FORMULA", raising=False)
    monkeypatch.setattr(hf.sys, "argv", [str(tmp_path / "pipx" / "aiuse"), "--version"])
    seen: list[tuple[str, list[str]]] = []

    def fake_exec(path: str, argv: list[str]) -> None:
        seen.append((path, argv))

    monkeypatch.setattr(hf.os, "execv", fake_exec)
    hf.prefer_homebrew_formula()
    assert seen == [(os.fspath(binary), [os.fspath(binary), "--version"])]


def test_prefer_stays_when_already_the_formula(monkeypatch, tmp_path: Path):
    prefix = tmp_path / "opt" / "aiuse"
    binary = _formula(prefix, with_caam=True)
    monkeypatch.setattr(hf, "FORMULA_PREFIXES", (prefix,))
    monkeypatch.delenv("PYTEST_CURRENT_TEST", raising=False)
    monkeypatch.setattr(hf.sys, "argv", [str(binary), "--version"])
    monkeypatch.setattr(hf.os, "execv", lambda *_a: (_ for _ in ()).throw(AssertionError("exec")))
    hf.prefer_homebrew_formula()


def test_reexec_target_when_module_file_deleted_or_cellar_upgraded(monkeypatch, tmp_path: Path):
    cellar_old = tmp_path / "Cellar" / "aiuse" / "3.7.2"
    cellar_new = tmp_path / "Cellar" / "aiuse" / "3.8.0"
    old_mod = cellar_old / "libexec/lib/python3.14/site-packages/aiuse/watch.py"
    old_mod.parent.mkdir(parents=True)
    old_mod.write_text("# old\n", encoding="utf-8")
    new_bin = _formula(cellar_new, with_caam=True)

    opt_dir = tmp_path / "opt"
    opt_dir.mkdir(parents=True)
    prefix = opt_dir / "aiuse"
    prefix.symlink_to(cellar_new)

    monkeypatch.delenv("PYTEST_CURRENT_TEST", raising=False)
    monkeypatch.delenv("AIUSE_SKIP_HOMEBREW_FORMULA", raising=False)

    # Old Cellar still exists on disk, but opt/aiuse points to 3.8.0
    assert hf.reexec_target(old_mod, argv0="aiuse", prefixes=(prefix,)) == prefix / "bin" / "aiuse"

    # Old Cellar was unlinked by brew upgrade
    old_mod.unlink()
    assert hf.reexec_target(old_mod, argv0="aiuse", prefixes=(prefix,)) == prefix / "bin" / "aiuse"

    # Running from the current 3.8.0 Cellar does not re-exec
    new_mod = cellar_new / "libexec/lib/python3.14/site-packages/aiuse/collectors/caam.py"
    assert hf.reexec_target(new_mod, argv0=str(new_bin), prefixes=(prefix,)) is None


def test_aiuse_test_script_skip_beats_a_caam_formula(monkeypatch, tmp_path: Path):
    """aiuse-test.sh runs .venv/bin/aiuse with the skip set; it must not exec."""
    prefix = tmp_path / "opt" / "aiuse"
    _formula(prefix, with_caam=True)
    monkeypatch.setattr(hf, "FORMULA_PREFIXES", (prefix,))
    monkeypatch.delenv("PYTEST_CURRENT_TEST", raising=False)
    monkeypatch.setenv("AIUSE_SKIP_HOMEBREW_FORMULA", "1")
    monkeypatch.setattr(hf.sys, "argv", [str(tmp_path / ".venv" / "bin" / "aiuse")])
    monkeypatch.setattr(hf.os, "execv", lambda *_a: (_ for _ in ()).throw(AssertionError("exec")))
    hf.prefer_homebrew_formula()


def test_python_dash_m_aiuse_stays_in_this_interpreter(monkeypatch, tmp_path: Path):
    """``python -m aiuse`` is an explicit choice of interpreter; never swap it out."""
    prefix = tmp_path / "opt" / "aiuse"
    _formula(prefix, with_caam=True)
    monkeypatch.setattr(hf.sys, "argv", ["python", "-m", "aiuse"])
    assert hf.formula_command("python", (prefix,)) is None


def test_executable_directory_rejected_by_formula_command_and_reexec(monkeypatch, tmp_path: Path):
    prefix = tmp_path / "opt" / "aiuse"
    fake_dir = prefix / "bin" / "aiuse"
    fake_dir.mkdir(parents=True)
    fake_dir.chmod(0o755)
    module = prefix / "libexec/lib/python3.14/site-packages/aiuse/collectors"
    module.mkdir(parents=True)
    (module / "caam.py").write_text("# collector\n", encoding="utf-8")

    assert hf.formula_command("aiuse", (prefix,)) is None

    monkeypatch.delenv("PYTEST_CURRENT_TEST", raising=False)
    monkeypatch.delenv("AIUSE_SKIP_HOMEBREW_FORMULA", raising=False)
    missing_mod = tmp_path / "gone.py"
    exe_dir = tmp_path / "standalone" / "aiuse"
    exe_dir.mkdir(parents=True)
    exe_dir.chmod(0o755)
    assert hf.reexec_target(missing_mod, argv0=str(exe_dir), prefixes=(tmp_path / "empty",)) is None


def test_formula_command_rejects_nul_and_non_str_argv0_and_bad_prefixes(tmp_path: Path):
    prefix = tmp_path / "opt" / "aiuse"
    binary = _formula(prefix, with_caam=True)

    bad_argv0: Any = 123
    assert hf.formula_command(bad_argv0, (prefix,)) is None
    assert hf.formula_command("", (prefix,)) is None
    assert hf.formula_command("aiuse\x00extra", (prefix,)) is None

    bad_prefixes: Any = ("not-a-path", Path("bad\x00prefix"), prefix)
    assert hf.formula_command("aiuse", bad_prefixes) == binary


def test_oserror_during_is_file_and_glob_in_command_and_status(monkeypatch, tmp_path: Path):
    first = tmp_path / "first"
    second = tmp_path / "second"
    _formula(first, with_caam=True)
    second_bin = _formula(second, with_caam=True)
    real_is_file = Path.is_file

    def fail_first_is_file(self: Path) -> bool:
        if first in self.parents or self == first:
            raise OSError("unreadable")
        return real_is_file(self)

    monkeypatch.setattr(Path, "is_file", fail_first_is_file)
    assert hf.formula_command("aiuse", (first, second)) == second_bin
    assert "includes the caam collector" in hf.formula_status_line((first, second))

    def fail_all_is_file(_self: Path) -> bool:
        raise OSError("unreadable")

    monkeypatch.setattr(Path, "is_file", fail_all_is_file)
    assert hf.formula_command("aiuse", (first,)) is None
    assert hf.formula_status_line((first,)) == "Homebrew formula: not installed"

    monkeypatch.setattr(Path, "is_file", real_is_file)

    def fail_glob(_self: Path, _pattern: str):
        raise OSError("permission denied")

    monkeypatch.setattr(Path, "glob", fail_glob)
    assert hf.formula_command("aiuse", (first,)) is None
    assert "no caam collector" in hf.formula_status_line((first,))

    def fail_has_caam(_prefix: Path) -> bool:
        raise OSError("permission denied")

    monkeypatch.setattr(hf, "_has_caam", fail_has_caam)
    assert hf.formula_status_line((first,)) == "Homebrew formula: not installed"


def test_prefer_handles_symlink_loop_runtime_error_and_execv_oserror(monkeypatch, tmp_path: Path):
    prefix = tmp_path / "opt" / "aiuse"
    binary = _formula(prefix, with_caam=True)
    monkeypatch.setattr(hf, "FORMULA_PREFIXES", (prefix,))
    monkeypatch.delenv("PYTEST_CURRENT_TEST", raising=False)
    monkeypatch.delenv("AIUSE_SKIP_HOMEBREW_FORMULA", raising=False)
    monkeypatch.setattr(hf.sys, "argv", [str(tmp_path / "pipx" / "aiuse"), "--status"])

    def fail_resolve(_self: Path) -> Path:
        raise RuntimeError("Symlink loop")

    monkeypatch.setattr(Path, "resolve", fail_resolve)

    seen: list[tuple[str, list[str]]] = []

    def fake_exec(path: str, argv: list[str]) -> None:
        seen.append((path, argv))

    monkeypatch.setattr(hf.os, "execv", fake_exec)
    hf.prefer_homebrew_formula()
    assert seen == [(os.fspath(binary), [os.fspath(binary), "--status"])]

    def fail_exec(_path: str, _argv: list[str]) -> None:
        raise OSError("exec failed")

    monkeypatch.setattr(hf.os, "execv", fail_exec)
    hf.prefer_homebrew_formula()


def test_reexec_handles_symlink_loop_and_invalid_inputs(monkeypatch, tmp_path: Path):
    cellar_old = tmp_path / "Cellar" / "aiuse" / "3.7.2"
    cellar_new = tmp_path / "Cellar" / "aiuse" / "3.8.0"
    old_mod = cellar_old / "libexec/lib/python3.14/site-packages/aiuse/watch.py"
    old_mod.parent.mkdir(parents=True)
    old_mod.write_text("# old\n", encoding="utf-8")
    _formula(cellar_new, with_caam=True)

    opt_dir = tmp_path / "opt"
    opt_dir.mkdir(parents=True)
    prefix = opt_dir / "aiuse"
    prefix.symlink_to(cellar_new)

    monkeypatch.delenv("PYTEST_CURRENT_TEST", raising=False)
    monkeypatch.delenv("AIUSE_SKIP_HOMEBREW_FORMULA", raising=False)

    assert hf.reexec_target("bad\x00mod.py", argv0="aiuse", prefixes=(prefix,)) is None
    bad_mod: Any = 123
    assert hf.reexec_target(bad_mod, argv0="aiuse", prefixes=(prefix,)) is None

    missing_mod = tmp_path / "gone.py"
    assert hf.reexec_target(missing_mod, argv0="aiuse\x00bad", prefixes=(tmp_path / "empty",)) is None
    bad_argv0: Any = 123
    assert hf.reexec_target(missing_mod, argv0=bad_argv0, prefixes=(tmp_path / "empty",)) is None

    def fail_resolve(_self: Path) -> Path:
        raise RuntimeError("Symlink loop")

    monkeypatch.setattr(Path, "resolve", fail_resolve)
    assert hf.reexec_target(old_mod, argv0="aiuse", prefixes=(prefix,)) == prefix / "bin" / "aiuse"

    def fail_exists(_self: Path) -> bool:
        raise PermissionError("unreadable")

    monkeypatch.setattr(Path, "exists", fail_exists)
    assert hf.reexec_target(old_mod, argv0="aiuse", prefixes=(prefix,)) is None


def test_prefer_skips_lexical_self_reexec_on_symlink_loop(monkeypatch):
    argv0 = "/opt/homebrew/opt/aiuse/bin/aiuse"
    target = Path(argv0)
    monkeypatch.setattr(hf, "formula_command", lambda _argv0: target)
    monkeypatch.delenv("PYTEST_CURRENT_TEST", raising=False)
    monkeypatch.delenv("AIUSE_SKIP_HOMEBREW_FORMULA", raising=False)
    monkeypatch.setattr(hf.sys, "argv", [argv0, "--status"])

    def fail_resolve(_self: Path) -> Path:
        raise RuntimeError("Symlink loop")

    monkeypatch.setattr(Path, "resolve", fail_resolve)
    monkeypatch.setattr(hf.os, "execv", lambda *_a: (_ for _ in ()).throw(AssertionError("exec")))
    hf.prefer_homebrew_formula()


def test_reexec_skips_lexical_self_reexec_on_symlink_loop(monkeypatch, tmp_path: Path):
    cellar_new = tmp_path / "Cellar" / "aiuse" / "3.8.0"
    current_mod = cellar_new / "libexec/lib/python3.14/site-packages/aiuse/watch.py"
    current_mod.parent.mkdir(parents=True)
    current_mod.write_text("# current\n", encoding="utf-8")
    _formula(cellar_new, with_caam=True)

    monkeypatch.delenv("PYTEST_CURRENT_TEST", raising=False)
    monkeypatch.delenv("AIUSE_SKIP_HOMEBREW_FORMULA", raising=False)

    def fail_resolve(_self: Path) -> Path:
        raise RuntimeError("Symlink loop")

    monkeypatch.setattr(Path, "resolve", fail_resolve)
    assert hf.reexec_target(current_mod, argv0="aiuse", prefixes=(cellar_new,)) is None
