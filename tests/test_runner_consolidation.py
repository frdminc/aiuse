import time
from datetime import datetime, timedelta, timezone

from aiuse.collectors.runner import (
    _consolidate_accounts,
    _matching_window,
    _select_and_cross_check,
    run_collectors,
)
from aiuse.models import AccountUsage, BillingKind, QuotaWindow, UsageCredits


def _account(source: str, provider: str, *, error: str | None = None) -> AccountUsage:
    return AccountUsage(
        source=source,
        provider=provider,
        billing_kind=BillingKind.SUBSCRIPTION_WINDOW,
        windows=[] if error else [QuotaWindow(label="quota", used_percent=10)],
        error=error,
    )


def test_cswap_is_only_claude_authority_when_enabled():
    accounts = _consolidate_accounts(
        [
            _account("cswap", "claude"),
            _account("codexbar", "claude"),
        ],
        cswap_authoritative=True,
    )
    assert [(account.source, account.provider) for account in accounts] == [("cswap", "claude")]


def test_tokscale_is_removed_when_codexbar_has_live_provider_data():
    accounts = _consolidate_accounts(
        [
            _account("codexbar", "codex"),
            _account("tokscale", "codex"),
            _account("codexbar", "grok"),
            _account("tokscale", "grok-build"),
        ],
        cswap_authoritative=True,
    )
    assert [account.source for account in accounts] == ["codexbar", "codexbar"]


def test_tokscale_remains_as_fallback_after_codexbar_error():
    accounts, checks = _select_and_cross_check(
        [
            _account("codexbar", "copilot", error="failed"),
            _account("tokscale", "copilot"),
        ],
        cswap_authoritative=True,
    )
    assert [account.source for account in accounts] == ["tokscale"]
    assert checks[0].status == "warning"


def test_copilot_prefers_tokscale_over_codexbar_when_both_live():
    accounts, _checks = _select_and_cross_check(
        [
            _account("codexbar", "copilot"),
            _account("tokscale", "copilot"),
        ],
        cswap_authoritative=True,
    )
    assert [account.source for account in accounts] == ["tokscale"]


def _cursor_with_grok_bot_pool() -> AccountUsage:
    return AccountUsage(
        source="codexbar",
        provider="cursor",
        billing_kind=BillingKind.SUBSCRIPTION_WINDOW,
        windows=[
            QuotaWindow(label="total", used_percent=50.0, window_minutes=43200, window_id="primary"),
            QuotaWindow(
                label="grok-bot",
                used_percent=36.98,
                remaining_percent=63.02,
                window_minutes=10080,
                window_id="cursor-grok-bot",
            ),
        ],
    )


def test_standalone_grok_bot_row_consolidates_with_cursor_pool_without_grok():
    cursor = _cursor_with_grok_bot_pool()
    standalone = AccountUsage(
        source="tokscale",
        provider="grok-bot",
        billing_kind=BillingKind.SUBSCRIPTION_WINDOW,
        windows=[QuotaWindow(label="Grok Bot Weekly", used_percent=36.92, remaining_percent=63.08)],
    )
    accounts, _checks = _select_and_cross_check([cursor, standalone], cswap_authoritative=True)
    by_provider = {account.provider: account for account in accounts}
    assert set(by_provider) == {"cursor", "grok"}
    assert [w.label for w in by_provider["cursor"].windows] == ["total"]
    assert any("grok-bot window folded" in note for note in by_provider["grok"].notes)

    cursor_only_grok_bot = AccountUsage(
        source="codexbar",
        provider="cursor",
        billing_kind=BillingKind.SUBSCRIPTION_WINDOW,
        windows=[
            QuotaWindow(
                label="grok-bot",
                used_percent=36.98,
                remaining_percent=63.02,
                window_minutes=10080,
                window_id="cursor-grok-bot",
            ),
            QuotaWindow(label="on-demand", used_percent=10.0, window_minutes=43200, window_id="on-demand"),
        ],
    )
    standalone2 = AccountUsage(
        source="tokscale",
        provider="grok-bot",
        billing_kind=BillingKind.SUBSCRIPTION_WINDOW,
        windows=[QuotaWindow(label="Grok Bot Weekly", used_percent=36.92, remaining_percent=63.08)],
    )
    accounts2, checks2 = _select_and_cross_check([cursor_only_grok_bot, standalone2], cswap_authoritative=True)
    assert [account.provider for account in accounts2] == ["grok"]
    assert all(check.provider != "cursor" for check in checks2)
    assert any("Legacy cursor row consolidated" in note for note in accounts2[0].notes)


def test_codexbar_grok_and_tokscale_grok_bot_collapse_to_single_grok_row():
    grok = AccountUsage(
        source="codexbar",
        provider="grok",
        account="user@example.com",
        billing_kind=BillingKind.SUBSCRIPTION_WINDOW,
        windows=[
            QuotaWindow(label="Grok usage limit", used_percent=100.0, remaining_percent=0.0, window_minutes=10080)
        ],
    )
    tokscale_bot = AccountUsage(
        source="tokscale",
        provider="grok-bot",
        account="user@example.com",
        billing_kind=BillingKind.SUBSCRIPTION_WINDOW,
        windows=[QuotaWindow(label="Grok Bot Weekly", used_percent=54.0, remaining_percent=46.0)],
    )
    accounts, _checks = _select_and_cross_check([grok, tokscale_bot], cswap_authoritative=True)
    assert [(a.source, a.provider) for a in accounts] == [("codexbar", "grok")]


def test_tokscale_grok_build_and_grok_bot_dedupe_to_single_grok_row():
    grok_build = AccountUsage(
        source="tokscale",
        provider="grok-build",
        billing_kind=BillingKind.SUBSCRIPTION_WINDOW,
        windows=[QuotaWindow(label="Grok weekly quota", used_percent=5.0, remaining_percent=95.0)],
    )
    grok_bot = AccountUsage(
        source="tokscale",
        provider="grok-bot",
        billing_kind=BillingKind.SUBSCRIPTION_WINDOW,
        windows=[QuotaWindow(label="Grok weekly quota", used_percent=54.0, remaining_percent=46.0)],
        notes=["from grok-bot"],
    )
    accounts, _checks = _select_and_cross_check([grok_bot, grok_build], cswap_authoritative=True)
    assert len(accounts) == 1
    assert (accounts[0].source, accounts[0].provider) == ("tokscale", "grok")
    assert accounts[0].windows[0].used_percent == 5.0
    assert "from grok-bot" in accounts[0].notes


