"""omp balance from the Admin API cost report: canned pages only, no network."""

from __future__ import annotations

import http.server
import json
import math
import threading
import urllib.parse
import urllib.request
from datetime import UTC, datetime, timedelta, timezone

import pytest

from aiuse import anthropic_cost as ac
from aiuse import credits_override as co
from aiuse.analysis.selfdescribe import enrich_snapshot
from aiuse.models import Snapshot

NOW = datetime(2026, 10, 20, 12, 0, tzinfo=UTC)
GRANTED = datetime(2026, 10, 13, tzinfo=UTC)
EXPIRES = datetime(2026, 11, 6, tzinfo=UTC)
FAKE_KEY = "sk-ant-admin-TESTONLY"
ENV = {ac.KEY_ENV: FAKE_KEY}


def _page(amounts, *, next_page=None):
    return {
        "data": [
            {"starting_at": "x", "ending_at": "y", "results": [{"amount": a, "currency": "USD"} for a in amounts]}
        ],
        "has_more": next_page is not None,
        "next_page": next_page,
    }


class Canned:
    def __init__(self, *responses):
        self.responses = list(responses)
        self.calls = []

    def __call__(self, url, headers, timeout):
        self.calls.append((url, dict(headers), timeout))
        status, doc = self.responses.pop(0)
        return status, doc if isinstance(doc, bytes) else json.dumps(doc).encode()


def _seed_grant(remaining=95.57):
    co.save_override(
        "omp",
        remaining=remaining,
        total=200.0,
        expires=EXPIRES,
        note="console",
        now=NOW - timedelta(days=1),
        granted=GRANTED,
    )


def test_two_pages_are_summed_in_dollars_and_paged_by_next_page():
    fetch = Canned((200, _page(["5000.5", "1000"], next_page="page_2")), (200, _page(["2500"])))
    spent = ac.fetch_spend_usd(FAKE_KEY, GRANTED, fetch=fetch)
    assert spent == pytest.approx(85.005)
    first, second = (urllib.parse.parse_qs(urllib.parse.urlparse(c[0]).query) for c in fetch.calls)
    assert first["starting_at"] == ["2026-10-13T00:00:00Z"] and first["bucket_width"] == ["1d"]
    assert "page" not in first and second["page"] == ["page_2"]
    for url, headers, timeout in fetch.calls:
        assert url.startswith(ac.COST_REPORT_URL + "?")
        assert headers["x-api-key"] == FAKE_KEY and headers["anthropic-version"] == "2023-06-01"
        assert timeout == 20.0


def test_clamping():
    assert ac.compute_remaining(200.0, 104.43) == pytest.approx(95.57)
    assert ac.compute_remaining(200.0, 250.0) == 0.0
    assert ac.compute_remaining(200.0, 0.0) == 200.0


def test_refresh_writes_an_admin_api_reading_and_it_beats_an_older_override(capsys):
    _seed_grant()
    fetch = Canned((200, _page(["6000", "4443"], next_page="p2")), (200, _page(["0"])))
    code, line = ac.refresh(env=ENV, fetch=fetch, now=NOW)
    assert code == 0 and "$95.57 of $200.00" in line
    entry = co.load_overrides(now=NOW)["omp"]
    assert entry["source"] == "admin-api" and entry["observed_at"] == NOW.isoformat()
    assert entry["remaining_usd"] == pytest.approx(95.57)
    assert entry["granted_at"] == GRANTED.isoformat()
    out = capsys.readouterr()
    assert FAKE_KEY not in out.out + out.err + line
    assert FAKE_KEY not in ac.readings_path().read_text()
    assert FAKE_KEY not in co.overrides_path().read_text()


def test_override_stays_the_fallback_when_it_is_fresher_than_the_reading():
    _seed_grant(remaining=95.57)
    ac.refresh(env=ENV, fetch=Canned((200, _page(["1000"]))), now=NOW - timedelta(days=3))
    entry = co.load_overrides(now=NOW)["omp"]  # override observed NOW-1d beats a reading from NOW-3d
    assert entry["source"] == "operator-override"


