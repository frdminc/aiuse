"""Regression tests for cswap's canonical schema-v1 Claude data."""

import math
import sys
import time
from datetime import datetime, timezone

import pytest

from aiuse.collectors.cswap import (
    _account_from_item,
    _finite_float,
    _finite_int,
    _hydrate_from_cache,
    _hydrate_from_item,
    _load_usage_cache,
    _named_window,
    _safe_fromtimestamp,
    _usage_credits_from_spend,
    _window_from_block,
)
from aiuse.models import BillingKind


def test_missing_number_does_not_mark_slot_active():
    account = _account_from_item(
        {
            "email": "a@example.com",
            "usageStatus": "ok",
            "usage": {"fiveHour": {"pct": 1}},
        },
        None,
    )
    assert any("cswap slot None" in n or "cswap slot" in n for n in account.notes)
    assert not any("; active" in n for n in account.notes)


def test_pct_is_parsed_as_used_percentage():
    account = _account_from_item(
        {
            "number": 2,
            "email": "work-account@example.org",
            "active": True,
            "usageStatus": "ok",
            "usageFetchedAt": "2026-07-21T22:00:00Z",
            "usageAgeSeconds": 12.5,
            "usage": {
                "fiveHour": {"pct": 25, "resetsAt": "2099-01-01T00:00:00Z"},
                "sevenDay": {"pct": 16, "resetsAt": "2099-01-02T00:00:00Z"},
            },
        },
        2,
    )
    assert account.account == "work-account@example.org"
    assert [window.label for window in account.windows] == [
        "Claude Code 5-hour",
        "Claude Code weekly",
    ]
    assert account.windows[0].used_percent == 25
    assert account.windows[0].remaining() == 75
    assert account.windows[1].remaining() == 84


def test_distinct_cswap_emails_remain_distinct_accounts():
    gmail = _account_from_item(
        {
            "number": 3,
            "email": "personal-account@example.com",
            "usageStatus": "no_credentials",
            "usage": None,
        },
        2,
    )
    mit = _account_from_item(
        {
            "number": 2,
            "email": "work-account@example.org",
            "usageStatus": "keychain_unavailable",
            "usage": None,
        },
        2,
    )
    assert gmail.account != mit.account
    assert "no readable credentials" in gmail.error
    assert "Keychain" in mit.error


def test_scoped_model_limit_has_semantic_name():
    account = _account_from_item(
        {
            "number": 2,
            "email": "work-account@example.org",
            "usageStatus": "ok",
            "usage": {
                "scoped": [
                    {
                        "name": "Claude Opus",
                        "pct": 40,
                        "resetsAt": "2099-01-02T00:00:00Z",
                    }
                ]
            },
        },
        2,
    )
    assert account.windows[0].label == "Claude Code weekly — Claude Opus"


def test_spend_block_becomes_structured_usage_credits():
    account = _account_from_item(
        {
            "number": 1,
            "email": "work@example.org",
            "usageStatus": "ok",
            "usage": {
                "fiveHour": {"pct": 0},
                "spend": {
                    "used": 110.76,
                    "limit": 200.0,
                    "pct": 55.38,
                    "currency": "USD",
                    "resetsAt": "2099-08-01T00:00:00Z",
                },
            },
        },
        1,
    )
    assert account.usage_credits is not None
    assert account.usage_credits.used == 110.76
    assert account.usage_credits.limit == 200.0
    assert account.usage_credits.remaining == pytest.approx(89.24)
    assert account.usage_credits.currency == "USD"
    assert account.usage_credits.used_percent == pytest.approx(55.38)
    assert account.usage_credits.resets_at is not None
    # Headroom mirrored for generic balance UI without reclassifying billing.
    assert account.balance_usd == pytest.approx(89.24)
    assert account.billing_kind.value == "subscription_window"
    assert any("Usage credits:" in n for n in account.notes)
    d = account.to_dict()
    assert d["usage_credits"]["used"] == 110.76
    assert d["usage_credits"]["remaining"] == pytest.approx(89.24)


