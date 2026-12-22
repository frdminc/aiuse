"""Google Developer Program: every signed-in credit, email in SCOPE."""

from __future__ import annotations

import http.cookiejar
import http.server
import json
import sys
import threading
from datetime import datetime, timedelta, timezone

from aiuse.collectors.google_developer import _account_from_credit, _credit_benefit, _page_value
from aiuse.models import AccountUsage, BillingKind, QuotaWindow, Snapshot, utcnow
from aiuse.report import render_clock_matrix

_NOW = datetime(2026, 11, 30, tzinfo=timezone.utc)


def _credit(granted: float = 100.0, left: float = 100.0) -> list:
    return [
        19,
        *([None] * 8),
        [
            None,
            [int((_NOW + timedelta(days=356)).timestamp())],
            *([None] * 4),
            [["USD", int(granted), 0], ["USD", int(left), 0], "billingAccounts/x"],
        ],
    ]


def test_page_value_reads_wiz_literal():
    html = '"oPEP7c":"djbclark@gmail.com","SNlM0e":"tok\\u003d1"'
    assert _page_value(html, "oPEP7c") == "djbclark@gmail.com"
    assert _page_value(html, "SNlM0e") == "tok=1"


def test_rpc_body_yields_the_credit_benefit():
    import json

    payload = json.dumps([[_credit()]])
    body = f"123\n{json.dumps([['wrb.fr', 'Ro0AYc', payload]])}\n"
    found = _credit_benefit(body)
    assert found is not None and found[0] == 19


def test_applied_credit_is_a_balance_row():
    account = _account_from_credit("djbclark@gmail.com", _credit(100, 87), _NOW)
    assert account is not None
    assert account.account == "djbclark@gmail.com"
    assert account.balance_usd == 87
    assert account.billing_kind == BillingKind.PREPAID_BALANCE
    assert account.windows[0].refill_capacity == 100


def test_unapplied_credit_is_still_reported():
    credit = [19, *([None] * 8), [None, None, None, None, None, None, None]]
    account = _account_from_credit("technoeuphora@gmail.com", credit, _NOW)
    assert account is not None
    assert account.balance_usd is None
    assert any("not applied" in note for note in account.notes)


def test_welcome_credit_adds_the_other_account(monkeypatch):
    import aiuse.collectors.google_developer as collector

    monkeypatch.setattr(collector, "_chrome_sessions", lambda notes=None: [])
    monkeypatch.setattr(collector, "_gcloud_account", lambda: "technoeuphora@gmail.com")
    rows = collector.collect_google_developer(
        welcome_credits=[
            {
                "account": "technoeuphora@gmail.com",
                "remaining_usd": 300.0,
                "original_usd": 300.0,
                "label": "Welcome credit",
                "billing_account": "01E9EC-6C9CFC-29339E",
            }
        ]
    )
    assert [row.account for row in rows] == ["technoeuphora@gmail.com"]
    assert rows[0].balance_usd == 300.0


def test_welcome_credit_survives_a_missing_cookie_library(monkeypatch):
    """No browser-cookie3 still reports the configured welcome credit and its expiry."""
    import aiuse.collectors.google_developer as collector
    from aiuse.collectors.base import CollectorError

    def no_cookies(notes=None) -> list[str]:
        raise CollectorError("browser-cookie3 is not installed")

    monkeypatch.setattr(collector, "_chrome_sessions", no_cookies)
    monkeypatch.setattr(collector, "_gcloud_account", lambda: "technoeuphora@gmail.com")
    rows = collector.collect_google_developer(
        welcome_credits=[{"account": "technoeuphora@gmail.com", "remaining_usd": 300.0, "expires": "2027-01-28"}]
    )
    assert [row.error is not None for row in rows] == [True, False]
    assert rows[1].account == "technoeuphora@gmail.com"
    assert rows[1].expires_at is not None and rows[1].expires_at.date().isoformat() == "2027-01-28"


def test_welcome_credit_expiry_counts_down(monkeypatch):
    import aiuse.collectors.google_developer as collector

    monkeypatch.setattr(collector, "_gcloud_account", lambda: "other@gmail.com")
    rows = collector._billing_welcome_credits(
        set(),
        _NOW,
        [{"account": "other@gmail.com", "remaining_usd": 300, "original_usd": 300, "expires": "2027-01-28"}],
    )
    assert rows[0].expires_at is not None and rows[0].expires_at.date().isoformat() == "2027-01-28"
    assert rows[0].windows[0].resets_at == rows[0].expires_at
    assert "Expires 2027-01-28" in (rows[0].windows[0].reset_description or "")


def test_welcome_credit_skips_an_account_the_benefits_page_already_has(monkeypatch):
    import aiuse.collectors.google_developer as collector

    monkeypatch.setattr(collector, "_gcloud_account", lambda: "djbclark@gmail.com")
    rows = collector._billing_welcome_credits(
        {"djbclark@gmail.com"},
        _NOW,
        [{"account": "djbclark@gmail.com", "remaining_usd": 10, "original_usd": 10}],
    )
    assert rows == []


def test_matrix_scope_is_the_email_and_both_accounts_show():
    now = utcnow()
    accounts = []
    for email, left in (("djbclark@gmail.com", 100.0), ("technoeuphora@gmail.com", 300.0)):
        accounts.append(
            AccountUsage(
                source="google_developer",
                provider="googledeveloper",
                account=email,
                billing_kind=BillingKind.PREPAID_BALANCE,
                balance_usd=left,
                windows=[
                    QuotaWindow(
                        label="Cloud credits",
                        used_percent=0.0,
                        remaining_percent=100.0,
                        resets_at=now + timedelta(days=356),
                        reset_description=f"${left:.2f} of ${left:.2f} left",
                        refill_capacity=left,
                        refill_capacity_unit="usd",
                    )
                ],
                requires_operator_approval=True,
            )
        )
    text = render_clock_matrix([], snapshot=Snapshot(collected_at=now, accounts=accounts), color=False, width=160)
    assert "djbclark@gmail.com" in text
    assert "technoeuphora@gmail.com" in text
    assert "$300.00" in text
    assert "AI: ask operator" in text or "AI: Do not use without asking operator" in text
    for line in text.splitlines():
        if "googledev" in line:
            assert len(line) <= 104, line