def test_failure_keeps_the_previous_reading(capsys):
    _seed_grant()
    ac.refresh(env=ENV, fetch=Canned((200, _page(["10000"]))), now=NOW - timedelta(hours=1))
    before = ac.readings_path().read_text()
    for response in [(500, b""), (429, b""), (200, b"not json"), (200, {"data": "nope"})]:
        code, line = ac.refresh(env=ENV, fetch=Canned(response), now=NOW)
        assert code == 1 and line.startswith("aiuse: credits refresh failed")
        assert FAKE_KEY not in line
    assert ac.readings_path().read_text() == before


def test_network_error_is_reported_without_headers():
    _seed_grant()

    def boom(url, headers, timeout):
        raise ac.CostReportError("request failed (TimeoutError)")

    code, line = ac.refresh(env=ENV, fetch=boom, now=NOW)
    assert code == 1 and "TimeoutError" in line and FAKE_KEY not in line


def test_never_runs_without_the_env_var():
    _seed_grant()
    fetch = Canned()
    code, line = ac.refresh(env={}, fetch=fetch, now=NOW)
    assert code == 2 and ac.KEY_ENV in line
    assert fetch.calls == [] and not ac.readings_path().exists()
    code, _ = ac.refresh(env={ac.KEY_ENV: ""}, fetch=fetch, now=NOW)
    assert code == 2 and fetch.calls == []


def test_cli_without_key_exits_2_and_never_calls_the_network(monkeypatch, capsys):
    monkeypatch.delenv(ac.KEY_ENV, raising=False)
    monkeypatch.setattr(ac, "_http_get", lambda *a, **k: pytest.fail("network call without a key"))
    assert ac.run_refresh_credits(["omp"]) == 2
    assert ac.KEY_ENV in capsys.readouterr().err


def test_no_grant_parameters_means_not_run():
    fetch = Canned()
    code, line = ac.refresh(env=ENV, fetch=fetch, now=NOW)
    assert code == 2 and "set-credits" in line and fetch.calls == []
    co.save_override("omp", remaining=1.0, total=200.0, expires=EXPIRES, note=None)  # no --granted
    assert ac.refresh(env=ENV, fetch=fetch, now=NOW)[0] == 2


def test_refresh_uses_config_grant_when_override_lacks_granted_at():
    fetch = Canned((200, _page(["10443"])))
    config = {
        "credits": {
            "omp": {
                "grant_total_usd": 200.0,
                "granted_at": "2026-10-13",
                "next_credit_at": "2026-11-06",
            }
        }
    }
    code, line = ac.refresh(env=ENV, fetch=fetch, now=NOW, config=config)
    assert code == 0 and "$95.57 of $200.00" in line
    assert fetch.calls


def test_spend_over_total_clamps_remaining_to_zero():
    _seed_grant()
    code, _ = ac.refresh(env=ENV, fetch=Canned((200, _page(["99999"]))), now=NOW)
    assert code == 0 and co.load_overrides(now=NOW)["omp"]["remaining_usd"] == 0.0


def test_admin_api_reading_decorates_the_row_and_may_make_it():
    _seed_grant()
    ac.refresh(env=ENV, fetch=Canned((200, _page(["10443"]))), now=NOW)
    snap = Snapshot(collected_at=NOW, accounts=[]).to_dict()
    enrich_snapshot(snap, now=NOW, credit_overrides=co.load_overrides(now=NOW))
    (omp,) = snap["accounts"]
    assert omp["source"] == "admin-api" and omp["balance_usd"] == pytest.approx(95.57)


def test_set_credits_granted_roundtrip_and_bad_date():
    assert co.run_set_credits(["omp", "--remaining", "1", "--total", "2", "--granted", "2026-10-13"]) == 0
    assert co.load_grant_params() == (2.0, GRANTED, None)
    assert co.run_set_credits(["omp", "--remaining", "1", "--total", "2", "--granted", "never"]) == 2


