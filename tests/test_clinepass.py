import math
from typing import Any

import pytest

from aiuse.collectors import clinepass
from aiuse.collectors.base import CollectorError
from aiuse.collectors.clinepass import _clinepass_window, collect_clinepass
from aiuse.models import BillingKind


def test_clinepass_window_types():
    assert _clinepass_window("five_hour") == ("ClinePass 5-hour", 300)
    assert _clinepass_window("weekly") == ("ClinePass weekly", 10080)
    assert _clinepass_window("monthly") == ("ClinePass monthly", 43200)


def test_collect_clinepass_parses_official_limits(monkeypatch):
    class FakeResponse:
        def raise_for_status(self) -> None:
            return None

        def json(self) -> dict:
            return {
                "success": True,
                "data": {
                    "limits": [
                        {"type": "five_hour", "percentUsed": 4, "resetsAt": "2026-08-19T22:17:09Z"},
                        {"type": "weekly", "percentUsed": 32, "resetsAt": "2026-08-23T22:36:15Z"},
                        {"type": "monthly", "percentUsed": 16, "resetsAt": "2026-09-15T22:36:15Z"},
                    ]
                },
            }

    monkeypatch.setattr("aiuse.collectors.clinepass.requests.get", lambda *_args, **_kwargs: FakeResponse())

    accounts = collect_clinepass(environ={"AIUSE_CLINE_API_KEY": "test-key"})
    assert len(accounts) == 1
    account = accounts[0]
    assert account.source == "clinepass"
    assert account.billing_kind == BillingKind.SUBSCRIPTION_WINDOW
    assert [window.label for window in account.windows] == [
        "ClinePass 5-hour",
        "ClinePass weekly",
        "ClinePass monthly",
    ]
    assert [window.used_percent for window in account.windows] == [4.0, 32.0, 16.0]
    assert [window.window_minutes for window in account.windows] == [300, 10080, 43200]
    assert all(window.rolling for window in account.windows)
    assert "test-key" not in str(account)


def test_unconfigured_returns_empty_list_quietly(monkeypatch):
    """When neither AIUSE_CLINE_API_KEY nor sudo-secretspec is available, return []."""
    monkeypatch.setattr(clinepass.shutil, "which", lambda _: None)
    accounts = clinepass.collect_clinepass(environ={})

    assert accounts == []


def test_sudo_secretspec_failure_still_reports_error_account(monkeypatch):
    """When sudo-secretspec is present on PATH but fails, surface an error row."""
    monkeypatch.setattr(clinepass.shutil, "which", lambda _: "/usr/bin/sudo-secretspec")

    class _Fail:
        returncode = 1
        stdout = ""

    monkeypatch.setattr(clinepass.subprocess, "run", lambda *_a, **_k: _Fail())
    accounts = clinepass.collect_clinepass(environ={})

    assert len(accounts) == 1
    assert accounts[0].provider == "clinepass"
    assert accounts[0].error
    assert "sudo-secretspec exited 1" in accounts[0].error
    assert not accounts[0].windows


def test_resolve_api_key_distinguishes_failure_causes(monkeypatch):
    """Each failure carries its own reason; they used to collapse into None."""
    monkeypatch.setattr(clinepass.shutil, "which", lambda _: None)
    key, err = clinepass._resolve_api_key({}, 45.0)
    assert key is None and err is not None and "not on PATH" in err

    monkeypatch.setattr(clinepass.shutil, "which", lambda _: "/usr/bin/sudo-secretspec")

    def _timeout(*a, **k):
        raise clinepass.subprocess.TimeoutExpired(cmd="x", timeout=1)

    monkeypatch.setattr(clinepass.subprocess, "run", _timeout)
    key, err = clinepass._resolve_api_key({}, 45.0)
    assert key is None and err is not None and "timed out" in err

    class _Empty:
        returncode = 0
        stdout = "   "

    monkeypatch.setattr(clinepass.subprocess, "run", lambda *a, **k: _Empty())
    key, err = clinepass._resolve_api_key({}, 45.0)
    assert key is None and err is not None and "empty" in err


def test_explicit_env_key_wins_and_reports_no_error():
    key, err = clinepass._resolve_api_key({"AIUSE_CLINE_API_KEY": "sk-x"}, 45.0)
    assert key == "sk-x" and err is None


class _PayloadResponse:
    def __init__(self, payload: Any = None, *, error: Exception | None = None) -> None:
        self._payload = payload
        self._error = error

    def raise_for_status(self) -> None:
        return None

    def json(self) -> Any:
        if self._error is not None:
            raise self._error
        return self._payload


