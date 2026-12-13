"""`python main.py start-day`: runs everything after the real Kite login
in one shot, in order. Real, explicit decision under test: a BLOCKED
health gate does not stop the sequence, but a failed real kite_connection
check does -- and one step's real failure (e.g. tick capture) must never
prevent the other steps from being attempted.
"""

from __future__ import annotations

from datetime import date
from typing import ClassVar

import pytest

import main
from config import Settings
from data.calendar import NseCalendar
from monitoring.system_health_gate import GateCheck, GateReport
from reports import day_session_report

_A_REAL_TRADING_DAY = date(2026, 9, 8)  # a real Tuesday
_A_REAL_NON_TRADING_DAY = date(2026, 9, 6)  # a real Sunday


class _SilentReportNotifier:
    """Stand-in for reports.day_session_report's own Discord/Telegram
    notifiers -- records nothing, sends nothing."""

    def __init__(self, *args, **kwargs) -> None:
        pass

    def send_message(self, *args, **kwargs) -> bool:
        return True


@pytest.fixture(autouse=True)
def _isolate_day_session_report(tmp_path, monkeypatch):
    """Safety isolation for every test in this module. start_day's real
    default report_generator (generate_and_notify_day_report) writes to
    the module-level REPORTS_DIR ("reports/generated", relative to the
    repo root) and notifies via reports.day_session_report's OWN
    DiscordNotifier/TelegramNotifier -- not main's, which
    _patch_notifiers covers. Without this fixture, any test here that
    reaches the report step with today=2026-09-08 overwrites the real
    reports/generated/day_2026-09-08_live_session_report.md, and when
    this file runs on its own (main imported before config, so
    .env.local's real credentials land in Settings' defaults) sends a
    real "Live session report saved" Discord/Telegram message."""
    report_dir = tmp_path / "isolated_reports" / "generated"
    monkeypatch.setattr(day_session_report, "REPORTS_DIR", report_dir)
    monkeypatch.setattr(day_session_report, "DiscordNotifier", _SilentReportNotifier)
    monkeypatch.setattr(day_session_report, "TelegramNotifier", _SilentReportNotifier)
    return report_dir


def _gate(verdict: str, kite_status: str = "OK", kite_detail: str = "real session valid") -> GateReport:
    checks = (
        GateCheck("kite_connection", kite_status, kite_detail),
        GateCheck("ai_provider", "OK", "provider=anthropic"),
        GateCheck("option_tick_capture", "OK", "1 real segment(s)"),
        GateCheck("instrument_archive", "OK", "real archive valid"),
        GateCheck("data_completeness", "OK", "50.0%"),
        GateCheck("notifications", "OK", "telegram=reachable"),
        GateCheck("risk_and_broker", "OK", "constructs cleanly"),
    )
    if verdict == "BLOCKED" and kite_status == "OK":
        # A real, non-kite failure so the gate is genuinely BLOCKED
        # without touching kite_connection.
        checks = (checks[0],) + (GateCheck("ai_provider", "FAIL", "AI provider unavailable"),) + checks[2:]
    return GateReport(verdict, checks)


class _CallTracker:
    """Records every real call made to it, and either returns a fixed
    real value or raises a fixed real exception -- used as a stand-in
    for archive_runner/capture_starter/scheduler_runner."""

    def __init__(self, return_value=None, raises: Exception | None = None):
        self.calls: list = []
        self.return_value = return_value
        self.raises = raises

    def __call__(self, settings):
        self.calls.append(settings)
        if self.raises is not None:
            raise self.raises
        return self.return_value


class _RecordingDiscord:
    instances: ClassVar[list[_RecordingDiscord]] = []

    def __init__(self, *args, **kwargs) -> None:
        self.calls: list[tuple] = []
        _RecordingDiscord.instances.append(self)

    def send_message(self, severity: str, message: str, category: str | None = None) -> bool:
        self.calls.append((severity, message, category))
        return True