def test_same_email_grok_and_cursor_consolidate_keeping_credits():
    grok = AccountUsage(
        source="codexbar",
        provider="grok",
        account="user@example.com",
        billing_kind=BillingKind.SUBSCRIPTION_WINDOW,
        usage_credits=UsageCredits(remaining=11.46, currency="USD"),
        windows=[QuotaWindow(label="Grok usage limit", used_percent=100.0, window_minutes=10080)],
    )
    cursor = AccountUsage(
        source="codexbar",
        provider="cursor",
        account="user@example.com",
        billing_kind=BillingKind.SUBSCRIPTION_WINDOW,
        windows=[
            QuotaWindow(label="total", used_percent=50.0, window_minutes=43200, window_id="primary"),
            QuotaWindow(label="auto", used_percent=37.0, window_minutes=43200, window_id="secondary"),
            QuotaWindow(label="grok-bot", used_percent=54.0, window_minutes=10080, window_id="cursor-grok-bot"),
        ],
    )
    accounts, checks = _select_and_cross_check([grok, cursor], cswap_authoritative=True)
    assert [a.provider for a in accounts] == ["grok"]
    assert accounts[0].usage_credits is not None
    assert accounts[0].usage_credits.remaining == 11.46
    assert all(check.provider != "cursor" for check in checks)
    assert any("Legacy cursor row consolidated" in note for note in accounts[0].notes)


def test_grok_product_usage_cursor_consolidates_anonymous_cursor_row():
    grok = AccountUsage(
        source="codexbar",
        provider="grok",
        billing_kind=BillingKind.SUBSCRIPTION_WINDOW,
        windows=[QuotaWindow(label="Grok usage limit", used_percent=100.0, window_minutes=10080)],
        raw={
            "productUsage": [{"product": "GrokBuild", "usagePercent": 5.0}, {"product": "Cursor", "usagePercent": 37.0}]
        },
    )
    cursor = AccountUsage(
        source="codexbar",
        provider="cursor",
        account="user@example.com",
        billing_kind=BillingKind.SUBSCRIPTION_WINDOW,
        windows=[QuotaWindow(label="auto", used_percent=37.0, window_minutes=43200, window_id="secondary")],
    )
    accounts, _checks = _select_and_cross_check([grok, cursor], cswap_authoritative=True)
    assert [a.provider for a in accounts] == ["grok"]
    assert accounts[0].account == "user@example.com"


def test_cursor_unified_plan_and_matching_weekly_reset_consolidate():
    reset = datetime(2026, 12, 28, 20, 39, 13, tzinfo=timezone.utc)
    grok = AccountUsage(
        source="codexbar",
        provider="grok",
        billing_kind=BillingKind.SUBSCRIPTION_WINDOW,
        windows=[QuotaWindow(label="Grok usage limit", used_percent=100.0, resets_at=reset, window_minutes=10080)],
    )
    unified_cursor = AccountUsage(
        source="codexbar",
        provider="cursor",
        plan="Cursor unified_ultra",
        billing_kind=BillingKind.SUBSCRIPTION_WINDOW,
        windows=[QuotaWindow(label="auto", used_percent=37.0, window_minutes=43200, window_id="secondary")],
    )
    accounts, _checks = _select_and_cross_check([grok, unified_cursor], cswap_authoritative=True)
    assert [a.provider for a in accounts] == ["grok"]

    grok2 = AccountUsage(
        source="codexbar",
        provider="grok",
        billing_kind=BillingKind.SUBSCRIPTION_WINDOW,
        windows=[QuotaWindow(label="Grok usage limit", used_percent=100.0, resets_at=reset, window_minutes=10080)],
    )
    reset_cursor = AccountUsage(
        source="codexbar",
        provider="cursor",
        billing_kind=BillingKind.SUBSCRIPTION_WINDOW,
        windows=[
            QuotaWindow(
                label="auto",
                used_percent=37.0,
                resets_at=reset + timedelta(seconds=60),
                window_minutes=10080,
                window_id="secondary",
            )
        ],
    )
    accounts2, _checks2 = _select_and_cross_check([grok2, reset_cursor], cswap_authoritative=True)
    assert [a.provider for a in accounts2] == ["grok"]


def test_distinct_email_grok_and_cursor_stay_separate_seats():
    grok = AccountUsage(
        source="codexbar",
        provider="grok",
        account="alice@example.com",
        billing_kind=BillingKind.SUBSCRIPTION_WINDOW,
        windows=[QuotaWindow(label="Grok usage limit", used_percent=20.0, window_minutes=10080)],
    )
    cursor = AccountUsage(
        source="codexbar",
        provider="cursor",
        account="bob@corp.com",
        billing_kind=BillingKind.SUBSCRIPTION_WINDOW,
        windows=[QuotaWindow(label="auto", used_percent=37.0, window_minutes=43200, window_id="secondary")],
    )
    accounts, _checks = _select_and_cross_check([grok, cursor], cswap_authoritative=True)
    assert sorted((a.provider, a.account) for a in accounts) == [
        ("cursor", "bob@corp.com"),
        ("grok", "alice@example.com"),
    ]


def test_wallet_only_grok_billing_receives_cursor_grok_bot_weekly_window():
    reset = datetime(2026, 12, 28, 20, 39, 13, tzinfo=timezone.utc)
    wallet = AccountUsage(
        source="grok_billing",
        provider="grok",
        usage_credits=UsageCredits(remaining=16.57, currency="USD"),
    )
    cursor = AccountUsage(
        source="codexbar",
        provider="cursor",
        billing_kind=BillingKind.SUBSCRIPTION_WINDOW,
        windows=[
            QuotaWindow(
                label="grok-bot",
                used_percent=54.0,
                remaining_percent=46.0,
                resets_at=reset,
                window_minutes=10080,
                window_id="cursor-grok-bot",
            )
        ],
    )
    accounts, _checks = _select_and_cross_check([wallet, cursor], cswap_authoritative=True)
    assert [a.provider for a in accounts] == ["grok"]
    assert accounts[0].usage_credits is not None
    assert accounts[0].usage_credits.remaining == 16.57
    assert accounts[0].billing_kind == BillingKind.SUBSCRIPTION_WINDOW
    assert len(accounts[0].windows) == 1
    assert accounts[0].windows[0].label == "Grok weekly quota"
    assert accounts[0].windows[0].window_id == "primary"
    assert accounts[0].windows[0].used_percent == 54.0


def test_anonymous_legacy_cursor_strips_grok_bot_and_keeps_monthly_auto():
    grok = AccountUsage(
        source="codexbar",
        provider="grok",
        account="user@example.com",
        billing_kind=BillingKind.SUBSCRIPTION_WINDOW,
        windows=[QuotaWindow(label="Grok usage limit", used_percent=20.0, window_minutes=10080)],
    )
    cursor = AccountUsage(
        source="codexbar",
        provider="cursor",
        account=None,
        billing_kind=BillingKind.SUBSCRIPTION_WINDOW,
        windows=[
            QuotaWindow(label="auto", used_percent=40.0, window_minutes=43200, window_id="secondary"),
            QuotaWindow(label="grok-bot", used_percent=54.0, window_minutes=10080, window_id="cursor-grok-bot"),
        ],
    )
    accounts, _checks = _select_and_cross_check([grok, cursor], cswap_authoritative=True)
    by_provider = {a.provider: a for a in accounts}
    assert set(by_provider) == {"grok", "cursor"}
    assert [w.label for w in by_provider["cursor"].windows] == ["auto"]
    assert any("grok-bot window folded" in note for note in by_provider["grok"].notes)