def test_unreadable_chrome_folder_is_a_collector_error(monkeypatch, tmp_path):
    """macOS TCC EPERM on Chrome's folder must not hide the welcome credit."""
    import pytest

    import aiuse.collectors.google_developer as collector
    from aiuse.collectors.base import CollectorError

    class Denied(type(tmp_path)):
        def iterdir(self):
            raise PermissionError(1, "Operation not permitted")

    monkeypatch.setattr(collector, "_CHROME_ROOT", Denied(tmp_path))
    with pytest.raises(CollectorError, match="Full Disk Access"):
        collector._chrome_profiles()


def test_gated_credit_keeps_its_countdown_at_110_columns():
    """The date and amount survive the operator notice at the operator's width."""
    now = utcnow()
    account = AccountUsage(
        source="google_developer",
        provider="googledeveloper",
        account="technoeuphora@gmail.com",
        billing_kind=BillingKind.PREPAID_BALANCE,
        balance_usd=300.0,
        expires_at=now + timedelta(days=59, hours=1),
        requires_operator_approval=True,
    )
    text = render_clock_matrix([], snapshot=Snapshot(collected_at=now, accounts=[account]), color=False, width=110)
    expiry = (now + timedelta(days=59, hours=1)).date().isoformat()
    assert f"59d left ({expiry}) · ↓ $300.00" in text


def test_prepaid_alert_row_keeps_the_countdown():
    """The real CLI draws the prepaid INFO alert's row, not the inventory row."""
    from aiuse.models import Urgency, UseOrLoseAlert

    now = utcnow()
    expires = now + timedelta(days=59, hours=1)
    account = AccountUsage(
        source="google_developer",
        provider="googledeveloper",
        account="technoeuphora@gmail.com",
        billing_kind=BillingKind.PREPAID_BALANCE,
        balance_usd=300.0,
        expires_at=expires,
        requires_operator_approval=True,
    )
    alert = UseOrLoseAlert(
        urgency=Urgency.INFO,
        provider="googledeveloper",
        account="technoeuphora@gmail.com",
        window_label="↓ $300.00",
        remaining_percent=0.0,
        days_until_reset=None,
        plan=None,
        message="googledeveloper: ↓ $300.00 prepaid balance",
        source="google_developer",
        score=0.0,
        kind="prepaid",
        requires_operator_approval=True,
    )
    snapshot = Snapshot(collected_at=now, accounts=[account])
    text = render_clock_matrix([alert], snapshot=snapshot, color=False, width=110)
    assert f"59d left ({expires.date().isoformat()}) · ↓ $300.00" in text


def test_codexbar_account_survives_when_native_cannot_read_chrome():
    """Native: error + welcome credit. CodexBar's other account must still show."""
    from aiuse.collectors.runner import _rows_from_primary

    welcome = AccountUsage(
        source="google_developer", provider="googledeveloper", account="t@example.com", balance_usd=300.0
    )
    native_error = AccountUsage(source="google_developer", provider="googledeveloper", error="cannot read Chrome")
    codexbar_same = AccountUsage(
        source="codexbar", provider="googledeveloper", account="t@example.com", balance_usd=1.0
    )
    codexbar_other = AccountUsage(
        source="codexbar", provider="googledeveloper", account="d@example.com", balance_usd=100.0
    )
    by_source = {"google_developer": [native_error, welcome], "codexbar": [codexbar_same, codexbar_other]}
    rows = _rows_from_primary("googledeveloper", "google_developer", by_source, [])
    assert rows == [welcome, codexbar_other]
    # A clean native read stays authoritative.
    by_source["google_developer"] = [welcome]
    assert _rows_from_primary("googledeveloper", "google_developer", by_source, []) == [welcome]


def test_benefit_credit_carries_its_expiry_for_the_countdown():
    account = _account_from_credit("djbclark@gmail.com", _credit(), _NOW)
    assert account is not None
    assert account.expires_at is not None
    assert account.expires_at == account.windows[0].resets_at


def test_narrow_matrix_pool_labels_are_short_and_distinct():
    """At 110 columns the two Google Developer POOL labels fit opencode-go's width."""
    from aiuse.models import Urgency, UseOrLoseAlert

    now = utcnow()
    expires = now + timedelta(days=59, hours=1)
    djb = AccountUsage(
        source="google_developer",
        provider="googledeveloper",
        account="djbclark@gmail.com",
        billing_kind=BillingKind.PREPAID_BALANCE,
        balance_usd=100.0,
        expires_at=now + timedelta(days=355, hours=1),
        requires_operator_approval=True,
    )
    welcome = AccountUsage(
        source="google_developer",
        provider="googledeveloper",
        account="technoeuphora@gmail.com",
        billing_kind=BillingKind.PREPAID_BALANCE,
        balance_usd=300.0,
        expires_at=expires,
        requires_operator_approval=True,
    )
    go = AccountUsage(
        source="codexbar",
        provider="opencode-go",
        account="djbclark",
        billing_kind=BillingKind.SUBSCRIPTION_WINDOW,
        windows=[QuotaWindow(label="monthly", used_percent=53, remaining_percent=47, window_minutes=43200)],
    )
    alerts = [
        UseOrLoseAlert(
            urgency=Urgency.INFO,
            provider="googledeveloper",
            account=acct.account,
            window_label=f"↓ ${acct.balance_usd:.2f}",
            remaining_percent=0.0,
            days_until_reset=None,
            plan=None,
            message="prepaid",
            source="google_developer",
            score=0.0,
            kind="prepaid",
            requires_operator_approval=True,
        )
        for acct in (djb, welcome)
    ]
    snapshot = Snapshot(collected_at=now, accounts=[djb, welcome, go])
    text = render_clock_matrix(alerts, snapshot=snapshot, color=False, width=110)
    lines = [line for line in text.splitlines() if "googledev" in line]
    assert len(lines) == 2, text
    labels = []
    for line in lines:
        label = next(tok for tok in line.split() if tok.startswith("googledev"))
        assert len(label) <= len("opencode-go/djbclark")
        labels.append(label)
    assert labels[0] != labels[1]
    assert sorted(labels) == ["googledev/djbclark", "googledev/t-e"]
    assert f"59d left ({expires.date().isoformat()}) · ↓ $300.00" in text
    assert "@" not in "".join(lines).split("left")[0]
    assert all(len(line) <= 104 for line in lines)