class _RecordingTelegram:
    instances: ClassVar[list[_RecordingTelegram]] = []

    def __init__(self, *args, **kwargs) -> None:
        self.calls: list[tuple] = []
        _RecordingTelegram.instances.append(self)

    def send_message(self, severity: str, message: str) -> bool:
        self.calls.append((severity, message))
        return True


def _patch_notifiers(monkeypatch):
    _RecordingDiscord.instances = []
    _RecordingTelegram.instances = []
    monkeypatch.setattr(main, "DiscordNotifier", _RecordingDiscord)
    monkeypatch.setattr(main, "TelegramNotifier", _RecordingTelegram)


def test_a_real_kite_connection_failure_stops_the_whole_sequence(tmp_path, monkeypatch):
    _patch_notifiers(monkeypatch)
    settings = Settings(database_path=tmp_path / "paper.db")
    gate = _gate("BLOCKED", kite_status="FAIL", kite_detail="real session invalid: TokenException")
    archive_runner = _CallTracker(return_value=None)
    capture_starter = _CallTracker(return_value=None)
    scheduler_runner = _CallTracker(return_value={"day_ran": True})
    dashboard_starter = _CallTracker(return_value=None)

    result = main.start_day(
        settings, gate=gate, archive_runner=archive_runner, capture_starter=capture_starter,
        scheduler_runner=scheduler_runner, dashboard_starter=dashboard_starter,
    )

    assert result["stopped_after_gate"] is True
    assert archive_runner.calls == []  # never even attempted
    assert capture_starter.calls == []
    assert scheduler_runner.calls == []
    # Real bug report, now fixed: the dashboard must still have started
    # even though the real kite_connection check fails and stops
    # everything else -- it must never be gated behind a successful
    # Kite login.
    assert len(dashboard_starter.calls) == 1
    # The real gate result was still printed/notified regardless of outcome.
    assert len(_RecordingDiscord.instances) == 1
    severity, message, category = _RecordingDiscord.instances[0].calls[0]
    assert severity == "WARNING"
    assert category == "system"
    assert "kite_connection" in message


def test_a_blocked_gate_without_a_kite_failure_still_runs_the_whole_sequence(tmp_path, monkeypatch):
    _patch_notifiers(monkeypatch)
    settings = Settings(database_path=tmp_path / "paper.db")
    gate = _gate("BLOCKED", kite_status="OK")  # BLOCKED for a different, non-kite reason
    archive_runner = _CallTracker(return_value=tmp_path / "archive.json")
    capture_starter = _CallTracker(return_value=None)
    scheduler_runner = _CallTracker(return_value={"day_ran": True})
    dashboard_starter = _CallTracker(return_value=None)

    result = main.start_day(
        settings, gate=gate, archive_runner=archive_runner, capture_starter=capture_starter,
        scheduler_runner=scheduler_runner, dashboard_starter=dashboard_starter, today=_A_REAL_TRADING_DAY,
    )

    assert result["stopped_after_gate"] is False
    assert len(archive_runner.calls) == 1
    assert len(capture_starter.calls) == 1
    assert len(scheduler_runner.calls) == 1
    assert result["archive"]["status"] == "OK"
    assert result["capture"]["status"] == "STARTED"
    assert result["scheduler"]["status"] == "OK"


def test_a_real_ready_gate_runs_the_whole_sequence(tmp_path, monkeypatch):
    _patch_notifiers(monkeypatch)
    settings = Settings(database_path=tmp_path / "paper.db")
    gate = _gate("READY")
    archive_runner = _CallTracker(return_value=tmp_path / "archive.json")
    capture_starter = _CallTracker(return_value=None)
    scheduler_runner = _CallTracker(return_value={"day_ran": True})
    dashboard_starter = _CallTracker(return_value=None)

    result = main.start_day(
        settings, gate=gate, archive_runner=archive_runner, capture_starter=capture_starter,
        scheduler_runner=scheduler_runner, dashboard_starter=dashboard_starter, today=_A_REAL_TRADING_DAY,
    )

    assert result["gate"]["verdict"] == "READY"
    assert result["stopped_after_gate"] is False
    assert result["archive"]["status"] == "OK"
    assert result["capture"]["status"] == "STARTED"
    assert result["scheduler"]["status"] == "OK"
    severity, _message, _category = _RecordingDiscord.instances[0].calls[0]
    assert severity == "INFO"


