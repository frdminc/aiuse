import os
from datetime import timedelta
from io import StringIO

import pytest

from aiuse import cli
from aiuse.models import AccountUsage, BillingKind, QuotaWindow, Snapshot, utcnow
from aiuse.watch import (
    StdinKeyReader,
    WatchError,
    WatchRuntime,
    _pop_input_key,
    _watch_color_enabled,
    all_providers_config,
    collect_watch_frame,
    is_quit_key,
    parse_interval,
    render_watch_board,
    run_watch,
)


def _snap() -> Snapshot:
    return Snapshot(
        collected_at=utcnow(),
        accounts=[
            AccountUsage(
                source="codexbar",
                provider="codex",
                billing_kind=BillingKind.SUBSCRIPTION_WINDOW,
                windows=[
                    QuotaWindow(
                        label="Codex weekly quota",
                        used_percent=10,
                        remaining_percent=90,
                        resets_at=utcnow() + timedelta(days=3),
                        window_minutes=10080,
                    )
                ],
            )
        ],
    )


def _cursor_watch_snap(*, full: bool) -> Snapshot:
    """Cursor board fixture: filtered view omits hidden auto + ceiling total."""
    reset = utcnow() + timedelta(days=10)
    windows: list[QuotaWindow] = []
    if full:
        windows.extend(
            [
                QuotaWindow(
                    label="total",
                    window_id="primary",
                    used_percent=71,
                    remaining_percent=29,
                    resets_at=reset,
                    window_minutes=44640,
                ),
                QuotaWindow(
                    label="auto",
                    window_id="secondary",
                    used_percent=30,
                    remaining_percent=70,
                    resets_at=reset,
                    window_minutes=44640,
                ),
            ]
        )
    windows.append(
        QuotaWindow(
            label="third-party",
            window_id="tertiary",
            used_percent=10,
            remaining_percent=90,
            resets_at=reset,
            window_minutes=44640,
        )
    )
    return Snapshot(
        collected_at=utcnow(),
        accounts=[
            AccountUsage(
                source="codexbar",
                provider="cursor",
                account="user@example.com",
                billing_kind=BillingKind.SUBSCRIPTION_WINDOW,
                windows=windows,
            )
        ],
    )


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("600", 600.0),
        (600, 600.0),
        ("10m", 600.0),
        ("90s", 90.0),
        ("1h", 3600.0),
        ("5", 5.0),
    ],
)
def test_parse_interval_accepts_seconds_and_suffixes(raw, expected):
    assert parse_interval(raw) == expected


@pytest.mark.parametrize("raw", ["0", "-1", "4", "nope", ""])
def test_parse_interval_rejects_bad_values(raw):
    with pytest.raises(WatchError):
        parse_interval(raw)


def test_quit_keys():
    assert is_quit_key("q")
    assert is_quit_key("Q")
    assert is_quit_key("\x1b")
    assert is_quit_key("\x03")
    assert not is_quit_key("x")
    assert not is_quit_key(None)
    assert not is_quit_key("\x1b[B")
    assert not is_quit_key("\x1b[<65;20;4M")


def test_pop_input_key_keeps_scroll_sequences_intact():
    down, rest = _pop_input_key(b"\x1b[B")
    assert down == "\x1b[B"
    assert rest == b""
    wheel, rest = _pop_input_key(b"\x1b[<65;20;4Mq")
    assert wheel == "\x1b[<65;20;4M"
    assert rest == b"q"
    assert _pop_input_key(b"\x1b") == (None, b"\x1b")
    assert _pop_input_key(b"q") == ("q", b"")


def test_trackpad_scroll_is_not_a_quit_key():
    """A two-finger swipe delivers an Escape sequence, not a bare Escape."""
    read_fd, write_fd = os.pipe()
    os.set_blocking(read_fd, False)
    stream = os.fdopen(read_fd, "rb", buffering=0)
    reader = StdinKeyReader(stream)
    try:
        os.write(write_fd, b"\x1b[B\x1b[<65;20;4M")
        assert reader.read() is None
        os.write(write_fd, b"\x1b[Bq")
        assert reader.read() == "q"
        os.write(write_fd, b"\x1b")
        assert reader.read() == "\x1b"
    finally:
        os.close(write_fd)
        stream.close()


def test_key_poll_leaves_stdin_blocking():
    """Reading a key must not set O_NONBLOCK on the tty.

    That flag is shared with stdout when both are the same open file
    description. Rich then fails the first alternate-screen write with
    BlockingIOError (EAGAIN, errno 35).
    """
    import fcntl

    read_fd, write_fd = os.pipe()
    os.set_blocking(read_fd, True)
    shared = os.dup(read_fd)
    stream = os.fdopen(read_fd, "rb", buffering=0)
    reader = StdinKeyReader(stream)
    try:
        arm = getattr(reader, "arm", None)
        if callable(arm):
            arm()
        os.write(write_fd, b"q")
        assert reader.read() == "q"
        flags = fcntl.fcntl(shared, fcntl.F_GETFL)
        assert flags & os.O_NONBLOCK == 0
    finally:
        os.close(write_fd)
        os.close(shared)
        stream.close()


@pytest.mark.parametrize(
    ("no_color", "detected", "force_color", "no_color_env", "expected"),
    [
        (False, "truecolor", None, False, True),
        (False, None, None, False, False),
        (True, "truecolor", "1", False, False),
        (False, "truecolor", None, True, False),
        (False, None, "1", False, True),
        (False, "truecolor", "0", False, False),
        (False, "truecolor", "1", True, False),
    ],
)
def test_watch_color_falls_back_without_disabling_terminal_control(
    monkeypatch,
    no_color,
    detected,
    force_color,
    no_color_env,
    expected,
):
    monkeypatch.delenv("NO_COLOR", raising=False)
    monkeypatch.delenv("FORCE_COLOR", raising=False)
    if no_color_env:
        monkeypatch.setenv("NO_COLOR", "1")
    if force_color is not None:
        monkeypatch.setenv("FORCE_COLOR", force_color)

    assert _watch_color_enabled(no_color=no_color, detected_color_system=detected) is expected


def test_render_watch_board_includes_header_and_matrix():
    text = render_watch_board(
        _snap(),
        [],
        color=False,
        last_at=utcnow(),
        next_in=125,
        collecting_for=None,
    )
    assert "aiuse watch" in text
    assert "q/esc quit" in text
    assert "next in 2:05" in text
    assert "codex" in text.lower() or "TUI" in text


def test_render_watch_board_shows_collecting():
    text = render_watch_board(None, [], collecting_for=7, color=False)
    assert "collecting… (7s)" in text
    assert "waiting for first collection" in text


def test_render_watch_board_names_collectors_still_running():
    text = render_watch_board(_snap(), [], collecting_for=3, collecting_pending=["codexbar", "muse"], color=False)
    assert "collecting… (3s), waiting on codexbar, muse" in text
    assert "waiting for first collection" not in text


def test_collect_reports_each_finished_collector_before_the_rest(monkeypatch):
    """Rows stream in arrival order and the board re-sorts them; the final frame is complete."""
    import time

    from aiuse.collectors.runner import run_collectors

    def slow():
        time.sleep(0.3)
        return [AccountUsage(source="muse", provider="muse", billing_kind=BillingKind.PAYG_API, balance_usd=2.0)]

    def fast():
        return [AccountUsage(source="codexbar", provider="codex", billing_kind=BillingKind.SUBSCRIPTION_WINDOW)]

    monkeypatch.setattr("aiuse.collectors.runner._enabled", lambda cfg, name: name in {"muse", "codexbar"})
    monkeypatch.setattr("aiuse.collectors.runner.collect_muse", lambda **k: slow())
    monkeypatch.setattr("aiuse.collectors.runner.collect_codexbar", lambda **k: fast())

    seen: list[list[str]] = []

    def on_progress(snapshot, pending):
        seen.append(sorted(a.provider for a in snapshot.accounts) + ["pending"] + pending)

    final = run_collectors({"collectors": {}}, on_progress=on_progress)
    assert seen and seen[0][0] == "codex"
    assert "muse" in seen[0]
    assert {a.provider for a in final.accounts} == {"codex", "muse"}


