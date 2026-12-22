"""Total AWS account billed usage before credit adjustments, from AWS Cost Explorer.

Cost Explorer's service-only total is net of promotional credits. Grouping
by record type preserves the spend even when credits cover the entire bill.
The total spans every month Cost Explorer still serves, not only the current
one, so a new month's empty first day does not read as $0.00.
"""

from __future__ import annotations

import json
import math
import os
import re
import shutil
import subprocess
import sys
import time
from collections.abc import Mapping
from datetime import UTC, datetime, timedelta
from typing import Any

from .base import CollectorError

# Whole months before the current one that Cost Explorer's monthly API serves
# (probed: 13 accepted, 14 rejected with ValidationException).
_HISTORY_MONTHS = 13

# This code executes *inside* sudo-secretspec's child. Secret values never enter
# argv, output, or the caller's environment.
_MANAGED_EXEC = (
    "import os,sys; e=os.environ.copy(); "
    "e['AWS_ACCESS_KEY_ID']=e['CODEXBAR_AWS_ACCESS_KEY_ID']; "
    "e['AWS_SECRET_ACCESS_KEY']=e['CODEXBAR_AWS_SECRET_ACCESS_KEY']; "
    "e.pop('AWS_SESSION_TOKEN',None); "
    "os.execvpe(sys.argv[1],sys.argv[1:],e)"
)


_MAX_TIMEOUT = 3600.0


def _safe_timeout(timeout: object, default: float = 45.0) -> float:
    """Return a positive finite timeout in seconds capped at _MAX_TIMEOUT."""
    if isinstance(timeout, bool) or not isinstance(timeout, (int, float)):
        return default
    try:
        value = float(timeout)
    except OverflowError:
        return default
    if not math.isfinite(value) or value <= 0:
        return default
    return min(value, _MAX_TIMEOUT)