def test_anonymous_cursor_with_matching_grok_bot_reset_keeps_monthly_pools():
    reset = datetime(2026, 12, 28, 20, 39, 13, tzinfo=timezone.utc)
    grok = AccountUsage(
        source="codexbar",
        provider="grok",
        account="user@example.com",
        billing_kind=BillingKind.SUBSCRIPTION_WINDOW,
        windows=[QuotaWindow(label="Grok usage limit", used_percent=20.0, resets_at=reset, window_minutes=10080)],
    )
    cursor = AccountUsage(
        source="codexbar",
        provider="cursor",
        account=None,
        billing_kind=BillingKind.SUBSCRIPTION_WINDOW,
        windows=[
            QuotaWindow(label="total", used_percent=50.0, window_minutes=43200, window_id="primary"),
            QuotaWindow(label="auto", used_percent=40.0, window_minutes=43200, window_id="secondary"),
            QuotaWindow(label="third-party", used_percent=10.0, window_minutes=43200, window_id="tertiary"),
            QuotaWindow(
                label="grok-bot",
                used_percent=54.0,
                resets_at=reset + timedelta(seconds=30),
                window_minutes=10080,
                window_id="cursor-grok-bot",
            ),
        ],
    )
    accounts, _checks = _select_and_cross_check([grok, cursor], cswap_authoritative=True)
    by_provider = {a.provider: a for a in accounts}
    assert set(by_provider) == {"grok", "cursor"}
    assert [w.label for w in by_provider["cursor"].windows] == ["total", "auto", "third-party"]
    assert any("grok-bot window folded" in note for note in by_provider["grok"].notes)


def test_multiple_grok_seats_ignore_anonymous_cursor_row():
    grok_a = AccountUsage(
        source="grok_billing",
        provider="grok",
        account="alice@example.com",
        usage_credits=UsageCredits(remaining=10.0, currency="USD"),
    )
    grok_b = AccountUsage(
        source="grok_billing",
        provider="grok",
        account="bob@example.com",
        usage_credits=UsageCredits(remaining=20.0, currency="USD"),
    )
    cursor = AccountUsage(
        source="codexbar",
        provider="cursor",
        account=None,
        billing_kind=BillingKind.SUBSCRIPTION_WINDOW,
        windows=[
            QuotaWindow(
                label="grok-bot",
                used_percent=100.0,
                remaining_percent=0.0,
                window_minutes=10080,
                window_id="cursor-grok-bot",
            )
        ],
    )
    accounts, _checks = _select_and_cross_check([grok_a, grok_b, cursor], cswap_authoritative=True)
    grok_rows = [a for a in accounts if a.provider == "grok"]
    assert len(grok_rows) == 2
    assert all(not a.windows for a in grok_rows)
    assert any(a.provider == "cursor" for a in accounts)


def test_wallet_only_grok_preserves_cursor_monthly_or_donates_unified_weekly():
    reset = datetime(2026, 12, 28, 20, 39, 13, tzinfo=timezone.utc)
    wallet_weekly = AccountUsage(
        source="grok_billing",
        provider="grok",
        account="user@example.com",
        usage_credits=UsageCredits(remaining=12.0, currency="USD"),
    )
    unified_cursor = AccountUsage(
        source="codexbar",
        provider="cursor",
        account="user@example.com",
        plan="Cursor unified_ultra",
        billing_kind=BillingKind.SUBSCRIPTION_WINDOW,
        windows=[
            QuotaWindow(label="auto", used_percent=37.0, resets_at=reset, window_minutes=10080, window_id="secondary")
        ],
    )
    accounts_w, _ = _select_and_cross_check([wallet_weekly, unified_cursor], cswap_authoritative=True)
    assert [a.provider for a in accounts_w] == ["grok"]
    assert len(accounts_w[0].windows) == 1
    assert accounts_w[0].windows[0].label == "Grok weekly quota"
    assert accounts_w[0].windows[0].used_percent == 37.0

    wallet_monthly = AccountUsage(
        source="grok_billing",
        provider="grok",
        account="user@example.com",
        usage_credits=UsageCredits(remaining=0.0, currency="USD"),
    )
    monthly_cursor = AccountUsage(
        source="codexbar",
        provider="cursor",
        account="user@example.com",
        billing_kind=BillingKind.SUBSCRIPTION_WINDOW,
        windows=[QuotaWindow(label="auto", used_percent=20.0, window_minutes=43200, window_id="secondary")],
    )
    accounts_m, _ = _select_and_cross_check([wallet_monthly, monthly_cursor], cswap_authoritative=True)
    assert sorted(a.provider for a in accounts_m) == ["cursor", "grok"]


def test_hidden_pools_grok_default_hides_aliased_grok_bot_row():
    from aiuse.collectors.runner import _apply_hidden_pools

    grok_bot = AccountUsage(
        source="tokscale",
        provider="grok-bot",
        billing_kind=BillingKind.SUBSCRIPTION_WINDOW,
        windows=[QuotaWindow(label="Grok weekly quota", used_percent=12.0, window_minutes=10080)],
    )
    accounts = [grok_bot]
    hidden = _apply_hidden_pools(accounts, {"hidden_pools": {"grok/default": "hide unified grok"}})
    assert accounts == []
    assert "grok/default" in hidden


def test_gemini_weekly_does_not_match_claude_gpt_weekly():
    gemini = QuotaWindow(
        label="Gemini weekly",
        used_percent=13.5,
        remaining_percent=86.5,
        window_minutes=10080,
    )
    claude = QuotaWindow(
        label="Claude/GPT weekly",
        used_percent=99.0,
        remaining_percent=1.0,
        window_minutes=10080,
    )
    same = QuotaWindow(
        label="Claude/GPT weekly",
        used_percent=99.0,
        remaining_percent=1.0,
        window_minutes=10080,
    )
    assert _matching_window(gemini, [claude], set()) is None
    assert _matching_window(claude, [gemini, same], set()) is same


