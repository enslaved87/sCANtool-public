"""GUI accuracy checks. Offscreen, no adapter, no ECU.

Each test pins one thing the 2026-12-28 GUI pass fixed: a step that failed or
did not run must not render as done, a value keeps its unit, no number is shown
when the vehicle gave no answer, a progress bar is not full before the work is
done, and Enter never starts a write, an erase or a code clear.

Jobs are driven by emitting the session's own signals in the order the session
emits them. Nothing here opens a bus.
"""

from __future__ import annotations

import os
import re
import sys
import time
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest
from PySide6.QtCore import Qt
from PySide6.QtGui import QColor
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QPushButton, QTableWidget, QTabWidget

from scantool_public import main_window as main_window_mod
from scantool_public import theme
from scantool_public.features.e92_write import FLASH_SIZE, VIN_ADDR
from scantool_public.main_window import MainWindow
from scantool_public.transport.obd import decode_monitor_status
from scantool_public.ui import widgets as W
from scantool_public.ui.datalog_page import DatalogPage, value_text
from scantool_public.ui.e92_page import E92Page, read_progress_pct
from scantool_public.ui.identity_page import IdentityPage
from scantool_public.ui.scan_page import ScanPage, mil_state, scan_answered
from scantool_public.ui.write_page import VERIFY_NOTE, WritePage

EARLY_VIN = "1G0TEST0000000001"
LATE_VIN = "1G0TEST00K0000001"


@pytest.fixture(scope="module")
def app():
    a = QApplication.instance() or QApplication(sys.argv[:1])
    theme.apply(a)
    return a


@pytest.fixture()
def win(app):
    w = MainWindow()
    w.resize(1366, 700)
    w.show()
    app.processEvents()
    yield w
    # A test that failed half way must not leave the window refusing to close.
    w._session._current_op = ""
    w._session.close_blocker = lambda: ""
    w._write_page._job_open = w._e92_page._job_open = False
    w._session.shutdown()
    w.close()
    app.processEvents()


def pump(app, seconds: float = 0.03) -> None:
    end = time.time() + seconds
    while True:
        app.processEvents()
        if time.time() >= end:
            break
        time.sleep(0.005)


def ident(vin: str = EARLY_VIN, cals=("12664769", "12664770")) -> dict:
    return {
        "vin": vin,
        "cal_ids": list(cals),
        "cal_id": " · ".join(cals),
        "os_id": "",
        "ecu_name": "ECM",
        "voltage_v": 12.6,
        "rpm": 0.0,
        "cvn": "",
        "present": True,
        "note": "",
    }


SILENT = {
    "vin": "",
    "cal_ids": [],
    "cal_id": "",
    "os_id": "",
    "ecu_name": "",
    "voltage_v": None,
    "rpm": None,
    "cvn": "",
    "present": False,
    "note": "",
}


def fake_raw(app, win, info: dict | None = None) -> None:
    """Pretend a raw CAN adapter is open. No bus exists."""
    s = win._session
    s._kind = "fakecan"
    s._last_identity = dict(info or ident())
    s.connected_changed.emit(True)
    s.identity_ready.emit(dict(s._last_identity))
    pump(app)


def busy(app, win, op: str, on: bool) -> None:
    s = win._session
    s._current_op = op if on else ""
    s.busy_changed.emit(on)
    pump(app)


def act(win, op: str, text: str, pct, active: bool) -> None:
    win._session.activity.emit({"op": op, "text": text, "pct": pct, "active": active})
    win._session.status_changed.emit(text)


def reopen(app, win, op: str, info: dict | None) -> None:
    """Signals the session sends when it reopens the adapter after a job."""
    s = win._session
    act(win, op, "Opening adapter…", None, True)
    s.connected_changed.emit(True)
    act(win, op, "Connected · fakecan 0 @ 500000", 100, False)
    act(win, op, "Reading VIN and calibration IDs…", None, True)
    if info is not None:
        s._last_identity = dict(info)
        s.identity_ready.emit(dict(info))
        act(win, op, info.get("vin") or "No identity reply", 100, False)
    pump(app)


def no_answer_report() -> dict:
    """What scan.run_scan returns when nothing on the bus answers."""
    mon = decode_monitor_status(b"")
    live = {
        k: {"name": k, "value": None, "text": f"PID {k}: —"}
        for k in ("0C", "0D", "05")
    }
    return {
        "dtcs": {"stored": [], "pending": [], "permanent": []},
        "live": live,
        "mil": False,
        "count": 0,
        "monitor": mon,
        "freeze_frame": None,
        "modules": [
            {
                "txid": 0x7E0,
                "rxid": 0x7E8,
                "label": "Engine",
                "dtcs": {"stored": [], "pending": [], "permanent": []},
                "monitor": mon,
                "count": 0,
                "mil": False,
            }
        ],
        "when": "2026-12-28 12:00:00",
    }


def bar_full(bar: W.ActivityBar) -> bool:
    return bar.bar.maximum() > 0 and bar.bar.value() >= bar.bar.maximum()