def test_runtime_does_not_overlap_and_fires_immediately_if_collect_overruns():
    clock = [0.0]
    calls: list[float] = []

    def collect():
        calls.append(clock[0])
        clock[0] += 15
        return _snap(), []

    runtime = WatchRuntime(interval=10, collect=collect, now=lambda: clock[0])
    started: list = []

    def start(fn):
        started.append(fn)

    runtime.maybe_start(start)
    assert len(started) == 1
    runtime.maybe_start(start)
    assert len(started) == 1
    started[0]()
    assert calls == [0.0]
    assert runtime.next_due == 15
    runtime.maybe_start(start)
    assert len(started) == 2
    started[1]()
    assert len(calls) == 2


def test_run_watch_once_prints_one_frame():
    out = StringIO()
    code = run_watch(
        {},
        interval=600,
        once=True,
        no_color=True,
        stdout=out,
        collect=lambda: (_snap(), []),
        require_tty=False,
    )
    assert code == 0
    assert "aiuse watch" in out.getvalue()
    assert "q/esc quit" in out.getvalue()


def test_run_watch_loop_quits_on_injected_key(monkeypatch):
    keys = iter(["q"])

    class Reader:
        def read(self):
            return next(keys, None)

    class FakeLive:
        def __init__(self, *args, **kwargs):
            assert kwargs["console"].is_terminal
            assert kwargs["console"].no_color is False

        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return False

        def update(self, *_args, **_kwargs):
            return None

    monkeypatch.setattr("rich.live.Live", FakeLive)
    out = StringIO()
    code = run_watch(
        {},
        interval=600,
        once=False,
        no_color=True,
        stdout=out,
        key_reader=Reader(),
        collect=lambda: (_snap(), []),
        sleep=lambda _s: None,
        require_tty=False,
    )
    assert code == 0


def test_run_watch_draws_rows_as_each_collector_finishes(monkeypatch):
    """A progress message paints the rows it carries, sorted, before the collect ends."""
    painted: list[str] = []

    class FakeProcessWorker:
        def __init__(self, config=None, max_age=None, persist=None):
            self.step = 0

        def start(self, config=None, max_age=None):
            return None

        def poll(self):
            self.step += 1
            if self.step == 1:
                early = Snapshot(
                    collected_at=utcnow(),
                    accounts=[AccountUsage(source="muse", provider="muse", balance_usd=2.0)],
                )
                return ("progress", early, ["codexbar"])
            if self.step == 2:
                return _snap(), []
            return None

        def stop(self):
            return None

    class Reader:
        def __init__(self):
            self.reads = 0

        def read(self):
            self.reads += 1
            return "q" if self.reads > 2 else None

    class FakeLive:
        def __init__(self, *args, **kwargs):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return False

        def update(self, renderable, *_args, **_kwargs):
            painted.append(str(renderable))

    monkeypatch.setattr("aiuse.watch._WatchCollectionProcess", FakeProcessWorker)
    monkeypatch.setattr("rich.live.Live", FakeLive)

    code = run_watch(
        {"collectors": {}},
        interval=600,
        no_color=True,
        stdout=StringIO(),
        key_reader=Reader(),
        sleep=lambda _s: None,
        require_tty=False,
    )
    assert code == 0
    partial = next(text for text in painted if "waiting on codexbar" in text)
    assert "muse" in partial.lower()


def test_open_watch_board_reads_new_burst_without_collecting_again(monkeypatch):
    from aiuse.analysis.history import save_snapshot, snapshot_dir

    full_at = utcnow() - timedelta(minutes=5)

    def go_account(name, used, measured_at):
        return AccountUsage(
            source="opencode_go",
            provider="opencode-go",
            account=name,
            collected_at=measured_at,
            billing_kind=BillingKind.SUBSCRIPTION_WINDOW,
            windows=[
                QuotaWindow(
                    label="OpenCode Go 5-hour",
                    used_percent=used,
                    remaining_percent=100 - used,
                    resets_at=full_at + timedelta(hours=4),
                    window_minutes=300,
                )
            ],
        )

    full = Snapshot(
        collected_at=full_at,
        accounts=[go_account("dclark", 83, full_at), go_account("other", 10, full_at)],
    )
    save_snapshot(full, [])
    latest = snapshot_dir() / "latest.json"
    original = latest.read_bytes()
    frames: list[str] = []
    ranked: list[float | None] = []
    starts = 0

    class Worker:
        def __init__(self, *_args, **_kwargs):
            self.result = None

        def start(self, *_args, **_kwargs):
            nonlocal starts
            starts += 1
            self.result = full, []

        def poll(self):
            result, self.result = self.result, None
            return result

        def stop(self):
            pass

    class Reader:
        def read(self):
            if len(frames) == 1:
                newer = full_at + timedelta(minutes=2)
                burst = Snapshot(collected_at=newer, accounts=[go_account("*dclark", 100, newer)])
                save_snapshot(burst, [], partial_providers=["opencode-go"])
                # A later batch can carry an older per-account measurement.
                carried = Snapshot(
                    collected_at=newer + timedelta(minutes=1),
                    accounts=[go_account("dclark", 91, full_at + timedelta(minutes=1))],
                )
                save_snapshot(carried, [], partial_providers=["opencode-go"])
            return "q" if len(frames) >= 2 else None

    class Live:
        def __init__(self, *_args, **_kwargs):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *_args):
            pass

        def update(self, renderable, **_kwargs):
            frames.append(str(renderable))

    def analyze(snapshot, _config):
        ranked.append(snapshot.accounts[0].windows[0].remaining_percent)
        return []

    monkeypatch.setattr("aiuse.watch._WatchCollectionProcess", Worker)
    monkeypatch.setattr("aiuse.watch.analyze_use_or_lose", analyze)
    monkeypatch.setattr("aiuse.watch.maybe_local_runtime_alerts", lambda *_a, **_k: [])
    monkeypatch.setattr("rich.live.Live", Live)
    assert (
        run_watch(
            {"analysis": {"persist_snapshots": True}},
            interval=600,
            no_color=True,
            stdout=StringIO(),
            key_reader=Reader(),
            now=lambda: 0.0,
            sleep=lambda _s: None,
            require_tty=False,
        )
        == 0
    )
    assert "83u/17l" in next(line for line in frames[0].splitlines() if "dclark" in line)
    assert "100u/0l" in next(line for line in frames[1].splitlines() if "dclark" in line)
    assert "10u/90l" in next(line for line in frames[1].splitlines() if "other" in line)
    assert ranked == [0]
    assert starts == 1
    assert latest.read_bytes() == original


def test_run_watch_stops_default_collection_process_on_quit(monkeypatch):
    instances = []

    class FakeProcessWorker:
        def __init__(self, config=None, max_age=None, persist=None):
            self.config = config or {}
            self.started = False
            self.stop_calls = 0
            instances.append(self)

        def start(self, config=None, max_age=None):
            if config is not None:
                self.config = config
            self.started = True

        def poll(self):
            return None

        def stop(self):
            self.stop_calls += 1

    class Reader:
        def read(self):
            return "q"

    class FakeLive:
        def __init__(self, *args, **kwargs):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return False

        def update(self, *_args, **_kwargs):
            return None

    monkeypatch.setattr("aiuse.watch._WatchCollectionProcess", FakeProcessWorker)
    monkeypatch.setattr("rich.live.Live", FakeLive)

    code = run_watch(
        {"collectors": {}},
        interval=600,
        no_color=True,
        stdout=StringIO(),
        key_reader=Reader(),
        sleep=lambda _s: None,
        require_tty=False,
    )

    assert code == 0
    # instances[0] is the regular worker; instances[1] the all-providers sweep.
    assert len(instances) == 2
    assert instances[0].started
    assert instances[0].config == {"collectors": {}}
    assert instances[0].stop_calls >= 1
    assert instances[1].stop_calls >= 1


