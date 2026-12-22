import math
import subprocess
import sys
from datetime import UTC, datetime, timedelta, timezone

import pytest

from aiuse.collectors.base import CollectorError
from aiuse.collectors.bedrock_cost import BedrockCostClient
from aiuse.collectors.bedrock_gate import gated_bedrock_payload

NOW = datetime(2026, 10, 29, 20, tzinfo=UTC)
ACCOUNT = "828035973072"


def _page(*groups, token=None, month="2026-10"):
    return {
        "ResultsByTime": [
            {
                "TimePeriod": {"Start": f"{month}-01", "End": f"{month}-28"},
                "Groups": [
                    {"Keys": [service, kind], "Metrics": {"UnblendedCost": {"Amount": str(amount), "Unit": "USD"}}}
                    for service, kind, amount in groups
                ],
                "Estimated": True,
            }
        ],
        **({"NextPageToken": token} if token else {}),
    }


def _client(monkeypatch, pages):
    monkeypatch.setattr("aiuse.collectors.bedrock_cost.shutil.which", lambda *a, **k: "/usr/bin/aws")
    c = BedrockCostClient(env={"AWS_PROFILE": "billing"})
    calls = []

    def run(args):
        calls.append(args)
        if args[0] == "sts":
            return {"Account": ACCOUNT}
        return pages.pop(0)

    monkeypatch.setattr(c, "_run", run)
    return c, calls


def test_credit_offset_keeps_gross_and_net_distinct(monkeypatch):
    c, calls = _client(
        monkeypatch,
        [
            _page(
                ("Amazon Bedrock", "Usage", 3.44721901),
                ("Amazon Bedrock", "Credit", -3.44721901),
                ("AWS Cost Explorer", "Usage", 13.44),
                ("AWS Cost Explorer", "Credit", -13.44),
            )
        ],
    )
    row = c.fetch(now=NOW)[0]
    metadata = row["usage"]["bedrockBilling"]
    assert row["usage"]["providerCost"]["used"] == pytest.approx(16.88721901)
    assert metadata == {
        "scope": "aws_account",
        "account_id": ACCOUNT,
        "billing_month": "2026-10",
        "since_month": "2026-10",
        "gross_usd": pytest.approx(16.88721901),
        "credits_usd": pytest.approx(-16.88721901),
        "net_usd": 0,
        "estimated": True,
    }
    assert "Type=DIMENSION,Key=RECORD_TYPE" in calls[1]
    assert "Start=2025-09-01,End=2026-10-30" in calls[1]
    c.account_id()
    assert len(calls) == 2  # identity reused


def test_zero_amount_record_is_a_measured_zero(monkeypatch):
    c, _ = _client(monkeypatch, [_page(("Amazon Bedrock", "Usage", 0))])
    assert c.fetch(now=NOW)[0]["usage"]["bedrockBilling"]["gross_usd"] == 0


def test_empty_window_is_unknown_not_zero(monkeypatch):
    c, _ = _client(monkeypatch, [_page()])
    with pytest.raises(CollectorError, match="no AWS cost records since 2025-09"):
        c.fetch(now=NOW)


def test_empty_new_month_keeps_the_total_of_earlier_months(monkeypatch):
    november_first = datetime(2026, 11, 1, 12, tzinfo=UTC)
    older = _page(("AWS Cost Explorer", "Usage", 22.21), ("Amazon Bedrock", "Usage", 3.45))
    current = _page(month="2026-11")
    older["ResultsByTime"].extend(current["ResultsByTime"])
    c, calls = _client(monkeypatch, [older])
    row = c.fetch(now=november_first)[0]
    assert row["usage"]["providerCost"]["used"] == pytest.approx(25.66)
    assert row["usage"]["bedrockBilling"]["since_month"] == "2026-10"
    assert row["usage"]["bedrockBilling"]["billing_month"] == "2026-11"
    assert "Start=2025-10-01,End=2026-11-02" in calls[1]


def test_missing_period_is_unknown(monkeypatch):
    c, _ = _client(monkeypatch, [{"ResultsByTime": []}])
    with pytest.raises(CollectorError, match="unavailable"):
        c.fetch(now=NOW)


def test_pagination_and_repeated_token(monkeypatch):
    c, calls = _client(
        monkeypatch, [_page(("Amazon Bedrock", "Usage", 2), token="next"), _page(("Amazon Bedrock", "Credit", -1))]
    )
    assert c.fetch(now=NOW)[0]["usage"]["bedrockBilling"]["net_usd"] == 1
    assert calls[-1][-2:] == ["--next-page-token", "next"]
    c, _ = _client(monkeypatch, [_page(token="same"), _page(token="same")])
    with pytest.raises(CollectorError, match="pagination"):
        c.fetch(now=NOW)


