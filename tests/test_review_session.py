"""Session worker, datalog, files. No adapter is opened."""

from __future__ import annotations

import csv
import os
import sys
import threading
import time
from pathlib import Path

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from _fakes import FakeModule, FakeVehicle  # noqa: E402

from scantool_public.features import datalog as dlog  # noqa: E402


@pytest.fixture(scope="module")
def app():
    from PySide6.QtWidgets import QApplication

    return QApplication.instance() or QApplication(sys.argv[:1])


@pytest.fixture
def session(app, tmp_path, monkeypatch):
    import scantool_public.session as sess

    monkeypatch.setattr(sess, "LOGS_DIR", tmp_path / "logs")
    monkeypatch.setattr(sess, "ensure_user_dirs", lambda: (tmp_path / "logs").mkdir(exist_ok=True))
    monkeypatch.setattr(dlog, "ensure_user_dirs", lambda: None)
    s = sess.Session()
    yield s
    s._current_op = ""
    s.shutdown()


def _pump() -> None:
    from PySide6.QtWidgets import QApplication

    QApplication.processEvents()


def _wait(pred, seconds: float) -> bool:
    """Signals from the worker thread arrive through the Qt event loop."""
    end = time.time() + seconds
    while time.time() < end:
        _pump()
        if pred():
            return True
        time.sleep(0.01)
    _pump()
    return bool(pred())


def _engine() -> FakeVehicle:
    replies = {bytes([0x01, pid]): bytes([0x41, pid, 0x0C, 0x80]) for pid in (0x0C, 0x10, 0x1F, 0x21, 0x31)}
    return FakeVehicle([FakeModule(0x7E0, replies)])


# ---- CSV ---------------------------------------------------------------
def test_csv_keeps_large_values_exact(tmp_path, monkeypatch):
    """Before: 23456 km was written as 2.346e+04."""
    monkeypatch.setattr(dlog, "ensure_user_dirs", lambda: None)
    path = tmp_path / "log.csv"
    log = dlog.CsvLog(path, ["31", "0C", "42"])
    log.write_row({"31": 23456.0, "0C": 812.25, "42": 13.2})
    log.close()
    rows = list(csv.reader(path.open(encoding="utf-8")))
    assert rows[1][1] == "23456"
    assert float(rows[1][2]) == pytest.approx(812.25, abs=0.5)
    assert rows[1][3] == "13.2"


def test_csv_does_not_replace_an_existing_log(tmp_path, monkeypatch):
    """Before: a second log started in the same second emptied the first."""
    monkeypatch.setattr(dlog, "ensure_user_dirs", lambda: None)
    path = tmp_path / "datalog_20260101-000000.csv"
    first = dlog.CsvLog(path, ["0C"])
    first.write_row({"0C": 800.0})
    first.close()
    second = dlog.CsvLog(path, ["0C"])
    second.close()
    assert second.path != path
    assert len(path.read_text(encoding="utf-8").splitlines()) == 2


# ---- datalog -----------------------------------------------------------
def test_log_does_not_claim_to_run_without_an_adapter(session):
    """Before: with no adapter the status said 'Logging…' and a header-only
    CSV was left behind. No sample was ever taken."""
    stopped: list[str] = []
    session.datalog_stopped.connect(stopped.append)
    path = Path(session_logs(session)) / "x.csv"
    session.start_datalog(["0C"], 5.0, path)
    assert _wait(lambda: bool(stopped), 2.0)
    assert stopped == [""]
    assert session._logging is False
    assert not path.exists()


def session_logs(_session) -> str:
    import scantool_public.session as sess

    Path(sess.LOGS_DIR).mkdir(parents=True, exist_ok=True)
    return str(sess.LOGS_DIR)


def test_log_runs_near_the_rate_it_was_asked_for(session):
    """Before: each PID waited 0.12 s after its answer and the row was then
    followed by a full period of sleep. Five PIDs at 10 Hz gave about 1.4 Hz."""
    session._transport = _engine()
    rows: list[dict] = []
    session.datalog_row.connect(rows.append)
    path = Path(session_logs(session)) / "rate.csv"
    session.start_datalog(["0C", "10", "1F", "21", "31"], 10.0, path)
    assert _wait(lambda: len(rows) >= 1, 2.0)
    n0, t0 = len(rows), time.time()
    _wait(lambda: False, 1.5)
    got = (len(rows) - n0) / (time.time() - t0)
    session.stop_datalog()
    assert got >= 6.0, f"asked 10 Hz, got {got:.1f} Hz"
    assert got <= 11.5, f"asked 10 Hz, got {got:.1f} Hz"