@pytest.mark.parametrize(
    ("payload", "error", "expected"),
    [
        ([], None, "ClinePass API returned invalid JSON"),
        (None, None, "ClinePass API returned invalid JSON"),
        (None, RecursionError("deeply nested JSON"), "ClinePass API returned invalid JSON"),
        ({"success": True, "data": None}, None, "ClinePass API limits missing or invalid type"),
        ({"success": True, "data": []}, None, "ClinePass API limits missing or invalid type"),
        ({"success": True, "data": {"limits": "bad"}}, None, "ClinePass API limits missing or invalid type"),
    ],
)
def test_fetch_windows_rejects_invalid_json_and_shapes(
    monkeypatch: pytest.MonkeyPatch,
    payload: Any,
    error: Exception | None,
    expected: str,
) -> None:
    monkeypatch.setattr(
        clinepass.requests,
        "get",
        lambda *_a, **_k: _PayloadResponse(payload=payload, error=error),
    )
    with pytest.raises(CollectorError, match=expected):
        clinepass._fetch_windows("test-key", 10.0)


@pytest.mark.parametrize(
    "bad_percent",
    [True, False, float("nan"), float("inf"), float("-inf"), 10**400, "N/A"],
)
def test_fetch_windows_rejects_non_finite_or_bool_percent_used(
    monkeypatch: pytest.MonkeyPatch,
    bad_percent: Any,
) -> None:
    payload = {"success": True, "data": {"limits": [{"type": "weekly", "percentUsed": bad_percent}]}}
    monkeypatch.setattr(clinepass.requests, "get", lambda *_a, **_k: _PayloadResponse(payload=payload))

    with pytest.raises(ValueError, match="percentUsed"):
        clinepass._fetch_windows("test-key", 10.0)

    rows = collect_clinepass(
        environ={"TEST_KEY": "test-key"},
        accounts=[{"label": "acct", "env": "TEST_KEY"}],
    )
    assert len(rows) == 1
    assert rows[0].error is not None and "unparsable" in rows[0].error


def test_fetch_windows_normalizes_signed_zero_and_remaining_percent(monkeypatch: pytest.MonkeyPatch) -> None:
    payload = {
        "success": True,
        "data": {
            "limits": [
                {"type": "five_hour", "percentUsed": "-0.0"},
                {"type": "weekly", "percentUsed": "100.0"},
                {"type": "monthly", "percentUsed": 120.0},
            ]
        },
    }
    monkeypatch.setattr(clinepass.requests, "get", lambda *_a, **_k: _PayloadResponse(payload=payload))

    windows = clinepass._fetch_windows("test-key", 10.0)
    assert len(windows) == 3

    assert windows[0].used_percent == 0.0
    assert math.copysign(1.0, windows[0].used_percent) == 1.0
    assert windows[0].remaining_percent == 100.0

    assert windows[1].used_percent == 100.0
    assert windows[1].remaining_percent == 0.0
    assert windows[1].remaining_percent is not None
    assert math.copysign(1.0, windows[1].remaining_percent) == 1.0

    assert windows[2].used_percent == 120.0
    assert windows[2].remaining_percent == 0.0
    assert windows[2].remaining_percent is not None
    assert math.copysign(1.0, windows[2].remaining_percent) == 1.0


@pytest.mark.parametrize("resets_at", ["0001-01-01T00:00:00+05:00", "9999-12-31T23:59:59-05:00"])
def test_fetch_windows_handles_out_of_range_resets_at(monkeypatch: pytest.MonkeyPatch, resets_at: str) -> None:
    payload = {
        "success": True,
        "data": {"limits": [{"type": "weekly", "percentUsed": 12.5, "resetsAt": resets_at}]},
    }
    monkeypatch.setattr(clinepass.requests, "get", lambda *_a, **_k: _PayloadResponse(payload=payload))

    windows = clinepass._fetch_windows("test-key", 10.0)
    assert len(windows) == 1
    assert windows[0].used_percent == 12.5
    assert windows[0].resets_at is None


@pytest.mark.parametrize(
    "bad_timeout",
    [10**400, -(10**400), float("nan"), float("inf"), float("-inf"), True, False, 0, -5],
)
def test_subprocess_helpers_sanitize_invalid_timeouts(
    monkeypatch: pytest.MonkeyPatch,
    bad_timeout: Any,
) -> None:
    seen: list[dict[str, Any]] = []

    class _Ok:
        returncode = 0
        stdout = "tok\n"

    def _fake_run(*_args: Any, **kwargs: Any) -> _Ok:
        seen.append(dict(kwargs))
        return _Ok()

    monkeypatch.setattr(clinepass.shutil, "which", lambda name: f"/usr/bin/{name}")
    monkeypatch.setattr(clinepass.subprocess, "run", _fake_run)

    assert clinepass._resolve_api_key({}, bad_timeout) == ("tok", None)
    assert clinepass._secretspec_get({}, "CLINE_API_KEY", bad_timeout) == ("tok", None)
    assert len(seen) == 2
    for kwargs in seen:
        assert kwargs["timeout"] == clinepass._TIMEOUT
        assert kwargs["errors"] == "replace"