def test_api_key_account_has_no_error_and_payg_billing():
    account = _account_from_item(
        {
            "number": 5,
            "email": "svc@example.com",
            "usageStatus": "api_key",
            "usage": None,
        },
        2,
    )
    assert account.billing_kind == BillingKind.PAYG_API
    assert account.error is None


def test_generic_label_windowminutes_bucketing_boundary():
    account = _account_from_item(
        {
            "number": 2,
            "email": "work-account@example.org",
            "usageStatus": "ok",
            "usage": {
                "primary": {
                    "pct": 10,
                    "windowMinutes": 44640,
                    "resetsAt": "2099-01-01T00:00:00Z",
                }
            },
        },
        2,
    )
    assert account.windows[0].label == "Claude Code monthly"


def test_description_only_block_is_retained_not_discarded():
    account = _account_from_item(
        {
            "number": 2,
            "email": "work-account@example.org",
            "usageStatus": "ok",
            "usage": {"primary": {"countdown": "resets in 2 days"}},
        },
        2,
    )
    assert account.windows[0].reset_description == "resets in 2 days"


def test_unavailable_json_row_hydrates_from_cswap_usage_cache():
    """`cswap list --json` drops decision-stale lastGood; we recover it for reports."""
    fetched_at = time.time() - 7200  # 2h old — past cswap TRUST_MAX_AGE_S
    cache = {
        "accounts": {
            "2": {
                "email": "personal-account@example.com",
                "lastGood": {
                    "five_hour": {"pct": 0.0},
                    "seven_day": {
                        "pct": 100.0,
                        "resets_at": "2099-01-02T00:00:00+00:00",
                        "countdown": "1d",
                    },
                },
                "fetchedAt": fetched_at,
            }
        }
    }
    account = _account_from_item(
        {
            "number": 2,
            "email": "personal-account@example.com",
            "usageStatus": "unavailable",
            "usage": None,
        },
        1,
        cache=cache,
    )
    assert account.error is None
    assert [window.label for window in account.windows] == [
        "Claude Code 5-hour",
        "Claude Code weekly",
    ]
    assert account.windows[0].used_percent == 0.0
    assert account.windows[1].used_percent == 100.0
    assert any("last-known quota" in note for note in account.notes)
    assert any("decision-stale" in note for note in account.notes)


def test_unavailable_json_row_prefers_official_last_good_usage():
    """cswap >=0.24 avoids local-cache coupling when it supplies the data."""
    cache = {
        "accounts": {
            "2": {
                "lastGood": {"seven_day": {"pct": 15.0}},
                "fetchedAt": time.time() - 7200,
            }
        }
    }
    account = _account_from_item(
        {
            "number": 2,
            "email": "personal-account@example.com",
            "usageStatus": "unavailable",
            "usage": None,
            "lastGoodUsage": {
                "sevenDay": {"pct": 100.0, "resetsAt": "2099-01-02T00:00:00Z"},
            },
            "lastGoodFetchedAt": "2026-07-30T11:00:00Z",
            "lastGoodAgeSeconds": 1800,
        },
        1,
        cache=cache,
    )

    assert account.error is None
    assert account.windows[0].used_percent == 100.0
    assert any("display-grade JSON" in note for note in account.notes)
    assert any("1800s old" in note for note in account.notes)


def test_malformed_official_last_good_usage_falls_back_to_cache():
    """An additive field must not break recovery on partial/future schemas."""
    cache = {
        "accounts": {
            "2": {
                "lastGood": {"five_hour": {"pct": 12.0}},
                "fetchedAt": time.time() - 600,
            }
        }
    }
    account = _account_from_item(
        {
            "number": 2,
            "email": "personal-account@example.com",
            "usageStatus": "unavailable",
            "usage": None,
            "lastGoodUsage": {"unknownFutureField": True},
        },
        1,
        cache=cache,
    )

    assert account.error is None
    assert account.windows[0].used_percent == 12.0
    assert any("local cache" in note for note in account.notes)


