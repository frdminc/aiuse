"""Tests for collectors.base.run_json recovery when stdout is not clean JSON."""

from __future__ import annotations

import json
import math
import os
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from aiuse.collectors.base import (
    _MAX_TIMEOUT,
    _MIN_TIMEOUT,
    DEFAULT_RUN_TIMEOUT,
    CollectorError,
    CollectorTimeout,
    _safe_timeout,
    probe_output,
    run_json,
    which_all,
)


def _fake_run(stdout: str, *, returncode: int = 0):
    def _run(argv, **kwargs):  # noqa: ARG001
        return SimpleNamespace(stdout=stdout, stderr="", returncode=returncode)

    return _run


def test_clean_json_object(monkeypatch):
    monkeypatch.setattr("aiuse.collectors.base.subprocess.run", _fake_run('{"a": 1}'))
    assert run_json(["tool"]) == {"a": 1}


def test_clean_json_array(monkeypatch):
    monkeypatch.setattr("aiuse.collectors.base.subprocess.run", _fake_run("[1, 2]"))
    assert run_json(["tool"]) == [1, 2]


def test_banner_then_payload_prefers_full_array_not_bracketed_number(monkeypatch):
    # Bug: first candidate was `[1]` from "Fetched [1] provider".
    stdout = 'Fetched [1] provider\n[{"a": 1}]'
    monkeypatch.setattr("aiuse.collectors.base.subprocess.run", _fake_run(stdout))
    assert run_json(["tool"]) == [{"a": 1}]


def test_concatenated_json_prefers_larger_trailing_payload(monkeypatch):
    stdout = '{"warning": "x"}\n[{"a": 1}]'
    monkeypatch.setattr("aiuse.collectors.base.subprocess.run", _fake_run(stdout))
    assert run_json(["tool"]) == [{"a": 1}]


def test_banner_then_single_json_value_still_works(monkeypatch):
    stdout = 'note: ok\n{"ok": true}'
    monkeypatch.setattr("aiuse.collectors.base.subprocess.run", _fake_run(stdout))
    assert run_json(["tool"]) == {"ok": True}


def test_trailing_noise_after_json_keeps_longest_value(monkeypatch):
    # raw_decode stops at end of value; remaining non-JSON text is ok if we
    # pick the longest successful decode.
    stdout = '[{"a": 1}]\ntrailing junk'
    monkeypatch.setattr("aiuse.collectors.base.subprocess.run", _fake_run(stdout))
    assert run_json(["tool"]) == [{"a": 1}]


def test_banner_noise_only_raises(monkeypatch):
    # No `{`/`[` that form a complete value — must not invent a payload.
    monkeypatch.setattr(
        "aiuse.collectors.base.subprocess.run",
        _fake_run("Fetched 1 provider\nnot json at all { unclosed"),
    )
    with pytest.raises(CollectorError, match="invalid JSON|no JSON"):
        run_json(["tool"])


def test_empty_stdout_raises(monkeypatch):
    monkeypatch.setattr("aiuse.collectors.base.subprocess.run", _fake_run(""))
    with pytest.raises(CollectorError, match="no JSON"):
        run_json(["tool"])


def test_json_loads_path_still_used_for_clean_output(monkeypatch):
    """Ensure we still take the fast path (no need to exercise candidates)."""
    payload = {"nested": [1, 2, {"x": True}]}
    monkeypatch.setattr(
        "aiuse.collectors.base.subprocess.run",
        _fake_run(json.dumps(payload)),
    )
    assert run_json(["tool"]) == payload


def test_run_json_passes_stdin_devnull(monkeypatch):
    """Collectors must not inherit the TTY (caut raw-mode / echo-off bug)."""
    import subprocess

    seen: dict[str, object] = {}

    def _run(argv, **kwargs):  # noqa: ARG001
        seen.update(kwargs)
        return SimpleNamespace(stdout='{"ok": true}', stderr="", returncode=0)

    monkeypatch.setattr("aiuse.collectors.base.subprocess.run", _run)
    assert run_json(["tool"]) == {"ok": True}
    assert seen.get("stdin") is subprocess.DEVNULL


def test_run_json_detaches_children_from_the_terminal(monkeypatch):
    """No stdin and a new session: a child cannot open /dev/tty and leave it raw."""
    seen: dict[str, object] = {}

    def _run(argv, **kwargs):  # noqa: ARG001
        seen.update(kwargs)
        return SimpleNamespace(stdout="{}", stderr="", returncode=0)

    monkeypatch.setattr("aiuse.collectors.base.subprocess.run", _run)
    assert run_json(["tool"]) == {}
    assert seen["stdin"] == subprocess.DEVNULL
    assert seen["start_new_session"] is True