def test_stop_reports_the_rate_that_was_reached(session):
    session._transport = _engine()
    texts: list[str] = []
    session.status_changed.connect(texts.append)
    path = Path(session_logs(session)) / "said.csv"
    session.start_datalog(["0C"], 5.0, path)
    _wait(lambda: False, 0.8)
    session.stop_datalog()
    assert _wait(lambda: any("Log stopped" in t for t in texts), 2.0)
    last = [t for t in texts if "Log stopped" in t][-1]
    assert "row" in last and "Hz" in last


def test_log_stops_and_says_so_when_the_adapter_is_gone(session):
    """Before: an unplugged adapter left 'Logging…' on screen for ever."""

    class Dead(FakeVehicle):
        def send(self, arbitration_id, data):
            raise OSError("adapter unplugged")

    session._transport = Dead([])
    stopped: list[str] = []
    errors: list[str] = []
    session.datalog_stopped.connect(stopped.append)
    session.error.connect(errors.append)
    path = Path(session_logs(session)) / "dead.csv"
    session.start_datalog(["0C"], 20.0, path)
    assert _wait(lambda: bool(stopped), 6.0)
    assert session._logging is False
    assert any("stopped" in e.lower() for e in errors)


# ---- scan --------------------------------------------------------------
def test_scan_with_no_answer_raises_a_warning_not_a_clean_result(session):
    session._transport = FakeVehicle([])
    reports: list[dict] = []
    errors: list[str] = []
    session.scan_ready.connect(reports.append)
    session.error.connect(errors.append)
    session.run_scan()
    assert _wait(lambda: bool(errors), 5.0)
    assert "No module answered" in errors[0]
    assert reports == []


# ---- closing the program ------------------------------------------------
def test_closing_waits_for_a_running_write(session):
    """Before: closing the window gave the worker two seconds and then left.
    A write in progress was abandoned part-way through a flash region."""
    finished = threading.Event()

    def slow_write(*_a, **_k):
        time.sleep(3.0)
        finished.set()

    session._do_write = slow_write
    session._q.put(("write", Path("image.bin"), (0x40000,), False, False, False))
    assert _wait(lambda: session.current_op == "write", 2.0)
    assert "write" in session.close_blocker().lower()
    session.shutdown()
    assert finished.is_set(), "shutdown returned while the write was still running"


def test_io_thread_is_not_a_daemon_so_a_gui_exit_cannot_kill_a_job(session):
    assert session._thread.daemon is False
    assert session._thread.is_alive()


def test_closing_waits_for_a_running_read(session):
    """A full read takes longer than the old five-minute give-up. Closing
    must wait until the read has put the module back."""
    finished = threading.Event()

    def slow_read(*_a, **_k):
        time.sleep(3.0)
        finished.set()

    session._do_e92 = slow_read
    session._q.put(("e92_read", False))
    assert _wait(lambda: session.current_op == "e92_read", 2.0)
    assert "read kernel" in session.close_blocker().lower()
    session.shutdown()
    assert finished.is_set(), "shutdown returned while the read was still running"


def test_closing_is_quick_when_idle(session):
    assert session.close_blocker() == ""
    t0 = time.time()
    session.shutdown()
    assert time.time() - t0 < 2.5


def test_gui_loop_stays_up_when_the_blocker_text_is_empty_but_a_write_is_running(monkeypatch):
    """The close-blocker string was empty while a write was still in the
    worker. The process then exited 0 and left the kernel in the ECM."""
    from scantool_public import app as appmod

    monkeypatch.setattr(appmod, "_note_loop_ended", lambda *_a, **_k: None)

    class Thread:
        def is_alive(self):
            return True

    class Sess:
        def __init__(self):
            self.current_op = "write"
            self._thread = Thread()
            self.shut = False

        def shutdown(self):
            self.shut = True

    class Win:
        def __init__(self):
            self._session = Sess()

        def _close_blocker(self):
            return ""

    class App:
        def __init__(self):
            self.calls = 0

        def exec(self):
            self.calls += 1
            if self.calls == 2:
                window._session.current_op = ""
            return 0

    window = Win()
    application = App()
    appmod.run_event_loop(application, window)
    assert application.calls == 2
    assert window._session.shut is True


def test_gui_loop_is_reentered_when_it_ends_during_a_read(monkeypatch):
    """app.exec() returning used to destroy Qt while the read thread was still
    in the ECM. The loop must be entered again, and the thread joined before
    Qt can be destroyed."""
    from scantool_public import app as appmod

    noted: list[tuple[str, int]] = []
    monkeypatch.setattr(appmod, "_note_loop_ended", lambda win, reason, stays: noted.append((reason, stays)))

    class App:
        def __init__(self):
            self.calls = 0

        def exec(self):
            self.calls += 1
            return 0

    class Sess:
        def __init__(self):
            self.checks = 0
            self.shut = False

        def shutdown(self):
            self.shut = True

    class Win:
        def __init__(self):
            self._session = Sess()

        def _close_blocker(self):
            self._session.checks += 1
            return "read kernel must be removed" if self._session.checks == 1 else ""

        def isVisible(self):
            return True

    application = App()
    window = Win()
    code = appmod.run_event_loop(application, window)
    assert code == 0
    assert application.calls == 2
    assert noted == [("read kernel must be removed", 1)]
    assert window._session.shut is True