def test_fresh_openusage_does_not_hide_codexbar_gemini_exhaustion():
    """OpenUsage omits Gemini. A fresh Claude/GPT-only row must not outrank CodexBar."""
    from aiuse.models import utcnow

    now = utcnow()
    codexbar = AccountUsage(
        source="codexbar",
        provider="antigravity",
        collected_at=now - timedelta(hours=3),
        billing_kind=BillingKind.SUBSCRIPTION_WINDOW,
        windows=[
            QuotaWindow(
                label="Gemini weekly",
                used_percent=100.0,
                remaining_percent=0.0,
                window_minutes=10080,
                window_id="antigravity-quota-summary-gemini-argon-wtu-weekly",
            ),
            QuotaWindow(
                label="Gemini weekly",
                used_percent=13.5,
                remaining_percent=86.5,
                window_minutes=10080,
                window_id="antigravity-quota-summary-gemini-weekly",
            ),
            QuotaWindow(
                label="Claude/GPT weekly",
                used_percent=99.0,
                remaining_percent=1.0,
                window_minutes=10080,
            ),
        ],
    )
    openusage = AccountUsage(
        source="openusage_ai",
        provider="antigravity",
        collected_at=now,
        billing_kind=BillingKind.SUBSCRIPTION_WINDOW,
        windows=[
            QuotaWindow(
                label="Claude/GPT 5-hour",
                used_percent=0.0,
                remaining_percent=100.0,
                window_minutes=300,
            ),
            QuotaWindow(
                label="Claude/GPT weekly",
                used_percent=99.0,
                remaining_percent=1.0,
                window_minutes=10080,
            ),
        ],
    )
    selected, checks = _select_and_cross_check(
        [openusage, codexbar],
        cswap_authoritative=False,
        fresh_threshold_seconds=1500,
    )
    assert [account.source for account in selected] == ["codexbar"]
    assert any(window.remaining_percent == 0.0 for window in selected[0].windows)
    text = " ".join(check.message for check in checks)
    assert "Gemini weekly differs" not in text


def test_cross_check_reports_consistent_duplicate_measurements():
    codexbar = _account("codexbar", "codex")
    tokscale = _account("tokscale", "codex")
    codexbar.windows[0].label = "Codex weekly quota"
    tokscale.windows[0].label = "Codex weekly quota"
    accounts, checks = _select_and_cross_check([codexbar, tokscale], cswap_authoritative=True)
    assert [account.source for account in accounts] == ["codexbar"]
    assert any(c.status == "consistent" for c in checks)


def test_opencode_zen_native_source_cross_checks_codexbar_but_keeps_codexbar_selected():
    codexbar = AccountUsage(
        source="codexbar",
        provider="opencode-zen",
        billing_kind=BillingKind.PREPAID_BALANCE,
        balance_usd=4.25,
    )
    native = AccountUsage(
        source="opencode_zen",
        provider="opencode-zen",
        billing_kind=BillingKind.PREPAID_BALANCE,
        balance_usd=4.25,
    )

    accounts, checks = _select_and_cross_check([codexbar, native], cswap_authoritative=True)

    assert [(account.source, account.provider) for account in accounts] == [("codexbar", "opencode-zen")]
    check = next(check for check in checks if check.provider == "opencode-zen")
    assert check.status == "consistent"
    assert check.sources == ["CodexBar", "OpenCode Zen (native)"]


def test_cross_check_warns_when_percentages_disagree():
    codexbar = _account("codexbar", "codex")
    tokscale = _account("tokscale", "codex")
    codexbar.windows[0].label = "Codex weekly quota"
    tokscale.windows[0].label = "Codex weekly quota"
    tokscale.windows[0].used_percent = 30
    accounts, checks = _select_and_cross_check([codexbar, tokscale], cswap_authoritative=True)
    assert [account.source for account in accounts] == ["codexbar"]
    warn = next(c for c in checks if c.status == "warning")
    assert "percentage points" in warn.message


def test_opencode_go_native_expired_beats_codexbar_local_estimate():
    native = AccountUsage(
        source="opencode_go",
        provider="opencode-go",
        plan="expired",
        billing_kind=BillingKind.SUBSCRIPTION_WINDOW,
        windows=[QuotaWindow(label="OpenCode Go", remaining_percent=0.0, reset_description="subscription expired")],
        notes=["OpenCode Go has no active subscription (expired or not renewed)."],
    )
    local = _account("codexbar", "opencode-go")
    local.notes = [
        "Live data fetched by CodexBar via local.",
        "OpenCode Go local estimate (SQLite costs vs fixed caps) — may diverge "
        "from the official Go limit; prefer CodexBar web when available.",
    ]
    local.windows[0].label = "OpenCode Go monthly quota (3)"
    local.windows[0].used_percent = 1.9
    local.windows[0].remaining_percent = 98.1

    accounts, checks = _select_and_cross_check([local, native], cswap_authoritative=True)
    assert [(account.source, account.plan) for account in accounts] == [("opencode_go", "expired")]
    warn = next(check for check in checks if check.status == "warning")
    assert "local cost estimate" in warn.message.casefold()


def test_opencode_cross_check_names_local_estimate_when_openusage_disagrees():
    """CodexBar web monthly 0% vs OpenUsage estimated ~19% — prefer web billing."""
    codexbar = _account("codexbar", "opencode-go")
    codexbar.notes = ["Live data fetched by CodexBar via web."]
    codexbar.windows[0].label = "OpenCode Go monthly quota (3)"
    codexbar.windows[0].used_percent = 100.0
    codexbar.windows[0].remaining_percent = 0.0
    codexbar.windows[0].window_minutes = 43200

    openusage = _account("openusage_ai", "opencode-go")
    openusage.notes = [
        "Live data fetched by OpenUsage via cli.",
        "OpenUsage marked estimated (local cost vs fixed $ caps): session, weekly, monthly. "
        "May understate used quota versus official OpenCode web billing.",
    ]
    openusage.windows[0].label = "OpenCode monthly"
    openusage.windows[0].used_percent = 80.6
    openusage.windows[0].remaining_percent = 19.4
    openusage.windows[0].window_minutes = 43200
    openusage.windows[0].raw = {"estimated": True, "unit": "usd", "limit": 60}

    accounts, checks = _select_and_cross_check([codexbar, openusage], cswap_authoritative=True)
    assert [account.source for account in accounts] == ["codexbar"]
    warn = next(c for c in checks if c.status == "warning" and c.provider == "opencode-go")
    assert "local cost estimate" in warn.message.casefold()
    assert "OpenUsage.ai" in warn.message
    assert "CodexBar" in warn.message
    assert "percentage points" in warn.message


def test_7d_window_label_matches_weekly_window():
    codexbar = _account("codexbar", "codex")
    codexbar.windows[0].label = "Codex weekly quota"
    openusage = _account("openusage_sh", "codex")
    openusage.windows[0].label = "weekly"

    _accounts, checks = _select_and_cross_check([codexbar, openusage], cswap_authoritative=True)

    assert any(check.status == "consistent" for check in checks)