def test_run_watch_starts_collection_with_reloaded_config(monkeypatch):
    instances = []

    class FakeProcessWorker:
        def __init__(self, config=None, max_age=None, persist=None):
            self.config = config or {}
            self.starts = []
            self.pending = False
            self.stop_calls = 0
            instances.append(self)

        def start(self, config=None, max_age=None):
            if config is not None:
                self.config = config
            self.starts.append(self.config)
            self.pending = True

        def poll(self):
            if self.pending:
                self.pending = False
                return _snap(), [], None
            return None

        def stop(self):
            self.stop_calls += 1

    class Reader:
        def __init__(self):
            self.keys = iter([None, None, "q"])

        def read(self):
            return next(self.keys, "q")

    class FakeLive:
        def __init__(self, *args, **kwargs):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return False

        def update(self, *_args, **_kwargs):
            return None

    monkeypatch.setattr("aiuse.watch._CONFIG_RELOAD_SECONDS", 0)
    monkeypatch.setattr("aiuse.watch._WatchCollectionProcess", FakeProcessWorker)
    monkeypatch.setattr("rich.live.Live", FakeLive)
    loaded = {"n": 0}

    def loader():
        loaded["n"] += 1
        if loaded["n"] <= 2:
            return {}
        return {"disabled_services": {"hermes": "off"}}

    code = run_watch(
        {"collectors": {"hermes": {"enabled": True}}},
        interval=600,
        no_color=True,
        stdout=StringIO(),
        key_reader=Reader(),
        sleep=lambda _s: None,
        require_tty=False,
        config_loader=loader,
    )

    assert code == 0
    assert [item.get("disabled_services") for item in instances[0].starts] == [
        None,
        {"hermes": "off"},
    ]


def test_run_watch_keeps_the_previous_config_when_reload_fails(monkeypatch):
    instances = []

    class FakeProcessWorker:
        def __init__(self, config=None, max_age=None, persist=None):
            self.config = config or {}
            instances.append(self)

        def start(self, config=None, max_age=None):
            if config is not None:
                self.config = config

        def poll(self):
            return None

        def stop(self):
            return None

    class Reader:
        def read(self):
            return "q"

    class FakeLive:
        def __init__(self, *args, **kwargs):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return False

        def update(self, *_args, **_kwargs):
            return None

    monkeypatch.setattr("aiuse.watch._WatchCollectionProcess", FakeProcessWorker)
    monkeypatch.setattr("rich.live.Live", FakeLive)
    initial = {"disabled_services": {"antigravity": "keep"}}
    err = StringIO()

    def loader():
        raise SystemExit("toml broken")

    code = run_watch(
        initial,
        interval=600,
        no_color=True,
        stdout=StringIO(),
        stderr=err,
        key_reader=Reader(),
        sleep=lambda _s: None,
        require_tty=False,
        config_loader=loader,
    )

    assert code == 0
    assert instances[0].config is initial
    assert err.getvalue().count("config reload failed") == 1


def test_run_watch_rejects_dumb_terminal_instead_of_showing_blank_board(monkeypatch):
    class TtyOutput(StringIO):
        def isatty(self):
            return True

    monkeypatch.setenv("TERM", "dumb")
    monkeypatch.delenv("TTY_COMPATIBLE", raising=False)
    monkeypatch.delenv("FORCE_COLOR", raising=False)
    err = StringIO()

    code = run_watch(
        {},
        interval=600,
        stdout=TtyOutput(),
        stderr=err,
        collect=lambda: (_snap(), []),
    )

    assert code == 2
    assert "TERM=dumb" in err.getvalue()


def test_cli_watch_rejects_json_and_no_tui(monkeypatch):
    monkeypatch.setattr(cli, "run_collectors", lambda _c: (_ for _ in ()).throw(AssertionError("no collect")))
    assert cli.main(["watch", "--json"]) == 2
    assert cli.main(["watch", "--alerts-only"]) == 2
    assert cli.main(["watch", "--flatten"]) == 2
    assert cli.main(["watch", "--no-tui"]) == 2
    assert cli.main(["watch", "--interval", "0"]) == 2


def test_cli_watch_once_uses_collectors(monkeypatch, capsys):
    monkeypatch.setattr("aiuse.watch.run_collectors", lambda _c: _snap())
    monkeypatch.setattr("aiuse.watch.analyze_use_or_lose", lambda *_a, **_k: [])
    monkeypatch.setattr("aiuse.watch.maybe_local_runtime_alerts", lambda *_a, **_k: [])
    monkeypatch.setattr("aiuse.watch.should_persist_snapshots", lambda _c: False)
    monkeypatch.setattr(cli, "check_dependencies", lambda _c: [])
    assert cli.main(["watch", "--once", "-q", "--no-color"]) == 0
    captured = capsys.readouterr()
    assert "aiuse watch" in captured.out


def test_cli_watch_once_reapplies_cli_overrides_when_it_reloads(monkeypatch, tmp_path):
    path = tmp_path / "config.toml"
    path.write_text("[collectors.cswap]\nenabled = true\n")
    seen: list[dict] = []
    monkeypatch.setattr("aiuse.watch.run_collectors", lambda config: seen.append(config) or _snap())
    monkeypatch.setattr("aiuse.watch.analyze_use_or_lose", lambda *_a, **_k: [])
    monkeypatch.setattr("aiuse.watch.maybe_local_runtime_alerts", lambda *_a, **_k: [])
    monkeypatch.setattr("aiuse.watch.should_persist_snapshots", lambda _c: False)
    monkeypatch.setattr(cli, "check_dependencies", lambda _c: [])
    assert cli.main(["watch", "--config", str(path), "--no-cswap", "--once", "-q", "--no-color"]) == 0
    assert seen and seen[0]["collectors"]["cswap"]["enabled"] is False


def test_cli_watch_forwards_default_interval_flags_and_timeout(monkeypatch, tmp_path):
    cfg = tmp_path / "config.toml"
    cfg.write_text("[timeouts]\ndefault = 30\n")
    captured: dict = {}

    def fake_run_watch(config, **kwargs):
        captured["config"] = config
        captured["kwargs"] = kwargs
        return 0

    monkeypatch.setattr("aiuse.watch.run_watch", fake_run_watch)
    monkeypatch.setattr(cli, "check_dependencies", lambda _c: [])

    assert cli.main(["watch", "--config", str(cfg), "--once", "-q", "--no-color", "-t", "17"]) == 0

    kwargs = captured["kwargs"]
    assert kwargs["interval"] == 600.0
    assert kwargs["once"] is True
    assert kwargs["quiet"] is True
    assert kwargs["no_color"] is True
    assert kwargs["all_providers"] is False
    assert captured["config"]["timeouts"]["force"] == 17.0
    assert captured["config"]["timeouts"]["default"] == 17.0

    cfg.write_text("[timeouts]\ndefault = 30\n\n[collectors.cswap]\nenabled = false\n", encoding="utf-8")
    reloaded = kwargs["config_loader"]()
    assert reloaded is not captured["config"]
    assert reloaded["collectors"]["cswap"]["enabled"] is False
    assert reloaded["timeouts"]["force"] == 17.0
    assert reloaded["timeouts"]["default"] == 17.0


def test_cli_watch_low_interval_warns_unless_once(monkeypatch, tmp_path, capsys):
    cfg = tmp_path / "config.toml"
    cfg.write_text("", encoding="utf-8")
    calls: list[dict] = []

    def fake_run_watch(_config, **kwargs):
        calls.append(kwargs)
        return 0

    monkeypatch.setattr("aiuse.watch.run_watch", fake_run_watch)
    monkeypatch.setattr(cli, "check_dependencies", lambda _c: [])

    assert cli.main(["watch", "--config", str(cfg), "-i", "15s"]) == 0
    err = capsys.readouterr().err
    assert calls[-1]["interval"] == 15.0
    assert "warning: watch interval 15s is below 30s; collectors may not keep up" in err

    assert cli.main(["watch", "--config", str(cfg), "--once", "-i", "15s"]) == 0
    err = capsys.readouterr().err
    assert calls[-1]["interval"] == 15.0
    assert "is below 30s" not in err