def test_probe_output_is_detached_and_swallows_failure(monkeypatch):
    seen: dict[str, object] = {}

    def _run(argv, **kwargs):  # noqa: ARG001
        seen.update(kwargs)
        return SimpleNamespace(stdout="out ", stderr="err", returncode=1)

    monkeypatch.setattr("aiuse.collectors.base.subprocess.run", _run)
    assert probe_output(["tool", "--help"]) == "out err"
    assert seen["stdin"] == subprocess.DEVNULL
    assert seen["start_new_session"] is True

    def _boom(argv, **kwargs):  # noqa: ARG001
        raise subprocess.TimeoutExpired(argv, 1)

    monkeypatch.setattr("aiuse.collectors.base.subprocess.run", _boom)
    assert probe_output(["tool", "--help"]) == ""


_INVALID_TIMEOUTS: list[Any] = [
    True,
    False,
    "10",
    None,
    [],
    float("nan"),
    float("inf"),
    float("-inf"),
    0,
    0.0,
    -0.0,
    -1.5,
    10**400,
]


@pytest.mark.parametrize("bad_timeout", _INVALID_TIMEOUTS)
def test_safe_timeout_rejects_invalid_values(bad_timeout: Any):
    result = _safe_timeout(bad_timeout, 5.0)
    assert result == 5.0
    assert math.copysign(1.0, result) == 1.0


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        (0.001, _MIN_TIMEOUT),
        (0.09, _MIN_TIMEOUT),
        (0.1, 0.1),
        (10, 10.0),
        (12.5, 12.5),
        (3600.0, 3600.0),
        (3600.1, _MAX_TIMEOUT),
        (1e9, _MAX_TIMEOUT),
    ],
)
def test_safe_timeout_clamps_positive_finite_values(raw: float, expected: float):
    result = _safe_timeout(raw, 5.0)
    assert result == expected
    assert isinstance(result, float)


@pytest.mark.parametrize("bad_timeout", _INVALID_TIMEOUTS)
def test_run_json_sanitizes_invalid_timeout_and_sets_utf8_replace(monkeypatch, bad_timeout: Any):
    seen: dict[str, object] = {}

    def _run(argv, **kwargs):  # noqa: ARG001
        seen.update(kwargs)
        return SimpleNamespace(stdout='{"ok": true}', stderr="", returncode=0)

    monkeypatch.setattr("aiuse.collectors.base.subprocess.run", _run)
    assert run_json(["tool"], timeout=bad_timeout) == {"ok": True}
    assert seen["timeout"] == DEFAULT_RUN_TIMEOUT
    assert seen["encoding"] == "utf-8"
    assert seen["errors"] == "replace"


@pytest.mark.parametrize(
    ("raw_timeout", "expected"),
    [
        (0.001, _MIN_TIMEOUT),
        (99999.0, _MAX_TIMEOUT),
        (12.5, 12.5),
    ],
)
def test_run_json_clamps_timeout_and_reports_effective_timeout(monkeypatch, raw_timeout: float, expected: float):
    seen: dict[str, object] = {}

    def _run(argv, **kwargs):
        seen.update(kwargs)
        raise subprocess.TimeoutExpired(argv, kwargs["timeout"])

    monkeypatch.setattr("aiuse.collectors.base.subprocess.run", _run)
    with pytest.raises(CollectorTimeout, match=f"timed out after {expected}s: tool"):
        run_json(["tool"], timeout=raw_timeout)
    assert seen["timeout"] == expected


def test_run_json_timeout_message_uses_default_for_nan(monkeypatch):
    def _run(argv, **kwargs):
        raise subprocess.TimeoutExpired(argv, kwargs["timeout"])

    monkeypatch.setattr("aiuse.collectors.base.subprocess.run", _run)
    with pytest.raises(CollectorTimeout, match=f"timed out after {DEFAULT_RUN_TIMEOUT}s: tool"):
        run_json(["tool"], timeout=float("nan"))


@pytest.mark.parametrize("bad_timeout", _INVALID_TIMEOUTS)
def test_probe_output_sanitizes_invalid_timeout_and_sets_utf8_replace(monkeypatch, bad_timeout: Any):
    seen: dict[str, object] = {}

    def _run(argv, **kwargs):  # noqa: ARG001
        seen.update(kwargs)
        return SimpleNamespace(stdout="ok", stderr="", returncode=0)

    monkeypatch.setattr("aiuse.collectors.base.subprocess.run", _run)
    assert probe_output(["tool"], timeout=bad_timeout) == "ok"
    assert seen["timeout"] == 5.0
    assert seen["encoding"] == "utf-8"
    assert seen["errors"] == "replace"