# --- pass 4: key hygiene, caps, redirects, age, merge order ---------------------------


def test_key_with_trailing_newline_is_trimmed_and_works():
    _seed_grant()
    fetch = Canned((200, _page(["10443"])))
    code, _ = ac.refresh(env={ac.KEY_ENV: FAKE_KEY + "\n"}, fetch=fetch, now=NOW)
    assert code == 0 and fetch.calls[0][1]["x-api-key"] == FAKE_KEY


@pytest.mark.parametrize("bad", ["SENT\nINEL-KEY", "SENT\rINEL", "has space", "semi;colon", "calf\u00e9"])
def test_key_with_bad_characters_is_refused_without_echoing_it(bad, capsys):
    _seed_grant()
    fetch = Canned()
    code, line = ac.refresh(env={ac.KEY_ENV: bad}, fetch=fetch, now=NOW)
    out = capsys.readouterr()
    assert code == 2 and fetch.calls == []
    for fragment in (bad, bad.strip(), "INEL", "SENT"):
        assert fragment not in line + out.out + out.err


def test_exception_text_with_the_key_never_reaches_output(capsys):
    _seed_grant()

    def leaky(url, headers, timeout):
        raise ValueError(f"Invalid header value {headers['x-api-key']!r}")

    code, line = ac.refresh(env=ENV, fetch=leaky, now=NOW)
    out = capsys.readouterr()
    assert code == 1 and "ValueError" in line
    assert FAKE_KEY not in line + out.out + out.err


def test_cli_with_newline_in_the_middle_prints_no_key(monkeypatch, capsys):
    _seed_grant()
    monkeypatch.setenv(ac.KEY_ENV, "SENTINEL\nKEY-3")
    monkeypatch.setattr(ac, "_http_get", lambda *a, **k: pytest.fail("network call"))
    assert ac.run_refresh_credits(["omp"]) == 2
    out = capsys.readouterr()
    assert "SENTINEL" not in out.out + out.err and "KEY-3" not in out.out + out.err


def test_empty_report_cannot_refill_the_grant_it_is_capped_at_the_override():
    _seed_grant(remaining=95.57)
    empty_bucket = {"data": [{"starting_at": "a", "ending_at": "b", "results": []}], "has_more": False}
    code, line = ac.refresh(env=ENV, fetch=Canned((200, empty_bucket)), now=NOW)
    assert code == 0 and "capped" in line and "$95.57 of $200.00" in line
    entry = co.load_overrides(now=NOW)["omp"]
    assert entry["remaining_usd"] == pytest.approx(95.57) and "capped" in entry["note"]
    assert "not promotional-only" in entry["note"]


def test_reading_is_capped_at_the_previous_reading():
    _seed_grant(remaining=95.57)
    ac.refresh(env=ENV, fetch=Canned((200, _page(["12000"]))), now=NOW - timedelta(hours=2))  # 80.00 left
    empty_bucket = {"data": [{"starting_at": "a", "ending_at": "b", "results": []}], "has_more": False}
    code, line = ac.refresh(env=ENV, fetch=Canned((200, empty_bucket)), now=NOW)
    assert code == 0 and "previous reading" in line
    assert json.loads(ac.readings_path().read_text())["omp"]["remaining_usd"] == pytest.approx(80.0)


def test_zero_buckets_since_the_grant_is_a_failure():
    _seed_grant()
    code, line = ac.refresh(env=ENV, fetch=Canned((200, {"data": [], "has_more": False})), now=NOW)
    assert code == 1 and "no buckets" in line
    assert not ac.readings_path().exists()