def test_cli_watch_rejects_non_positive_timeout(monkeypatch, tmp_path):
    cfg = tmp_path / "config.toml"
    cfg.write_text("", encoding="utf-8")
    monkeypatch.setattr("aiuse.watch.run_watch", lambda *_a, **_k: (_ for _ in ()).throw(AssertionError("no watch")))
    monkeypatch.setattr(cli, "run_collectors", lambda _c: (_ for _ in ()).throw(AssertionError("no collect")))
    with pytest.raises(SystemExit, match=r"--timeout / -t must be a positive number of seconds"):
        cli.main(["watch", "--config", str(cfg), "--once", "--timeout", "0"])


def test_collect_watch_frame_persists_when_enabled(monkeypatch):
    saved: list = []
    monkeypatch.setattr("aiuse.watch.run_collectors", lambda _c: _snap())
    monkeypatch.setattr("aiuse.watch.analyze_use_or_lose", lambda *_a, **_k: [])
    monkeypatch.setattr("aiuse.watch.maybe_local_runtime_alerts", lambda *_a, **_k: [])
    monkeypatch.setattr("aiuse.watch.should_persist_snapshots", lambda _c: True)
    monkeypatch.setattr("aiuse.watch.save_snapshot", lambda *a, **k: saved.append(True) or "/tmp/x")
    collect_watch_frame({"analysis": {"persist_snapshots": True}})
    assert saved == [True]


def test_watch_frame_reuses_a_fresh_snapshot_instead_of_collecting(monkeypatch):
    """The board rides the scheduled sampler's data rather than polling beside it."""
    from aiuse.analysis.history import save_snapshot

    save_snapshot(_snap(), [])
    monkeypatch.setattr("aiuse.watch.run_collectors", lambda _c: pytest.fail("must not collect"))
    snapshot, alerts = collect_watch_frame({"analysis": {"persist_snapshots": True}}, max_age=600)
    assert [a.provider for a in snapshot.accounts] == [a.provider for a in _snap().accounts]
    assert alerts == []


def test_watch_reuses_unknown_bedrock_snapshot_as_unknown(monkeypatch):
    """A first watch paints a reused unknown Bedrock row as UNKNOWN and does not collect."""
    from aiuse.analysis.history import save_snapshot

    when = utcnow()
    snap = Snapshot(
        collected_at=when,
        accounts=[
            AccountUsage(
                source="codexbar",
                provider="bedrock",
                billing_kind=BillingKind.PAYG_API,
                error="UNKNOWN",
                collected_at=when,
            ),
            AccountUsage(
                source="codexbar",
                provider="codex",
                error="signed out",
            ),
        ],
    )
    save_snapshot(snap, [])
    monkeypatch.setattr("aiuse.watch.run_collectors", lambda _c: pytest.fail("must not collect"))
    snapshot, alerts = collect_watch_frame({"analysis": {"persist_snapshots": True}}, max_age=600)
    board = render_watch_board(snapshot, alerts, color=False, quiet=True, now=when)
    bedrock = [line for line in board.splitlines() if "bedrock" in line]
    codex = [line for line in board.splitlines() if "codex" in line]
    assert bedrock and all("??" not in line and "$0.00" not in line for line in bedrock)
    assert any("[UNKNOWN]" in line for line in bedrock)
    assert any("??" in line and "signed out" in line for line in codex)


def test_watch_frame_does_not_reuse_a_snapshot_from_a_different_disable_list(monkeypatch):
    """The failure that dropped agy: a young snapshot still listed it as disabled."""
    from aiuse.analysis.history import save_snapshot

    stale = _snap()
    stale.disabled_services = {"antigravity": "operator 2026-10-08: purposefully disabled"}
    save_snapshot(stale, [])
    calls: list[int] = []
    monkeypatch.setattr("aiuse.watch.run_collectors", lambda _c: calls.append(1) or _snap())
    monkeypatch.setattr("aiuse.watch.analyze_use_or_lose", lambda *_a, **_k: [])
    monkeypatch.setattr("aiuse.watch.maybe_local_runtime_alerts", lambda *_a, **_k: [])
    collect_watch_frame({"analysis": {"persist_snapshots": True}}, max_age=600)
    assert calls == [1]


def test_watch_frame_does_not_reuse_a_snapshot_with_a_different_policy_fingerprint(monkeypatch):
    from aiuse.analysis.history import save_snapshot
    from aiuse.config import collection_policy_fingerprint

    stale = _snap()
    stale.config_fingerprint = "deadbeefdeadbeef"
    save_snapshot(stale, [])
    config = {"analysis": {"persist_snapshots": True}}
    assert collection_policy_fingerprint(config) != "deadbeefdeadbeef"
    calls: list[int] = []
    monkeypatch.setattr("aiuse.watch.run_collectors", lambda _c: calls.append(1) or _snap())
    monkeypatch.setattr("aiuse.watch.analyze_use_or_lose", lambda *_a, **_k: [])
    monkeypatch.setattr("aiuse.watch.maybe_local_runtime_alerts", lambda *_a, **_k: [])
    collect_watch_frame(config, max_age=600)
    assert calls == [1]


def test_watch_frame_collects_when_the_snapshot_is_stale_and_records_a_sample(monkeypatch):
    from datetime import timedelta

    from aiuse import sampler
    from aiuse.analysis.history import load_recent_snapshots, save_snapshot

    old = _snap()
    old.collected_at -= timedelta(hours=2)
    save_snapshot(old, [])
    calls: list[int] = []
    monkeypatch.setattr("aiuse.watch.run_collectors", lambda _c: calls.append(1) or _snap())
    monkeypatch.setattr("aiuse.watch.analyze_use_or_lose", lambda *_a, **_k: [])
    monkeypatch.setattr("aiuse.watch.maybe_local_runtime_alerts", lambda *_a, **_k: [])
    collect_watch_frame({"analysis": {"persist_snapshots": True}}, max_age=600)
    assert calls == [1] and len(load_recent_snapshots(retention_days=10_000)) == 2
    # The scheduled job now sees a sample this recent and skips its own.
    state = sampler.load_state()
    assert sampler.decide(state, sampler.sampling_settings(None), _snap().collected_at).action == "skip"


def test_board_header_shows_now_data_time_and_the_sampler_schedule():
    from datetime import datetime, timedelta, timezone

    from aiuse import sampler
    from aiuse.timefmt import format_clock
    from aiuse.watch import render_watch_board

    snap = _snap()
    snap.collected_at = datetime(2026, 10, 3, 12, 0, 5, tzinfo=timezone.utc)
    now = snap.collected_at + timedelta(minutes=7)
    state = {"tier": "active", "last_sample_at": snap.collected_at.isoformat()}
    schedule = sampler.schedule(state, sampler.sampling_settings(None))
    assert schedule is not None and schedule[1] == snap.collected_at + timedelta(minutes=30)
    board = render_watch_board(snap, [], color=False, quiet=True, now=now, sample_schedule=schedule)
    header = board.splitlines()[0]

    def hms(value):
        return format_clock(value, seconds=True)

    assert f"now: {hms(now)}" in header and f"last: {hms(snap.collected_at)}" in header
    assert f"sampler {hms(snap.collected_at)}→{hms(schedule[1])} active" in header
    late = render_watch_board(snap, [], color=False, quiet=True, now=now + timedelta(hours=1), sample_schedule=schedule)
    assert "(due)" in late.splitlines()[0]
    assert sampler.schedule({}, sampler.sampling_settings(None)) is None