def test_googledev_lines_stay_within_overall_char_limit_and_preserve_key_info():
    """Across narrow and wide widths, googledev lines stay compact without dropping balance, countdown, or gate."""
    from aiuse.report import _GOOGLEDEV_LINE_LIMIT

    now = utcnow()
    accounts = [
        AccountUsage(
            source="google_developer",
            provider="googledeveloper",
            account="djbclark@gmail.com",
            billing_kind=BillingKind.PREPAID_BALANCE,
            balance_usd=100.0,
            expires_at=now + timedelta(days=355, hours=1),
            requires_operator_approval=True,
        ),
        AccountUsage(
            source="google_developer",
            provider="googledeveloper",
            account="david.barnhart.clark@gmail.com",
            billing_kind=BillingKind.PREPAID_BALANCE,
            balance_usd=300.0,
            expires_at=now + timedelta(days=58, hours=1),
            requires_operator_approval=True,
        ),
        AccountUsage(
            source="codexbar",
            provider="codex",
            account="user@example.com",
            windows=[QuotaWindow(label="weekly", used_percent=50.0, remaining_percent=50.0, window_minutes=10080)],
        ),
    ]
    snap = Snapshot(collected_at=now, accounts=accounts)
    for width in (80, 96, 110, 140, 200):
        text = render_clock_matrix([], snapshot=snap, color=False, width=width)
        lines = [line for line in text.splitlines() if "googledev" in line]
        assert len(lines) == 2
        cap = min(width, _GOOGLEDEV_LINE_LIMIT)
        for line in lines:
            assert len(line) <= cap, (width, len(line), line)
            assert "(AI: ask operator)" in line or "(AI: Do not use without asking operator)" in line
            assert "↓ $" in line
            assert "d left" in line or "d ·" in line
        if width <= 110:
            # Long email local part is truncated in folded POOL column so it never blows up column width.
            assert any("googledev/david.ba…" in line for line in lines)


# --- parsed-result cache ----------------------------------------------------


def _live_chrome(monkeypatch, collector, *, left: float = 87.0):
    """A readable Chrome whose one account holds the credit."""
    import json

    payload = json.dumps([[_credit(100, left)]])
    body = f"1\n{json.dumps([['wrb.fr', 'Ro0AYc', payload]])}\n"
    monkeypatch.setattr(collector, "_chrome_sessions", lambda notes=None: ["SECRETSESSION"])
    monkeypatch.setattr(
        collector,
        "_get",
        lambda url, cookie, timeout: (
            '"SNlM0e":"SECRETTOKEN","oPEP7c":"djbclark@gmail.com"' if "authuser=0" in url else None
        ),
    )
    monkeypatch.setattr(collector, "_post_benefits", lambda index, token, cookie, timeout: body)


def _deny_chrome(monkeypatch, collector):
    from aiuse.collectors.base import CollectorError

    def deny(notes=None):
        raise CollectorError(
            "cannot read Chrome profiles (Operation not permitted); grant this terminal Full Disk Access"
        )

    monkeypatch.setattr(collector, "_chrome_sessions", deny)


def _rewrite_cache(collector, **changes):
    import json

    path = collector.cache_path()
    data = json.loads(path.read_text("utf-8"))
    for key, value in changes.items():
        if key.startswith("entry_"):
            data["accounts"][0][key[len("entry_") :]] = value
        else:
            data[key] = value
    path.write_text(json.dumps(data), "utf-8")


def test_live_read_writes_the_cache_without_cookie_or_token(monkeypatch):
    import json
    import stat

    import aiuse.collectors.google_developer as collector

    _live_chrome(monkeypatch, collector)
    rows = collector.collect_google_developer()
    assert [row.account for row in rows] == ["djbclark@gmail.com"]
    path = collector.cache_path()
    text = path.read_text("utf-8")
    assert "SECRETCOOKIE" not in text and "SECRETTOKEN" not in text
    data = json.loads(text)
    assert set(data) == {"schema_version", "written_at", "accounts"}
    entry = data["accounts"][0]
    assert set(entry) == {
        "email",
        "balance_usd",
        "granted",
        "currency",
        "expires_at",
        "collected_at",
        "reset_description",
    }
    assert entry["balance_usd"] == 87 and entry["granted"] == 100 and entry["currency"] == "USD"
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    # the atomic write leaves no temp file behind
    assert [p.name for p in path.parent.iterdir() if p.name.startswith(".google")] == []