def test_multi_source_prefers_codexbar_and_cross_checks_all_peers():
    """caut + openusage + tokscale peers cross-check; only codexbar is selected."""
    codexbar = _account("codexbar", "codex")
    caut = _account("caut", "codex")
    openusage = _account("openusage_ai", "codex")
    tokscale = _account("tokscale", "codex")
    for row in (codexbar, caut, openusage, tokscale):
        row.windows[0].label = "weekly"
        row.windows[0].used_percent = 10
    accounts, checks = _select_and_cross_check(
        [codexbar, caut, openusage, tokscale],
        cswap_authoritative=True,
    )
    assert [a.source for a in accounts] == ["codexbar"]
    # All pairs among 4 sources → C(4,2) = 6 pair comparisons
    assert len([c for c in checks if c.status == "consistent"]) >= 3
    sources_seen = {tuple(c.sources) for c in checks if c.status == "consistent"}
    assert any("CodexBar" in s and "caut" in s for s in sources_seen)
    assert any("OpenUsage.ai" in s for s in sources_seen)


def test_caut_selected_when_codexbar_missing():
    caut = _account("caut", "codex")
    tokscale = _account("tokscale", "codex")
    accounts, _ = _select_and_cross_check([caut, tokscale], cswap_authoritative=True)
    assert [a.source for a in accounts] == ["caut"]


def test_claude_cross_check_matches_accounts_case_insensitively():
    cswap_row = _account("cswap", "claude")
    cswap_row.account = "User@Example.com"
    cswap_row.windows[0].label = "Claude Code weekly"
    codexbar_row = _account("codexbar", "claude")
    codexbar_row.account = "user@example.com"
    codexbar_row.windows[0].label = "Claude Code weekly"
    codexbar_row.windows[0].used_percent = 50

    accounts, checks = _select_and_cross_check([cswap_row, codexbar_row], cswap_authoritative=True)

    assert [account.source for account in accounts] == ["cswap"]
    assert checks[0].status == "warning"
    assert "percentage points" in checks[0].message


def test_single_account_per_source_is_normalized_automatically():
    codexbar = _account("codexbar", "codex")
    codexbar.account = "me@example.com"
    openusage = _account("openusage_sh", "codex")
    openusage.account = "codex-cli"
    anonymous = _account("openusage_ai", "codex")

    selected, checks = _select_and_cross_check([codexbar, openusage, anonymous], cswap_authoritative=True)

    assert selected[0].account == "me@example.com"
    assert openusage.account == "me@example.com"
    assert not any("account identifiers differ" in check.message for check in checks)


def test_multi_account_alias_is_not_guessed_and_gives_toml_hint():
    codexbar_one = _account("codexbar", "codex")
    codexbar_one.account = "one@example.com"
    codexbar_two = _account("codexbar", "codex")
    codexbar_two.account = "two@example.com"
    openusage = _account("openusage_sh", "codex")
    openusage.account = "codex-cli"

    _selected, checks = _select_and_cross_check([codexbar_one, codexbar_two, openusage], cswap_authoritative=True)

    assert openusage.account == "codex-cli"
    assert any("[account_aliases.codex.openusage_sh]" in check.message for check in checks)


def test_explicit_multi_account_alias_is_applied():
    codexbar_one = _account("codexbar", "codex")
    codexbar_one.account = "one@example.com"
    codexbar_two = _account("codexbar", "codex")
    codexbar_two.account = "two@example.com"
    openusage = _account("openusage_sh", "codex")
    openusage.account = "codex-cli"

    _selected, _checks = _select_and_cross_check(
        [codexbar_one, codexbar_two, openusage],
        cswap_authoritative=True,
        account_aliases={"codex": {"openusage_sh": {"codex-cli": "one@example.com"}}},
    )

    assert openusage.account == "one@example.com"


def test_claude_gets_cross_checked_when_cswap_disabled():
    codexbar_row = _account("codexbar", "claude")
    tokscale_row = _account("tokscale", "claude")
    codexbar_row.windows[0].used_percent = 5
    tokscale_row.windows[0].used_percent = 90

    accounts, checks = _select_and_cross_check([codexbar_row, tokscale_row], cswap_authoritative=False)

    assert [account.source for account in accounts] == ["codexbar"]
    assert checks
    assert checks[0].status == "warning"


def test_run_collectors_runs_sources_concurrently_not_sequentially(monkeypatch):
    def slow_cswap(**_kwargs):
        time.sleep(1)
        return [_account("cswap", "claude")]

    def slow_codexbar(**_kwargs):
        time.sleep(1)
        return [_account("codexbar", "codex")]

    def slow_tokscale(**_kwargs):
        time.sleep(1)
        return [_account("tokscale", "grok")]

    monkeypatch.setattr("aiuse.collectors.runner.collect_cswap", slow_cswap)
    monkeypatch.setattr("aiuse.collectors.runner.collect_codexbar", slow_codexbar)
    monkeypatch.setattr("aiuse.collectors.runner.collect_tokscale", slow_tokscale)
    monkeypatch.setattr("aiuse.collectors.runner.collect_google_developer", lambda **_k: [])
    monkeypatch.setattr("aiuse.collectors.runner.collect_caut", lambda **_k: [])
    monkeypatch.setattr("aiuse.collectors.runner.collect_caam", lambda **_k: [])
    monkeypatch.setattr("aiuse.collectors.runner.collect_openusage_ai", lambda **_k: [])
    monkeypatch.setattr("aiuse.collectors.runner.collect_openusage_sh", lambda **_k: [])
    monkeypatch.setattr("aiuse.collectors.runner.collect_opencode_zen", lambda **_k: [])
    monkeypatch.setattr("aiuse.collectors.runner.collect_opencode_go", lambda **_k: [])
    monkeypatch.setattr("aiuse.collectors.runner.collect_clinepass", lambda **_k: [])
    monkeypatch.setattr("aiuse.collectors.runner.collect_openrouter", lambda **_k: [])
    monkeypatch.setattr("aiuse.collectors.runner.collect_deepseek", lambda **_k: [])
    monkeypatch.setattr("aiuse.collectors.runner.collect_rfab", lambda **_k: [])
    monkeypatch.setattr("aiuse.collectors.runner.collect_hermes", lambda **_k: [])
    monkeypatch.setattr("aiuse.collectors.runner.collect_muse", lambda **_k: [])
    monkeypatch.setattr("aiuse.collectors.runner.collect_qwencloud", lambda **_k: [])
    monkeypatch.setattr("aiuse.collectors.runner.collect_bailian", lambda **_k: [])
    monkeypatch.setattr("aiuse.collectors.runner.collect_acp", lambda **_k: [])
    monkeypatch.setattr("aiuse.collectors.runner.collect_sipb", lambda **_k: [])
    monkeypatch.setattr("aiuse.collectors.runner.collect_paseo", lambda **_k: [])
    monkeypatch.setattr("aiuse.collectors.runner.collect_grok", lambda **_k: [])

    start = time.monotonic()
    snapshot = run_collectors({})
    elapsed = time.monotonic() - start

    # Concurrent execution takes about one second; sequential execution takes
    # at least three. Keep a full second of scheduler headroom.
    assert elapsed < 2
    assert {account.provider for account in snapshot.accounts} == {"claude", "codex", "grok"}
    assert snapshot.collector_errors == []