@pytest.mark.parametrize(
    ("raw_timeout", "expected"),
    [
        (0.001, _MIN_TIMEOUT),
        (99999.0, _MAX_TIMEOUT),
        (2.5, 2.5),
    ],
)
def test_probe_output_clamps_timeout(monkeypatch, raw_timeout: float, expected: float):
    seen: dict[str, object] = {}

    def _run(argv, **kwargs):  # noqa: ARG001
        seen.update(kwargs)
        return SimpleNamespace(stdout="ok", stderr="", returncode=0)

    monkeypatch.setattr("aiuse.collectors.base.subprocess.run", _run)
    assert probe_output(["tool"], timeout=raw_timeout) == "ok"
    assert seen["timeout"] == expected


def test_run_json_empty_argv_raises(monkeypatch):
    def _fail(*args, **kwargs):  # noqa: ARG001
        pytest.fail("subprocess.run must not be called for empty argv")

    monkeypatch.setattr("aiuse.collectors.base.subprocess.run", _fail)
    with pytest.raises(CollectorError, match="^empty command$"):
        run_json([])


def test_probe_output_empty_argv_returns_empty(monkeypatch):
    def _fail(*args, **kwargs):  # noqa: ARG001
        pytest.fail("subprocess.run must not be called for empty argv")

    monkeypatch.setattr("aiuse.collectors.base.subprocess.run", _fail)
    assert probe_output([]) == ""


def test_run_json_file_not_found_raises_collector_error(monkeypatch):
    def _run(argv, **kwargs):  # noqa: ARG001
        raise FileNotFoundError(2, "No such file or directory", argv[0])

    monkeypatch.setattr("aiuse.collectors.base.subprocess.run", _run)
    with pytest.raises(CollectorError, match="command not found: missing-tool") as exc_info:
        run_json(["missing-tool"])
    assert not isinstance(exc_info.value, CollectorTimeout)


@pytest.mark.parametrize(
    "exc",
    [
        PermissionError("denied"),
        OSError("io error"),
        subprocess.SubprocessError("subproc failure"),
        ValueError("embedded null byte"),
        OverflowError("timeout overflow"),
    ],
)
def test_run_json_subprocess_errors_raise_collector_error(monkeypatch, exc: Exception):
    def _run(argv, **kwargs):  # noqa: ARG001
        raise exc

    monkeypatch.setattr("aiuse.collectors.base.subprocess.run", _run)
    with pytest.raises(CollectorError, match="command failed: tool") as exc_info:
        run_json(["tool"])
    assert not isinstance(exc_info.value, CollectorTimeout)


@pytest.mark.parametrize(
    "exc",
    [
        PermissionError("denied"),
        OSError("io error"),
        subprocess.SubprocessError("subproc failure"),
        ValueError("embedded null byte"),
        OverflowError("timeout overflow"),
    ],
)
def test_probe_output_subprocess_errors_return_empty(monkeypatch, exc: Exception):
    def _run(argv, **kwargs):  # noqa: ARG001
        raise exc

    monkeypatch.setattr("aiuse.collectors.base.subprocess.run", _run)
    assert probe_output(["tool"]) == ""


def test_run_json_real_subprocess_invalid_utf8_banner():
    argv = [sys.executable, "-c", r'import sys; sys.stdout.buffer.write(b"\xff\xfe banner\n{\"ok\": true}\n")']
    assert run_json(argv, timeout=5.0) == {"ok": True}


def test_run_json_real_subprocess_invalid_utf8_in_string():
    argv = [sys.executable, "-c", r'import sys; sys.stdout.buffer.write(b"{\"msg\": \"a\xffb\"}")']
    assert run_json(argv, timeout=5.0) == {"msg": "a\ufffdb"}


def test_probe_output_real_subprocess_invalid_utf8():
    argv = [
        sys.executable,
        "-c",
        r'import sys; sys.stdout.buffer.write(b"out\xff"); sys.stderr.buffer.write(b"err\xfe")',
    ]
    assert probe_output(argv, timeout=5.0) == "out\ufffderr\ufffd"