def test_watch_frame_overlays_newer_burst_samples_on_the_full_snapshot(monkeypatch):
    from datetime import timedelta

    from aiuse.analysis.history import save_snapshot

    def account(provider: str, used: float, source: str = "codexbar") -> AccountUsage:
        window = QuotaWindow(label=f"{provider} weekly", used_percent=used, window_minutes=10080)
        return AccountUsage(
            source=source, provider=provider, billing_kind=BillingKind.SUBSCRIPTION_WINDOW, windows=[window]
        )

    full_at = utcnow() - timedelta(minutes=5)
    save_snapshot(Snapshot(collected_at=full_at, accounts=[account("clinepass", 40), account("codex", 10)]), [])
    for minutes, used in ((2, 44), (4, 47)):
        burst = Snapshot(collected_at=full_at + timedelta(minutes=minutes), accounts=[account("clinepass", used)])
        save_snapshot(burst, [], partial_providers=["clinepass"])
    # A burst reading older than the full snapshot must not roll it back.
    stale = Snapshot(collected_at=full_at - timedelta(minutes=3), accounts=[account("codex", 1)])
    save_snapshot(stale, [], partial_providers=["codex"])

    monkeypatch.setattr("aiuse.watch.run_collectors", lambda _c: pytest.fail("must not collect"))
    seen: list[Snapshot] = []
    monkeypatch.setattr("aiuse.watch.analyze_use_or_lose", lambda snap, _c: seen.append(snap) or [])
    monkeypatch.setattr("aiuse.watch.maybe_local_runtime_alerts", lambda *_a, **_k: [])
    snapshot, _alerts = collect_watch_frame({"analysis": {"persist_snapshots": True}}, max_age=600)
    used = {a.provider: a.windows[0].used_percent for a in snapshot.accounts}
    assert used == {"clinepass": 47, "codex": 10}
    assert seen == [snapshot], "alerts are re-derived from the overlaid readings"


def test_watch_frame_preserves_and_reapplies_operator_gates_across_partial_overlays(monkeypatch):
    from datetime import timedelta

    from aiuse.analysis.history import save_snapshot
    from aiuse.config import collection_policy_fingerprint
    from aiuse.models import OPERATOR_APPROVAL_NOTICE

    def gated_window_account(provider: str, used: float, *, gated: bool) -> AccountUsage:
        window = QuotaWindow(
            label=f"{provider} weekly",
            used_percent=used,
            remaining_percent=100.0 - used,
            resets_at=utcnow() + timedelta(hours=12),
            window_minutes=10080,
        )
        return AccountUsage(
            source="codexbar",
            provider=provider,
            billing_kind=BillingKind.SUBSCRIPTION_WINDOW,
            windows=[window],
            requires_operator_approval=gated,
        )

    config = {
        "analysis": {"persist_snapshots": True},
        "plans": {
            "clinepass": {"monthly_price": 20, "requires_operator_approval": True},
            "codex": {"monthly_price": 20},
        },
    }
    full_at = utcnow() - timedelta(minutes=5)
    # Full snapshot matches policy: clinepass is config-gated (even if stored ungated), codex carries a recorded gate.
    save_snapshot(
        Snapshot(
            collected_at=full_at,
            accounts=[
                gated_window_account("clinepass", 10, gated=False),
                gated_window_account("codex", 10, gated=True),
            ],
            config_fingerprint=collection_policy_fingerprint(config),
        ),
        [],
        config=config,
    )
    # Newer burst partials arrived ungated (e.g. from a sampler under older config).
    burst = Snapshot(
        collected_at=full_at + timedelta(minutes=3),
        accounts=[
            gated_window_account("clinepass", 15, gated=False),
            gated_window_account("codex", 15, gated=False),
        ],
    )
    save_snapshot(burst, [], partial_providers=["clinepass", "codex"])

    monkeypatch.setattr("aiuse.watch.run_collectors", lambda _c: pytest.fail("must not collect"))
    monkeypatch.setattr("aiuse.watch.maybe_local_runtime_alerts", lambda *_a, **_k: [])

    snapshot, alerts = collect_watch_frame(config, max_age=600)
    by_provider = {a.provider: a for a in snapshot.accounts}
    assert by_provider["clinepass"].windows[0].used_percent == 15
    assert by_provider["codex"].windows[0].used_percent == 15
    assert by_provider["clinepass"].requires_operator_approval is True
    assert by_provider["codex"].requires_operator_approval is True
    assert {alert.provider for alert in alerts} == {"clinepass", "codex"}
    for alert in alerts:
        assert alert.requires_operator_approval is True
        assert OPERATOR_APPROVAL_NOTICE in alert.message


def test_format_clock_is_twelve_hour_without_leading_zeros():
    from datetime import datetime

    from aiuse.timefmt import format_as_of, format_clock, format_stamp

    evening = datetime(2026, 10, 3, 21, 2, 7).astimezone()
    assert format_clock(evening) == "9:02pm"
    assert format_as_of(evening) == "(as of 10/03 9:02pm)"
    assert format_as_of(datetime(2026, 10, 3, 0, 5).astimezone()) == "(as of 10/03 12:05am)"
    assert format_stamp(evening) == "10/03 9:02pm"
    assert format_clock(evening, seconds=True) == "9:02:07pm"
    assert format_clock(evening, date=True) == "Sat Oct 3 9:02pm"
    assert format_clock(datetime(2026, 10, 3, 0, 5).astimezone()) == "12:05am"
    assert format_clock(datetime(2026, 10, 3, 12, 0).astimezone()) == "12:00pm"
    assert format_clock(evening, weekday=True) == "Sat 9:02pm"
    assert format_clock(datetime(2026, 10, 5, 0, 5).astimezone(), weekday=True) == "Mon 12:05am"
    assert format_clock(datetime(2026, 10, 5, 12, 0).astimezone(), weekday=True) == "Mon 12:00pm"