class _Redirector(http.server.BaseHTTPRequestHandler):
    seen_keys: list = []

    def do_GET(self):  # noqa: N802
        _Redirector.seen_keys.append(self.headers.get("x-api-key"))
        if self.path.startswith("/start"):
            self.send_response(302)
            self.send_header("Location", f"http://127.0.0.1:{self.server.server_port}/final")
            self.end_headers()
        else:
            self.send_response(200)
            self.end_headers()
            self.wfile.write(b"{}")

    def log_message(self, *args):
        pass


def test_redirects_are_refused_and_the_key_is_not_forwarded():
    _Redirector.seen_keys = []
    server = http.server.HTTPServer(("127.0.0.1", 0), _Redirector)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        with pytest.raises(ac.CostReportError, match="redirect refused"):
            ac._http_get(f"http://127.0.0.1:{server.server_port}/start", {"x-api-key": FAKE_KEY}, 5.0)
    finally:
        server.shutdown()
        server.server_close()
    assert _Redirector.seen_keys == [FAKE_KEY]  # only the first hop ever saw it


def _write_reading(observed, remaining=50.0):
    entry = {
        "remaining_usd": remaining,
        "total_usd": 200.0,
        "granted_at": GRANTED.isoformat(),
        "expires_at": EXPIRES.isoformat(),
        "observed_at": observed.isoformat(),
        "source": "admin-api",
    }
    ac.readings_path().parent.mkdir(parents=True, exist_ok=True)
    ac.readings_path().write_text(json.dumps({"omp": entry}))


def test_admin_api_reading_has_the_24h_limit():
    _seed_grant()
    _write_reading(NOW - timedelta(hours=25))
    assert co.load_overrides(now=NOW)["omp"]["source"] == "operator-override"
    _write_reading(NOW - timedelta(hours=23))
    assert co.load_overrides(now=NOW)["omp"]["source"] == "admin-api"


def test_override_keeps_its_7_day_limit_while_a_reading_does_not_outlive_24h():
    co.save_override("omp", remaining=90.0, total=200.0, expires=EXPIRES, note=None, now=NOW - timedelta(days=6))
    assert co.load_overrides(now=NOW)["omp"]["source"] == "operator-override"
    _write_reading(NOW - timedelta(days=2))
    assert co.load_overrides(now=NOW)["omp"]["source"] == "operator-override"


def test_future_dated_reading_cannot_hide_a_valid_override():
    _seed_grant()
    _write_reading(datetime(2099, 1, 1, tzinfo=UTC))
    entry = co.load_overrides(now=NOW)["omp"]
    assert entry["source"] == "operator-override" and entry["remaining_usd"] == 95.57


def test_expired_reading_cannot_hide_a_valid_override():
    _seed_grant()
    _write_reading(NOW - timedelta(minutes=1))
    expired = json.loads(ac.readings_path().read_text())
    expired["omp"]["expires_at"] = (NOW - timedelta(days=1)).isoformat()
    ac.readings_path().write_text(json.dumps(expired))
    assert co.load_overrides(now=NOW)["omp"]["source"] == "operator-override"


def test_a_source_claimed_inside_the_override_file_is_ignored():
    co.overrides_path().parent.mkdir(parents=True, exist_ok=True)
    co.overrides_path().write_text(
        json.dumps(
            {"omp": {"remaining_usd": 1.0, "total_usd": 2.0, "observed_at": NOW.isoformat(), "source": "admin-api"}}
        )
    )
    assert co.load_overrides(now=NOW)["omp"]["source"] == "operator-override"


# --- Codex review of the cost-report branch -----------------------------------------------------


def test_set_credits_without_granted_keeps_the_stored_grant_date():
    _seed_grant()
    co.save_override("omp", remaining=80.0, total=200.0, expires=EXPIRES, note="again", now=NOW)
    entry = co.load_overrides(config={}, now=NOW)["omp"]
    assert entry["remaining_usd"] == 80.0 and entry["granted_at"] == GRANTED.isoformat()
    assert co.load_grant_params()[1] == GRANTED