def test_run_json_json_loads_recursion_error_raises(monkeypatch):
    monkeypatch.setattr("aiuse.collectors.base.subprocess.run", _fake_run('{"ok": true}'))

    def _recurse(s):  # noqa: ARG001
        raise RecursionError("maximum recursion depth exceeded")

    monkeypatch.setattr("aiuse.collectors.base.json.loads", _recurse)
    with pytest.raises(CollectorError, match="invalid JSON"):
        run_json(["tool"])


def test_run_json_raw_decode_recursion_error_raises(monkeypatch):
    monkeypatch.setattr("aiuse.collectors.base.subprocess.run", _fake_run('banner { bad\n{"ok": true}'))

    class _FakeDecoder:
        def raw_decode(self, s):
            if s.startswith('{"ok"'):
                raise RecursionError("maximum recursion depth exceeded")
            raise json.JSONDecodeError("bad prefix", s, 0)

    monkeypatch.setattr("aiuse.collectors.base.json.JSONDecoder", _FakeDecoder)
    with pytest.raises(CollectorError, match="invalid JSON"):
        run_json(["tool"])


def test_run_json_json_loads_value_error_raises(monkeypatch):
    monkeypatch.setattr("aiuse.collectors.base.subprocess.run", _fake_run('{"ok": true}'))

    def _bad_value(s):  # noqa: ARG001
        raise ValueError("Exceeds the limit for integer string conversion")

    monkeypatch.setattr("aiuse.collectors.base.json.loads", _bad_value)
    with pytest.raises(CollectorError, match="invalid JSON"):
        run_json(["tool"])


def test_run_json_raw_decode_value_error_raises(monkeypatch):
    monkeypatch.setattr("aiuse.collectors.base.subprocess.run", _fake_run('banner\n{"ok": true}'))

    class _FakeDecoder:
        def raw_decode(self, s):  # noqa: ARG002
            raise ValueError("Exceeds the limit for integer string conversion")

    monkeypatch.setattr("aiuse.collectors.base.json.JSONDecoder", _FakeDecoder)
    with pytest.raises(CollectorError, match="invalid JSON"):
        run_json(["tool"])


@pytest.mark.parametrize(
    "payload",
    [
        "[" * 2500 + "]" * 2500,
        "banner\n" + '{"a":' * 2500 + "1" + "}" * 2500,
    ],
    ids=["nested-array", "banner-nested-object"],
)
def test_run_json_deeply_nested_json_does_not_crash(monkeypatch, payload: str):
    monkeypatch.setattr("aiuse.collectors.base.subprocess.run", _fake_run(payload))
    try:
        parsed = run_json(["tool"])
    except CollectorError as exc:
        assert "invalid JSON" in str(exc)
    else:
        assert isinstance(parsed, (list, dict))


@pytest.mark.parametrize(
    "payload",
    [
        '{"n": ' + "9" * 5000 + "}",
        'banner\n{"n": ' + "9" * 5000 + "}",
        'banner\n{"nested": {"ok": 1}, "n": ' + "9" * 5000 + "}",
        "9" * 5000,
    ],
    ids=["object", "banner-object", "banner-nested-object", "bare-int"],
)
def test_run_json_oversized_integer_literal_raises(monkeypatch, payload: str):
    monkeypatch.setattr("aiuse.collectors.base.subprocess.run", _fake_run(payload))
    with pytest.raises(CollectorError, match="invalid JSON"):
        run_json(["tool"])


def _make_executable(path: Path) -> str:
    path.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    os.chmod(path, 0o755)
    return str(path)


def test_which_all_nul_byte_returns_empty(monkeypatch, tmp_path: Path):
    good = _make_executable(tmp_path / "mytool")
    monkeypatch.setenv("PATH", str(tmp_path))
    assert which_all("tool\x00bad") == []
    assert which_all("missing", extra_paths=(str(tmp_path / "bad\x00bin"), good)) == [good]


@pytest.mark.parametrize("target", ["isfile", "access", "realpath"])
@pytest.mark.parametrize("exc", [OSError("boom"), ValueError("embedded null character")])
def test_which_all_skips_oserror_and_value_error(monkeypatch, tmp_path: Path, target: str, exc: Exception):
    bad = _make_executable(tmp_path / "bad")
    good = _make_executable(tmp_path / "good")
    monkeypatch.setenv("PATH", "")

    real_fn = getattr(os.path, target) if target != "access" else os.access

    def _wrapped(path, *args):
        if path == bad:
            raise exc
        return real_fn(path, *args)

    attr = f"aiuse.collectors.base.os.path.{target}" if target != "access" else "aiuse.collectors.base.os.access"
    monkeypatch.setattr(attr, _wrapped)
    assert which_all("missing", extra_paths=(bad, good)) == [good]