def test_denied_chrome_serves_the_cache_with_note_and_error_row(monkeypatch):
    import aiuse.collectors.google_developer as collector

    _live_chrome(monkeypatch, collector)
    collector.collect_google_developer()
    _deny_chrome(monkeypatch, collector)
    rows = collector.collect_google_developer()
    errors = [row for row in rows if row.error]
    cached = [row for row in rows if row.account == "djbclark@gmail.com"]
    assert len(errors) == 1 and "Full Disk Access" in errors[0].error
    assert len(cached) == 1
    row = cached[0]
    assert row.balance_usd == 87
    assert row.windows[0].refill_capacity == 100
    assert row.expires_at is not None
    assert row.collected_at is not None and row.collected_at <= utcnow()
    assert any(note.startswith("Cached from ") and "aiuse --update-cache" in note for note in row.notes)
    assert not any("Stale" in note for note in row.notes)


def test_cached_row_keeps_the_original_collected_time(monkeypatch):
    import aiuse.collectors.google_developer as collector

    _live_chrome(monkeypatch, collector)
    collector.collect_google_developer()
    old = utcnow() - timedelta(days=2)
    _rewrite_cache(collector, entry_collected_at=old.isoformat())
    _deny_chrome(monkeypatch, collector)
    row = next(r for r in collector.collect_google_developer() if r.account)
    assert row.collected_at == old


def test_stale_cache_is_still_served_but_says_so(monkeypatch):
    import aiuse.collectors.google_developer as collector

    _live_chrome(monkeypatch, collector)
    collector.collect_google_developer()
    _rewrite_cache(collector, written_at=(utcnow() - timedelta(days=9)).isoformat())
    _deny_chrome(monkeypatch, collector)
    row = next(r for r in collector.collect_google_developer() if r.account)
    assert any(note.startswith("Stale cache") for note in row.notes)
    row = next(r for r in collector.collect_google_developer(cache_max_age_days=30) if r.account)
    assert not any("Stale" in note for note in row.notes)


def test_expired_credit_is_not_served_from_cache(monkeypatch):
    import aiuse.collectors.google_developer as collector

    _live_chrome(monkeypatch, collector)
    collector.collect_google_developer()
    _rewrite_cache(collector, entry_expires_at=(utcnow() - timedelta(days=1)).isoformat())
    _deny_chrome(monkeypatch, collector)
    rows = collector.collect_google_developer()
    assert [row.account for row in rows if row.account] == []
    assert len([row for row in rows if row.error]) == 1


def test_cached_account_suppresses_only_its_own_welcome_credit(monkeypatch):
    import aiuse.collectors.google_developer as collector

    _live_chrome(monkeypatch, collector)
    collector.collect_google_developer()
    _deny_chrome(monkeypatch, collector)
    monkeypatch.setattr(collector, "_gcloud_account", lambda: "technoeuphora@gmail.com")
    rows = collector.collect_google_developer(
        welcome_credits=[
            {"account": "djbclark@gmail.com", "remaining_usd": 10, "original_usd": 10},
            {"account": "technoeuphora@gmail.com", "remaining_usd": 300, "original_usd": 300},
        ]
    )
    assert sorted(row.account for row in rows if row.account) == ["djbclark@gmail.com", "technoeuphora@gmail.com"]
    assert next(r for r in rows if r.account == "djbclark@gmail.com").balance_usd == 87


def test_failed_read_never_clobbers_the_cache(monkeypatch):
    import aiuse.collectors.google_developer as collector

    _live_chrome(monkeypatch, collector)
    collector.collect_google_developer()
    before = collector.cache_path().read_text("utf-8")
    _deny_chrome(monkeypatch, collector)
    collector.collect_google_developer()
    assert collector.cache_path().read_text("utf-8") == before


def test_corrupt_cache_reads_as_empty(monkeypatch):
    import aiuse.collectors.google_developer as collector

    collector.cache_path().write_text("{not json", "utf-8")
    _deny_chrome(monkeypatch, collector)
    rows = collector.collect_google_developer()
    assert [row.account for row in rows if row.account] == []


def test_update_cache_reports_the_error_instead_of_serving_the_cache(monkeypatch):
    import aiuse.collectors.google_developer as collector

    _live_chrome(monkeypatch, collector)
    collector.collect_google_developer()
    _deny_chrome(monkeypatch, collector)
    accounts, error = collector.update_cache()
    assert accounts == [] and error is not None and "Full Disk Access" in error


# --- profile enumeration and --update-cache notes ---------------------------


def test_profiles_include_local_state_names_and_skip_system_profiles(tmp_path, monkeypatch):
    import aiuse.collectors.google_developer as collector

    root = tmp_path / "chrome-root"
    for name in ("Default", "Profile 1", "Work", "System Profile"):
        (root / name).mkdir(parents=True)
    cache = {name: {} for name in ("Default", "Profile 1", "Work", "System Profile", "Gone")}
    (root / "Local State").write_text(json.dumps({"profile": {"info_cache": cache}}), encoding="utf-8")
    monkeypatch.setattr(collector, "_CHROME_ROOT", root)
    assert collector._chrome_profiles() == ["Default", "Profile 1", "Work"]


def _cookie(domain: str, name: str, value: str) -> http.cookiejar.Cookie:
    return http.cookiejar.Cookie(
        version=0,
        name=name,
        value=value,
        port=None,
        port_specified=False,
        domain=domain,
        domain_specified=True,
        domain_initial_dot=domain.startswith("."),
        path="/",
        path_specified=True,
        secure=False,
        expires=None,
        discard=True,
        comment=None,
        comment_url=None,
        rest={},
    )


def _jar(*cookies: http.cookiejar.Cookie) -> http.cookiejar.CookieJar:
    jar = http.cookiejar.CookieJar()
    for item in cookies:
        jar.set_cookie(item)
    return jar