class BedrockCostClient:
    """Bounded AWS CLI reads using existing AWS authentication, never installing it."""

    def __init__(self, *, timeout: float = 45, env: Mapping[str, str] | None = None) -> None:
        self.env = dict(os.environ if env is None else env)
        self.deadline = time.monotonic() + _safe_timeout(timeout)
        aws = shutil.which("aws", path=self.env.get("PATH"))
        if aws is None:
            raise CollectorError("Bedrock billing requires the AWS CLI")
        self.prefix = [aws]
        # Let the AWS CLI resolve default profiles, credential_process, and
        # workload roles before consulting this optional machine-local broker.
        self._fallback_prefix: list[str] | None = None
        if self.env.get("CODEXBAR_AWS_ACCESS_KEY_ID") and self.env.get("CODEXBAR_AWS_SECRET_ACCESS_KEY"):
            self._fallback_prefix = [sys.executable, "-c", _MANAGED_EXEC, aws]
        else:
            broker = shutil.which("sudo-secretspec", path=self.env.get("PATH"))
            if broker:
                self._fallback_prefix = [
                    broker,
                    "run",
                    "--reason",
                    "aiuse Bedrock billing",
                    "--",
                    sys.executable,
                    "-c",
                    _MANAGED_EXEC,
                    aws,
                ]
        self._fallback_attempted = False
        self.env["AWS_PAGER"] = ""
        self.env["AWS_CLI_AUTO_PROMPT"] = "off"
        self._account: str | None = None

    def _run(self, args: list[str]) -> dict[str, Any]:
        remaining = self.deadline - time.monotonic()
        if remaining <= 0:
            raise CollectorError("Bedrock billing query timed out")
        try:
            proc = subprocess.run(
                [*self.prefix, *args, "--output", "json", "--no-cli-pager"],
                env=self.env,
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                errors="replace",
                timeout=remaining,
                check=False,
                start_new_session=True,
            )
        except (OSError, subprocess.SubprocessError, ValueError, OverflowError) as exc:
            raise CollectorError(f"Bedrock AWS CLI failed ({type(exc).__name__})") from exc
        if proc.returncode:
            diagnostic = (proc.stderr or "").casefold()
            missing_credentials = (
                "unable to locate credentials" in diagnostic
                or re.search(r"\((?:nocredentials|nocredentialserror|nocredentialproviders)\)", diagnostic) is not None
            )
            if (
                missing_credentials
                and args[:2] == ["sts", "get-caller-identity"]
                and self._account is None
                and self._fallback_prefix is not None
                and not self._fallback_attempted
            ):
                # Only a definite absence of credentials permits trying another
                # source. Access errors and timeouts must not switch accounts.
                self._fallback_attempted = True
                self.prefix = self._fallback_prefix
                return self._run(args)
            # AWS errors may include request headers or credential diagnostics;
            # expose the category only, never the raw child output.
            category = re.search(r"\((\w+)\)", proc.stderr or "")
            if category:
                detail = category.group(1)
            elif "session has expired" in diagnostic and "aws login" in diagnostic:
                # aws-cli 2.3x `aws login` sessions say this without an error code.
                detail = "AWS login session expired; run `aws login`"
            elif "sso" in diagnostic and ("expired" in diagnostic or "refresh failed" in diagnostic):
                detail = "AWS SSO session expired; run `aws sso login`"
            else:
                detail = f"exit {proc.returncode}"
            raise CollectorError(f"Bedrock AWS billing unavailable ({detail})")
        try:
            result = json.loads(proc.stdout)
        except (ValueError, RecursionError) as exc:
            raise CollectorError("Bedrock AWS CLI returned invalid JSON") from exc
        if not isinstance(result, dict):
            raise CollectorError("Bedrock AWS CLI returned a non-object")
        return result

    def account_id(self) -> str:
        if self._account is None:
            result = self._run(["sts", "get-caller-identity", "--region", "us-east-1"])
            account = str(result.get("Account") or "")
            if not re.fullmatch(r"\d{12}", account):
                raise CollectorError("Bedrock AWS account identity unavailable")
            self._account = account
        return self._account

    def fetch(self, *, now: datetime | None = None) -> list[dict[str, Any]]:
        try:
            moment = (now or datetime.now(UTC)).astimezone(UTC)
            end = (moment.date() + timedelta(days=1)).isoformat()
        except OverflowError as exc:
            raise CollectorError("Bedrock billing date out of range") from exc
        account = self.account_id()
        # Total billed so far, not month-to-date: Cost Explorer's monthly
        # history reaches back 13 whole months before the current one (an
        # older Start is a ValidationException). Charges of an earlier month
        # still count when the current month has no records yet.
        months = moment.year * 12 + moment.month - 1 - _HISTORY_MONTHS
        start = f"{months // 12:04d}-{months % 12 + 1:02d}-01"
        args = [
            "ce",
            "get-cost-and-usage",
            "--region",
            "us-east-1",
            "--time-period",
            f"Start={start},End={end}",
            "--granularity",
            "MONTHLY",
            "--metrics",
            "UnblendedCost",
            "--group-by",
            "Type=DIMENSION,Key=SERVICE",
            "Type=DIMENSION,Key=RECORD_TYPE",
            "--no-paginate",
        ]
        gross = credits = net = 0.0
        records = 0
        since: str | None = None
        estimated = False
        tokens: set[str] = set()
        while True:
            result = self._run(args)
            periods = result.get("ResultsByTime")
            if not isinstance(periods, list) or not periods:
                raise CollectorError("Bedrock billing data unavailable (no billing period)")
            for period in periods:
                if not isinstance(period, dict) or not isinstance(period.get("Groups"), list):
                    raise CollectorError("Bedrock billing data malformed")
                estimated = estimated or bool(period.get("Estimated"))
                for group in period["Groups"]:
                    records += 1
                    period_span = period.get("TimePeriod")
                    first = period_span.get("Start") if isinstance(period_span, dict) else None
                    if isinstance(first, str) and (since is None or first[:7] < since):
                        since = first[:7]
                    if not isinstance(group, dict):
                        raise CollectorError("Bedrock billing group malformed")
                    keys = group.get("Keys")
                    if not isinstance(keys, list) or len(keys) != 2:
                        raise CollectorError("Bedrock billing group malformed")
                    metrics = group.get("Metrics")
                    metric = metrics.get("UnblendedCost") if isinstance(metrics, dict) else None
                    if not isinstance(metric, dict):
                        raise CollectorError("Bedrock billing amount malformed")
                    raw_amount = metric.get("Amount")
                    if raw_amount is None or isinstance(raw_amount, bool):
                        raise CollectorError("Bedrock billing amount malformed")
                    try:
                        amount = float(raw_amount)
                        if metric.get("Unit") != "USD" or not math.isfinite(amount):
                            raise ValueError
                    except (KeyError, TypeError, ValueError, OverflowError) as exc:
                        raise CollectorError("Bedrock billing amount malformed") from exc
                    net += amount
                    if str(keys[1]).casefold() in {"credit", "refund"}:
                        credits += amount
                    else:
                        gross += amount
                    if not (math.isfinite(net) and math.isfinite(credits) and math.isfinite(gross)):
                        raise CollectorError("Bedrock billing amount malformed")
            token = result.get("NextPageToken")
            if not token:
                break
            if not isinstance(token, str) or token in tokens or len(tokens) >= 100:
                raise CollectorError("Bedrock billing pagination invalid")
            tokens.add(token)
            args = [
                *(args[: args.index("--next-page-token")] if "--next-page-token" in args else args),
                "--next-page-token",
                token,
            ]
        if not records:
            # Cost Explorer lags by up to a day and answers an empty window
            # with an Amount of "0". No record is not a measurement of $0.00.
            raise CollectorError(f"Bedrock billing data unavailable (no AWS cost records since {start[:7]})")
        gross = 0.0 if gross == 0.0 else gross
        credits = 0.0 if credits == 0.0 else credits
        net = 0.0 if net == 0.0 else net
        metadata = {
            "scope": "aws_account",
            "account_id": account,
            "billing_month": moment.strftime("%Y-%m"),
            "since_month": since,
            "gross_usd": gross,
            "credits_usd": credits,
            "net_usd": net,
            "estimated": estimated,
        }
        return [
            {
                "provider": "bedrock",
                "source": "aws-cost-explorer",
                "usage": {
                    "loginMethod": f"Spend: ${gross:.2f}",
                    "providerCost": {"used": gross, "currencyCode": "USD", "period": "Total"},
                    "updatedAt": moment.isoformat(),
                    "bedrockReadAt": moment.isoformat(),
                    "bedrockBilling": metadata,
                },
            }
        ]


def native_bedrock_payload(
    *, timeout: float = 45, now: datetime | None = None, store: str | None = None, snapshot: str | None = None
) -> Any:
    """One account-scoped, rate-gated billing read, including genuine zero spend."""
    from .bedrock_gate import gated_bedrock_payload

    moment = now or datetime.now(UTC)
    try:
        client = BedrockCostClient(timeout=timeout)
        account = client.account_id()
        return gated_bedrock_payload(
            lambda: client.fetch(now=moment),
            now=moment,
            store=store,
            snapshot=snapshot,
            account_id=account,
            billing_month=moment.astimezone(UTC).strftime("%Y-%m"),
            meter_scope="aws_account",
        )
    except CollectorError as exc:
        return exc
    except OSError:
        return CollectorError("Bedrock billing cache unavailable")