def test_refresh_makes_no_request_once_the_grant_has_expired(capsys):
    _seed_grant()
    fetch = Canned()
    code, msg = ac.refresh(env={ac.KEY_ENV: FAKE_KEY}, fetch=fetch, now=EXPIRES + timedelta(hours=1))
    assert code != 0 and "expired" in msg and FAKE_KEY not in msg
    assert fetch.calls == []


def test_overrides_signature_changes_when_a_reading_is_written():
    before = co.overrides_signature()
    _seed_grant()
    fetch = Canned((200, _page(["1000"])))
    assert ac.refresh(env={ac.KEY_ENV: FAKE_KEY}, fetch=fetch, now=NOW)[0] == 0
    assert co.overrides_signature() != before and co.overrides_signature()[1] is not None


def test_pre_override_spend_anchors_to_override_remaining_when_purchased_credits_Also_burned():
    # Grant is $200 on Oct 13; operator calibrates $95.57 remaining at NOW-1d (Oct 19 12:00Z).
    # Org cost_report has $110.44 in daily buckets ending before Oct 19 12:00Z ($104.43 grant +
    # $6.01 purchased credits) and $0.00 in buckets after Oct 19 12:00Z.
    _seed_grant(remaining=95.57)
    doc = {
        "data": [
            {
                "starting_at": "2026-10-18T00:00:00Z",
                "ending_at": "2026-10-19T00:00:00Z",
                "results": [{"amount": "11044", "currency": "USD"}],
            },
            {
                "starting_at": "2026-10-19T00:00:00Z",
                "ending_at": "2026-10-20T00:00:00Z",
                "results": [],
            },
        ],
        "has_more": False,
    }
    code, line = ac.refresh(env=ENV, fetch=Canned((200, doc)), now=NOW)
    assert code == 0 and "$95.57 of $200.00" in line
    entry = co.load_overrides(now=NOW)["omp"]
    assert entry["source"] == "admin-api"
    assert entry["remaining_usd"] == pytest.approx(95.57)


# --- HTTP, pagination, shape, numeric, and timestamp hardening ----------------------------------


class _FakeResponse:
    def __init__(self, body: bytes, status: int = 200):
        self._body = body
        self.status = status
        self.read_sizes: list[int | None] = []

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def read(self, size: int | None = None) -> bytes:
        self.read_sizes.append(size)
        return self._body if size is None else self._body[:size]


class _FakeOpener:
    def __init__(self, response: _FakeResponse):
        self._response = response
        self.timeouts: list[object] = []

    def open(self, request, timeout=None):
        self.timeouts.append(timeout)
        return self._response


def test_http_get_rejects_response_exceeding_max_body(monkeypatch):
    resp = _FakeResponse(b"x" * (ac._MAX_BODY + 1))
    opener = _FakeOpener(resp)
    monkeypatch.setattr(urllib.request, "build_opener", lambda *a: opener)
    with pytest.raises(ac.CostReportError, match="exceeds 4 MiB limit"):
        ac._http_get(ac.COST_REPORT_URL, {"x-api-key": FAKE_KEY}, 5.0)
    assert resp.read_sizes == [ac._MAX_BODY + 1]


def test_http_get_accepts_response_at_exact_max_body(monkeypatch):
    payload = b"y" * ac._MAX_BODY
    resp = _FakeResponse(payload)
    opener = _FakeOpener(resp)
    monkeypatch.setattr(urllib.request, "build_opener", lambda *a: opener)
    status, body = ac._http_get(ac.COST_REPORT_URL, {"x-api-key": FAKE_KEY}, 5.0)
    assert status == 200 and body == payload
    assert resp.read_sizes == [ac._MAX_BODY + 1]