def test_gui_loop_gives_up_and_still_shuts_down_if_quit_keeps_firing(monkeypatch):
    from scantool_public import app as appmod

    monkeypatch.setattr(appmod, "_note_loop_ended", lambda *_a, **_k: None)

    class App:
        def __init__(self):
            self.calls = 0

        def exec(self):
            self.calls += 1
            return 0

    class Sess:
        def __init__(self):
            self.shut = False

        def shutdown(self):
            self.shut = True

    class Win:
        def __init__(self):
            self._session = Sess()

        def _close_blocker(self):
            return "a flash write is running"

        def isVisible(self):
            return True

    application = App()
    window = Win()
    appmod.run_event_loop(application, window)
    assert application.calls == 5
    assert window._session.shut is True


# ---- write preparation --------------------------------------------------
def test_failed_checksum_restamp_refuses_the_write(session, tmp_path, monkeypatch):
    """Before: when the requested checksum restamp failed the tool logged one
    line and wrote the image without it."""
    import scantool_public.features.cal_cs as cal_cs
    import scantool_public.session as sess

    def boom(_raw):
        raise ValueError("bad module table")

    monkeypatch.setattr(cal_cs, "restamp_calibration_image", boom)
    called: list[object] = []
    monkeypatch.setattr(sess, "request_write", lambda *a, **k: called.append(k))
    monkeypatch.setattr(sess.write_process, "start_worker", lambda *a, **k: called.append("process"))
    image = tmp_path / "image.bin"
    image.write_bytes(b"\x00" * 16)
    session._last_spec = {"kind": "kvaser", "interface": "kvaser", "channel": 0, "raw_can": True}
    done: list[dict] = []
    session.write_done.connect(done.append)
    session.start_write(image, [0x40000], restamp=True)
    assert _wait(lambda: bool(done), 3.0)
    assert done[0]["ok"] is False
    assert "restamp" in done[0]["error"].lower()
    assert called == []


# ---- E92 read -----------------------------------------------------------
def test_read_reports_a_result_when_the_documents_folder_cannot_be_made(session, monkeypatch):
    """Before: with Documents read-only the OBD session was closed, the folder
    error escaped, and no result or reconnect ever came."""
    import scantool_public.session as sess

    def denied():
        raise PermissionError("Documents is read-only")

    monkeypatch.setattr(sess, "ensure_user_dirs", denied)
    monkeypatch.setattr(sess, "kernel_present", lambda: True)
    seen: dict = {}

    def fake_read(**kwargs):
        from scantool_public.features.e92_read import E92ReadOutcome

        kwargs["log"]("probe line")
        seen.update(kwargs)
        return E92ReadOutcome(ok=False, error="stopped for the test")

    monkeypatch.setattr(sess, "full_read", fake_read)
    session._reconnect_after_read = False
    session._last_spec = {"kind": "kvaser", "interface": "kvaser", "channel": 0, "raw_can": True}
    done: list[dict] = []
    session.e92_done.connect(done.append)
    session._q.put(("e92_read", False))
    assert _wait(lambda: bool(done), 3.0)
    assert done[0]["error"] == "stopped for the test"
    assert "spec" in seen


def test_read_trace_file_hides_the_vehicle_serial(session):
    """The trace file is what people post when they ask for help."""
    import scantool_public.session as sess

    line = sess.redact_vins("VIN from $1A $90: TESTSCANTJ0L00001 ok")
    assert "TESTSCANTJ0L00001" not in line
    assert "TESTSCANTJ*******" in line
    assert sess.redact_vins("KEY (algo 146): 08b3b3656d") == "KEY (algo 146): 08b3b3656d"
    assert sess.redact_vins("OSID 12696753 12345678") == "OSID 12696753 12345678"