def test_chrome_sessions_note_each_profile_without_cookie_values(tmp_path, monkeypatch):
    import types

    import aiuse.collectors.google_developer as collector

    root = tmp_path / "chrome-root"
    for name in ("Default", "Profile 1", "Profile 2"):
        (root / name / "Network").mkdir(parents=True)
        (root / name / "Network" / "Cookies").write_bytes(b"")
    monkeypatch.setattr(collector, "_CHROME_ROOT", root)

    def chrome(cookie_file, domain_name):
        if "/Default/" in cookie_file:
            raise RuntimeError("Unable to get key for cookie decryption")
        if "/Profile 2/" in cookie_file:
            return _jar()
        return _jar(_cookie(".google.com", "SID", "SECRETCOOKIE"))

    monkeypatch.setitem(sys.modules, "browser_cookie3", types.SimpleNamespace(chrome=chrome))
    notes: list[str] = []
    sessions = collector._chrome_sessions(notes)
    assert sessions is not None and len(sessions) == 1
    assert [item.name for item in sessions[0]] == ["SID"]
    text = "\n".join(notes)
    assert "'Default': cookies unreadable (RuntimeError: Unable to get key" in text
    assert "'Profile 1': cookie set 1 (1 Google cookies; SID ok, __Secure-1PSID missing" in text
    assert "'Profile 2': no Google cookies" in text
    assert "SECRETCOOKIE" not in text


def test_update_cache_notes_name_each_account(monkeypatch):
    import aiuse.collectors.google_developer as collector

    _live_chrome(monkeypatch, collector)
    notes: list[str] = []
    accounts, error = collector.update_cache(notes=notes)
    assert error is None and len(accounts) == 1
    assert "cookie set 1 authuser=0: djbclark@gmail.com: credit found" in notes
    assert not any("SECRET" in line for line in notes)


def test_chrome_sessions_keep_every_google_cookie_and_count_the_benefits_host_ones(tmp_path, monkeypatch):
    import types

    import aiuse.collectors.google_developer as collector

    root = tmp_path / "chrome-root"
    (root / "Default" / "Network").mkdir(parents=True)
    (root / "Default" / "Network" / "Cookies").write_bytes(b"")
    monkeypatch.setattr(collector, "_CHROME_ROOT", root)
    source = _jar(
        _cookie("mail.google.com", "OSID", "mail"),
        _cookie("accounts.google.com", "__Host-GAPS", "gaps"),
        _cookie(".google.com", "SID", "sid"),
        _cookie("me.developers.google.com", "OSID", "benefits"),
        _cookie(".google.com", "BAD", "x\r\nInjected: 1"),
    )
    monkeypatch.setitem(sys.modules, "browser_cookie3", types.SimpleNamespace(chrome=lambda **_: source))
    notes: list[str] = []
    (jar,) = collector._chrome_sessions(notes) or []
    assert isinstance(jar, http.cookiejar.CookieJar)
    # accounts.google.com's host-only cookies stay: the passive sign-in needs them.
    assert sorted((item.domain, item.name) for item in jar) == [
        (".google.com", "SID"),
        ("accounts.google.com", "__Host-GAPS"),
        ("mail.google.com", "OSID"),
        ("me.developers.google.com", "OSID"),
    ]
    # Only SID and the benefits host's own OSID apply to that host.
    assert "cookie set 1 (2 Google cookies; SID ok" in "\n".join(notes)
    assert "OSID ok" in "\n".join(notes)
    assert not any(secret in "\n".join(notes) for secret in ("benefits", "gaps", "Injected"))


class _FakeBenefits(http.server.BaseHTTPRequestHandler):
    """Signed-out until a passive sign-in round trip sets OSID, like Google's."""

    def log_message(self, *args):
        pass

    def _send(self, status, headers, body=b""):
        self.send_response(status)
        for key, value in headers:
            self.send_header(key, value)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        cookies = self.headers.get("Cookie", "")
        if self.path.startswith("/benefits") and "OSID=1" not in cookies:
            self._send(302, [("Location", "/login")])
        elif self.path.startswith("/login"):
            self._send(302, [("Set-Cookie", "OSID=1; Path=/"), ("Location", "/benefits")])
        elif self.path.startswith("/benefits"):
            self._send(200, [("Content-Type", "text/html")], b'"SNlM0e":"T","oPEP7c":"a@example.com"')
        else:
            self._send(404, [])


def test_get_follows_the_passive_sign_in_redirect_and_keeps_osid(monkeypatch):
    import aiuse.collectors.google_developer as collector

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _FakeBenefits)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        origin = f"http://127.0.0.1:{server.server_address[1]}"
        monkeypatch.setattr(collector, "_ORIGIN", origin)
        jar = _jar(_cookie(".google.com", "SID", "sid"))
        page = collector._get(f"{origin}/benefits?authuser=0", jar, timeout=5)
        assert page is not None
        assert collector._page_value(page, "SNlM0e") == "T"
        assert collector._page_value(page, "oPEP7c") == "a@example.com"
        assert [item.name for item in jar if item.name == "OSID"] == ["OSID"]
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


def test_osid_summary_reports_only_a_cookie_jar(monkeypatch):
    import aiuse.collectors.google_developer as collector

    assert collector._osid_summary("opaque") == ""
    assert collector._osid_summary(_jar(_cookie(".google.com", "SID", "s"))).endswith("OSID after fetch: no")
    held = _jar(_cookie("me.developers.google.com", "OSID", "o"))
    assert collector._osid_summary(held).endswith("OSID after fetch: yes")


def test_page_summary_names_a_sign_in_page_without_its_body():
    from aiuse.collectors.google_developer import _page_summary

    page = '<html><head><title>Sign in - Google Accounts</title></head><a href="https://accounts.google.com/x">'
    summary = _page_summary(page)
    assert "'Sign in - Google Accounts'" in summary and "sign-in page" in summary
    assert "href" not in summary