def test_run_collectors_keeps_other_sources_when_one_raises(monkeypatch):
    def failing_cswap(**_kwargs):
        raise RuntimeError("boom")

    monkeypatch.setattr("aiuse.collectors.runner.collect_cswap", failing_cswap)
    monkeypatch.setattr(
        "aiuse.collectors.runner.collect_codexbar",
        lambda **_kwargs: [_account("codexbar", "codex")],
    )
    monkeypatch.setattr(
        "aiuse.collectors.runner.collect_tokscale",
        lambda **_kwargs: [_account("tokscale", "grok")],
    )
    monkeypatch.setattr("aiuse.collectors.runner.collect_google_developer", lambda **_k: [])
    monkeypatch.setattr("aiuse.collectors.runner.collect_caut", lambda **_k: [])
    monkeypatch.setattr("aiuse.collectors.runner.collect_caam", lambda **_k: [])
    monkeypatch.setattr("aiuse.collectors.runner.collect_openusage_ai", lambda **_k: [])
    monkeypatch.setattr("aiuse.collectors.runner.collect_openusage_sh", lambda **_k: [])
    monkeypatch.setattr("aiuse.collectors.runner.collect_opencode_zen", lambda **_k: [])
    monkeypatch.setattr("aiuse.collectors.runner.collect_opencode_go", lambda **_k: [])
    monkeypatch.setattr("aiuse.collectors.runner.collect_clinepass", lambda **_k: [])
    monkeypatch.setattr("aiuse.collectors.runner.collect_openrouter", lambda **_k: [])
    monkeypatch.setattr("aiuse.collectors.runner.collect_deepseek", lambda **_k: [])
    monkeypatch.setattr("aiuse.collectors.runner.collect_rfab", lambda **_k: [])
    monkeypatch.setattr("aiuse.collectors.runner.collect_hermes", lambda **_k: [])
    monkeypatch.setattr("aiuse.collectors.runner.collect_muse", lambda **_k: [])
    monkeypatch.setattr("aiuse.collectors.runner.collect_qwencloud", lambda **_k: [])
    monkeypatch.setattr("aiuse.collectors.runner.collect_bailian", lambda **_k: [])
    monkeypatch.setattr("aiuse.collectors.runner.collect_acp", lambda **_k: [])
    monkeypatch.setattr("aiuse.collectors.runner.collect_sipb", lambda **_k: [])
    monkeypatch.setattr("aiuse.collectors.runner.collect_paseo", lambda **_k: [])
    monkeypatch.setattr("aiuse.collectors.runner.collect_grok", lambda **_k: [])
    snapshot = run_collectors({})

    assert {account.provider for account in snapshot.accounts} == {"codex", "grok"}
    assert snapshot.collector_errors == ["cswap: boom"]


def test_more_than_two_cswap_claude_accounts_all_survive_selection():
    accounts = [_account("cswap", "claude") for _ in range(4)]
    for i, account in enumerate(accounts):
        account.account = f"user{i}@example.com"

    selected, checks = _select_and_cross_check(accounts, cswap_authoritative=True)

    assert {account.account for account in selected} == {f"user{i}@example.com" for i in range(4)}
    # Single-source provider gets one multi-tool unavailability note (not per account).
    assert any(check.status == "unavailable" for check in checks)
    assert any("only by cswap" in check.message for check in checks)


def test_claude_falls_back_to_codexbar_when_cswap_has_no_live_data():
    cswap_err = _account("cswap", "claude", error="cswap empty")
    cswap_err.account = "a@example.com"
    codexbar = _account("codexbar", "claude")
    codexbar.account = "a@example.com"
    codexbar.windows[0].label = "Claude Code weekly"

    selected, checks = _select_and_cross_check([cswap_err, codexbar], cswap_authoritative=True)

    assert [account.source for account in selected] == ["codexbar"]
    assert any(check.status == "warning" and "falling back" in check.message for check in checks)


def test_claude_falls_back_to_tokscale_when_cswap_and_codexbar_empty():
    cswap_err = _account("cswap", "claude", error="no data")
    tokscale = _account("tokscale", "claude")
    tokscale.windows[0].label = "Session"

    selected, checks = _select_and_cross_check([cswap_err, tokscale], cswap_authoritative=True)

    assert [account.source for account in selected] == ["tokscale"]
    assert any("falling back" in check.message for check in checks)


def test_openusage_ai_claude_without_windows_is_not_a_reading():
    row = _account("openusage_ai", "claude")
    row.windows = []
    row.plan = "Max 5x"

    selected, checks = _select_and_cross_check([row], cswap_authoritative=True)

    assert selected == []
    assert any("cswap returned no" in check.message for check in checks)


def test_openusage_ai_claude_without_windows_does_not_hide_a_live_peer():
    empty = _account("openusage_ai", "claude")
    empty.windows = []
    empty.plan = "Max 5x"
    tokscale = _account("tokscale", "claude")

    selected, _checks = _select_and_cross_check([empty, tokscale], cswap_authoritative=True)

    assert [account.source for account in selected] == ["tokscale"]


def test_claude_keeps_cswap_error_when_no_alternate_live_source():
    cswap_err = _account("cswap", "claude", error="no data")
    selected, checks = _select_and_cross_check([cswap_err], cswap_authoritative=True)
    assert [account.source for account in selected] == ["cswap"]
    assert any("falling back" in check.message for check in checks)


def test_claude_cross_check_includes_tokscale_when_cswap_live():
    cswap_row = _account("cswap", "claude")
    cswap_row.account = "user@example.com"
    cswap_row.windows[0].label = "Claude Code weekly"
    cswap_row.windows[0].used_percent = 10
    tokscale_row = _account("tokscale", "claude")
    tokscale_row.account = "user@example.com"
    tokscale_row.windows[0].label = "Claude Code weekly"
    tokscale_row.windows[0].used_percent = 40

    _selected, checks = _select_and_cross_check([cswap_row, tokscale_row], cswap_authoritative=True)

    assert any(
        check.status == "warning" and "percentage points" in check.message and "tokscale" in check.sources
        for check in checks
    )


def test_errored_cswap_with_matching_codexbar_email_gets_specific_warning():
    # Keep one live cswap account so selection stays on cswap rows (not global fallback).
    cswap_ok = _account("cswap", "claude")
    cswap_ok.account = "other@example.com"
    cswap_err = _account("cswap", "claude", error="token expired")
    cswap_err.account = "user@example.com"
    codexbar_row = _account("codexbar", "claude")
    codexbar_row.account = "user@example.com"
    codexbar_row.windows[0].label = "Claude weekly"
    codexbar_row.windows[0].used_percent = 50

    _selected, checks = _select_and_cross_check([cswap_ok, cswap_err, codexbar_row], cswap_authoritative=True)
    messages = [c.message for c in checks if c.account == "user@example.com"]
    assert messages, checks
    assert any("could not read canonical usage" in m for m in messages)
    assert any("do not replace" in m.lower() or "do not substitute" in m.lower() for m in messages)
    assert not any("reporting inconsistency" in m.lower() for m in messages)