# --------------------------------------------------------------- ActivityBar
def test_bar_is_full_only_when_done(app):
    bar = W.ActivityBar()
    bar.busy("working", 100)
    assert not bar_full(bar) and bar.state == "busy"
    bar.failed("it broke")
    assert not bar_full(bar) and bar.label.objectName() == "bad"
    bar.warn("not confirmed")
    assert not bar_full(bar) and bar.label.objectName() == "warn"
    bar.done("finished")
    assert bar_full(bar)
    # The session sends these two with pct=100 although nothing happened.
    for text in W.NOT_DONE_TEXTS:
        bar.set_activity(text, pct=100, active=False)
        assert not bar_full(bar), text
        assert bar.state == "warn", text
    # A job that ends without a result is a failure, not "Ready".
    bar.busy("Scanning…")
    assert bar.settle() is True
    assert bar.state == "failed" and not bar_full(bar)


def test_session_still_uses_the_texts_the_bar_knows():
    """If session.py rewords these, the mapping in the GUI must follow."""
    src = (Path(theme.__file__).parent / "session.py").read_text(encoding="utf-8")
    for text in W.NOT_DONE_TEXTS + ("Codes cleared", "Scan complete", "Write complete", "Read saved"):
        assert text in src, text


# ---------------------------------------------------------------------- Scan
def test_scan_with_no_answer_is_not_shown_as_clean(app, win):
    page = win.findChild(ScanPage)
    report = no_answer_report()
    assert scan_answered(report) is False
    assert mil_state(report) == "unknown"

    fake_raw(app, win)
    busy(app, win, "scan", True)
    act(win, "scan", "Scanning DTCs, MIL, and readiness…", None, True)
    win._session.scan_ready.emit(report)
    act(win, "scan", "Scan complete · 0 code(s) · 1 module(s) · MIL off", 100, False)
    busy(app, win, "scan", False)

    text = page.summary.text()
    assert "No answer" in text
    assert "MIL off" not in text and "0 code" not in text
    assert page.summary.objectName() == "warn"
    assert not bar_full(page.activity) and page.activity.state == "warn"
    assert "MIL off" not in page.activity.label.text()
    assert "No answer" in page.table.item(0, 0).text()
    assert "No freeze frame" not in page.detail.toPlainText()
    # The window's status bar must not contradict the tab.
    assert "MIL off" not in win._status.text()
    assert "did not answer" in win._status.text()


def test_scan_mil_comes_from_pid01_not_from_stored_codes(app, win):
    page = win.findChild(ScanPage)
    mon = decode_monitor_status(bytes([0x01, 0x07, 0xE5, 0x00]))  # MIL bit clear
    assert mon["mil"] is False
    code = {"code": "P0171", "name": "System too lean (Bank 1)", "ecu": "Engine", "txid": 0x7E0}
    report = {
        "dtcs": {"stored": [code], "pending": [dict(code)], "permanent": []},
        "live": {},
        "mil": True,  # the scan logic's guess: a stored code exists
        "count": 2,
        "monitor": mon,
        "freeze_frame": None,
        "modules": [
            {"txid": 0x7E0, "rxid": 0x7E8, "label": "Engine", "monitor": mon, "count": 2, "mil": True}
        ],
        "when": "2026-12-28 12:00:00",
    }
    assert mil_state(report) == "off"
    win._session.scan_ready.emit(report)
    pump(app)
    text = page.summary.text()
    assert "MIL off" in text and "MIL ON" not in text
    # One code seen as stored and as pending is one code in two entries.
    assert text.startswith("1 code(s) in 2 entries")
    assert page.summary.objectName() == "warn"
    # Stored rows come before pending rows.
    assert [page.table.item(r, 2).text() for r in range(2)] == ["stored", "pending"]


def test_clear_not_acknowledged_is_not_a_full_bar(app, win):
    page = win.findChild(ScanPage)
    fake_raw(app, win)
    busy(app, win, "clear", True)
    act(win, "clear", "Clearing stored codes…", None, True)
    act(win, "clear", "Clear not acknowledged", 100, False)
    busy(app, win, "clear", False)
    assert not bar_full(page.activity)
    assert page.activity.state == "warn"
    assert "Not cleared" in page.activity.label.text()


def test_scan_that_raises_does_not_stay_running(app, win, monkeypatch):
    page = win.findChild(ScanPage)
    monkeypatch.setattr(
        "scantool_public.main_window.QMessageBox.warning", lambda *a, **k: None
    )
    fake_raw(app, win)
    busy(app, win, "scan", True)
    act(win, "scan", "Scanning DTCs, MIL, and readiness…", None, True)
    assert page.activity.state == "busy"
    busy(app, win, "scan", False)  # the session's finally block
    win._session.error.emit("RuntimeError: adapter unplugged")
    pump(app)
    assert page.activity.state == "failed"
    assert page.activity.bar.maximum() == 100  # not the moving busy bar
    assert "adapter unplugged" in page.activity.label.text()
    assert "did not finish" in page.summary.text()


def test_result_tables_can_not_be_edited(app, win):
    for table in win.findChildren(QTableWidget):
        assert table.editTriggers() == QTableWidget.EditTrigger.NoEditTriggers