def test_live_accounts_stops_when_no_credit_email_repeats_across_authuser(monkeypatch):
    import aiuse.collectors.google_developer as collector

    get_calls: list[str] = []
    post_calls: list[int] = []
    empty_rpc = f"1\n{json.dumps([['wrb.fr', 'Ro0AYc', json.dumps([[]])]])}\n"

    def fake_get(url, session, *, timeout):
        get_calls.append(url)
        return '"SNlM0e":"TOK","oPEP7c":"nocredit@example.com"'

    def fake_post(index, token, session, *, timeout):
        post_calls.append(index)
        return empty_rpc

    monkeypatch.setattr(collector, "_chrome_sessions", lambda notes=None: ["sess"])
    monkeypatch.setattr(collector, "_get", fake_get)
    monkeypatch.setattr(collector, "_post_benefits", fake_post)

    notes: list[str] = []
    confirmed_absent: set[str] = set()
    accounts, error = collector._live_accounts(5.0, utcnow(), notes, confirmed_absent=confirmed_absent)
    assert error is None and accounts == []
    # authuser=0 is queried; authuser=1 repeats the same email so the loop breaks immediately.
    assert len(get_calls) == 2
    assert post_calls == [0]
    assert confirmed_absent == {"nocredit@example.com"}
    assert notes == ["cookie set 1 authuser=0: nocredit@example.com: no Developer Program credit found"]


def test_live_accounts_checks_higher_authuser_after_duplicate_email_from_earlier_profile(monkeypatch):
    import aiuse.collectors.google_developer as collector

    payload = json.dumps([[_credit(100, 75)]])
    credit_rpc = f"1\n{json.dumps([['wrb.fr', 'Ro0AYc', payload]])}\n"

    def fake_get(url, session, *, timeout):
        if session == "s1":
            return '"SNlM0e":"T1","oPEP7c":"a@example.com"'
        if "authuser=0" in url:
            return '"SNlM0e":"T2","oPEP7c":"a@example.com"'
        if "authuser=1" in url:
            return '"SNlM0e":"T3","oPEP7c":"b@example.com"'
        return '"SNlM0e":"T2","oPEP7c":"a@example.com"'

    monkeypatch.setattr(collector, "_chrome_sessions", lambda notes=None: ["s1", "s2"])
    monkeypatch.setattr(collector, "_get", fake_get)
    monkeypatch.setattr(collector, "_post_benefits", lambda index, token, session, timeout: credit_rpc)

    accounts, error = collector._live_accounts(5.0, utcnow())
    assert error is None
    assert [row.account for row in accounts] == ["a@example.com", "b@example.com"]


def test_partial_dbsc_stale_run_merges_cache_and_serves_cached_rows_without_error(monkeypatch):
    import aiuse.collectors.google_developer as collector

    def rpc_for(left: float) -> str:
        return f"1\n{json.dumps([['wrb.fr', 'Ro0AYc', json.dumps([[_credit(100, left)]])]])}\n"

    empty_rpc = f"1\n{json.dumps([['wrb.fr', 'Ro0AYc', json.dumps([[]])]])}\n"

    # Run 1: both profiles have fresh DBSC cookies and credits.
    monkeypatch.setattr(collector, "_chrome_sessions", lambda notes=None: ["p1", "p2"])
    monkeypatch.setattr(
        collector,
        "_get",
        lambda url, session, timeout: (
            '"SNlM0e":"T1","oPEP7c":"a@example.com"'
            if session == "p1" and "authuser=0" in url
            else '"SNlM0e":"T2","oPEP7c":"b@example.com"'
            if session == "p2" and "authuser=0" in url
            else None
        ),
    )
    monkeypatch.setattr(
        collector,
        "_post_benefits",
        lambda index, token, session, timeout: rpc_for(90.0 if session == "p1" else 40.0),
    )
    rows = collector.collect_google_developer()
    assert sorted((r.account, r.balance_usd) for r in rows) == [("a@example.com", 90.0), ("b@example.com", 40.0)]

    # Run 2: p1 refreshes (balance 60), p2 is DBSC-stale (signed-out page, no error).
    monkeypatch.setattr(
        collector,
        "_get",
        lambda url, session, timeout: (
            '"SNlM0e":"T1","oPEP7c":"a@example.com"'
            if session == "p1" and "authuser=0" in url
            else "<html><title>Google Developer Program</title></html>"
            if session == "p2"
            else None
        ),
    )
    monkeypatch.setattr(collector, "_post_benefits", lambda index, token, session, timeout: rpc_for(60.0))
    rows = collector.collect_google_developer()
    by_email = {r.account: r for r in rows}
    assert set(by_email) == {"a@example.com", "b@example.com"}
    assert by_email["a@example.com"].balance_usd == 60.0
    assert not any("Cached from " in n for n in by_email["a@example.com"].notes)
    assert by_email["b@example.com"].balance_usd == 40.0
    assert any("Cached from " in n for n in by_email["b@example.com"].notes)

    # Run 3: all profiles are DBSC-stale (live=[], error=None); both cached rows still serve and cache is untouched.
    before = collector.cache_path().read_text("utf-8")
    monkeypatch.setattr(
        collector, "_get", lambda url, session, timeout: "<html><title>Google Developer Program</title></html>"
    )
    rows = collector.collect_google_developer()
    assert sorted((r.account, r.balance_usd) for r in rows) == [("a@example.com", 60.0), ("b@example.com", 40.0)]
    assert collector.cache_path().read_text("utf-8") == before

    # Run 4: p2 is signed in again and confirmed to have no credit -> dropped from cache and output.
    monkeypatch.setattr(
        collector,
        "_get",
        lambda url, session, timeout: (
            '"SNlM0e":"T2","oPEP7c":"b@example.com"' if session == "p2" and "authuser=0" in url else "<html></html>"
        ),
    )
    monkeypatch.setattr(collector, "_post_benefits", lambda index, token, session, timeout: empty_rpc)
    rows = collector.collect_google_developer()
    assert [r.account for r in rows] == ["a@example.com"]
    saved = json.loads(collector.cache_path().read_text("utf-8"))
    assert [entry["email"] for entry in saved["accounts"]] == ["a@example.com"]