def test_unavailable_without_cache_still_errors():
    account = _account_from_item(
        {
            "number": 2,
            "email": "personal-account@example.com",
            "usageStatus": "unavailable",
            "usage": None,
        },
        1,
        cache={"accounts": {}},
    )
    assert account.error is not None
    assert account.windows == []
    assert "live Claude quota could not be fetched" in account.error


def test_cache_hydration_matches_by_email_when_slot_number_missing_in_cache():
    cache = {
        "accounts": {
            "9": {
                "email": "work-account@example.org",
                "lastGood": {"five_hour": {"pct": 12.0}},
                "fetchedAt": time.time() - 600,
            }
        }
    }
    account = _account_from_item(
        {
            "number": 2,
            "email": "Work-Account@example.org",
            "usageStatus": "unavailable",
            "usage": None,
        },
        1,
        cache=cache,
    )
    assert account.error is None
    assert account.windows[0].used_percent == 12.0


def test_named_five_hour_block_gets_nominal_window_minutes():
    account = _account_from_item(
        {
            "number": 1,
            "email": "a@example.com",
            "usageStatus": "ok",
            "usage": {"fiveHour": {"pct": 10, "resetsAt": "2099-01-01T00:00:00Z"}},
        },
        1,
    )
    assert account.windows[0].label == "Claude Code 5-hour"
    assert account.windows[0].window_minutes == 300


def test_named_seven_day_keeps_explicit_window_minutes():
    account = _account_from_item(
        {
            "number": 1,
            "email": "a@example.com",
            "usageStatus": "ok",
            "usage": {
                "sevenDay": {
                    "pct": 20,
                    "windowMinutes": 10079,
                    "resetsAt": "2099-01-02T00:00:00Z",
                }
            },
        },
        1,
    )
    assert account.windows[0].label == "Claude Code weekly"
    assert account.windows[0].window_minutes == 10079


def test_stale_cached_countdown_is_recomputed_from_resets_at():
    """lastGood freezes countdown at fetch; we must not report a 17h string ~2h later."""
    from datetime import datetime, timedelta, timezone

    from aiuse.collectors.cswap import _countdown_from_reset, _window_from_block

    now = datetime(2026, 7, 23, 18, 50, 0, tzinfo=timezone.utc)
    resets = now + timedelta(hours=15, minutes=10)
    frozen = "17h 8m"  # what cswap stored when the row was ~2h younger
    window = _window_from_block(
        "Claude Code weekly",
        {"pct": 100.0, "resets_at": resets.isoformat(), "countdown": frozen},
        now=now,
    )
    assert window is not None
    assert window.reset_description != frozen
    assert window.reset_description == _countdown_from_reset(resets, now=now)
    assert window.reset_description == "15h 10m"


def test_cswap_sets_collected_at_from_usage_fetched_at_and_hydrated_last_good():
    from datetime import datetime, timezone

    live = _account_from_item(
        {
            "number": 2,
            "email": "work@example.org",
            "usageStatus": "ok",
            "usageFetchedAt": "2026-10-21T12:00:00Z",
            "usage": {"fiveHour": {"pct": 10}},
        },
        2,
    )
    assert live.collected_at == datetime(2026, 10, 21, 12, 0, tzinfo=timezone.utc)

    hydrated = _account_from_item(
        {
            "number": 2,
            "email": "work@example.org",
            "usageStatus": "relogin_required",
            "usage": None,
            "lastGoodUsage": {"sevenDay": {"pct": 100.0}},
            "lastGoodFetchedAt": "2026-10-21T07:48:38Z",
            "lastGoodAgeSeconds": 21600,
        },
        2,
    )
    assert hydrated.error is None
    assert hydrated.collected_at == datetime(2026, 10, 21, 7, 48, 38, tzinfo=timezone.utc)