# ------------------------------------------------------------------ Identity
def test_identity_units_and_no_answer(app, win):
    page = win.findChild(IdentityPage)
    fake_raw(app, win, {**ident(), "rpm": 901.4})
    assert page.rpm.text() == "901 rpm"
    assert page.volt.text() == "12.60 V"
    win._session.identity_ready.emit(dict(SILENT))
    pump(app)
    for w in (page.vin, page.cal, page.name, page.volt, page.rpm, page.cvn):
        assert w.text() == "not reported"
    assert "did not answer" in page.note.text()
    assert page.note.objectName() == "warn"
    # "No identity reply" arrives with pct=100.
    busy(app, win, "identity", True)
    act(win, "identity", "No identity reply", 100, False)
    busy(app, win, "identity", False)
    assert not bar_full(page.activity) and page.activity.state == "warn"


# ------------------------------------------------------------------- Datalog
def test_datalog_value_column_and_no_answer(app, win):
    assert value_text("Engine RPM: 902 rpm") == "902 rpm"
    assert value_text("Coolant temp: —") == "no answer"
    assert value_text("") == "no answer"
    page = win.findChild(DatalogPage)
    page._running = True
    page._file = str(Path.home() / "Documents" / "sCANtool Public" / "logs" / "datalog_x.csv")
    page._asked_hz = 10.0
    page.table.setRowCount(1)
    from PySide6.QtWidgets import QTableWidgetItem

    page.table.setItem(0, 0, QTableWidgetItem("0C"))
    page.table.setItem(0, 1, QTableWidgetItem("Engine RPM"))
    page.table.setItem(0, 2, QTableWidgetItem("waiting"))
    win._session.datalog_row.emit(
        {"values": {"0C": 902.0}, "texts": {"0C": "Engine RPM: 902 rpm"}, "ts": 100.0}
    )
    win._session.datalog_row.emit(
        {"values": {"0C": 905.0}, "texts": {"0C": "Engine RPM: 905 rpm"}, "ts": 101.0}
    )
    pump(app)
    assert page.table.item(0, 2).text() == "905 rpm"
    # Two rows one second apart is 1 row/s, whatever rate was asked for.
    assert "1.0 rows/s measured" in page.activity.label.text()
    assert "limit 10 Hz" in page.activity.label.text()
    win._session.datalog_row.emit(
        {"values": {"0C": None}, "texts": {"0C": "Engine RPM: —"}, "ts": 102.0}
    )
    pump(app)
    assert page.table.item(0, 2).text() == "no answer"
    assert page.activity.state == "warn"
    assert "No channel answered" in page.activity.label.text()
    # A log that could not start is a failure.
    win._session.datalog_stopped.emit("")
    pump(app)
    assert page.activity.state == "failed" and not bar_full(page.activity)


def test_paths_on_screen_do_not_carry_the_home_folder(app, win):
    home = str(Path.home())
    p = Path.home() / "Documents" / "sCANtool Public" / "reads" / "x.bin"
    assert home not in W.short_path(p)
    assert W.short_path(p).endswith("x.bin")
    page = win.findChild(E92Page)
    from PySide6.QtWidgets import QLabel

    for lab in page.findChildren(QLabel):
        assert home not in lab.text(), lab.text()


# ------------------------------------------------------------------ E92 read
def test_read_progress_never_reaches_the_end_early():
    full = {"pct": 100, "phase": "read", "bytes": FLASH_SIZE, "addr": FLASH_SIZE - 1}
    assert read_progress_pct(full, verify_double=False) < 100
    assert read_progress_pct(full, verify_double=True) < 50
    assert read_progress_pct({**full, "phase": "verify"}, verify_double=True) < 100
    assert read_progress_pct({**full, "phase": "shadow_read"}, verify_double=False) < 100


def _run_read(app, win, *, ok: bool, reconnected: bool, after: dict | None):
    page = win.findChild(E92Page)
    fake_raw(app, win)
    busy(app, win, "e92_read", True)
    win._session.connected_changed.emit(False)
    info = {"bytes": FLASH_SIZE, "total": FLASH_SIZE, "pct": 100, "addr": FLASH_SIZE - 1, "phase": "read"}
    win._session.e92_progress.emit(info)
    act(win, "e92_read", "Full read (read)  0x3FFFFF", 100, True)
    pump(app)
    assert page.activity.state == "busy" and not bar_full(page.activity)
    if reconnected:
        reopen(app, win, "e92_read", after)
        # "Connected" at pct=100 is not the result of the read.
        assert page.activity.state == "busy" and not bar_full(page.activity)
    win._session.e92_done.emit(
        {
            "ok": ok,
            "path": str(Path.home() / "Documents" / "sCANtool Public" / "reads" / "E92_x.bin") if ok else "",
            "vin": EARLY_VIN,
            "os_id": "12664769",
            "error": "" if ok else "no reply from ECM",
            "skipped_blocks": 2,
            "reconnected": reconnected,
            "region": "flash",
        }
    )
    act(win, "e92_read", "Read saved · 12664769" if ok else "no reply from ECM", 100 if ok else 0, False)
    busy(app, win, "e92_read", False)
    return page


def test_read_saved_but_ecm_not_heard_is_not_done(app, win):
    page = _run_read(app, win, ok=True, reconnected=False, after=None)
    assert page.activity.state == "warn" and not bar_full(page.activity)
    assert "can not confirm" in page.activity.label.text()
    assert "not been heard" in win._status.text()
    assert "reading" not in win.ident.text()

    page = _run_read(app, win, ok=True, reconnected=True, after=dict(SILENT))
    assert page.activity.state == "warn" and not bar_full(page.activity)
    assert "did not answer" in page.activity.label.text()