def test_psidts_age_diagnostics_report_stale_dbsc_without_leaking_values(tmp_path, monkeypatch):
    import sqlite3
    import types

    import aiuse.collectors.google_developer as collector

    root = tmp_path / "chrome-root"
    (root / "Profile 5" / "Network").mkdir(parents=True)
    db_path = root / "Profile 5" / "Network" / "Cookies"
    con = sqlite3.connect(db_path)
    try:
        con.execute("CREATE TABLE cookies (host_key TEXT, name TEXT, last_update_utc INTEGER, value TEXT)")
        stale_ts = int(((utcnow() - timedelta(hours=33)).timestamp() + collector._CHROME_EPOCH_OFFSET) * 1_000_000)
        con.execute(
            "INSERT INTO cookies VALUES (?, ?, ?, ?)",
            (".google.com", "__Secure-1PSIDTS", stale_ts, "SECRETDBVALUE"),
        )
        con.commit()
    finally:
        con.close()
    (root / "Local State").write_text(
        json.dumps({"profile": {"info_cache": {"Profile 5": {"user_name": "stale@example.com"}}}}),
        encoding="utf-8",
    )
    monkeypatch.setattr(collector, "_CHROME_ROOT", root)
    source = _jar(
        _cookie(".google.com", "SID", "SECRETSID"),
        _cookie(".google.com", "__Secure-1PSIDTS", "SECRETTS"),
    )
    monkeypatch.setitem(sys.modules, "browser_cookie3", types.SimpleNamespace(chrome=lambda **_: source))
    monkeypatch.setattr(
        collector,
        "_get",
        lambda url, session, timeout: "<html><title>Google Developer Program</title>WIZ_global_data</html>",
    )

    notes: list[str] = []
    accounts, error = collector.update_cache(notes=notes)
    assert error is None and accounts == []
    text = "\n".join(notes)
    assert "PSIDTS rotated 33h ago" in text
    assert "cookie set 1 ('Profile 5', stale@example.com)" in text
    assert "Chrome DBSC likely stale" in text
    assert not any(secret in text for secret in ("SECRETDBVALUE", "SECRETSID", "SECRETTS"))


# --- numeric, JSON, timeout, and cache hardening ----------------------------


def test_unix_date_rejects_overflow_and_bool():
    from aiuse.collectors.google_developer import _unix_date

    assert _unix_date([10**20]) is None
    assert _unix_date([10**400]) is None
    assert _unix_date([True]) is None
    assert _unix_date([1_700_000_000]) == datetime(2023, 11, 14, 22, 13, 20, tzinfo=timezone.utc)


def test_money_rejects_overflow_and_normalizes_negative_zero():
    import math

    from aiuse.collectors.google_developer import _money

    assert _money(["USD", 10**400, 0]) is None
    assert _money(["USD", 0, 10**400]) is None
    zero = _money(["USD", 0, 0])
    assert zero == ("USD", 0.0)
    assert math.copysign(1.0, zero[1]) == 1.0
    cancelled = _money(["USD", 1, -1_000_000_000])
    assert cancelled == ("USD", 0.0)
    assert math.copysign(1.0, cancelled[1]) == 1.0


def test_credit_account_normalizes_zero_and_guards_huge_values():
    import math

    from aiuse.collectors.google_developer import _credit_account

    full = _credit_account("a@example.com", "USD", 100.0, 100.0, None, _NOW)
    assert full.windows[0].used_percent == 0.0
    assert math.copysign(1.0, full.windows[0].used_percent) == 1.0
    assert full.windows[0].remaining_percent == 100.0

    neg_zero = _credit_account("a@example.com", "USD", 100.0, -0.0, None, _NOW)
    assert neg_zero.balance_usd == 0.0
    assert math.copysign(1.0, neg_zero.balance_usd) == 1.0
    assert neg_zero.windows[0].remaining_percent == 0.0
    assert math.copysign(1.0, neg_zero.windows[0].remaining_percent) == 1.0

    for granted, left in (
        (1e308, -1e308),
        (1e-308, 1e308),
        (10**400, 10**400),
        (float("inf"), float("nan")),
    ):
        row = _credit_account("a@example.com", "USD", granted, left, None, _NOW)
        assert row.balance_usd is not None and math.isfinite(row.balance_usd)
        assert row.windows[0].refill_capacity is not None and math.isfinite(row.windows[0].refill_capacity)
        assert math.isfinite(row.windows[0].used_percent)
        assert math.isfinite(row.windows[0].remaining_percent)


def test_page_value_and_rpc_payload_catch_recursion_and_large_int_errors(monkeypatch):
    import aiuse.collectors.google_developer as collector

    big_int = "9" * 4500
    assert collector._rpc_payload(f"[{big_int}]") is None
    inner_body = json.dumps([["wrb.fr", "Ro0AYc", f"[{big_int}]"]])
    assert collector._rpc_payload(inner_body) is None

    def raise_recursion(*args, **kwargs):
        raise RecursionError("deeply nested")

    monkeypatch.setattr(collector.json, "loads", raise_recursion)
    assert collector._page_value('"SNlM0e":"tok"', "SNlM0e") is None
    assert collector._rpc_payload('[["wrb.fr","Ro0AYc","[]"]]') is None

    real_loads = json.loads
    calls = 0

    def fail_inner(text, *args, **kwargs):
        nonlocal calls
        calls += 1
        if calls == 2:
            raise RecursionError("deeply nested inner")
        return real_loads(text, *args, **kwargs)

    monkeypatch.setattr(collector.json, "loads", fail_inner)
    assert collector._rpc_payload('[["wrb.fr","Ro0AYc","[]"]]') is None

    def raise_int_limit(*args, **kwargs):
        raise ValueError("Exceeds the limit (4300 digits) for integer string conversion")

    monkeypatch.setattr(collector.json, "loads", raise_int_limit)
    assert collector._page_value('"SNlM0e":"tok"', "SNlM0e") is None