@pytest.mark.parametrize(
    "bad_url",
    [
        "file:///etc/passwd",
        "ftp://example.com/cost_report",
        "javascript:alert(1)",
        "https:///no-host",
        "http://:8080/no-host",
        "",
        "https://[::1/bad",
    ],
)
def test_http_get_rejects_unsupported_urls(monkeypatch, bad_url):
    monkeypatch.setattr(urllib.request, "build_opener", lambda *a: pytest.fail("opener should not be built"))
    with pytest.raises(ac.CostReportError, match="unsupported URL"):
        ac._http_get(bad_url, {"x-api-key": FAKE_KEY}, 5.0)


@pytest.mark.parametrize(
    ("raw_timeout", "expected"),
    [
        (7.5, 7.5),
        (3600.0, 3600.0),
        (5000.0, 3600.0),
        (0, ac.TIMEOUT_SECONDS),
        (-5.0, ac.TIMEOUT_SECONDS),
        (float("nan"), ac.TIMEOUT_SECONDS),
        (float("inf"), ac.TIMEOUT_SECONDS),
        (float("-inf"), ac.TIMEOUT_SECONDS),
        (True, ac.TIMEOUT_SECONDS),
        (False, ac.TIMEOUT_SECONDS),
        (None, ac.TIMEOUT_SECONDS),
        ("15", ac.TIMEOUT_SECONDS),
        (10**400, ac.TIMEOUT_SECONDS),
    ],
)
def test_http_get_sanitizes_and_clamps_timeout(monkeypatch, raw_timeout, expected):
    opener = _FakeOpener(_FakeResponse(b"{}"))
    monkeypatch.setattr(urllib.request, "build_opener", lambda *a: opener)
    status, body = ac._http_get(ac.COST_REPORT_URL, {"x-api-key": FAKE_KEY}, raw_timeout)
    assert (status, body) == (200, b"{}")
    assert opener.timeouts == [expected]


@pytest.mark.parametrize(
    "doc",
    [
        [],
        "not-a-dict",
        123,
        None,
        {"has_more": False},
        {"data": {}, "has_more": False},
        {"data": "nope", "has_more": False},
        {"data": None, "has_more": False},
        {"data": [[]], "has_more": False},
        {"data": ["bad"], "has_more": False},
        {"data": [None], "has_more": False},
        {"data": [{}], "has_more": False},
        {"data": [{"results": {}}], "has_more": False},
        {"data": [{"results": "nope"}], "has_more": False},
        {"data": [{"results": None}], "has_more": False},
        {"data": [{"results": [[]]}], "has_more": False},
        {"data": [{"results": ["bad"]}], "has_more": False},
        {"data": [{"results": [None]}], "has_more": False},
    ],
)
def test_fetch_spend_rejects_malformed_shapes(doc):
    with pytest.raises(ac.CostReportError, match="documented shape"):
        ac.fetch_spend_usd(FAKE_KEY, GRANTED, fetch=Canned((200, doc)))


@pytest.mark.parametrize(
    "raw_amount",
    [True, False, 10**400, "1e400", "NaN", "inf", "-inf", "-1", -0.01, "abc", None],
)
def test_fetch_spend_rejects_invalid_and_overflowing_amounts(raw_amount):
    payload = json.dumps({"data": [{"results": [{"amount": raw_amount}]}], "has_more": False}).encode("utf-8")
    with pytest.raises(ac.CostReportError, match="documented shape"):
        ac.fetch_spend_usd(FAKE_KEY, GRANTED, fetch=Canned((200, payload)))


@pytest.mark.parametrize("after", [None, NOW])
@pytest.mark.parametrize("ending_at", ["2026-10-18T00:00:00Z", "2026-10-21T00:00:00Z"])
def test_fetch_spend_rejects_overflowing_sum(after, ending_at):
    doc = {
        "data": [
            {
                "starting_at": "2026-10-17T00:00:00Z",
                "ending_at": ending_at,
                "results": [{"amount": "1e308"}, {"amount": "1e308"}],
            }
        ],
        "has_more": False,
    }
    with pytest.raises(ac.CostReportError, match="documented shape"):
        ac.fetch_spend_usd(FAKE_KEY, GRANTED, fetch=Canned((200, doc)), after=after)