def test_read_ok_and_ecm_back_is_done(app, win):
    page = _run_read(app, win, ok=True, reconnected=True, after=ident())
    assert page.activity.state == "done" and bar_full(page.activity)
    text = page.activity.label.text()
    assert "ECC holes" in text  # the file is not byte-for-byte the chip
    assert str(Path.home()) not in text
    assert EARLY_VIN not in text  # the header already shows it


def test_read_failed_is_failed(app, win):
    page = _run_read(app, win, ok=False, reconnected=True, after=ident())
    assert page.activity.state == "failed" and not bar_full(page.activity)
    assert page.activity.label.objectName() == "bad"


def test_e92_hint_does_not_claim_more_than_the_release_notes(app, win):
    page = win.findChild(E92Page)
    from PySide6.QtWidgets import QLabel

    blob = " ".join(lab.text() for lab in page.findChildren(QLabel)).lower()
    assert "proven" not in blob and "safe" not in blob
    assert "not on an early ecm" in blob


# --------------------------------------------------------------------- Write
def _image(tmp_path: Path, vin: str = EARLY_VIN) -> Path:
    raw = bytearray(b"\x11" * FLASH_SIZE)
    raw[VIN_ADDR : VIN_ADDR + 17] = vin.encode("ascii")
    raw[0xC0110:0xC0118] = b"12664769"
    p = tmp_path / "image.bin"
    p.write_bytes(raw)
    return p


def _arm_write(app, win, tmp_path, monkeypatch, vin: str = EARLY_VIN) -> WritePage:
    page = win.findChild(WritePage)
    img = _image(tmp_path, vin)
    monkeypatch.setattr(
        "scantool_public.ui.write_page.QFileDialog.getOpenFileName",
        lambda *a, **k: (str(img), ""),
    )
    fake_raw(app, win, ident(vin))
    page._browse()
    page.pf_early.setChecked(True)
    page.pf_tools.setChecked(True)
    page.pf_brick.setChecked(True)
    pump(app)
    assert page.btn_cal.isEnabled()
    return page


def _run_write(app, win, page, *, ok: bool, reconnected: bool, after: dict | None):
    busy(app, win, "write", True)
    win._session.connected_changed.emit(False)
    line = "Write 3/3  Finished MAS 0x80000"
    win._session.write_progress.emit({"dest": "MAS 0x80000", "text": line, "pct": 100})
    act(win, "write", line, 100, True)
    pump(app)
    # Last dest finished: reset, reconnect and identity are still to come.
    assert page.activity.state == "busy" and not bar_full(page.activity)
    if reconnected:
        reopen(app, win, "write", after)
        assert page.activity.state == "busy" and not bar_full(page.activity)
    win._session.write_done.emit(
        {
            "ok": ok,
            "error": "" if ok else "LAS 0x60000 post dump-match failed",
            "dests_done": 3 if ok else 1,
            "path": "image.bin",
            "reconnected": reconnected,
            # The session copies its remembered identity here, even when the
            # probe after the write got no answer.
            "after": ident(),
        }
    )
    act(win, "write", "Write complete (3 dests)" if ok else "write failed", 100 if ok else 0, False)
    busy(app, win, "write", False)


def test_write_ok_but_ecm_not_heard_is_not_done(app, win, tmp_path, monkeypatch):
    page = _arm_write(app, win, tmp_path, monkeypatch)
    _run_write(app, win, page, ok=True, reconnected=False, after=None)
    assert page.activity.state == "warn" and not bar_full(page.activity)
    assert "Do not key-off" in page.activity.label.text()
    assert "Write complete" not in win._status.text()
    assert "not been heard" in win._status.text()

    _run_write(app, win, page, ok=True, reconnected=True, after=dict(SILENT))
    assert page.activity.state == "warn" and not bar_full(page.activity)
    assert "did not answer" in page.activity.label.text()
    # The stale identity in the result must not be shown as "ECM now reports".
    assert "ECM now reports" not in page.activity.label.text()


def test_write_ok_and_ecm_back_is_done(app, win, tmp_path, monkeypatch):
    page = _arm_write(app, win, tmp_path, monkeypatch)
    _run_write(app, win, page, ok=True, reconnected=True, after=ident())
    assert page.activity.state == "done" and bar_full(page.activity)
    assert "ECM now reports" in page.activity.label.text()


def test_write_failed_is_failed(app, win, tmp_path, monkeypatch):
    page = _arm_write(app, win, tmp_path, monkeypatch)
    _run_write(app, win, page, ok=False, reconnected=True, after=ident())
    assert page.activity.state == "failed" and not bar_full(page.activity)
    assert "Write failed" in page.activity.label.text()


def test_write_failure_that_says_keep_power_on_gets_no_other_advice(app, win):
    page = win.findChild(WritePage)
    fake_raw(app, win)
    busy(app, win, "write", True)
    win._session.connected_changed.emit(False)
    err = "Verify failed. BOOT IS NOT COMPLETE. Do NOT power off or key off."
    win._session.write_done.emit({"ok": False, "error": err, "dests_done": 9, "reconnected": False})
    pump(app)
    text = page.activity.label.text()
    assert page.activity.state == "failed" and err in text
    assert "Press Connect" not in text
    busy(app, win, "write", False)