def _stale_claude_slot(account: str) -> AccountUsage:
    """A not-renewed slot the way cswap serves it: stale lastGood windows."""
    return AccountUsage(
        source="cswap",
        provider="claude",
        account=account,
        billing_kind=BillingKind.SUBSCRIPTION_WINDOW,
        windows=[
            QuotaWindow(label="Claude Code 5-hour", used_percent=5.0, resets_at=None),
            QuotaWindow(label="Claude Code weekly", used_percent=89.0, remaining_percent=11.0),
        ],
        notes=["cswap slot 1"],
    )


def test_lapsed_accounts_rule_empties_only_the_declared_account():
    from aiuse.collectors.runner import _apply_lapsed_accounts

    mit = _stale_claude_slot("djbclark@mit.edu")
    gmail = _stale_claude_slot("djbclark@gmail.com")
    config = {"analysis": {"lapsed_accounts": {"claude/djbclark@mit.edu": "not renewed 2026-08"}}}

    _apply_lapsed_accounts([mit, gmail], config)

    assert mit.plan == "expired"
    assert mit.error is None
    assert len(mit.windows) == 1
    assert mit.windows[0].remaining_percent == 0.0
    assert mit.windows[0].resets_at is None
    assert "not renewed 2026-08" in (mit.windows[0].reset_description or "")
    assert any("lapsed_accounts" in note for note in mit.notes)

    assert gmail.plan is None
    assert len(gmail.windows) == 2
    assert gmail.windows[1].remaining_percent == 11.0


def test_lapsed_accounts_true_value_uses_default_description():
    from aiuse.collectors.runner import _apply_lapsed_accounts

    mit = _stale_claude_slot("djbclark@mit.edu")
    _apply_lapsed_accounts([mit], {"analysis": {"lapsed_accounts": {"claude/djbclark@mit.edu": True}}})

    assert mit.windows[0].reset_description == "subscription not renewed"


def test_lapsed_accounts_matches_provider_aliases_and_case_insensitive_account():
    from aiuse.collectors.runner import _apply_lapsed_accounts

    row = _stale_claude_slot("DJBclark@MIT.edu")
    _apply_lapsed_accounts([row], {"analysis": {"lapsed_accounts": {"claude/djbclark@mit.edu": "gone"}}})

    assert row.plan == "expired"


def test_lapsed_accounts_ignores_other_providers():
    from aiuse.collectors.runner import _apply_lapsed_accounts

    codex = _account("codexbar", "codex")
    _apply_lapsed_accounts([codex], {"analysis": {"lapsed_accounts": {"claude/someone@mit.edu": "gone"}}})

    assert codex.plan is None
    assert len(codex.windows) == 1


_ALL_COLLECTORS = (
    "cswap",
    "codexbar",
    "grok_billing",
    "caut",
    "caam",
    "openusage_ai",
    "openusage_sh",
    "opencode_go",
    "opencode_zen",
    "openrouter",
    "deepseek",
    "rfab",
    "tokscale",
    "clinepass",
    "hermes",
    "muse",
    "qwencloud",
    "bailian",
    "acp",
    "paseo",
    "copilot",
    "google_developer",
)


def _only(*names: str) -> dict:
    return {c: {"enabled": c in names} for c in _ALL_COLLECTORS}


def test_run_collectors_drops_rows_for_disabled_services(monkeypatch):
    import aiuse.collectors.runner as runner

    monkeypatch.setattr(runner, "collect_sipb", lambda **_kw: [])
    monkeypatch.setattr(
        runner,
        "collect_tokscale",
        lambda **_kw: [
            _account("tokscale", "grok"),
            _account("tokscale", "grok-build"),
            _account("tokscale", "copilot"),
        ],
    )
    snapshot = run_collectors(
        {
            "collectors": _only("tokscale"),
            "disabled_services": {"grok": "vendor shelved this week"},
        }
    )
    assert [(a.source, a.provider) for a in snapshot.accounts] == [("tokscale", "copilot")]
    assert snapshot.disabled_services == {"grok": "vendor shelved this week"}
    assert snapshot.to_dict()["disabled_services"] == {"grok": "vendor shelved this week"}


def test_run_collectors_skips_single_provider_collector_when_disabled(monkeypatch):
    import aiuse.collectors.runner as runner

    calls: list[str] = []
    monkeypatch.setattr(runner, "collect_sipb", lambda **_kw: [])
    monkeypatch.setattr(
        runner, "collect_grok", lambda **_kw: calls.append("grok") or [_account("grok_billing", "grok")]
    )
    snapshot = run_collectors(
        {
            "collectors": _only("grok_billing"),
            "disabled_services": {"grok": "off-limits"},
        }
    )
    assert calls == []
    assert snapshot.accounts == []
    assert snapshot.disabled_services == {"grok": "off-limits"}


def test_disabled_opencode_zen_does_not_surface_a_vault_timeout(monkeypatch):
    import aiuse.collectors.runner as runner

    def explode(**_kwargs):
        raise AssertionError("opencode_zen ran")

    monkeypatch.setattr(runner, "collect_sipb", lambda **_kw: [])
    monkeypatch.setattr(runner, "collect_opencode_zen", explode)
    snapshot = run_collectors(
        {
            "collectors": _only("opencode_zen"),
            "disabled_services": {"opencode-zen": "unused"},
        }
    )
    assert snapshot.accounts == []
    assert snapshot.collector_errors == []
    assert snapshot.disabled_services == {"opencode-zen": "unused"}


def test_fresh_source_beats_stale_source_despite_priority():
    from datetime import timedelta

    from aiuse.models import utcnow

    now = utcnow()
    stale_codexbar = _account("codexbar", "antigravity")
    stale_codexbar.collected_at = now - timedelta(hours=3)
    fresh_openusage = _account("openusage_ai", "antigravity")
    fresh_openusage.collected_at = now - timedelta(minutes=2)

    selected, _checks = _select_and_cross_check([stale_codexbar, fresh_openusage], cswap_authoritative=True)

    # CodexBar is priority-first, but its 3h-old reading must not beat a fresh one.
    assert [account.source for account in selected] == ["openusage_ai"]


def test_unknown_age_source_keeps_priority_order():
    # Neither row sets collected_at, so neither is provably fresh or stale;
    # priority order (codexbar before tokscale) must be preserved.
    selected, _checks = _select_and_cross_check(
        [_account("codexbar", "codex"), _account("tokscale", "codex")],
        cswap_authoritative=True,
    )
    assert [account.source for account in selected] == ["codexbar"]