def test_cswap_drops_hydrated_window_past_reset_and_rejects_old_unexhausted_last_good():
    from datetime import datetime, timezone

    now = datetime(2026, 10, 21, 14, 0, tzinfo=timezone.utc)
    # 5h reset at 11:00Z (already passed at 14:00Z); 7d resets Oct 23 and is 100% exhausted.
    partial = _account_from_item(
        {
            "number": 2,
            "email": "work@example.org",
            "usageStatus": "relogin_required",
            "usageError": "re-login required",
            "usage": None,
            "lastGoodUsage": {
                "fiveHour": {"pct": 24.0, "resetsAt": "2026-10-21T11:00:00Z"},
                "sevenDay": {"pct": 100.0, "resetsAt": "2026-10-23T10:00:00Z"},
            },
            "lastGoodFetchedAt": "2026-10-21T07:48:38Z",
            "lastGoodAgeSeconds": 22282,
        },
        2,
        now=now,
    )
    assert partial.error is None
    assert [w.label for w in partial.windows] == ["Claude Code weekly"]
    assert partial.windows[0].used_percent == 100.0

    # Unexhausted reading >30m old when cswap is down must not be reported as live quota.
    stale_unexhausted = _account_from_item(
        {
            "number": 2,
            "email": "work@example.org",
            "usageStatus": "relogin_required",
            "usageError": "re-login required",
            "usage": None,
            "lastGoodUsage": {
                "sevenDay": {"pct": 40.0, "resetsAt": "2026-10-23T10:00:00Z"},
            },
            "lastGoodFetchedAt": "2026-10-21T07:48:38Z",
            "lastGoodAgeSeconds": 22282,
        },
        2,
        now=now,
    )
    assert stale_unexhausted.windows == []
    assert stale_unexhausted.error is not None
    assert "Canonical Claude usage unavailable" in stale_unexhausted.error


def test_plan_label_comes_from_cswap_plan_block():
    item = {
        "number": 3,
        "email": "pro-account@example.org",
        "usageStatus": "ok",
        "usage": {"fiveHour": {"pct": 1}},
        "plan": {"label": "Pro", "tier": "default_claude_pro"},
    }
    assert _account_from_item(item, 2).plan == "Pro"
    assert _account_from_item({**item, "plan": {"planDisplayName": "Ultra"}}, 2).plan == "Ultra"
    assert _account_from_item({**item, "plan": None}, 2).plan is None
    assert _account_from_item({k: v for k, v in item.items() if k != "plan"}, 2).plan is None


@pytest.mark.parametrize(
    "bad",
    [
        None,
        True,
        False,
        float("nan"),
        float("inf"),
        float("-inf"),
        "nan",
        "inf",
        "-inf",
        "1e500",
        10**400,
        "bad",
    ],
)
def test_finite_float_rejects_invalid_and_normalizes_negative_zero(bad):
    assert _finite_float(bad) is None
    neg_zero = _finite_float(-0.0)
    assert neg_zero == 0.0
    assert neg_zero is not None and math.copysign(1.0, neg_zero) == 1.0
    neg_zero_str = _finite_float("-0.0")
    assert neg_zero_str == 0.0
    assert neg_zero_str is not None and math.copysign(1.0, neg_zero_str) == 1.0


def test_finite_int_and_safe_fromtimestamp_guards():
    for bad in (None, True, False, float("nan"), float("inf"), float("-inf"), "1e500", "bad"):
        assert _finite_int(bad) is None
    huge = 10**400
    assert _finite_int(huge) == huge
    assert type(_finite_int(huge)) is int
    assert _finite_int(12.9) == 12
    assert _finite_int(-0.0) == 0

    for bad_ts in (float("nan"), float("inf"), float("-inf"), 1e20, -1e20, 1e308, -1e308):
        assert _safe_fromtimestamp(bad_ts) is None
    assert _safe_fromtimestamp(-0.0) == datetime(1970, 1, 1, 0, 0, tzinfo=timezone.utc)


@pytest.mark.parametrize(
    "bad",
    [True, False, float("nan"), float("inf"), float("-inf"), 10**400, "nan", "inf", "-inf"],
)
def test_named_window_rejects_bool_nonfinite_and_huge_int(bad):
    assert _named_window({"fiveHour": bad}, ("fiveHour",), "Claude Code 5-hour") == []