def test_cancel_is_in_view_when_a_job_starts(app, win):
    win.resize(1366, 560)
    for cls, op in ((WritePage, "write"), (E92Page, "e92_read")):
        page = win.findChild(cls)
        tabs = win.findChild(QTabWidget)
        tabs.setCurrentWidget(page)
        fake_raw(app, win)
        page._body.scroll.verticalScrollBar().setValue(0)
        busy(app, win, op, True)
        pump(app)
        view = page._body.scroll.viewport()
        top = page.btn_cancel.mapTo(view, page.btn_cancel.rect().topLeft()).y()
        assert 0 <= top and top + page.btn_cancel.height() <= view.height(), op
        busy(app, win, op, False)


def test_write_error_before_first_dest_does_not_stay_running(app, win, tmp_path, monkeypatch):
    page = _arm_write(app, win, tmp_path, monkeypatch)
    monkeypatch.setattr(
        "scantool_public.main_window.QMessageBox.warning", lambda *a, **k: None
    )
    page.activity.busy("Starting write calibration…")
    busy(app, win, "write", True)
    win._session.connected_changed.emit(False)
    busy(app, win, "write", False)
    win._session.error.emit("RuntimeError: could not open CAN channel 0")
    pump(app)
    assert page.activity.state == "failed"
    assert page.activity.bar.maximum() == 100
    assert "still closed" in page.activity.label.text()


def test_header_says_what_the_session_is_doing(app, win):
    fake_raw(app, win)
    busy(app, win, "write", True)
    win._session.connected_changed.emit(False)
    pump(app)
    assert "writing" in win.ident.text() and "reading" not in win.ident.text()
    busy(app, win, "write", False)
    # Adapter closed, nothing running: neither reading nor writing.
    assert "reading" not in win.ident.text() and "writing" not in win.ident.text()
    assert "adapter closed" in win.ident.text()
    # Demo answers are marked as made up.
    win._session._kind = "demo"
    win._session.connected_changed.emit(True)
    pump(app)
    assert win.ident.text().startswith("Demo data")


# ------------------------------------------------- default buttons and Enter
class _Enter:
    """Stands in for ConfirmDialog.exec: shows the box and presses Enter."""

    seen: list = []

    @staticmethod
    def exec(dlg):
        dlg.show()
        QApplication.processEvents()
        default = dlg.default_button()
        _Enter.seen.append(
            {
                "title": dlg.windowTitle(),
                "question": dlg.question.text(),
                "detail": dlg.detail.text(),
                "pinned": dlg.pinned.text(),
                "default_is_cancel": default is dlg.cancel_btn,
                "proceed_default": dlg.proceed_btn.isDefault() or dlg.proceed_btn.autoDefault(),
                "proceed": dlg.proceed_btn.text(),
                "height": dlg.height(),
                "screen_h": dlg.screen().availableGeometry().height(),
            }
        )
        QTest.keyClick(dlg, Qt.Key.Key_Return)
        QApplication.processEvents()
        dlg.hide()
        return dlg.result()


def test_enter_never_starts_a_write_a_read_or_a_clear(app, win, tmp_path, monkeypatch):
    _Enter.seen = []
    monkeypatch.setattr(W.ConfirmDialog, "exec", _Enter.exec)
    started: list = []
    s = win._session
    monkeypatch.setattr(s, "start_write", lambda *a, **k: started.append(("write", a, k)))
    monkeypatch.setattr(s, "clear_dtcs", lambda *a, **k: started.append(("clear",)))
    monkeypatch.setattr(s, "e92_full_read", lambda *a, **k: started.append(("read",)))
    monkeypatch.setattr(s, "e92_shadow_read", lambda *a, **k: started.append(("shadow",)))

    wr = _arm_write(app, win, tmp_path, monkeypatch, LATE_VIN)
    for mode in ("calibration", "entire", "clone"):
        wr._start(mode)
    wr.advanced.setChecked(True)
    wr._start("dest")
    wr.advanced.setChecked(False)

    win.findChild(ScanPage)._clear()
    e92 = win.findChild(E92Page)
    e92.pf_tools.setChecked(True)
    e92.pf_key.setChecked(True)
    e92._start()
    e92._start_shadow()
    pump(app)

    assert started == []
    assert len(_Enter.seen) == 7
    for box in _Enter.seen:
        assert box["default_is_cancel"], box["title"]
        assert not box["proceed_default"], box["title"]
        assert box["proceed"] not in ("Yes", "OK"), box["title"]
        # The box fits the screen, so its buttons can be reached.
        assert box["height"] <= box["screen_h"], box["title"]
    by_title = {b["title"]: b for b in _Enter.seen}
    assert set(by_title) >= {"Write calibration", "Write entire", "Clone to this ECU", "Write dest", "Clear codes"}
    for title in ("Write calibration", "Write entire", "Clone to this ECU", "Write dest"):
        box = by_title[title]
        # Exact about the check: large dests are not read back in full.
        assert VERIFY_NOTE in box["detail"], title
        assert "committed after dump-match" not in box["detail"], title
        assert "image.bin" in box["pinned"], title
    assert LATE_VIN in by_title["Clone to this ECU"]["pinned"]
    assert "readiness monitors" in by_title["Clear codes"]["detail"]