def test_board_footer_is_centered_over_the_table():
    from aiuse.report import AI_JSON_NOTE
    from aiuse.watch import render_watch_board

    rows = render_watch_board(_snap(), [], color=False, width=100).splitlines()
    header = next(i for i, r in enumerate(rows) if r.split()[:2] == ["##", "POOL"])
    ai_idx = next(i for i, r in enumerate(rows) if AI_JSON_NOTE in r)
    assert header == 1 and ai_idx > header
    width = max(len(r) for r in rows[header:ai_idx])
    meta = next(r for r in rows if "Collected by aiuse" in r)
    left = len(meta) - len(meta.lstrip())
    assert left == max(0, (width - len(meta.strip())) // 2)
    assert "am ·" in meta or "pm ·" in meta


def test_all_providers_config_enables_everything_and_keeps_the_original():
    original = {
        "disabled_services": {"grok": "burst limit"},
        "hidden_pools": {"cursor/auto": "hide"},
        "analysis": {"excluded_pools": {"codex": "skip"}, "show_total_rows": False},
        "collectors": {
            "grok_billing": {"enabled": False},
            "cswap": False,
            "codexbar": {"providers": "codex", "timeout": 30},
        },
    }
    sweep = all_providers_config(original)
    assert "disabled_services" not in sweep
    assert "hidden_pools" not in sweep
    assert sweep["analysis"]["show_total_rows"] is True
    assert "excluded_pools" not in sweep["analysis"]
    assert sweep["collectors"]["grok_billing"]["enabled"] is True
    assert sweep["collectors"]["cswap"] is True
    assert sweep["collectors"]["codexbar"]["providers"] == "all"
    assert sweep["collectors"]["codexbar"]["include_disabled"] is True
    assert sweep["collectors"]["codexbar"]["timeout"] == 30
    # the live config object is never mutated
    assert original["disabled_services"] == {"grok": "burst limit"}
    assert original["collectors"]["grok_billing"]["enabled"] is False
    assert original["collectors"]["codexbar"]["providers"] == "codex"
    bare = all_providers_config({"collectors": {}})
    assert bare["analysis"]["show_total_rows"] is True


def test_all_providers_config_leaves_deprecated_collectors_at_config_state():
    """2026-10-22: an uninstalled deprecated collector must not turn the
    operator-only sweep into four "not found on PATH" error lines."""
    original = {
        "collectors": {
            # Deprecated and disabled (this machine's live state): stays off.
            "caut": {"enabled": False},
            "caam": False,
            "openusage_ai": {"enabled": False},
            # Deprecated but deliberately enabled (binary installed): also
            # stays exactly as configured — the sweep never disables, it just
            # stops force-collecting deprecated tools.
            "openusage_sh": {"enabled": True},
            # A non-deprecated disabled collector is still force-enabled.
            "grok_billing": {"enabled": False},
        }
    }
    sweep = all_providers_config(original)
    assert sweep["collectors"]["caut"]["enabled"] is False
    assert sweep["collectors"]["caam"] is False
    assert sweep["collectors"]["openusage_ai"]["enabled"] is False
    assert sweep["collectors"]["openusage_sh"]["enabled"] is True
    assert sweep["collectors"]["grok_billing"]["enabled"] is True


def test_collect_watch_frame_persist_false_is_screen_only(monkeypatch):
    monkeypatch.setattr("aiuse.watch._frame_from_disk", lambda *a, **k: pytest.fail("must not read the disk cache"))
    monkeypatch.setattr("aiuse.watch.save_snapshot", lambda *a, **k: pytest.fail("must not write a snapshot"))
    monkeypatch.setattr("aiuse.watch.run_collectors", lambda _c: _snap())
    monkeypatch.setattr("aiuse.watch.analyze_use_or_lose", lambda *_a, **_k: [])
    monkeypatch.setattr("aiuse.watch.maybe_local_runtime_alerts", lambda *_a, **_k: [])
    monkeypatch.setattr("aiuse.watch.should_persist_snapshots", lambda _c: True)
    snapshot, alerts = collect_watch_frame({"analysis": {"persist_snapshots": True}}, max_age=600, persist=False)
    assert snapshot.accounts and alerts == []


def test_screen_only_sweep_collects_through_the_shared_pipeline(monkeypatch):
    """The docs promise the sweep's queries still pass the cross-process
    QueryGate. That holds only while collect_watch_frame(persist=False)
    collects through run_collectors — pin it so a future side path cannot
    silently bypass the vendors' rate-limit protection."""
    seen: list[dict] = []
    monkeypatch.setattr("aiuse.watch.run_collectors", lambda cfg: seen.append(cfg) or _snap())
    monkeypatch.setattr("aiuse.watch.analyze_use_or_lose", lambda *_a, **_k: [])
    monkeypatch.setattr("aiuse.watch.maybe_local_runtime_alerts", lambda *_a, **_k: [])
    sweep_config = all_providers_config({"disabled_services": {"grok": "off"}})
    snapshot, _alerts = collect_watch_frame(sweep_config, max_age=600, persist=False)
    assert snapshot.accounts
    assert seen == [sweep_config], "the sweep must collect through run_collectors (QueryGate applies)"


def test_render_watch_board_marks_the_all_providers_view():
    text = render_watch_board(_snap(), [], color=False, quiet=True, all_providers=True)
    assert "ALL · hidden+total · screen only" in text
    assert "u now" in text and "a all" in text


def test_render_watch_board_shows_collecting_all():
    text = render_watch_board(None, [], collecting_all_for=9, color=False)
    assert "all… (9s)" in text


class _LoopFakes:
    """Process-worker/Live doubles for key-handling loop tests."""

    def __init__(
        self,
        monkeypatch,
        hold_sweep=False,
        hold_u=False,
        hold_regular_polls=0,
        *,
        regular_snap=None,
        sweep_snap=None,
    ):
        self.instances = []
        self.texts = []
        self._regular_snap = regular_snap if regular_snap is not None else _snap()
        self._sweep_snap = sweep_snap if sweep_snap is not None else self._regular_snap
        outer = self

        class FakeProcessWorker:
            def __init__(self, config=None, max_age=None, persist=None):
                self.config = config or {}
                self.max_age = max_age
                self.persist = persist
                self.starts = []
                self.pending = None
                self.polls = 0
                self.stop_calls = 0
                outer.instances.append(self)

            def start(self, config=None, max_age=None):
                if config is not None:
                    self.config = config
                self.starts.append({"config": config, "max_age": max_age})
                held = (hold_sweep and self.persist is False) or (hold_u and max_age == 0.0)
                snap = outer._sweep_snap if self.persist is False else outer._regular_snap
                self.pending = None if held else (snap, [], None)

            def poll(self):
                # hold_regular_polls: the regular worker's first N polls come
                # back empty, simulating a long-running collect that finishes.
                if self.persist is not False and self.polls < hold_regular_polls:
                    self.polls += 1
                    return None
                result = self.pending
                self.pending = None
                return result

            def stop(self):
                self.stop_calls += 1

        class FakeLive:
            def __init__(self, *args, **kwargs):
                pass

            def __enter__(self):
                return self

            def __exit__(self, *_args):
                return False

            def update(self, *args, **_kwargs):
                outer.texts.append(str(args[0]))

        monkeypatch.setattr("aiuse.watch._WatchCollectionProcess", FakeProcessWorker)
        monkeypatch.setattr("rich.live.Live", FakeLive)

    @property
    def regular(self):
        return self.instances[0]

    @property
    def sweep(self):
        return self.instances[1]


class _KeySequence:
    def __init__(self, keys):
        self.keys = iter(keys)

    def read(self):
        return next(self.keys, "q")


def test_u_key_collects_immediately_bypassing_the_disk_snapshot(monkeypatch):
    fakes = _LoopFakes(monkeypatch)
    code = run_watch(
        {"collectors": {}},
        interval=600,
        no_color=True,
        stdout=StringIO(),
        key_reader=_KeySequence([None, "u", "q"]),
        sleep=lambda _s: None,
        require_tty=False,
    )
    assert code == 0
    starts = fakes.regular.starts
    assert len(starts) == 2
    assert starts[0]["max_age"] is None  # scheduled refresh may reuse the disk snapshot
    assert starts[1]["max_age"] == 0.0  # `u` must not show the same cached frame again


def test_a_key_runs_a_screen_only_all_providers_sweep(monkeypatch):
    fakes = _LoopFakes(monkeypatch)
    config = {
        "disabled_services": {"grok": "burst limit"},
        "collectors": {"grok_billing": {"enabled": False}, "codexbar": {"providers": "codex"}},
    }
    code = run_watch(
        config,
        interval=600,
        no_color=True,
        stdout=StringIO(),
        key_reader=_KeySequence([None, "a", None, "q"]),
        sleep=lambda _s: None,
        require_tty=False,
    )
    assert code == 0
    assert fakes.sweep.persist is False
    assert len(fakes.sweep.starts) == 1
    sweep_config = fakes.sweep.starts[0]["config"]
    assert "disabled_services" not in sweep_config
    assert sweep_config["collectors"]["grok_billing"]["enabled"] is True
    assert sweep_config["collectors"]["codexbar"]["providers"] == "all"
    assert any("ALL · hidden+total · screen only" in text for text in fakes.texts)
    # the base config object was not mutated by the sweep
    assert config["disabled_services"] == {"grok": "burst limit"}


def test_a_key_toggles_sweep_shows_hidden_and_total_then_filters(monkeypatch):
    filtered_snap = _cursor_watch_snap(full=False)
    sweep_snap = _cursor_watch_snap(full=True)
    fakes = _LoopFakes(
        monkeypatch,
        regular_snap=filtered_snap,
        sweep_snap=sweep_snap,
    )
    code = run_watch(
        {"collectors": {}, "hidden_pools": {"cursor/auto": "hide"}},
        interval=600,
        no_color=True,
        stdout=StringIO(),
        key_reader=_KeySequence([None, "a", None, "a", "q"]),
        sleep=lambda _s: None,
        require_tty=False,
    )
    assert code == 0
    texts = fakes.texts
    sweep_frames = [t for t in texts if "ALL · hidden+total · screen only" in t]
    assert sweep_frames, "expected at least one all-providers sweep frame"
    sweep_text = sweep_frames[-1]
    assert " total " in f" {sweep_text} "
    assert " auto " in f" {sweep_text} "

    last_sweep_idx = max(i for i, t in enumerate(texts) if t == sweep_frames[-1])
    post_toggle = texts[last_sweep_idx + 1 :]
    assert post_toggle, "expected filtered frames after the second `a`"
    filtered_body = "\n".join(t for t in post_toggle if "ALL · hidden+total" not in t)
    assert " total " not in f" {filtered_body} "
    assert " auto " not in f" {filtered_body} "
    assert "3rd-party" in filtered_body


def test_a_key_is_ignored_while_a_sweep_is_still_running(monkeypatch):
    fakes = _LoopFakes(monkeypatch, hold_sweep=True)
    code = run_watch(
        {"collectors": {}},
        interval=600,
        no_color=True,
        stdout=StringIO(),
        key_reader=_KeySequence(["a", "a", "q"]),
        sleep=lambda _s: None,
        require_tty=False,
    )
    assert code == 0
    assert len(fakes.sweep.starts) == 1, "a second `a` press must not restart an in-flight sweep"
    assert any("all…" in text for text in fakes.texts)


def test_u_within_90s_of_a_is_rolled_into_the_sweep(monkeypatch):
    fakes = _LoopFakes(monkeypatch, hold_sweep=True)
    code = run_watch(
        {"collectors": {}},
        interval=600,
        no_color=True,
        stdout=StringIO(),
        key_reader=_KeySequence(["a", "u", "q"]),
        sleep=lambda _s: None,
        require_tty=False,
    )
    assert code == 0
    # Only the initial scheduled collect ran; the u was covered by the sweep.
    assert [start["max_age"] for start in fakes.regular.starts] == [None]
    assert len(fakes.sweep.starts) == 1
    assert any("rolled into the all-providers run" in text for text in fakes.texts)


def test_u_waits_for_a_long_running_sweep_beyond_90s(monkeypatch):
    fakes = _LoopFakes(monkeypatch, hold_sweep=True)
    clock = [0.0]

    def tick(_seconds):
        clock[0] += 30.0

    code = run_watch(
        {"collectors": {}},
        interval=600,
        no_color=True,
        stdout=StringIO(),
        key_reader=_KeySequence(["a", "u", "u", "u", "q"]),
        sleep=tick,
        now=lambda: clock[0],
        require_tty=False,
    )
    assert code == 0
    assert len(fakes.sweep.starts) == 1
    assert [start["max_age"] for start in fakes.regular.starts] == [None], "u never starts beside the sweep"
    texts = "\n".join(fakes.texts)
    assert "rolled into the all-providers run (30s in)" in texts
    assert "rolled into the all-providers run (60s in)" in texts
    assert "waiting for the all-providers run (90s in)" in texts


def test_u_shortly_after_a_finished_is_covered(monkeypatch):
    fakes = _LoopFakes(monkeypatch)
    code = run_watch(
        {"collectors": {}},
        interval=600,
        no_color=True,
        stdout=StringIO(),
        key_reader=_KeySequence(["a", None, "u", "q"]),
        sleep=lambda _s: None,
        require_tty=False,
    )
    assert code == 0
    assert [start["max_age"] for start in fakes.regular.starts] == [None], "the sweep result already covers the u"
    assert any("covered by the all-providers run" in text for text in fakes.texts)


def test_manual_keys_share_a_two_minute_cooldown(monkeypatch):
    fakes = _LoopFakes(monkeypatch)
    code = run_watch(
        {"collectors": {}},
        interval=600,
        no_color=True,
        stdout=StringIO(),
        key_reader=_KeySequence([None, "u", "a", "q"]),
        sleep=lambda _s: None,
        require_tty=False,
    )
    assert code == 0
    # scheduled collect, then the one allowed u; the a never fires.
    assert [start["max_age"] for start in fakes.regular.starts] == [None, 0.0]
    assert fakes.sweep.starts == []
    assert any("ready in" in text and "2min minimum" in text for text in fakes.texts)


def test_a_queues_behind_a_long_running_u(monkeypatch):
    fakes = _LoopFakes(monkeypatch, hold_u=True)
    clock = [0.0]

    def tick(_seconds):
        clock[0] += 65.0

    # A u that outlasts the 2-minute cooldown (held): an a past its cooldown
    # may not overlap it — it queues until the u update finishes.
    code = run_watch(
        {"collectors": {}},
        interval=600,
        no_color=True,
        stdout=StringIO(),
        key_reader=_KeySequence([None, "u", None, "a", "q"]),
        sleep=tick,
        now=lambda: clock[0],
        require_tty=False,
    )
    assert code == 0
    assert fakes.sweep.starts == [], "a must not start while a u-triggered update is collecting"
    assert any("queued behind the u update" in text for text in fakes.texts)


def test_a_queued_behind_a_scheduled_refresh_fires_when_it_finishes(monkeypatch):
    fakes = _LoopFakes(monkeypatch, hold_regular_polls=2)
    code = run_watch(
        {"collectors": {}},
        interval=600,
        no_color=True,
        stdout=StringIO(),
        key_reader=_KeySequence([None, "a", None, None, None, "q"]),
        sleep=lambda _s: None,
        require_tty=False,
    )
    assert code == 0
    assert any("queued behind the scheduled refresh" in text for text in fakes.texts)
    # One scheduled collect, then the released sweep — never overlapping.
    assert len(fakes.regular.starts) == 1
    assert len(fakes.sweep.starts) == 1
    assert any("ALL · hidden+total · screen only" in text for text in fakes.texts)


def test_u_waits_for_a_queued_sweep(monkeypatch):
    fakes = _LoopFakes(monkeypatch, hold_regular_polls=2)
    code = run_watch(
        {"collectors": {}},
        interval=600,
        no_color=True,
        stdout=StringIO(),
        key_reader=_KeySequence([None, "a", "u", "q"]),
        sleep=lambda _s: None,
        require_tty=False,
    )
    assert code == 0
    assert any("u: waiting for the queued all-providers run" in text for text in fakes.texts)
    # The queued u never forced a regular collect beside the sweep.
    assert [start["max_age"] for start in fakes.regular.starts] == [None]
    assert len(fakes.sweep.starts) == 1


def test_second_u_within_two_minutes_is_throttled(monkeypatch):
    fakes = _LoopFakes(monkeypatch)
    code = run_watch(
        {"collectors": {}},
        interval=600,
        no_color=True,
        stdout=StringIO(),
        key_reader=_KeySequence([None, "u", None, "u", "q"]),
        sleep=lambda _s: None,
        require_tty=False,
    )
    assert code == 0
    assert [start["max_age"] for start in fakes.regular.starts] == [None, 0.0]
    assert any("u: manual refresh ready in" in text for text in fakes.texts)


def test_manual_cooldown_expires_after_two_minutes(monkeypatch):
    fakes = _LoopFakes(monkeypatch)
    clock = [0.0]

    def tick(_seconds):
        clock[0] += 65.0

    code = run_watch(
        {"collectors": {}},
        interval=600,
        no_color=True,
        stdout=StringIO(),
        key_reader=_KeySequence([None, "u", None, "u", "q"]),
        sleep=tick,
        now=lambda: clock[0],
        require_tty=False,
    )
    assert code == 0
    assert [start["max_age"] for start in fakes.regular.starts] == [None, 0.0, 0.0]


def test_cli_watch_all_providers_once(monkeypatch, capsys):
    seen: list[dict] = []
    monkeypatch.setattr("aiuse.watch.run_collectors", lambda config: seen.append(config) or _snap())
    monkeypatch.setattr("aiuse.watch.analyze_use_or_lose", lambda *_a, **_k: [])
    monkeypatch.setattr("aiuse.watch.maybe_local_runtime_alerts", lambda *_a, **_k: [])
    monkeypatch.setattr("aiuse.watch.save_snapshot", lambda *a, **k: pytest.fail("must not record the sweep"))
    monkeypatch.setattr(cli, "check_dependencies", lambda _c: [])
    assert cli.main(["watch", "--all-providers", "--once", "-q", "--no-color"]) == 0
    captured = capsys.readouterr()
    assert "ALL · hidden+total · screen only" in captured.out
    assert "Operator-only" in captured.err
    assert seen and "disabled_services" not in seen[0]


def test_cli_watch_all_providers_rejects_json(monkeypatch):
    monkeypatch.setattr(cli, "check_dependencies", lambda _c: [])
    assert cli.main(["watch", "--all-providers", "--json"]) == 2


def test_cli_watch_all_providers_without_once_needs_a_tty(monkeypatch, capsys):
    monkeypatch.setattr("aiuse.watch.run_collectors", lambda _config: _snap())
    monkeypatch.setattr("aiuse.watch.analyze_use_or_lose", lambda *_a, **_k: [])
    monkeypatch.setattr("aiuse.watch.maybe_local_runtime_alerts", lambda *_a, **_k: [])
    monkeypatch.setattr(cli, "check_dependencies", lambda _c: [])
    assert cli.main(["watch", "--all-providers", "-q", "--no-color"]) == 2
    captured = capsys.readouterr()
    assert "interactive terminal" in captured.err
    assert "Operator-only" in captured.err


def test_watch_reexecs_when_install_is_upgraded(monkeypatch, tmp_path):
    import sys

    assert "aiuse.serve" in sys.modules
    assert "aiuse.ledger" in sys.modules

    fakes = _LoopFakes(monkeypatch)
    target_bin = tmp_path / "aiuse"
    monkeypatch.setattr("aiuse.watch.reexec_target", lambda _f: target_bin)
    monkeypatch.setattr("aiuse.watch.sys.argv", ["/old/bin/aiuse", "watch", "-i", "60"])
    exec_calls: list[tuple[str, list[str]]] = []
    monkeypatch.setattr("aiuse.watch.os.execv", lambda path, argv: exec_calls.append((path, argv)))

    code = run_watch(
        {"collectors": {}},
        interval=600,
        no_color=True,
        stdout=StringIO(),
        key_reader=_KeySequence([None, "q"]),
        sleep=lambda _s: None,
        require_tty=False,
    )
    assert code == 0
    assert len(fakes.regular.starts) == 1
    assert exec_calls == [(str(target_bin), [str(target_bin), "watch", "-i", "60"])]


def test_progress_snapshot_deduplicates_sources_merges_grok_and_applies_hidden_pools():
    """Mid-collection progress frames must not duplicate multi-collector rows or flash hidden pools (aiuse-3rp)."""
    from aiuse.collectors.runner import _progress_snapshot
    from aiuse.models import UsageCredits

    now = utcnow()
    reset = now + timedelta(days=5)
    raw = Snapshot(
        collected_at=now,
        accounts=[
            AccountUsage(
                source="cswap",
                provider="claude",
                account="user@example.com",
                billing_kind=BillingKind.SUBSCRIPTION_WINDOW,
                windows=[QuotaWindow(label="Claude Code weekly", used_percent=70.0, resets_at=reset)],
            ),
            AccountUsage(
                source="codexbar",
                provider="claude",
                account="user@example.com",
                billing_kind=BillingKind.SUBSCRIPTION_WINDOW,
                windows=[QuotaWindow(label="Claude Code weekly", used_percent=69.0, resets_at=reset)],
            ),
            AccountUsage(
                source="codexbar",
                provider="grok",
                account="user@example.com",
                billing_kind=BillingKind.SUBSCRIPTION_WINDOW,
                windows=[QuotaWindow(label="Grok weekly", used_percent=2.0, resets_at=reset)],
            ),
            AccountUsage(
                source="paseo",
                provider="grok",
                account="user@example.com",
                billing_kind=BillingKind.SUBSCRIPTION_WINDOW,
                windows=[QuotaWindow(label="Grok weekly", used_percent=2.0, resets_at=reset)],
            ),
            AccountUsage(
                source="grok_billing",
                provider="grok",
                account="user@example.com",
                billing_kind=BillingKind.SUBSCRIPTION_WINDOW,
                usage_credits=UsageCredits(remaining=5.0),
            ),
            AccountUsage(
                source="codexbar",
                provider="cursor",
                account=None,
                billing_kind=BillingKind.SUBSCRIPTION_WINDOW,
                windows=[
                    QuotaWindow(label="auto", window_id="secondary", used_percent=40.0, resets_at=reset),
                    QuotaWindow(label="grok-bot", window_id="cursor-grok-bot", used_percent=18.0, resets_at=reset),
                ],
            ),
        ],
    )
    config = {
        "collectors": {"cswap": True, "codexbar": True, "paseo": True},
        "hidden_pools": {"cursor/grok-bot": "shown on dedicated Grok Bot row"},
    }
    progress = _progress_snapshot(raw, config)

    # Raw accumulating snapshot is untouched.
    assert len(raw.accounts) == 6
    assert len(raw.accounts[-1].windows) == 2

    # Progress snapshot deduplicates claude & grok, folds grok_billing credits, and drops cursor/grok-bot.
    claude_rows = [a for a in progress.accounts if a.provider == "claude"]
    assert len(claude_rows) == 1
    assert claude_rows[0].source == "cswap"

    grok_rows = [a for a in progress.accounts if a.provider == "grok"]
    assert len(grok_rows) == 1
    assert grok_rows[0].usage_credits is not None
    assert grok_rows[0].usage_credits.remaining == pytest.approx(5.0)

    cursor_rows = [a for a in progress.accounts if a.provider == "cursor"]
    assert len(cursor_rows) == 1
    assert [w.label for w in cursor_rows[0].windows] == ["auto"]
    assert "cursor/grok_bot" in progress.hidden_pools


def test_collect_watch_frame_applies_overlays_to_progress_frames(monkeypatch):
    """Progress frames emitted by collect_watch_frame apply overlays without persisting rate-gate evidence."""
    seen: list[Snapshot] = []
    override_calls: list[Snapshot] = []
    gate_calls: list[tuple[Snapshot, bool]] = []

    def fake_run_collectors(cfg, on_progress=None):
        partial = _snap()
        if on_progress is not None:
            on_progress(partial, ["google_developer"])
        return _snap()

    monkeypatch.setattr("aiuse.watch.run_collectors", fake_run_collectors)
    monkeypatch.setattr("aiuse.watch.analyze_use_or_lose", lambda *_a, **_k: [])
    monkeypatch.setattr("aiuse.watch.maybe_local_runtime_alerts", lambda *_a, **_k: [])
    monkeypatch.setattr(
        "aiuse.watch.apply_credit_overrides_to_snapshot",
        lambda snap, _cfg: (override_calls.append(snap), False)[1],
    )
    monkeypatch.setattr(
        "aiuse.watch.apply_shared_rate_gate_to_snapshot",
        lambda snap, *, record=True: (gate_calls.append((snap, record)), False)[1],
    )

    final_snap, _ = collect_watch_frame(
        {"collectors": {}},
        persist=False,
        on_progress=lambda snap, _pending: seen.append(snap),
    )
    assert len(seen) == 1
    assert seen[0] in override_calls
    assert (seen[0], False) in gate_calls
    assert (final_snap, True) in gate_calls


def test_apply_shared_rate_gate_to_snapshot_record_false_does_not_persist(monkeypatch):
    """Read-only progress gate application must never latch evidence into the durable store."""
    from aiuse.analysis.selfdescribe import apply_shared_rate_gate_to_snapshot

    now = utcnow()
    reset = now + timedelta(days=3)
    recorded: list[tuple] = []
    monkeypatch.setattr("aiuse.omp_rate_events.omp_has_active_api_key", lambda **_k: False)
    monkeypatch.setattr("aiuse.rate_gates.active_gate", lambda *_a, **_k: None)
    monkeypatch.setattr("aiuse.rate_gates.record_evidence", lambda *a, **k: recorded.append((a, k)))

    snap = Snapshot(
        collected_at=now,
        accounts=[
            AccountUsage(
                source="codexbar",
                provider="claude",
                account="u@example.com",
                billing_kind=BillingKind.SUBSCRIPTION_WINDOW,
                windows=[
                    QuotaWindow(
                        label="Claude Code weekly",
                        used_percent=100.0,
                        remaining_percent=0.0,
                        window_minutes=10080,
                        resets_at=reset,
                    )
                ],
            ),
            AccountUsage(
                source="omp",
                provider="omp",
                account="u@example.com",
                billing_kind=BillingKind.PREPAID_BALANCE,
                balance_usd=50.0,
            ),
        ],
    )
    applied = apply_shared_rate_gate_to_snapshot(snap, now=now, record=False)
    assert applied is True
    assert recorded == []
    assert snap.accounts[1].rate_gated_by is not None