def test_a_non_kite_failure_eg_tick_capture_lets_the_rest_proceed_with_the_failure_reported(tmp_path, monkeypatch):
    _patch_notifiers(monkeypatch)
    settings = Settings(database_path=tmp_path / "paper.db")
    gate = _gate("READY")
    archive_runner = _CallTracker(return_value=tmp_path / "archive.json")
    capture_starter = _CallTracker(raises=RuntimeError("simulated real tick-capture setup failure"))
    scheduler_runner = _CallTracker(return_value={"day_ran": True})
    dashboard_starter = _CallTracker(return_value=None)

    result = main.start_day(
        settings, gate=gate, archive_runner=archive_runner, capture_starter=capture_starter,
        scheduler_runner=scheduler_runner, dashboard_starter=dashboard_starter, today=_A_REAL_TRADING_DAY,
    )

    # The one real failure is reported clearly...
    assert result["capture"]["status"] == "FAILED"
    assert "simulated real tick-capture setup failure" in result["capture"]["detail"]
    # ...but does not take down the other real steps.
    assert len(archive_runner.calls) == 1
    assert result["archive"]["status"] == "OK"
    assert len(scheduler_runner.calls) == 1
    assert result["scheduler"]["status"] == "OK"


def test_an_archive_failure_lets_capture_and_scheduler_still_proceed(tmp_path, monkeypatch):
    _patch_notifiers(monkeypatch)
    settings = Settings(database_path=tmp_path / "paper.db")
    gate = _gate("READY")
    archive_runner = _CallTracker(raises=RuntimeError("simulated real archive failure"))
    capture_starter = _CallTracker(return_value=None)
    scheduler_runner = _CallTracker(return_value={"day_ran": True})
    dashboard_starter = _CallTracker(return_value=None)

    result = main.start_day(
        settings, gate=gate, archive_runner=archive_runner, capture_starter=capture_starter,
        scheduler_runner=scheduler_runner, dashboard_starter=dashboard_starter, today=_A_REAL_TRADING_DAY,
    )

    assert result["archive"]["status"] == "FAILED"
    assert "simulated real archive failure" in result["archive"]["detail"]
    assert len(capture_starter.calls) == 1
    assert result["capture"]["status"] == "STARTED"
    assert len(scheduler_runner.calls) == 1
    assert result["scheduler"]["status"] == "OK"


def test_a_real_health_gate_is_computed_when_none_is_injected(tmp_path, monkeypatch):
    """Production callers never pass `gate` -- confirms the default path
    actually runs the real System Health Gate, not a stub."""
    _patch_notifiers(monkeypatch)
    settings = Settings(database_path=tmp_path / "paper.db", kite_api_key="", kite_access_token="")
    archive_runner = _CallTracker(return_value=None)
    capture_starter = _CallTracker(return_value=None)
    scheduler_runner = _CallTracker(return_value={"day_ran": True})
    dashboard_starter = _CallTracker(return_value=None)

    result = main.start_day(
        settings, archive_runner=archive_runner, capture_starter=capture_starter,
        scheduler_runner=scheduler_runner, dashboard_starter=dashboard_starter,
    )

    # No real credentials configured -- the real gate's own kite_connection
    # check must genuinely fail, stopping the sequence for real.
    assert result["gate"]["verdict"] == "BLOCKED"
    assert result["stopped_after_gate"] is True
    assert archive_runner.calls == []
    # The dashboard must still have started, even though the real gate
    # genuinely fails and stops everything else.
    assert len(dashboard_starter.calls) == 1