def test_get_and_post_benefits_sanitize_invalid_timeouts(monkeypatch):
    import aiuse.collectors.google_developer as collector

    seen: list[float] = []

    class _FakeResponse:
        status = 200

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def read(self) -> bytes:
            return b"ok"

    class _FakeOpener:
        def open(self, request, timeout):
            seen.append(timeout)
            return _FakeResponse()

    monkeypatch.setattr(collector, "_opener", lambda session: _FakeOpener())

    bad_timeouts = [float("nan"), float("inf"), float("-inf"), 10**400, True, False, 0, -5]
    for bad in bad_timeouts:
        seen.clear()
        assert collector._get("https://me.developers.google.com/benefits", object(), timeout=bad) == "ok"
        assert collector._post_benefits(0, "tok", object(), timeout=bad) == "ok"
        assert seen == [30.0, 30.0]

    seen.clear()
    assert collector._get("https://me.developers.google.com/benefits", object(), timeout=12.5) == "ok"
    assert collector._post_benefits(0, "tok", object(), timeout=12.5) == "ok"
    assert seen == [12.5, 12.5]


def test_get_and_post_benefits_cap_excessive_and_preserve_valid_timeouts(monkeypatch):
    import aiuse.collectors.google_developer as collector

    seen: list[float] = []

    class _FakeResponse:
        status = 200

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def read(self) -> bytes:
            return b"ok"

    class _FakeOpener:
        def open(self, request, timeout):
            seen.append(timeout)
            return _FakeResponse()

    monkeypatch.setattr(collector, "_opener", lambda session: _FakeOpener())

    for huge in (3600.1, 9_300_000_000.0, 1e308):
        assert collector._safe_timeout(huge) == 3600.0
        seen.clear()
        assert collector._get("https://me.developers.google.com/benefits", object(), timeout=huge) == "ok"
        assert collector._post_benefits(0, "tok", object(), timeout=huge) == "ok"
        assert seen == [3600.0, 3600.0]

    for valid in (3600.0, 45):
        expected = float(valid)
        assert collector._safe_timeout(valid) == expected
        seen.clear()
        assert collector._get("https://me.developers.google.com/benefits", object(), timeout=valid) == "ok"
        assert collector._post_benefits(0, "tok", object(), timeout=valid) == "ok"
        assert seen == [expected, expected]


def test_get_and_post_benefits_handle_overflow_error(monkeypatch):
    import aiuse.collectors.google_developer as collector

    class _OverflowOpener:
        def open(self, request, timeout):
            raise OverflowError("timestamp out of range for platform time_t")

    monkeypatch.setattr(collector, "_opener", lambda session: _OverflowOpener())

    assert collector._get("https://me.developers.google.com/benefits", object(), timeout=30.0) is None
    assert collector._post_benefits(0, "tok", object(), timeout=30.0) is None


def test_cached_accounts_sanitizes_max_age_and_catches_recursion_and_overflow(monkeypatch):
    import aiuse.collectors.google_developer as collector

    _live_chrome(monkeypatch, collector)
    collector.collect_google_developer()
    _rewrite_cache(collector, written_at=(utcnow() - timedelta(days=9)).isoformat())
    now = utcnow()

    for bad in (float("nan"), float("inf"), float("-inf"), 10**400, 1e10, True):
        rows = collector._cached_accounts(now, bad)
        assert len(rows) == 1
        assert any("older than 7 days" in note for note in rows[0].notes)

    no_expiry = collector._cached_accounts(now, 0)
    assert len(no_expiry) == 1
    assert not any("Stale cache" in note for note in no_expiry[0].notes)

    # Huge numeric fields in a corrupted cache file do not crash decoding.
    path = collector.cache_path()
    path.write_text(
        json.dumps(
            {
                "schema_version": collector._CACHE_SCHEMA,
                "written_at": now.isoformat(),
                "accounts": [{"email": "big@example.com", "balance_usd": 10**400, "granted": 100}],
            }
        ),
        encoding="utf-8",
    )
    rows = collector._cached_accounts(now, 7.0)
    assert len(rows) == 1 and rows[0].account == "big@example.com" and rows[0].balance_usd is None

    def raise_recursion(*args, **kwargs):
        raise RecursionError("deeply nested cache")

    monkeypatch.setattr(collector.json, "loads", raise_recursion)
    assert collector._cached_accounts(now, 7.0) == []
    assert collector._read_raw_cache_entries(now) == []


def test_write_cache_closes_fd_and_removes_tmp_on_fdopen_failure(monkeypatch):
    import os

    import aiuse.collectors.google_developer as collector

    closed: list[int] = []
    real_close = os.close

    def track_close(fd: int) -> None:
        closed.append(fd)
        real_close(fd)

    def fail_fdopen(fd: int, *args, **kwargs):
        raise OSError("fdopen failed")

    monkeypatch.setattr(collector.os, "fdopen", fail_fdopen)
    monkeypatch.setattr(collector.os, "close", track_close)

    account = _account_from_credit("djbclark@gmail.com", _credit(100, 87), _NOW)
    assert account is not None
    assert collector._write_cache([account], _NOW) == []
    assert len(closed) == 1
    path = collector.cache_path()
    assert not list(path.parent.glob(f".{path.name}.*.tmp"))