def test_stale_source_alone_is_still_selected():
    from datetime import timedelta

    from aiuse.models import utcnow

    now = utcnow()
    stale_codexbar = _account("codexbar", "antigravity")
    stale_codexbar.collected_at = now - timedelta(hours=3)

    selected, _checks = _select_and_cross_check([stale_codexbar], cswap_authoritative=True)

    # No fresh peer exists, so the stale (but only) reading still surfaces.
    assert [account.source for account in selected] == ["codexbar"]


def test_hidden_pools_drop_matching_windows_at_collection():
    from aiuse.collectors.runner import _apply_hidden_pools

    account = AccountUsage(
        source="codexbar",
        provider="cursor",
        billing_kind=BillingKind.SUBSCRIPTION_WINDOW,
        windows=[
            QuotaWindow(label="auto", window_id="secondary", used_percent=10),
            QuotaWindow(label="total", window_id="primary", used_percent=20),
        ],
    )
    accounts = [account]
    hidden = _apply_hidden_pools(accounts, {"hidden_pools": {"cursor/auto": "hide auto"}})
    assert hidden == {"cursor/auto": "hide auto"}
    assert [w.label for w in accounts[0].windows] == ["total"]


def test_hidden_pools_keep_windowless_status_and_drop_fully_hidden_accounts():
    from aiuse.collectors.runner import _apply_hidden_pools

    sipb = AccountUsage(
        source="sipb",
        provider="sipb",
        billing_kind=BillingKind.UNKNOWN,
        error="SIPB server unreachable",
        notes=["SIPB LLMs (MIT): Unlimited quota."],
    )
    only_auto = AccountUsage(
        source="codexbar",
        provider="cursor",
        billing_kind=BillingKind.SUBSCRIPTION_WINDOW,
        windows=[QuotaWindow(label="auto", window_id="secondary", used_percent=10)],
    )
    accounts = [sipb, only_auto]
    hidden = _apply_hidden_pools(accounts, {"hidden_pools": {"cursor/auto": "hide auto"}})
    assert hidden == {"cursor/auto": "hide auto"}
    assert [account.provider for account in accounts] == ["sipb"]
    assert accounts[0].error == "SIPB server unreachable"


def test_hidden_pools_dict_keeps_windowless_status_row():
    from aiuse.analysis.selfdescribe import apply_hidden_pools_dict

    snap = {
        "accounts": [
            {"provider": "sipb", "source": "sipb", "windows": [], "error": "SIPB server unreachable"},
            {
                "provider": "cursor",
                "source": "codexbar",
                "windows": [{"label": "auto", "window_id": "secondary", "used_percent": 10}],
            },
        ]
    }
    hidden = apply_hidden_pools_dict(snap, {"hidden_pools": {"cursor/auto": "hide auto"}})
    assert hidden == {"cursor/auto": "hide auto"}
    assert [account["provider"] for account in snap["accounts"]] == ["sipb"]


def test_single_slot_stale_cswap_yields_to_fresh_openusage_and_keeps_account_name():
    from datetime import timedelta

    from aiuse.models import utcnow

    now = utcnow()
    stale_cswap = _account("cswap", "claude")
    stale_cswap.account = "djbclark@gmail.com"
    stale_cswap.collected_at = now - timedelta(hours=6)

    stale_codexbar = _account("codexbar", "claude")
    stale_codexbar.account = "djbclark@gmail.com"
    stale_codexbar.collected_at = now - timedelta(hours=6)

    fresh_openusage = _account("openusage_ai", "claude")
    fresh_openusage.account = None
    fresh_openusage.windows[0].used_percent = 100.0
    fresh_openusage.collected_at = now - timedelta(seconds=30)

    selected, _checks = _select_and_cross_check(
        [stale_cswap, stale_codexbar, fresh_openusage],
        cswap_authoritative=True,
    )
    assert [(a.source, a.account, a.windows[0].used_percent) for a in selected] == [
        ("openusage_ai", "djbclark@gmail.com", 100.0)
    ]


def test_multi_slot_cswap_stays_authoritative_even_when_stale():
    from datetime import timedelta

    from aiuse.models import utcnow

    now = utcnow()
    slot_one = _account("cswap", "claude")
    slot_one.account = "one@example.com"
    slot_one.collected_at = now - timedelta(hours=6)
    slot_two = _account("cswap", "claude")
    slot_two.account = "two@example.com"
    slot_two.collected_at = now - timedelta(hours=6)
    fresh_openusage = _account("openusage_ai", "claude")
    fresh_openusage.collected_at = now - timedelta(seconds=30)

    selected, _checks = _select_and_cross_check(
        [slot_one, slot_two, fresh_openusage],
        cswap_authoritative=True,
    )
    assert [a.source for a in selected] == ["cswap", "cswap"]


def test_drop_reset_passed_windows_strips_cached_pre_reset_5h_window():
    from datetime import timedelta

    from aiuse.models import utcnow

    now = utcnow()
    stale_codexbar = AccountUsage(
        source="codexbar",
        provider="claude",
        account="djbclark@gmail.com",
        billing_kind=BillingKind.SUBSCRIPTION_WINDOW,
        collected_at=now - timedelta(hours=6),
        windows=[
            QuotaWindow(
                label="5h",
                window_id="primary",
                used_percent=24.0,
                remaining_percent=76.0,
                resets_at=now - timedelta(hours=3),
            ),
            QuotaWindow(
                label="7d",
                window_id="secondary",
                used_percent=100.0,
                remaining_percent=0.0,
                resets_at=now + timedelta(days=2),
            ),
        ],
    )
    fresh_openusage = AccountUsage(
        source="openusage_ai",
        provider="claude",
        account=None,
        billing_kind=BillingKind.SUBSCRIPTION_WINDOW,
        collected_at=now - timedelta(seconds=10),
        windows=[
            QuotaWindow(
                label="5h",
                window_id="primary",
                used_percent=0.0,
                remaining_percent=100.0,
                resets_at=None,
            ),
            QuotaWindow(
                label="7d",
                window_id="secondary",
                used_percent=100.0,
                remaining_percent=0.0,
                resets_at=now + timedelta(days=2),
            ),
        ],
    )

    selected, checks = _select_and_cross_check(
        [stale_codexbar, fresh_openusage],
        cswap_authoritative=True,
    )
    assert [a.source for a in selected] == ["openusage_ai"]
    # Pre-reset 5h window on stale_codexbar was stripped before cross-check,
    # so it does not fire a false 24pp discrepancy warning against openusage_ai's 0%.
    assert [w.label for w in stale_codexbar.windows] == ["7d"]
    assert not any(c.status == "warning" and "percentage points" in c.message for c in checks)