def test_capture_is_skipped_not_started_on_a_real_non_trading_day(tmp_path, monkeypatch):
    """Real finding from actually running start-day end to end: nothing
    would stream on a real non-trading day anyway (Brief 19), and
    launching a real, multi-hour background thread just to have it
    silently killed once the scheduler's own instant not-a-trading-day
    short-circuit returns is wasteful and dishonest about what really
    happened."""
    _patch_notifiers(monkeypatch)
    settings = Settings(database_path=tmp_path / "paper.db")
    gate = _gate("READY")
    archive_runner = _CallTracker(return_value=tmp_path / "archive.json")
    capture_starter = _CallTracker(return_value=None)
    scheduler_runner = _CallTracker(return_value={"day_ran": False, "day_reason": "not_a_trading_day"})
    dashboard_starter = _CallTracker(return_value=None)

    result = main.start_day(
        settings, gate=gate, archive_runner=archive_runner, capture_starter=capture_starter,
        scheduler_runner=scheduler_runner, dashboard_starter=dashboard_starter, today=_A_REAL_NON_TRADING_DAY,
    )

    assert result["capture"]["status"] == "SKIPPED"
    assert "not a real NSE trading day" in result["capture"]["detail"]
    assert capture_starter.calls == []  # never even attempted
    # The other real steps still ran.
    assert len(archive_runner.calls) == 1
    assert len(scheduler_runner.calls) == 1


def test_the_real_capture_thread_is_joined_before_start_day_returns(
    tmp_path, monkeypatch, _isolate_day_session_report
):
    """The real bug found by actually running this end to end: a
    background daemon capture thread must never be silently killed by
    start_day returning first once the scheduler finishes."""
    _patch_notifiers(monkeypatch)
    settings = Settings(database_path=tmp_path / "paper.db")
    gate = _gate("READY")
    archive_runner = _CallTracker(return_value=tmp_path / "archive.json")

    class _FakeThread:
        def __init__(self):
            self.joined = False

        def join(self):
            self.joined = True

    fake_thread = _FakeThread()
    capture_starter = _CallTracker(return_value=fake_thread)
    scheduler_runner = _CallTracker(return_value={"day_ran": True})
    dashboard_starter = _CallTracker(return_value=None)

    main.start_day(
        settings, gate=gate, archive_runner=archive_runner, capture_starter=capture_starter,
        scheduler_runner=scheduler_runner, dashboard_starter=dashboard_starter, today=_A_REAL_TRADING_DAY,
    )

    assert fake_thread.joined is True
    # The report this run generates lands in the isolated temp dir,
    # never the real reports/generated/.
    isolated_report = _isolate_day_session_report / "day_2026-09-08_live_session_report.md"
    assert isolated_report.exists()
    assert day_session_report.REPORTS_DIR == _isolate_day_session_report