def test_nonfinite_amount_is_not_a_reading(monkeypatch):
    c, _ = _client(monkeypatch, [_page(("Amazon Bedrock", "Usage", "nan"))])
    with pytest.raises(CollectorError, match="malformed"):
        c.fetch(now=NOW)


def _native(amount):
    return [
        {
            "provider": "bedrock",
            "usage": {
                "updatedAt": NOW.isoformat(),
                "providerCost": {"used": amount},
                "bedrockBilling": {
                    "account_id": ACCOUNT,
                    "billing_month": "2026-10",
                    "gross_usd": amount,
                    "credits_usd": -amount,
                    "net_usd": 0,
                    "estimated": True,
                },
            },
        }
    ]


def test_scoped_cache_preserves_native_zero_and_metadata(tmp_path):
    p = tmp_path / "spend.json"

    def read():
        return _native(0)

    first = gated_bedrock_payload(read, now=NOW, store=p, account_id=ACCOUNT, billing_month="2026-10")
    held = gated_bedrock_payload(
        lambda: pytest.fail("duplicate billed read"),
        now=NOW + timedelta(minutes=1),
        store=p,
        account_id=ACCOUNT,
        billing_month="2026-10",
    )
    assert held[0]["usage"]["bedrockBilling"] == first[0]["usage"]["bedrockBilling"]
    assert held[0]["usage"]["providerCost"]["used"] == 0


def test_scoped_cache_account_and_month_changes_invalidate(tmp_path):
    p = tmp_path / "spend.json"
    gated_bedrock_payload(lambda: _native(10), now=NOW, store=p, account_id=ACCOUNT, billing_month="2026-10")
    calls = []

    def read():
        calls.append(1)
        return _native(0)

    row = gated_bedrock_payload(read, now=NOW, store=p, account_id="123456789012", billing_month="2026-10")
    assert row[0]["usage"]["providerCost"]["used"] == 0
    row = gated_bedrock_payload(
        read, now=NOW.replace(month=11, day=1), store=p, account_id="123456789012", billing_month="2026-11"
    )
    assert row[0]["usage"]["providerCost"]["used"] == 0
    assert len(calls) == 2


def test_legacy_ambiguous_zero_not_fabricated(tmp_path):
    p = tmp_path / "spend.json"
    p.write_text('{"schema_version":1,"spent_usd":0,"fetched_at":"2026-10-29T20:00:00+00:00"}')
    result = gated_bedrock_payload(
        lambda: pytest.fail("legacy hold must retain six-hour cap"),
        now=NOW,
        store=p,
        account_id=ACCOUNT,
        billing_month="2026-10",
    )
    assert isinstance(result, CollectorError)


def test_concurrent_collects_share_one_billed_read(tmp_path):
    import time
    from concurrent.futures import ThreadPoolExecutor

    p = tmp_path / "spend.json"
    calls = []

    def read():
        calls.append(1)
        time.sleep(0.05)
        return _native(3)

    def collect():
        return gated_bedrock_payload(read, now=NOW, store=p, account_id=ACCOUNT, billing_month="2026-10")

    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = [pool.submit(collect), pool.submit(collect)]
        results = [f.result() for f in futures]
    assert len(calls) == 1
    assert [r[0]["usage"]["providerCost"]["used"] for r in results] == [3, 3]


def test_subprocess_failure_does_not_expose_credentials(monkeypatch):
    import subprocess

    monkeypatch.setattr("aiuse.collectors.bedrock_cost.shutil.which", lambda *a, **k: "/usr/bin/aws")
    c = BedrockCostClient(env={"AWS_PROFILE": "billing"})
    monkeypatch.setattr(
        "aiuse.collectors.bedrock_cost.subprocess.run",
        lambda *a, **k: subprocess.CompletedProcess(a, 1, "", "SECRET credential (AccessDeniedException)"),
    )
    with pytest.raises(CollectorError, match="AccessDeniedException") as err:
        c.account_id()
    assert "SECRET" not in str(err.value)


def _credential_client(monkeypatch, outcomes):
    import subprocess

    calls = []
    monkeypatch.setattr("aiuse.collectors.bedrock_cost.shutil.which", lambda name, **k: f"/tools/{name}")

    def run(argv, **kwargs):
        calls.append((argv, kwargs))
        returncode, stdout, stderr = outcomes.pop(0)
        return subprocess.CompletedProcess(argv, returncode, stdout, stderr)

    monkeypatch.setattr("aiuse.collectors.bedrock_cost.subprocess.run", run)
    return BedrockCostClient(env={}), calls