def test_write_reports_a_result_when_the_process_will_not_start(session, tmp_path, monkeypatch):
    """Was: when the adapter will not open. That is in the write process now, see test_write_process.py."""
    import scantool_public.session as sess

    def refused(*_a, **_k):
        raise OSError("blocked by a policy")

    monkeypatch.setattr(sess.write_process, "JOBS_DIR", tmp_path / "jobs")
    monkeypatch.setattr(sess.write_process, "start_worker", refused)
    image = tmp_path / "image.bin"
    image.write_bytes(b"\x00" * 16)
    session._reconnect_after_read = False
    session._last_spec = {"kind": "kvaser", "interface": "kvaser", "channel": 0, "raw_can": True}
    done: list[dict] = []
    session.write_done.connect(done.append)
    session._q.put(("write", image, (0x40000,), False, False, False))
    assert _wait(lambda: bool(done), 6.0)
    assert done[0]["ok"] is False and "blocked by a policy" in done[0]["error"]
    assert "Nothing was written" in done[0]["error"]


def test_disconnect_during_a_log_reports_the_saved_file(session):
    """Before: disconnecting closed the file without saying where it was."""
    session._transport = _engine()
    stopped: list[str] = []
    rows: list[dict] = []
    session.datalog_stopped.connect(stopped.append)
    session.datalog_row.connect(rows.append)
    path = Path(session_logs(session)) / "disc.csv"
    session.start_datalog(["0C"], 10.0, path)
    assert _wait(lambda: len(rows) >= 2, 2.0)
    session.disconnect()
    assert _wait(lambda: bool(stopped), 2.0)
    assert stopped == [str(path)]
    assert len(path.read_text(encoding="utf-8").splitlines()) >= 3


def test_read_falls_back_to_a_temp_folder_before_touching_the_ecu(tmp_path, monkeypatch):
    import tempfile

    import scantool_public.features.e92_read as rd

    blocker = tmp_path / "file_not_folder"
    blocker.write_text("x", encoding="utf-8")
    monkeypatch.setattr(rd, "READS_DIR", blocker / "reads")
    monkeypatch.setattr(rd, "ensure_user_dirs", lambda: None)
    monkeypatch.setattr(tempfile, "gettempdir", lambda: str(tmp_path / "tmp"))
    said: list[str] = []
    got = rd._reads_folder(None, said.append)
    assert got == tmp_path / "tmp" / "sCANtool Public" / "reads"
    assert got.is_dir() and any("cannot write" in line for line in said)


def test_closing_waits_for_a_job_that_was_just_taken_from_the_queue(session):
    """The job name was read before the two second wait. A write that started
    in that moment was treated as idle and cut off."""
    finished = threading.Event()

    def slow_write(*_a, **_k):
        time.sleep(3.0)
        finished.set()

    session._do_write = slow_write
    join = session._thread.join
    first = []

    def join_and_start(timeout=None):
        if not first:
            first.append(1)
            session._current_op = "write"
            slow = threading.Thread(target=lambda: (slow_write(), setattr(session, "_current_op", "")))
            slow.start()
            session._thread = slow
            return slow.join(timeout)
        return join(timeout)

    class Proxy:
        join = staticmethod(join_and_start)
        is_alive = staticmethod(lambda: True)

    session._thread = Proxy()
    session.shutdown()
    assert finished.is_set()


@pytest.mark.parametrize("cmd", ["connect", "identity", "scan", "clear", "snapshot", "datalog_start", "e92_read", "e92_shadow", "write"])
def test_nothing_reaches_a_module_whose_boot_block_is_not_proven(session, monkeypatch, cmd):
    """A read ends with a reset. After a failed boot block that reset can brick the module (2026-12-29)."""
    import scantool_public.session as sess
    from scantool_public.features import e92_write as w

    touched = []
    for name in ("open_transport", "full_read", "read_shadow"):
        monkeypatch.setattr(sess, name, lambda *a, _n=name, **k: touched.append(_n))
    monkeypatch.setattr(sess.write_process, "start_worker", lambda *a, **k: touched.append("write"))
    session._transport = object()
    for name in ("_do_connect", "_do_identity", "_do_scan", "_do_clear", "_do_snapshot", "_do_log_start", "_do_e92", "_do_e92_shadow", "_do_write"):
        monkeypatch.setattr(session, name, lambda *a, _n=name, **k: touched.append(_n))
    errors = []
    session.error.connect(errors.append)
    monkeypatch.setitem(w._BOOT_UNPROVEN, 0x0, "boot 0x00000")
    args = {"connect": ({}, 500000), "snapshot": ([],), "datalog_start": ([], 1.0, Path("x")), "e92_read": (False,)}
    session._q.put((cmd, *args.get(cmd, ())))
    assert _wait(lambda: errors, 3.0)
    assert not touched and "BOOT IS NOT COMPLETE" in errors[0] and "sends nothing more" in errors[0]
    session._transport = None


def test_the_boot_guard_is_silent_when_the_boot_block_is_fine(session):
    import scantool_public.session as sess

    assert sess._boot_guard("write") == "" and sess._boot_guard("disconnect") == ""