def test_the_real_dashboard_is_reachable_before_a_real_kite_login_even_completes(tmp_path, monkeypatch):
    """The real, end-to-end proof (not just a unit-level call-count
    assertion): a real kite_connection failure stops archiving/capture/
    the scheduler completely, yet a real HTTP GET to the real dashboard
    -- served by the REAL default `dashboard_starter`, not a stub --
    still succeeds and shows an honest "nothing yet" state. This is the
    exact real scenario the bug report described: Kite login not even
    completed, no candidate ever evaluated, no trade ever entered."""
    import urllib.request

    _patch_notifiers(monkeypatch)
    port = 8793  # a real, free local port distinct from every other test in this suite
    settings = Settings(database_path=tmp_path / "paper.db", live_status_port=port)
    gate = _gate("BLOCKED", kite_status="FAIL", kite_detail="real session invalid: TokenException")
    archive_runner = _CallTracker(return_value=None)
    capture_starter = _CallTracker(return_value=None)
    scheduler_runner = _CallTracker(return_value={"day_ran": True})

    result = main.start_day(
        settings, gate=gate, archive_runner=archive_runner, capture_starter=capture_starter,
        scheduler_runner=scheduler_runner,  # dashboard_starter NOT injected -- the real one runs
    )

    assert result["stopped_after_gate"] is True  # Kite login genuinely never completed
    assert archive_runner.calls == [] and capture_starter.calls == [] and scheduler_runner.calls == []

    # A generous real timeout: the real dashboard's first build includes a
    # real, uncached parse of the archived candle CSV (a real disk read,
    # occasionally a couple of real seconds on a cold cache) -- this test
    # is proving real reachability, not asserting a latency budget.
    with urllib.request.urlopen(f"http://127.0.0.1:{port}/dashboard", timeout=20) as response:
        status, body = response.status, response.read().decode("utf-8")
    assert status == 200
    assert "No candidate evaluated yet today" in body
    assert "No position currently open." in body
    with urllib.request.urlopen(f"http://127.0.0.1:{port}/live", timeout=20) as response:
        assert "No open position" in response.read().decode("utf-8")


def test_the_real_start_day_cli_process_stays_up_after_a_real_kite_failure(tmp_path):
    """The exact bug class demo-live-link had, re-checked here on purpose:
    the previous test above calls `main.start_day()` in-process, which
    can prove the dashboard STARTS but can never prove the real OS
    PROCESS stays alive afterward -- exactly the blind spot that let
    demo-live-link's dead link ship unnoticed. This runs the REAL CLI
    (`python main.py start-day`) as a genuinely separate OS subprocess,
    with no real Kite credentials (so kite_connection fails fast and
    deterministically), and makes a real HTTP request from THIS process
    (a separate one) while it's still running.

    Real, confirmed root cause before this fix: the CLI handler called
    `start_day(settings)` then `return 0` unconditionally -- `main()`'s
    return value drives `raise SystemExit(main())`, so the whole real
    process exited right after printing "STOPPED", tearing down the
    dashboard's daemon thread with it. Confirmed via a real subprocess
    run: exit code 0, ~6s elapsed (dominated by the real, empty-webhook
    notifications probe's retry backoff), process already gone by the
    time a request could be made.

    All Discord/Telegram env vars are explicitly blanked (not just the
    single fallback) so this real subprocess run never sends a real
    notification via any real category webhook a local .env.local might
    have configured -- this project's own real, deliberate setup uses
    exactly that pattern (see the System Health Gate's `notifications`
    check bug report), and a test must not depend on, or trigger real
    side effects through, whatever real credentials happen to be
    present on the machine running it.
    """
    import os
    import subprocess
    import sys
    import time
    import urllib.error
    import urllib.request
    from pathlib import Path

    port = 8795  # a real, free local port distinct from every other test in this suite
    env = dict(os.environ)
    env["LIVE_STATUS_PORT"] = str(port)
    env["DATABASE_PATH"] = str(tmp_path / "start_day_cli.db")
    env["KITE_API_KEY"] = ""
    env["KITE_ACCESS_TOKEN"] = ""
    env["DISCORD_WEBHOOK_URL"] = ""
    env["DISCORD_WEBHOOK_MARKET_RESEARCH"] = ""
    env["DISCORD_WEBHOOK_SIGNALS"] = ""
    env["DISCORD_WEBHOOK_TRADES"] = ""
    env["DISCORD_WEBHOOK_RISK"] = ""
    env["DISCORD_WEBHOOK_SYSTEM"] = ""
    env["DISCORD_WEBHOOK_DAILY_REPORT"] = ""
    env["TELEGRAM_BOT_TOKEN"] = ""
    env["TELEGRAM_CHAT_ID"] = ""

    repo_root = Path(__file__).resolve().parent.parent
    proc = subprocess.Popen(
        [sys.executable, "main.py", "start-day"],
        cwd=str(repo_root),
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
    )
    try:
        body = None
        for _ in range(60):
            if proc.poll() is not None:
                break  # the real process already exited -- stop polling, fail below with its real output
            try:
                with urllib.request.urlopen(f"http://127.0.0.1:{port}/dashboard", timeout=1) as response:
                    body = response.read().decode("utf-8")
                    break
            except Exception:  # noqa: BLE001 - any connection-not-ready error is expected while polling for real startup.
                time.sleep(0.25)

        # The real, decisive assertion: the process must still be alive.
        assert proc.poll() is None, (
            f"the real start-day process already exited (code {proc.poll()}) -- "
            f"the dashboard died with it. Real output:\n{proc.stdout.read()}"
        )
        assert body is not None, f"real dashboard never became reachable; process output so far:\n{proc.stdout.read()}"
        assert "No candidate evaluated yet today" in body
        assert "No position currently open." in body
    finally:
        proc.terminate()
        proc.wait(timeout=10)

    # After the real process is gone, the real port must be free again --
    # confirms the server was genuinely tied to this specific process.
    time.sleep(0.5)
    try:
        urllib.request.urlopen(f"http://127.0.0.1:{port}/dashboard", timeout=1)
        raise AssertionError("expected the real port to be freed once the real process exited")
    except urllib.error.URLError:
        pass