def test_mismatch_box_also_defaults_to_no(app, win, tmp_path, monkeypatch):
    _Enter.seen = []
    answers = iter([True, None])  # accept the first box, press Enter on the second

    def fake_exec(dlg):
        if next(answers):
            dlg.show()
            dlg.proceed_btn.click()
            dlg.hide()
            return dlg.result()
        return _Enter.exec(dlg)

    monkeypatch.setattr(W.ConfirmDialog, "exec", fake_exec)
    started: list = []
    monkeypatch.setattr(win._session, "start_write", lambda *a, **k: started.append(1))
    wr = _arm_write(app, win, tmp_path, monkeypatch)
    # The ECU now reports another VIN than the image holds.
    win._session._last_identity = ident("1G0TEST0000000002", ("12999999",))
    wr._start("calibration")
    assert started == []
    assert _Enter.seen and _Enter.seen[0]["default_is_cancel"]
    assert "may not match" in _Enter.seen[0]["question"]


def _close_attempt(app, win, monkeypatch) -> tuple[bool, list[str]]:
    """Close the window. Returns (did it shut down, warning texts shown)."""
    shown: list[str] = []
    stopped: list[int] = []
    monkeypatch.setattr(
        main_window_mod.QMessageBox,
        "warning",
        staticmethod(lambda _p, _t, text, *a, **k: shown.append(text)),
    )
    real = win._session.shutdown
    win._session.shutdown = lambda: stopped.append(1)
    try:
        win.close()
        pump(app)
    finally:
        win._session.shutdown = real
    return bool(stopped), shown


@pytest.mark.parametrize("op", ["write", "e92_read", "e92_shadow"])
@pytest.mark.parametrize("has_method", [True, False])
def test_window_refuses_to_close_during_a_write_or_read(app, win, monkeypatch, op, has_method):
    if has_method:
        monkeypatch.setattr(
            win._session, "close_blocker", lambda: "Reason from the session.", raising=False
        )
    else:
        monkeypatch.setattr(win._session, "close_blocker", None, raising=False)
    fake_raw(app, win)
    busy(app, win, op, True)
    stopped, shown = _close_attempt(app, win, monkeypatch)
    assert not stopped and win.isVisible()
    assert len(shown) == 1
    want = "Reason from the session." if has_method else "is running"
    assert want in shown[0] and "Cancel" in shown[0]
    # When the job is over the window closes without a question.
    monkeypatch.setattr(win._session, "close_blocker", lambda: "", raising=False)
    busy(app, win, op, False)
    stopped, shown = _close_attempt(app, win, monkeypatch)
    assert stopped and shown == []


def test_accessibility_events_stay_off_for_the_life_of_the_window(app, win):
    """A UI Automation client walking this window raised 0x8001010D on the
    GUI thread and the process ended. The bridge stays off after the job."""
    from PySide6.QtGui import QAccessible

    QAccessible.setActive(True)
    for op in ("e92_read", "e92_shadow", "write"):
        busy(app, win, op, True)
        assert QAccessible.isActive() is False
        busy(app, win, op, False)
        assert QAccessible.isActive() is False


def test_status_label_does_not_set_its_tooltip_from_inside_paint(app):
    from scantool_public.ui.widgets import ElidedLabel

    label = ElidedLabel("x" * 400)
    label.resize(80, 24)
    label.show()
    app.processEvents()
    assert label.toolTip() == "x" * 400
    label.repaint()
    assert label.toolTip() == "x" * 400


def test_closing_the_last_window_does_not_quit_the_application(app, win):
    """A returned GUI loop is what killed the read thread. The last window
    closing must not be enough to end it."""
    assert app.quitOnLastWindowClosed() is False


def test_a_quit_sent_to_the_application_is_eaten_during_a_read(app, win, monkeypatch):
    """sendEvent's return is true either way: the filter eats the quit, or
    QApplication handles it. aboutToQuit is the tell. It must not run."""
    from PySide6.QtCore import QEvent

    quit_seen: list[int] = []

    def mark() -> None:
        quit_seen.append(1)

    app.aboutToQuit.connect(mark)
    try:
        monkeypatch.setattr(win._session, "close_blocker", lambda: "read kernel must be removed")
        event = QEvent(QEvent.Type.Quit)
        app.sendEvent(app, event)
        assert quit_seen == []
        assert win.isVisible()
    finally:
        app.aboutToQuit.disconnect(mark)


@pytest.mark.parametrize("op", ["write", "e92_read", "e92_shadow"])
def test_a_quit_event_is_swallowed_during_a_read_or_a_write(app, win, monkeypatch, op):
    """Exit code 0 during a full read was the GUI loop returning. The read
    thread died with it and the kernel stayed in the ECU."""
    from PySide6.QtCore import QEvent

    monkeypatch.setattr(win._session, "close_blocker", lambda: f"{op} is running")
    event = QEvent(QEvent.Type.Quit)
    assert win.eventFilter(app, event) is True
    assert win.isVisible()
    monkeypatch.setattr(win._session, "close_blocker", lambda: "")
    assert win.eventFilter(app, event) is False