def test_named_window_normalizes_negative_zero():
    windows = _named_window({"fiveHour": -0.0}, ("fiveHour",), "Claude Code 5-hour")
    assert len(windows) == 1
    assert windows[0].used_percent == 0.0
    assert windows[0].used_percent is not None
    assert math.copysign(1.0, windows[0].used_percent) == 1.0


def test_window_from_block_ratio_overflow_huge_ints_and_negative_zero():
    # Float ratio overflow: 1e308 / 1.0 * 100 -> inf, must not leak inf.
    assert _window_from_block("Claude Code 5-hour", {"used": 1e308, "limit": 1.0}) is None
    # Huge exact int ratios succeed when finite and return None on float overflow.
    equal_huge = _window_from_block("Claude Code 5-hour", {"used": 10**400, "limit": 10**400})
    assert equal_huge is not None
    assert equal_huge.used_percent == 100.0
    assert equal_huge.remaining_percent == 0.0
    assert _window_from_block("Claude Code 5-hour", {"used": 10**400, "limit": 1}) is None
    # Underflow to -0.0 is normalized to +0.0.
    underflow = _window_from_block("Claude Code 5-hour", {"used": -1, "limit": 10**400})
    assert underflow is not None
    assert underflow.used_percent == 0.0
    assert underflow.used_percent is not None
    assert math.copysign(1.0, underflow.used_percent) == 1.0
    float_underflow = _window_from_block("Claude Code 5-hour", {"used": -1e-320, "limit": 1e100})
    assert float_underflow is not None
    assert float_underflow.used_percent == 0.0
    assert float_underflow.used_percent is not None
    assert math.copysign(1.0, float_underflow.used_percent) == 1.0
    # Booleans and non-finite pct/used/limit/windowMinutes are rejected.
    assert _window_from_block("Claude Code 5-hour", {"used": True, "limit": 100}) is None
    assert _window_from_block("Claude Code 5-hour", {"used": 10, "limit": True}) is None
    for bad in (True, False, float("nan"), float("inf"), float("-inf"), 10**400):
        assert _window_from_block("Claude Code 5-hour", {"pct": bad}) is None
    neg_zero = _window_from_block("Claude Code 5-hour", {"pct": -0.0})
    assert neg_zero is not None
    assert neg_zero.used_percent == 0.0
    assert neg_zero.used_percent is not None
    assert math.copysign(1.0, neg_zero.used_percent) == 1.0
    bad_win = _window_from_block("Claude Code 5-hour", {"pct": 10, "windowMinutes": True})
    assert bad_win is not None and bad_win.window_minutes is None
    inf_win = _window_from_block("Claude Code 5-hour", {"pct": 10, "windowMinutes": float("inf")})
    assert inf_win is not None and inf_win.window_minutes is None


def test_spend_credits_guards_invalid_values_negative_zero_and_overflow():
    for bad in (True, False, float("nan"), float("inf"), float("-inf"), 10**400):
        assert _usage_credits_from_spend({"spend": {"used": bad, "limit": bad, "pct": bad}}) is None

    neg_zero = _usage_credits_from_spend({"spend": {"used": -0.0, "limit": -0.0, "pct": -0.0}})
    assert neg_zero is not None
    for val in (neg_zero.used, neg_zero.limit, neg_zero.used_percent, neg_zero.remaining):
        assert val == 0.0 and math.copysign(1.0, val) == 1.0

    diff_overflow = _usage_credits_from_spend({"spend": {"used": -1e308, "limit": 1e308}})
    assert diff_overflow is not None
    assert diff_overflow.remaining is None

    pct_overflow = _usage_credits_from_spend({"spend": {"pct": -1e308, "limit": 1e308}})
    assert pct_overflow is not None
    assert pct_overflow.remaining is None