def test_default_aws_credentials_precede_optional_broker(monkeypatch):
    c, calls = _credential_client(monkeypatch, [(0, '{"Account":"828035973072"}', "")])
    assert c.account_id() == ACCOUNT
    assert len(calls) == 1
    assert calls[0][0][0] == "/tools/aws"


def test_missing_credentials_uses_broker_once_with_same_deadline(monkeypatch):
    c, calls = _credential_client(
        monkeypatch, [(253, "", "Unable to locate credentials"), (0, '{"Account":"828035973072"}', "")]
    )
    assert c.account_id() == ACCOUNT
    assert [call[0][0] for call in calls] == ["/tools/aws", "/tools/sudo-secretspec"]
    assert calls[1][1]["timeout"] <= calls[0][1]["timeout"]
    assert len(calls) == 2


def test_missing_credentials_broker_failure_does_not_recurse(monkeypatch):
    c, calls = _credential_client(
        monkeypatch, [(253, "", "Unable to locate credentials"), (253, "", "Unable to locate credentials")]
    )
    with pytest.raises(CollectorError):
        c.account_id()
    assert len(calls) == 2


def test_access_denied_never_switches_to_broker(monkeypatch):
    c, calls = _credential_client(monkeypatch, [(254, "", "An error occurred (AccessDeniedException)")])
    with pytest.raises(CollectorError, match="AccessDeniedException"):
        c.account_id()
    assert len(calls) == 1
    assert calls[0][0][0] == "/tools/aws"


@pytest.mark.parametrize(
    ("stderr", "hint"),
    [
        # aws-cli 2.39 `aws login` (2026-12-20 on mac: shown as a bare "exit 255").
        ("\naws: [ERROR]: Your session has expired. Please reauthenticate using 'aws login'.\n", "run `aws login`"),
        ("Error when retrieving token from sso: Token has expired and refresh failed", "run `aws sso login`"),
    ],
)
def test_expired_session_names_the_login_command_and_keeps_the_account(monkeypatch, stderr, hint):
    c, calls = _credential_client(monkeypatch, [(255, "", stderr)])
    with pytest.raises(CollectorError, match="Bedrock AWS billing unavailable") as err:
        c.account_id()
    assert hint in str(err.value)
    # An expired session is not an absence of credentials: no switch to the broker.
    assert len(calls) == 1 and calls[0][0][0] == "/tools/aws"


def test_timeout_never_switches_to_broker(monkeypatch):
    import subprocess

    c, _ = _credential_client(monkeypatch, [])
    calls = []

    def timeout(argv, **kwargs):
        calls.append(argv)
        raise subprocess.TimeoutExpired(argv, kwargs["timeout"])

    monkeypatch.setattr("aiuse.collectors.bedrock_cost.subprocess.run", timeout)
    with pytest.raises(CollectorError, match="TimeoutExpired"):
        c.account_id()
    assert len(calls) == 1


def test_bedrock_only_cache_is_not_relabelled_as_account_total(tmp_path):
    store = tmp_path / "scope.json"
    gated_bedrock_payload(lambda: _native(3.45), now=NOW, store=store, account_id=ACCOUNT, billing_month="2026-10")
    held = gated_bedrock_payload(
        lambda: pytest.fail("scope migration must retain query cap"),
        now=NOW + timedelta(minutes=1),
        store=store,
        account_id=ACCOUNT,
        billing_month="2026-10",
        meter_scope="aws_account",
    )
    assert isinstance(held, CollectorError)

    def total():
        rows = _native(16.89)
        rows[0]["usage"]["bedrockBilling"]["scope"] = "aws_account"
        return rows

    fresh = gated_bedrock_payload(
        total,
        now=NOW + timedelta(hours=6),
        store=store,
        account_id=ACCOUNT,
        billing_month="2026-10",
        meter_scope="aws_account",
    )
    assert fresh[0]["usage"]["providerCost"]["used"] == 16.89
    cached = gated_bedrock_payload(
        lambda: pytest.fail("reuse account total"),
        now=NOW + timedelta(hours=6, minutes=1),
        store=store,
        account_id=ACCOUNT,
        billing_month="2026-10",
        meter_scope="aws_account",
    )
    assert cached[0]["usage"]["bedrockBilling"]["scope"] == "aws_account"
    assert cached[0]["usage"]["providerCost"]["used"] == 16.89