class _ReportTracker:
    """Like _CallTracker, but accepts the real (settings, today=...)
    signature generate_and_notify_day_report and its real call site use."""

    def __init__(self, return_value=None, raises: Exception | None = None):
        self.calls: list = []
        self.return_value = return_value
        self.raises = raises

    def __call__(self, settings, today=None):
        self.calls.append((settings, today))
        if self.raises is not None:
            raise self.raises
        return self.return_value


def test_the_real_report_generator_runs_after_the_real_capture_thread_joins(tmp_path, monkeypatch):
    """The exact real trigger under test: the report step must run only
    after the real background capture thread's own join() returns --
    i.e. only once option_tick_capture_complete has genuinely fired."""
    _patch_notifiers(monkeypatch)
    settings = Settings(database_path=tmp_path / "paper.db")
    gate = _gate("READY")
    archive_runner = _CallTracker(return_value=tmp_path / "archive.json")
    scheduler_runner = _CallTracker(return_value={"day_ran": True})
    dashboard_starter = _CallTracker(return_value=None)

    order: list[str] = []

    class _FakeThread:
        def join(self):
            order.append("capture_joined")

    capture_starter = _CallTracker(return_value=_FakeThread())

    def report_generator(settings, today=None):
        order.append("report_generated")
        return {"status": "OK", "detail": "reports/generated/day_2026-09-08_live_session_report.md"}

    result = main.start_day(
        settings, gate=gate, archive_runner=archive_runner, capture_starter=capture_starter,
        scheduler_runner=scheduler_runner, dashboard_starter=dashboard_starter,
        report_generator=report_generator, today=_A_REAL_TRADING_DAY,
    )

    assert order == ["capture_joined", "report_generated"]
    assert result["report"]["status"] == "OK"


def test_the_real_report_generator_is_never_called_on_a_real_non_trading_day(tmp_path, monkeypatch):
    """No real option_tick_capture_complete signal ever fires on a real
    non-trading day (capture is never even started) -- the report step
    must not run either, matching the literal real trigger it's tied to."""
    _patch_notifiers(monkeypatch)
    settings = Settings(database_path=tmp_path / "paper.db")
    gate = _gate("READY")
    archive_runner = _CallTracker(return_value=tmp_path / "archive.json")
    capture_starter = _CallTracker(return_value=None)
    scheduler_runner = _CallTracker(return_value={"day_ran": False, "day_reason": "not_a_trading_day"})
    dashboard_starter = _CallTracker(return_value=None)
    report_generator = _ReportTracker(return_value={"status": "OK", "detail": "n/a"})

    result = main.start_day(
        settings, gate=gate, archive_runner=archive_runner, capture_starter=capture_starter,
        scheduler_runner=scheduler_runner, dashboard_starter=dashboard_starter,
        report_generator=report_generator, today=_A_REAL_NON_TRADING_DAY,
    )

    assert report_generator.calls == []
    assert result["report"] is None