def test_safe_timeout_clamps_positive_finite_values() -> None:
    assert clinepass._safe_timeout(0.01) == 0.1
    assert clinepass._safe_timeout(3.5) == 3.5
    assert clinepass._safe_timeout(45.0) == clinepass._TIMEOUT
    assert clinepass._safe_timeout(45.0, default=clinepass._HTTP_TIMEOUT, max_timeout=clinepass._MAX_TIMEOUT) == 45.0
    assert (
        clinepass._safe_timeout(1e308, default=clinepass._HTTP_TIMEOUT, max_timeout=clinepass._MAX_TIMEOUT)
        == clinepass._MAX_TIMEOUT
    )
    assert clinepass._safe_timeout("not-a-number") == clinepass._TIMEOUT
    assert clinepass._safe_timeout(None) == clinepass._TIMEOUT


@pytest.mark.parametrize(
    "bad_timeout",
    [float("nan"), float("inf"), float("-inf"), 0, -5, 10**400, -(10**400), True, False],
)
def test_fetch_windows_sanitizes_invalid_timeouts(
    monkeypatch: pytest.MonkeyPatch,
    bad_timeout: Any,
) -> None:
    seen: list[dict[str, Any]] = []
    payload = {"success": True, "data": {"limits": [{"type": "weekly", "percentUsed": 10.0}]}}

    def _fake_get(*_args: Any, **kwargs: Any) -> _PayloadResponse:
        seen.append(dict(kwargs))
        return _PayloadResponse(payload=payload)

    monkeypatch.setattr(clinepass.requests, "get", _fake_get)

    windows = clinepass._fetch_windows("test-key", bad_timeout)
    assert len(windows) == 1
    assert len(seen) == 1
    assert seen[0]["timeout"] == clinepass._HTTP_TIMEOUT
    assert type(seen[0]["timeout"]) is float


@pytest.mark.parametrize(
    ("raw_timeout", "expected"),
    [
        (0.01, 0.1),
        (10.0, 10.0),
        (45.0, 45.0),
        (120.0, 120.0),
        (3600.0, 3600.0),
        (3600.1, 3600.0),
        (1e308, 3600.0),
    ],
)
def test_fetch_windows_preserves_valid_and_caps_oversized_timeouts(
    monkeypatch: pytest.MonkeyPatch,
    raw_timeout: float,
    expected: float,
) -> None:
    seen: list[dict[str, Any]] = []
    payload = {"success": True, "data": {"limits": [{"type": "weekly", "percentUsed": 10.0}]}}

    def _fake_get(*_args: Any, **kwargs: Any) -> _PayloadResponse:
        seen.append(dict(kwargs))
        return _PayloadResponse(payload=payload)

    monkeypatch.setattr(clinepass.requests, "get", _fake_get)

    windows = clinepass._fetch_windows("test-key", raw_timeout)
    assert len(windows) == 1
    assert len(seen) == 1
    assert seen[0]["timeout"] == expected
    assert type(seen[0]["timeout"]) is float


def test_subprocess_helpers_replace_non_utf8_output(monkeypatch: pytest.MonkeyPatch, tmp_path: Any) -> None:
    fake_bin = tmp_path / "fake-secretspec"
    fake_bin.write_text("#!/bin/sh\nprintf 'tok\\377\\376\\n'\n", encoding="utf-8")
    fake_bin.chmod(0o755)
    monkeypatch.setattr(clinepass.shutil, "which", lambda _name: str(fake_bin))

    assert clinepass._resolve_api_key({}, 5.0) == ("tok\ufffd\ufffd", None)
    assert clinepass._secretspec_get({}, "CLINE_API_KEY", 5.0) == ("tok\ufffd\ufffd", None)


@pytest.mark.parametrize(
    ("exc", "exc_name"),
    [
        (ValueError("bad"), "ValueError"),
        (UnicodeDecodeError("utf-8", b"\xff", 0, 1, "invalid"), "UnicodeDecodeError"),
    ],
)
def test_subprocess_helpers_catch_value_and_decode_errors(
    monkeypatch: pytest.MonkeyPatch,
    exc: Exception,
    exc_name: str,
) -> None:
    def _boom(*_args: Any, **_kwargs: Any) -> Any:
        raise exc

    monkeypatch.setattr(clinepass.shutil, "which", lambda name: f"/usr/bin/{name}")
    monkeypatch.setattr(clinepass.subprocess, "run", _boom)

    key, err = clinepass._resolve_api_key({}, 5.0)
    assert key is None and err == f"sudo-secretspec failed: {exc_name}"

    key, err = clinepass._secretspec_get({}, "CLINE_API_KEY", 5.0)
    assert key is None and err == f"secretspec failed: {exc_name}"