def test_window_refuses_to_close_when_a_started_write_is_still_queued(app, win, monkeypatch):
    """Between Start and the worker picking the job up, current_op is empty."""
    monkeypatch.setattr(win._session, "close_blocker", lambda: "", raising=False)
    page = win.findChild(WritePage)
    page._open_job()
    stopped, shown = _close_attempt(app, win, monkeypatch)
    assert not stopped and "write is running" in shown[0]
    busy(app, win, "write", True)
    busy(app, win, "write", False)
    stopped, _ = _close_attempt(app, win, monkeypatch)
    assert stopped


def test_scan_page_uses_mil_known_answered_and_notes(app, win):
    page = win.findChild(ScanPage)
    fake_raw(app, win)
    report = no_answer_report()
    report["answered"] = True
    report["mil_known"] = False
    note = "Engine: the stored code list did not arrive complete."
    report["notes"] = [note]
    win._session.scan_ready.emit(report)
    act(win, "scan", "Scan complete · 0 code(s) · 1 module(s) · MIL off", 100, False)
    pump(app)
    assert "MIL state not reported" in page.summary.text()
    assert page.summary.objectName() == "warn"
    assert page.notes.isVisibleTo(page) and note in page.notes.text()
    assert note in page.detail.toPlainText()
    assert page.activity.state == "warn" and "not complete" in win._status.text()

    # 'answered' False wins over anything else in the report.
    report["answered"] = False
    win._session.scan_ready.emit(report)
    pump(app)
    assert "No answer from the vehicle" in page.summary.text()
    assert not page.notes.isVisibleTo(page)


def test_scan_without_a_report_does_not_leave_old_results_as_new(app, win):
    """The newer session sends no report at all when no module answered."""
    page = win.findChild(ScanPage)
    fake_raw(app, win)
    report = no_answer_report()
    report["monitor"] = decode_monitor_status(bytes([0x00, 0x07, 0xE5, 0x00]))
    win._session.scan_ready.emit(report)
    pump(app)
    assert page.summary.objectName() == "ok"
    busy(app, win, "scan", True)
    act(win, "scan", "Scanning DTCs, MIL, and readiness…", None, True)
    act(win, "scan", "No module answered the scan", 0, False)
    busy(app, win, "scan", False)
    assert "not a clean result" in page.summary.text()
    assert "still show the scan from" in page.summary.text()
    assert page.summary.objectName() == "warn"
    assert page.activity.state == "warn"


def test_scan_results_are_marked_old_after_the_adapter_was_closed(app, win):
    page = win.findChild(ScanPage)
    fake_raw(app, win)
    win._session.scan_ready.emit(no_answer_report())
    pump(app)
    assert not page.older.isVisibleTo(page)
    win._session.connected_changed.emit(False)
    win._session.connected_changed.emit(True)
    pump(app)
    assert page.older.isVisibleTo(page)
    win._session.scan_ready.emit(no_answer_report())
    pump(app)
    assert not page.older.isVisibleTo(page)


def test_long_file_name_fits_the_column(app, win):
    bar = win.findChild(E92Page).activity
    name = "E92_12664769_FULLREAD_INCOMPLETE_261228-120000_" + "x" * 60 + ".bin"
    bar.failed(f"Partial file kept: reads/{name}")
    pump(app)
    fm = bar.label.fontMetrics()
    assert all(
        fm.horizontalAdvance(w) <= bar.label.width() for w in re.split(r"[\s/]+", bar.label.text())
    )
    assert name in bar.label.toolTip()


def test_e92_shows_skipped_blocks_and_the_kept_partial_file(app, win):
    page = win.findChild(E92Page)
    base = {"vin": "", "os_id": "12664769", "reconnected": True, "region": "flash"}
    kept = str(Path.home() / "reads" / "E92_x_FULLREAD_INCOMPLETE.bin.incomplete")

    # Failed, with a file left behind.
    fake_raw(app, win)
    busy(app, win, "e92_read", True)
    win._session.connected_changed.emit(False)
    reopen(app, win, "e92_read", ident())
    win._session.e92_done.emit({**base, "ok": False, "path": kept, "error": "bus lost", "skipped_blocks": 5})
    pump(app)
    text = page.activity.label.text()
    assert page.activity.state == "failed"
    assert "Partial file kept" in text and str(Path.home()) not in text
    assert "INCOMPLETE.bin.incomplete" in page.log.toPlainText()
    assert "5 block(s) were not read" in text and "Do not write it" in text
    busy(app, win, "e92_read", False)

    # Reported as ok, but with more holes than the two known ones.
    fake_raw(app, win)
    busy(app, win, "e92_read", True)
    win._session.connected_changed.emit(False)
    reopen(app, win, "e92_read", ident())
    win._session.e92_done.emit({**base, "ok": True, "path": kept, "error": "", "skipped_blocks": 3})
    act(win, "e92_read", "Read saved · 12664769", 100, False)
    assert page.activity.state == "warn" and not bar_full(page.activity)
    assert "not a complete dump" in page.activity.label.text()
    assert "unread blocks" in win._status.text()
    busy(app, win, "e92_read", False)


def test_no_page_button_is_a_default_button(app, win):
    for btn in win.findChildren(QPushButton):
        assert not btn.isDefault(), btn.text()
        assert not btn.autoDefault(), btn.text()