@pytest.mark.parametrize(
    "bad_timeout",
    [True, False, float("nan"), float("inf"), float("-inf"), 10**400, -(10**400), "bad", 0, -5],
)
def test_client_sanitizes_invalid_timeout(monkeypatch, bad_timeout):
    monkeypatch.setattr("aiuse.collectors.bedrock_cost.shutil.which", lambda *a, **k: "/usr/bin/aws")
    captured = {}

    def run(argv, **kwargs):
        captured.update(kwargs)
        return subprocess.CompletedProcess(argv, 0, '{"Account":"828035973072"}', "")

    monkeypatch.setattr("aiuse.collectors.bedrock_cost.subprocess.run", run)
    c = BedrockCostClient(timeout=bad_timeout, env={})
    assert c.account_id() == ACCOUNT
    assert captured["errors"] == "replace"
    assert math.isfinite(captured["timeout"])
    assert 40.0 < captured["timeout"] <= 45.0


@pytest.mark.parametrize("huge_timeout", [5_000_000.0, 9_300_000_000.0, 1e308, 3600.1])
def test_client_caps_excessive_finite_timeout(monkeypatch, huge_timeout):
    monkeypatch.setattr("aiuse.collectors.bedrock_cost.shutil.which", lambda *a, **k: "/usr/bin/aws")
    captured = {}

    def run(argv, **kwargs):
        captured.update(kwargs)
        return subprocess.CompletedProcess(argv, 0, '{"Account":"828035973072"}', "")

    monkeypatch.setattr("aiuse.collectors.bedrock_cost.subprocess.run", run)
    c = BedrockCostClient(timeout=huge_timeout, env={})
    assert c.account_id() == ACCOUNT
    assert math.isfinite(captured["timeout"])
    assert 3590.0 < captured["timeout"] <= 3600.0


@pytest.mark.parametrize("valid_timeout", [45, 3600.0])
def test_client_preserves_valid_timeout(monkeypatch, valid_timeout):
    monkeypatch.setattr("aiuse.collectors.bedrock_cost.shutil.which", lambda *a, **k: "/usr/bin/aws")
    captured = {}

    def run(argv, **kwargs):
        captured.update(kwargs)
        return subprocess.CompletedProcess(argv, 0, '{"Account":"828035973072"}', "")

    monkeypatch.setattr("aiuse.collectors.bedrock_cost.subprocess.run", run)
    c = BedrockCostClient(timeout=valid_timeout, env={})
    assert c.account_id() == ACCOUNT
    assert math.isfinite(captured["timeout"])
    assert valid_timeout - 5.0 < captured["timeout"] <= valid_timeout


def test_run_handles_invalid_utf8_subprocess_output(monkeypatch):
    monkeypatch.setattr("aiuse.collectors.bedrock_cost.shutil.which", lambda *a, **k: "/usr/bin/aws")
    c = BedrockCostClient(env={})
    c.prefix = [
        sys.executable,
        "-c",
        (
            "import sys; "
            "sys.stdout.buffer.write(b'\\xff\\xfe'); "
            "sys.stderr.buffer.write(b'\\xff\\xfe (AccessDeniedException)'); "
            "sys.exit(1)"
        ),
    ]
    with pytest.raises(CollectorError, match="AccessDeniedException"):
        c._run(["sts", "get-caller-identity"])

    c.prefix = [
        sys.executable,
        "-c",
        "import sys; sys.stdout.buffer.write(b'\\xff\\xfe')",
    ]
    with pytest.raises(CollectorError, match="invalid JSON"):
        c._run(["sts", "get-caller-identity"])


def test_run_wraps_subprocess_value_error(monkeypatch):
    monkeypatch.setattr("aiuse.collectors.bedrock_cost.shutil.which", lambda *a, **k: "/usr/bin/aws")
    c = BedrockCostClient(env={})

    def fail(argv, **kwargs):
        raise ValueError("embedded null byte")

    monkeypatch.setattr("aiuse.collectors.bedrock_cost.subprocess.run", fail)
    with pytest.raises(CollectorError, match="ValueError"):
        c.account_id()


def test_run_wraps_subprocess_overflow_error(monkeypatch):
    monkeypatch.setattr("aiuse.collectors.bedrock_cost.shutil.which", lambda *a, **k: "/usr/bin/aws")
    c = BedrockCostClient(env={})

    def fail(argv, **kwargs):
        raise OverflowError("timeout is too large")

    monkeypatch.setattr("aiuse.collectors.bedrock_cost.subprocess.run", fail)
    with pytest.raises(CollectorError, match="OverflowError"):
        c.account_id()