def test_usage_age_seconds_and_hydrated_age_guards():
    now = datetime(2026, 10, 21, 14, 0, tzinfo=timezone.utc)
    for bad_age in (True, False, float("nan"), float("inf"), float("-inf"), 10**400, -5):
        account = _account_from_item(
            {
                "number": 1,
                "email": "a@example.com",
                "usageStatus": "ok",
                "usageFetchedAt": "not-a-date",
                "usageAgeSeconds": bad_age,
                "usage": {"fiveHour": {"pct": 10}},
            },
            1,
            now=now,
        )
        assert account.collected_at is None
        assert not any("s old)" in n for n in account.notes)

    neg_zero_age = _account_from_item(
        {
            "number": 1,
            "email": "a@example.com",
            "usageStatus": "ok",
            "usageFetchedAt": "not-a-date",
            "usageAgeSeconds": -0.0,
            "usage": {"fiveHour": {"pct": 10}},
        },
        1,
        now=now,
    )
    assert neg_zero_age.collected_at == now
    assert any("(0s old)" in n for n in neg_zero_age.notes)

    huge_age = _account_from_item(
        {
            "number": 1,
            "email": "a@example.com",
            "usageStatus": "ok",
            "usageAgeSeconds": 1e308,
            "usage": {"fiveHour": {"pct": 10}},
        },
        1,
        now=now,
    )
    assert huge_age.collected_at is None

    hydrated_overflow = _account_from_item(
        {
            "number": 1,
            "email": "a@example.com",
            "usageStatus": "unavailable",
            "usage": None,
            "lastGoodUsage": {"sevenDay": {"pct": 100.0, "resetsAt": "2099-01-02T00:00:00Z"}},
            "lastGoodAgeSeconds": 1e308,
        },
        1,
        now=now,
    )
    assert hydrated_overflow.error is None
    assert hydrated_overflow.collected_at is None

    for bad_age in (True, float("nan"), float("inf"), 10**400):
        hydrated = _hydrate_from_item({"lastGoodUsage": {"fiveHour": {"pct": 5}}, "lastGoodAgeSeconds": bad_age})
        assert hydrated is not None and hydrated[1] is None


@pytest.mark.parametrize(
    "bad_fetched_at",
    [True, False, float("nan"), float("inf"), float("-inf"), 10**400, -sys.float_info.max],
)
def test_hydrate_from_cache_rejects_invalid_and_overflowing_fetched_at(bad_fetched_at):
    cache = {
        "accounts": {
            "2": {
                "email": "a@example.com",
                "lastGood": {"seven_day": {"pct": 100.0}},
                "fetchedAt": bad_fetched_at,
            }
        }
    }
    hydrated = _hydrate_from_cache(cache, number=2, email="a@example.com")
    assert hydrated is not None
    _, age_s, fetched_iso = hydrated
    assert age_s is None
    assert fetched_iso is None


def test_hydrate_from_cache_out_of_range_and_negative_zero_timestamps():
    for ts in (1e20, -1e20):
        cache = {"accounts": {"2": {"lastGood": {"seven_day": {"pct": 100.0}}, "fetchedAt": ts}}}
        hydrated = _hydrate_from_cache(cache, number=2, email=None)
        assert hydrated is not None
        assert hydrated[1] is None
        assert hydrated[2] is None

    cache_zero = {"accounts": {"2": {"lastGood": {"seven_day": {"pct": 100.0}}, "fetchedAt": -0.0}}}
    hydrated_zero = _hydrate_from_cache(cache_zero, number=2, email=None)
    assert hydrated_zero is not None
    assert hydrated_zero[2] == "1970-01-01T00:00:00Z"


@pytest.mark.parametrize(
    "payload",
    [
        ('{"n": ' + "9" * 5000 + "}").encode("utf-8"),
        b"\xff\xfe\x00invalid-utf8",
        ("[" * 2000 + "]" * 2000).encode("utf-8"),
    ],
)
def test_load_usage_cache_handles_huge_int_non_utf8_and_deep_nesting(tmp_path, monkeypatch, payload):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "xdg"))
    cache_path = tmp_path / "xdg" / "claude-swap" / "cache" / "usage.json"
    cache_path.parent.mkdir(parents=True)
    cache_path.write_bytes(payload)
    assert _load_usage_cache() is None