def test_fetch_spend_negative_zero_amount_normalizes_to_positive_zero():
    spent = ac.fetch_spend_usd(FAKE_KEY, GRANTED, fetch=Canned((200, _page(["-0.0"]))))
    assert isinstance(spent, float)
    assert spent == 0.0 and math.copysign(1.0, spent) == 1.0


@pytest.mark.parametrize("has_more", [None, 1, 0, "true", "false", [], {}])
def test_fetch_spend_rejects_non_bool_has_more(has_more):
    doc = {"data": [{"results": [{"amount": "100"}]}], "has_more": has_more}
    with pytest.raises(ac.CostReportError, match="documented shape"):
        ac.fetch_spend_usd(FAKE_KEY, GRANTED, fetch=Canned((200, doc)))


def test_fetch_spend_rejects_missing_has_more():
    doc = {"data": [{"results": [{"amount": "100"}]}]}
    with pytest.raises(ac.CostReportError, match="documented shape"):
        ac.fetch_spend_usd(FAKE_KEY, GRANTED, fetch=Canned((200, doc)))


@pytest.mark.parametrize("bad_cursor", [None, "", "   ", 123, True, ["p2"], {}])
def test_fetch_spend_rejects_missing_or_invalid_next_page_when_has_more(bad_cursor):
    doc: dict[str, object] = {"data": [{"results": [{"amount": "100"}]}], "has_more": True}
    if bad_cursor is not None:
        doc["next_page"] = bad_cursor
    with pytest.raises(ac.CostReportError, match="invalid or repeated pagination cursor"):
        ac.fetch_spend_usd(FAKE_KEY, GRANTED, fetch=Canned((200, doc)))
    doc_explicit_none = {"data": [{"results": [{"amount": "100"}]}], "has_more": True, "next_page": None}
    with pytest.raises(ac.CostReportError, match="invalid or repeated pagination cursor"):
        ac.fetch_spend_usd(FAKE_KEY, GRANTED, fetch=Canned((200, doc_explicit_none)))


def test_fetch_spend_rejects_repeated_next_page_cursor():
    fetch = Canned(
        (200, _page(["100"], next_page="p1")),
        (200, _page(["200"], next_page="p1")),
    )
    with pytest.raises(ac.CostReportError, match="repeated pagination cursor"):
        ac.fetch_spend_usd(FAKE_KEY, GRANTED, fetch=fetch)

    fetch_cycle = Canned(
        (200, _page(["100"], next_page="p1")),
        (200, _page(["200"], next_page="p2")),
        (200, _page(["300"], next_page="p1")),
    )
    with pytest.raises(ac.CostReportError, match="repeated pagination cursor"):
        ac.fetch_spend_usd(FAKE_KEY, GRANTED, fetch=fetch_cycle)


def test_fetch_spend_rejects_overflowing_starting_at():
    overflow_dt = datetime.min.replace(tzinfo=timezone(timedelta(hours=1)))
    with pytest.raises(ac.CostReportError, match="invalid starting_at timestamp"):
        ac.fetch_spend_usd(FAKE_KEY, overflow_dt, fetch=Canned())


@pytest.mark.parametrize(
    ("total", "spent"),
    [
        (-0.0, 0.0),
        (0.0, -0.0),
        (-0.0, -0.0),
        (100.0, 100.0),
        (100.0, 150.0),
        (float("nan"), 10.0),
        (100.0, float("nan")),
        (float("inf"), 10.0),
        (float("-inf"), 10.0),
        (100.0, float("inf")),
        (100.0, float("-inf")),
    ],
)
def test_compute_remaining_normalizes_negative_zero_and_non_finite(total, spent):
    result = ac.compute_remaining(total, spent)
    assert result == 0.0
    assert math.copysign(1.0, result) == 1.0