def test_run_handles_deeply_nested_json(monkeypatch):
    monkeypatch.setattr("aiuse.collectors.bedrock_cost.shutil.which", lambda *a, **k: "/usr/bin/aws")
    c = BedrockCostClient(env={})
    deep = "[" * 5000 + "]" * 5000
    monkeypatch.setattr(
        "aiuse.collectors.bedrock_cost.subprocess.run",
        lambda argv, **kwargs: subprocess.CompletedProcess(argv, 0, deep, ""),
    )
    with pytest.raises(CollectorError, match="invalid JSON|non-object"):
        c.account_id()


def test_run_handles_json_recursion_error(monkeypatch):
    monkeypatch.setattr("aiuse.collectors.bedrock_cost.shutil.which", lambda *a, **k: "/usr/bin/aws")
    c = BedrockCostClient(env={})
    monkeypatch.setattr(
        "aiuse.collectors.bedrock_cost.subprocess.run",
        lambda argv, **kwargs: subprocess.CompletedProcess(argv, 0, "{}", ""),
    )

    def boom(_text):
        raise RecursionError("maximum recursion depth exceeded")

    monkeypatch.setattr("aiuse.collectors.bedrock_cost.json.loads", boom)
    with pytest.raises(CollectorError, match="invalid JSON"):
        c.account_id()


@pytest.mark.parametrize(
    "group",
    [
        "not-a-dict",
        {"Keys": ["Amazon Bedrock", "Usage"], "Metrics": "bad"},
        {"Keys": ["Amazon Bedrock", "Usage"], "Metrics": {"UnblendedCost": "bad"}},
        {"Keys": ["Amazon Bedrock", "Usage"], "Metrics": {"UnblendedCost": {"Amount": True, "Unit": "USD"}}},
        {"Keys": ["Amazon Bedrock", "Usage"], "Metrics": {"UnblendedCost": {"Amount": False, "Unit": "USD"}}},
        {"Keys": ["Amazon Bedrock", "Usage"], "Metrics": {"UnblendedCost": {"Amount": 10**400, "Unit": "USD"}}},
        {"Keys": ["Amazon Bedrock", "Usage"], "Metrics": {"UnblendedCost": {"Amount": "NaN", "Unit": "USD"}}},
        {"Keys": ["Amazon Bedrock", "Usage"], "Metrics": {"UnblendedCost": {"Amount": "Infinity", "Unit": "USD"}}},
        {"Keys": ["Amazon Bedrock", "Usage"], "Metrics": {"UnblendedCost": {"Amount": "-Infinity", "Unit": "USD"}}},
    ],
)
def test_fetch_rejects_malformed_groups_and_amounts(monkeypatch, group):
    page = {
        "ResultsByTime": [
            {
                "TimePeriod": {"Start": "2026-10-01", "End": "2026-10-28"},
                "Groups": [group],
                "Estimated": True,
            }
        ]
    }
    c, _ = _client(monkeypatch, [page])
    with pytest.raises(CollectorError, match="malformed"):
        c.fetch(now=NOW)


def test_fetch_rejects_sum_overflow(monkeypatch):
    c, _ = _client(
        monkeypatch,
        [_page(("Amazon Bedrock", "Usage", 1e308), ("AWS Cost Explorer", "Usage", 1e308))],
    )
    with pytest.raises(CollectorError, match="malformed"):
        c.fetch(now=NOW)


def test_fetch_normalizes_negative_zero(monkeypatch):
    c, _ = _client(
        monkeypatch,
        [_page(("Amazon Bedrock", "Usage", "-0.0"), ("Amazon Bedrock", "Credit", "-0.0"))],
    )
    row = c.fetch(now=NOW)[0]
    metadata = row["usage"]["bedrockBilling"]
    assert row["usage"]["loginMethod"] == "Spend: $0.00"
    assert math.copysign(1.0, metadata["gross_usd"]) == 1.0
    assert math.copysign(1.0, metadata["credits_usd"]) == 1.0
    assert math.copysign(1.0, metadata["net_usd"]) == 1.0


@pytest.mark.parametrize(
    "extreme_now",
    [
        datetime(9999, 12, 31, tzinfo=UTC),
        datetime(1, 1, 1, 0, tzinfo=timezone(timedelta(hours=1))),
    ],
)
def test_fetch_handles_out_of_range_dates(monkeypatch, extreme_now):
    c, calls = _client(monkeypatch, [])
    with pytest.raises(CollectorError, match="date out of range"):
        c.fetch(now=extreme_now)
    assert calls == []