# ------------------------------------------------- write page: gates as before
def test_write_gates_are_unchanged(app, win, tmp_path, monkeypatch):
    page = win.findChild(WritePage)
    # Default state of the gating controls.
    assert not page.pf_early.isChecked()
    assert not page.pf_tools.isChecked()
    assert not page.pf_brick.isChecked()
    assert page.pf_cs.isChecked()
    assert not page.advanced.isChecked()
    assert page._path is None
    buttons = (page.btn_cal, page.btn_entire, page.btn_clone, page.btn_write)
    assert not any(b.isEnabled() for b in buttons)

    page = _arm_write(app, win, tmp_path, monkeypatch)
    assert all(b.isEnabled() for b in buttons)
    # Each of the three boxes gates on its own. The option box does not.
    for box in (page.pf_early, page.pf_tools, page.pf_brick):
        box.setChecked(False)
        assert not any(b.isEnabled() for b in buttons), box.text()
        assert "three Confirm boxes" in page.why.text()
        box.setChecked(True)
        assert all(b.isEnabled() for b in buttons)
    page.pf_cs.setChecked(False)
    assert all(b.isEnabled() for b in buttons)
    page.pf_cs.setChecked(True)
    # Demo and serial OBD stay refused, and the page says why.
    for kind in ("demo", "elm327"):
        win._session._kind = kind
        page._sync()
        assert not any(b.isEnabled() for b in buttons), kind
        assert page.why.text().startswith("Off:"), kind
    win._session._kind = "fakecan"
    # Busy and disconnected stay refused.
    busy(app, win, "scan", True)
    assert not any(b.isEnabled() for b in buttons)
    busy(app, win, "scan", False)
    win._session.connected_changed.emit(False)
    pump(app)
    assert not any(b.isEnabled() for b in buttons)
    assert "no adapter" in page.why.text()
    # Keyboard order of the gating controls is the on-screen order.
    order = [
        page.btn_browse, page.advanced, page.pf_early, page.pf_tools,
        page.pf_brick, page.pf_cs, page.btn_cal, page.btn_entire,
    ]
    for a, b in zip(order, order[1:]):
        w = a.nextInFocusChain()
        while w is not b and not (w.isVisibleTo(win) and w.focusPolicy() & Qt.FocusPolicy.TabFocus):
            w = w.nextInFocusChain()
        assert w is b, (a.text(), b.text())


def test_write_page_says_how_the_family_is_chosen(app, win):
    page = win.findChild(WritePage)
    fake_raw(app, win, ident(LATE_VIN))
    assert "LATE list" in page.family_lbl.text()
    assert "model-year" in page.family_lbl.text()
    assert "does not read it from the ECM" in page.family_lbl.text()
    fake_raw(app, win, ident(EARLY_VIN))
    assert "EARLY list" in page.family_lbl.text()
    # The gate table is a list of constants, not live checks.
    assert "not checks run on your ECM" in page.tree_caption.text()
    statuses = {page.tree.topLevelItem(i).text(1) for i in range(page.tree.topLevelItemCount())}
    assert "ready" not in statuses


# -------------------------------------------------------------------- layout
def test_window_fits_a_1366x768_screen(app, win):
    hint = win.minimumSizeHint()
    # 768 minus a title bar and a taskbar leaves about 690.
    assert hint.height() <= 690, hint
    assert hint.width() <= 1366, hint


def test_confirm_boxes_do_not_overlap_in_a_short_window(app, win, tmp_path, monkeypatch):
    page = _arm_write(app, win, tmp_path, monkeypatch)
    from PySide6.QtWidgets import QTabWidget

    win.findChild(QTabWidget).setCurrentWidget(page)
    for height in (560, 700, 1040):
        win.resize(1366, height)
        pump(app, 0.05)
        boxes = [page.pf_early, page.pf_tools, page.pf_brick, page.pf_cs]
        for box in boxes:
            assert box.height() >= box.sizeHint().height() - 1, (height, box.text())
            assert box.width() >= box.sizeHint().width() - 1, (height, box.text())
        tops = [b.mapTo(page, b.rect().topLeft()).y() for b in boxes]
        for a, b, box in zip(tops, tops[1:], boxes):
            assert b >= a + box.height(), (height, tops)


def test_long_status_text_does_not_widen_the_window(app, win):
    before = win.minimumSizeHint().width()
    long_text = "E92 full-read needs a raw CAN adapter " * 12
    win._session.status_changed.emit(long_text)
    win._session._last_identity = ident()
    win._session.connected_changed.emit(False)
    pump(app)
    assert win.minimumSizeHint().width() == before
    assert win._status.text() == long_text  # full text kept; only the painting is cut


def test_disabled_primary_button_does_not_look_enabled(app, win):
    page = win.findChild(ScanPage)
    assert not page.btn_scan.isEnabled()  # no adapter
    pump(app, 0.05)
    img = page.btn_scan.grab().toImage()
    px = QColor(img.pixel(4, img.height() // 2))
    accent = QColor(theme.ACCENT)
    assert (px.red(), px.green(), px.blue()) != (accent.red(), accent.green(), accent.blue())
    assert "no adapter" in page.why.text()