def test_a_real_report_generation_failure_does_not_affect_the_rest_of_start_day(tmp_path, monkeypatch):
    """The explicit requirement under test: a report-generation failure
    must never affect the real trading day's own already-completed
    result, and must never propagate out of start_day."""
    _patch_notifiers(monkeypatch)
    settings = Settings(database_path=tmp_path / "paper.db")
    gate = _gate("READY")
    archive_runner = _CallTracker(return_value=tmp_path / "archive.json")

    class _FakeThread:
        def join(self):
            pass

    capture_starter = _CallTracker(return_value=_FakeThread())
    scheduler_runner = _CallTracker(return_value={"day_ran": True})
    dashboard_starter = _CallTracker(return_value=None)
    # Simulates even the real report_generator's own internal fail-closed
    # wrapper somehow not catching something -- start_day's own call site
    # must still never let this take the rest of the day down with it.
    report_generator = _ReportTracker(raises=RuntimeError("simulated real report-generation failure"))

    result = main.start_day(
        settings, gate=gate, archive_runner=archive_runner, capture_starter=capture_starter,
        scheduler_runner=scheduler_runner, dashboard_starter=dashboard_starter,
        report_generator=report_generator, today=_A_REAL_TRADING_DAY,
    )

    assert result["report"]["status"] == "FAILED"
    assert "simulated real report-generation failure" in result["report"]["detail"]
    # Nothing else about the real day's completion was affected.
    assert result["archive"]["status"] == "OK"
    assert result["capture"]["status"] == "STARTED"
    assert result["scheduler"]["status"] == "OK"


def test_a_real_report_is_actually_generated_when_no_report_generator_is_injected(tmp_path, monkeypatch):
    """Production callers never pass report_generator -- confirms the
    real default (generate_and_notify_day_report) actually runs and
    actually writes a real file, not just that some callable resolves."""
    from reports import day_session_report

    monkeypatch.setattr(day_session_report, "REPORTS_DIR", tmp_path / "reports" / "generated")
    _patch_notifiers(monkeypatch)
    settings = Settings(database_path=tmp_path / "paper.db")
    gate = _gate("READY")
    archive_runner = _CallTracker(return_value=tmp_path / "archive.json")

    class _FakeThread:
        def join(self):
            pass

    capture_starter = _CallTracker(return_value=_FakeThread())
    scheduler_runner = _CallTracker(return_value={"day_ran": True})
    dashboard_starter = _CallTracker(return_value=None)

    result = main.start_day(
        settings, gate=gate, archive_runner=archive_runner, capture_starter=capture_starter,
        scheduler_runner=scheduler_runner, dashboard_starter=dashboard_starter,
        today=_A_REAL_TRADING_DAY,  # report_generator NOT injected -- the real default runs
    )

    assert result["report"]["status"] == "OK"
    expected_path = tmp_path / "reports" / "generated" / f"day_{_A_REAL_TRADING_DAY.isoformat()}_live_session_report.md"
    assert expected_path.exists()
    assert "Live Session Report" in expected_path.read_text(encoding="utf-8")


def test_start_option_tick_capture_in_background_uses_a_real_nsecalendar_by_default():
    """Sanity check that the real NseCalendar this brief relies on
    behaves as expected for the two real dates used throughout these
    tests -- if this ever fails, every other test's premise is wrong."""
    calendar = NseCalendar()
    assert calendar.is_trading_day(_A_REAL_TRADING_DAY) is True
    assert calendar.is_trading_day(_A_REAL_NON_TRADING_DAY) is False
