"""Scan tab — compact controls, scrolling tables."""

from __future__ import annotations

from pathlib import Path

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QFileDialog,
    QLabel,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)

from scantool_public.features.scan import save_report
from scantool_public.paths import REPORTS_DIR, ensure_user_dirs
from scantool_public.ui.widgets import (
    ActivityBar,
    PageBody,
    busy_elsewhere,
    button_row,
    compact_button,
    confirm,
    fit_columns,
    group,
    hint_label,
    note_label,
    output_log,
    output_table,
    route_activity,
    set_button_role,
    set_label_role,
    short_path,
    title_label,
)

OWN_OPS = ("scan", "clear")
DTC_ORDER = ("stored", "pending", "permanent")
DEMO_NOTE = "Demo adapter: these answers are made up by the tool. No vehicle was asked."


def scan_answered(report: dict) -> bool:
    """True when at least one request of the scan got an answer.

    2026-12-28: the scan logic always returns an 'Engine 0x7E0' module, also
    when nothing on the bus answered. The page must not show that as
    '0 codes, MIL off'. A report that carries 'answered' is taken at its word.
    """
    if report.get("answered") is not None:
        return bool(report["answered"])
    for m in report.get("modules") or []:
        if (m.get("monitor") or {}).get("raw"):
            return True
        if m.get("count"):
            return True
    if (report.get("monitor") or {}).get("raw"):
        return True
    if report.get("freeze_frame"):
        return True
    for v in (report.get("live") or {}).values():
        if v.get("value") is not None:
            return True
    return any((report.get("dtcs") or {}).get(k) for k in DTC_ORDER)


def monitor_answered(mon: dict | None) -> bool:
    """True when the module answered PID 01, so its MIL bit is known."""
    mon = mon or {}
    if mon.get("answered") is not None:
        return bool(mon["answered"])
    return bool(mon.get("raw"))


def mil_state(report: dict) -> str:
    """'on', 'off' or 'unknown', from the MIL bit of PID 01 only.

    2026-12-28: the scan logic also sets its 'mil' flag when a stored code
    exists. That is a guess, not what the vehicle said, so it is not used here.
    """
    seen = False
    monitors = [(m.get("monitor") or {}) for m in report.get("modules") or []]
    monitors.append(report.get("monitor") or {})
    for mon in monitors:
        if not monitor_answered(mon):
            continue
        seen = True
        if mon.get("mil"):
            return "on"
    if report.get("mil_known") is False:
        # Another module said "off", but the engine module did not answer.
        return "unknown"
    return "off" if seen else "unknown"


def _value_line(text: str) -> str:
    """'Name: —' is how the decode marks a PID with no answer."""
    if text.endswith(": —"):
        return text[:-1] + "no answer"
    return text


def _message_row(table: QTableWidget, text: str) -> None:
    """Empty state inside a table, so an empty grid is never ambiguous."""
    table.clearSpans()
    table.setRowCount(1)
    item = QTableWidgetItem(text)
    item.setFlags(Qt.ItemFlag.ItemIsEnabled)
    item.setForeground(Qt.GlobalColor.gray)
    table.setItem(0, 0, item)
    for col in range(1, table.columnCount()):
        table.setItem(0, col, QTableWidgetItem(""))
    table.setSpan(0, 0, 1, table.columnCount())


class ScanPage(QWidget):
    def __init__(self, session, parent=None):
        super().__init__(parent)
        self._s = session
        self._report: dict = {}
        self._report_identity: dict = {}
        self._connected = False
        self._busy = False
        self._op = ""
        self._got_result = False
        self._await_error = False
        self._answered = False
        self._notes: list[str] = []
        self.status_line = ""  # closing text for the window's status bar

        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        body = PageBody()
        outer.addWidget(body)

        body.add_control(title_label("Scan"))
        body.add_control(
            hint_label(
                "OBD-II (J1979) scan of every module that answers on 0x7E8–0x7EF: "
                "stored, pending, and permanent codes, MIL, I/M readiness, freeze frame."
            )
        )

        self.btn_scan = compact_button("Scan", primary=True)
        self.btn_scan.clicked.connect(self._s.run_scan)
        self.btn_clear = compact_button("Clear codes…", danger=True)
        self.btn_clear.clicked.connect(self._clear)
        self.btn_export = compact_button("Export report…")
        self.btn_export.clicked.connect(self._export)
        body.add_control(button_row(self.btn_scan, self.btn_clear, self.btn_export))
        self.why = note_label("")
        body.add_control(self.why)

        summary, slay = group("Summary")
        self.summary = QLabel("Not scanned.")
        self.summary.setWordWrap(True)
        self.summary.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        self.modules = QLabel("Modules appear after a scan.")
        self.modules.setObjectName("muted")
        self.modules.setWordWrap(True)
        self.modules.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        slay.addWidget(self.summary)
        # Warnings of the scan itself, for example a code list that did not
        # arrive complete. Hidden when there are none.
        self.notes = note_label("", "warn")
        self.notes.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        self.notes.setVisible(False)
        self.older = note_label(
            "The adapter was closed after this scan. Scan again for the "
            "vehicle that is connected now.",
            "warn",
        )
        self.older.setVisible(False)
        slay.addWidget(self.older)
        slay.addWidget(self.notes)
        slay.addWidget(self.modules)
        body.add_control(summary)
        body.control_layout.addStretch(1)
        self.activity = ActivityBar()
        body.add_footer(self.activity)

        self.ready_caption = QLabel("Readiness monitors")
        self.ready_caption.setObjectName("fieldName")
        self.ready_table = output_table(["Monitor", "Group", "Status"])
        self.codes_caption = QLabel("Trouble codes")
        self.codes_caption.setObjectName("fieldName")
        self.table = output_table(["Module", "Code", "Status", "Description"])
        self.detail_caption = QLabel("Freeze frame and live values")
        self.detail_caption.setObjectName("fieldName")
        self.detail = output_log(min_height=96)
        self.detail.setPlainText("Freeze frame and live values appear here after a scan.")
        _message_row(self.ready_table, "Readiness monitors appear here after a scan.")
        _message_row(self.table, "Trouble codes appear here after a scan.")
        body.add_output(self.ready_caption, 0)
        body.add_output(self.ready_table, 2)
        body.add_output(self.codes_caption, 0)
        body.add_output(self.table, 3)
        body.add_output(self.detail_caption, 0)
        body.add_output(self.detail, 2)

        QWidget.setTabOrder(self.btn_scan, self.btn_clear)
        QWidget.setTabOrder(self.btn_clear, self.btn_export)
        QWidget.setTabOrder(self.btn_export, self.ready_table)
        QWidget.setTabOrder(self.ready_table, self.table)
        QWidget.setTabOrder(self.table, self.detail)

        session.scan_ready.connect(self._on_scan)
        session.connected_changed.connect(self._on_conn)
        session.busy_changed.connect(self._on_busy)
        session.activity.connect(self._on_activity)
        session.error.connect(self._on_error)
        self._sync()

    def _on_conn(self, ok: bool) -> None:
        if self._connected and not ok and self._report:
            # 2026-12-28: after a change of vehicle the old codes stood next
            # to the new vehicle's VIN with nothing to tell them apart.
            self.older.setVisible(True)
        self._connected = ok
        self._sync()

    def _on_busy(self, busy: bool) -> None:
        self._busy = busy
        if busy and self._s.current_op:
            self._op = self._s.current_op
        self._await_error = busy_elsewhere(self.activity, busy, self._op, OWN_OPS)
        if not busy:
            # 2026-12-28: a scan that raised used to leave the bar moving for
            # ever over the old results. Say that the scan did not finish.
            if self._await_error and not self._got_result:
                self._mark_stale(
                    "Clear codes did not finish."
                    if self._op == "clear"
                    else "The last scan did not finish."
                )
            self._op = ""
        self._sync()

    def _mark_stale(self, why: str) -> None:
        when = (self._report or {}).get("when") or ""
        if self._report:
            self.summary.setText(f"{why} The tables still show the scan from {when}.")
        else:
            self.summary.setText(f"{why} Nothing was read.")
        set_label_role(self.summary, "warn")

    def _on_error(self, msg: str) -> None:
        if self._await_error:
            self._await_error = False
            self.activity.failed(msg)

    def _sync(self) -> None:
        # The op comes from the session's activity messages. Its current_op
        # can already be empty again when a queued signal is handled here.
        scanning = self._busy and self._op in OWN_OPS
        ready = self._connected and not self._busy
        self.btn_scan.setEnabled(ready)
        self.btn_clear.setEnabled(ready)
        self.btn_export.setEnabled(bool(self._report))
        if scanning:
            set_button_role(
                self.btn_scan,
                "active",
                text="Clearing…" if self._op == "clear" else "Scanning…",
            )
        else:
            set_button_role(self.btn_scan, "primary", text="Scan")
        # Say why the buttons are off.
        if not self._connected and not self._busy:
            self.why.setText("Scan and Clear codes are off: no adapter is connected.")
        else:
            self.why.setText("")
        self.why.setVisible(bool(self.why.text()))
        self.btn_export.setToolTip(
            "Save the last scan as a text file. The file includes the VIN."
            if self._report
            else "Off until a scan has been run."
        )
        self.btn_clear.setToolTip(
            "Asks every module to erase its codes. You are asked to confirm first."
        )

    def _on_activity(self, info: dict) -> None:
        text = str(info.get("text") or "")
        op = str(info.get("op") or "")
        if op in OWN_OPS and info.get("active"):
            if self._op != op or self.activity.state != "busy":
                self._got_result = False  # a new scan or clear has started
            if self._op != op:
                self._op = op
                self._sync()
        if op in OWN_OPS and not info.get("active"):
            # 2026-12-28: the session sends these two with pct=100. Neither
            # means the vehicle is clear.
            if text == "Clear not acknowledged":
                self.activity.warn(
                    "Not cleared: no module acknowledged the clear request."
                )
                return
            if text == "Codes cleared":
                self.activity.busy(
                    "Clear acknowledged by at least one module. Scanning again…"
                )
                return
            if text.startswith("Scan complete") and self.status_line:
                # 2026-12-28: the session's closing text counts entries as
                # codes and says "MIL off" when nothing answered. Show what
                # this tab worked out from the report instead.
                if self._answered and not self._notes:
                    self.activity.done(self.status_line)
                else:
                    self.activity.warn(self.status_line)
                return
            if text == "No module answered the scan":
                # 2026-12-28: this session sends no report in that case. The
                # old results must not stand there as if they were new.
                self._got_result = True
                self._mark_stale(
                    "No module answered the last scan. This is not a clean result."
                )
                self.activity.warn("Scan ran, but no module answered. Nothing is known.")
                return
        route_activity(self.activity, info, OWN_OPS)

    def _clear(self) -> None:
        # 2026-12-28: the old box said only "This does not fix the fault" and
        # its default button was Yes. Mode 04 also wipes the freeze frame and
        # resets the readiness monitors.
        if not confirm(
            self,
            "Clear codes",
            "Clear diagnostic trouble codes on every module?",
            "Sends the OBD-II clear request (Mode 04) to every module on the bus.\n\n"
            "It erases stored and pending codes and the freeze frame, and it "
            "resets the readiness monitors to incomplete. The vehicle can fail "
            "an emissions inspection until the monitors have run again.\n\n"
            "Permanent codes are not erased by this request.\n\n"
            "It does not fix the fault. Key ON, engine OFF.",
            proceed="Clear codes",
            cancel="Keep codes",
        ):
            return
        self._s.clear_dtcs()

    def _export(self) -> None:
        if not self._report:
            return
        ensure_user_dirs()
        suggested = str(REPORTS_DIR / "scan_report.txt")
        path, _ = QFileDialog.getSaveFileName(
            self, "Export scan report", suggested, "Text (*.txt)"
        )
        if not path:
            return
        # 2026-12-28: use the identity read at scan time, not whatever vehicle
        # is connected when Export is pressed.
        dest = save_report(self._report, path=Path(path), identity=self._report_identity)
        note = f"Saved report: {short_path(dest)}"
        if self._report_identity.get("vin"):
            note += "  (the file includes the VIN)"
        self.detail.appendPlainText("")
        self.detail.appendPlainText(note)

    def _fill_codes(self, report: dict, answered: bool) -> tuple[int, dict[str, int]]:
        dtcs = report.get("dtcs") or {}
        rows: list[tuple[str, str, str, str]] = []
        per_status: dict[str, int] = {}
        distinct: set[tuple[str, str]] = set()
        # Stored first. The dict arrives in alphabetical order through Qt.
        for status in DTC_ORDER:
            items = dtcs.get(status) or []
            per_status[status] = len(items)
            for item in items:
                ecu = item.get("ecu") or ""
                code = item.get("code") or ""
                distinct.add((ecu, code))
                rows.append((ecu, code, status, item.get("name") or "—"))
        self.table.clearSpans()
        if not rows:
            _message_row(
                self.table,
                "No codes reported by the modules that answered."
                if answered
                else "No answer from the vehicle.",
            )
            return 0, per_status
        self.table.setRowCount(len(rows))
        for i, row in enumerate(rows):
            for col, text in enumerate(row):
                self.table.setItem(i, col, QTableWidgetItem(text))
        fit_columns(self.table)
        return len(distinct), per_status

    def _on_scan(self, report: dict) -> None:
        self._got_result = True
        self.older.setVisible(False)
        self._report = report
        self._report_identity = dict(self._s.last_identity)
        demo = self._s.kind == "demo"
        answered = scan_answered(report)
        n_codes, per_status = self._fill_codes(report, answered)

        when = report.get("when") or ""
        mil = mil_state(report)
        notes = [str(n) for n in report.get("notes") or [] if n] if answered else []
        self._notes = notes
        self.notes.setText("\n".join(notes))
        self.notes.setVisible(bool(notes))
        if not answered:
            # 2026-12-28: was "0 code(s) · MIL off" in green.
            self.summary.setText(
                "No answer from the vehicle. Codes and MIL state are not known."
                + (f"  ·  {when}" if when else "")
            )
            set_label_role(self.summary, "warn")
            self.status_line = "Scan ran, but the vehicle did not answer. Nothing is known."
        else:
            entries = sum(per_status.values())
            parts = ", ".join(f"{per_status.get(k, 0)} {k}" for k in DTC_ORDER)
            mil_text = {
                "on": "MIL ON",
                "off": "MIL off",
                "unknown": "MIL state not reported",
            }[mil]
            self.summary.setText(
                f"{n_codes} code(s) in {entries} entries ({parts})  ·  {mil_text}"
                + (f"  ·  {when}" if when else "")
            )
            if mil == "on":
                role = "bad"
            elif n_codes or notes or mil == "unknown":
                role = "warn"
            else:
                role = "ok"
            set_label_role(self.summary, role)
            self.status_line = (
                f"Scan finished: {n_codes} code(s) in {entries} entries, {mil_text}."
            )
            if notes:
                self.status_line += " The result is not complete. See the notes in Summary."
        self._answered = answered

        mods = report.get("modules") or []
        bits = []
        for m in mods:
            mon = m.get("monitor") or {}
            raw = monitor_answered(mon)
            if not raw and not m.get("count"):
                state = "no answer to the status request"
            else:
                mil_s = (
                    ("MIL ON" if mon.get("mil") else "MIL off")
                    if raw
                    else "MIL state not reported"
                )
                state = f"{m.get('count') or 0} code entries, {mil_s}"
            bits.append(f"{m.get('label')} 0x{m.get('txid', 0):03X}: {state}")
        if not answered:
            self.modules.setText(
                "No module answered. Check that the ignition is on, the adapter "
                "is on the OBD-II CAN pins, and the bit rate is right."
            )
        elif bits:
            self.modules.setText("\n".join(bits))
        else:
            self.modules.setText("No modules answered.")

        mon = report.get("monitor") or {}
        rrows = mon.get("rows") or []
        self.ready_table.clearSpans()
        if rrows:
            self.ready_table.setRowCount(len(rrows))
            for i, rec in enumerate(rrows):
                self.ready_table.setItem(i, 0, QTableWidgetItem(str(rec.get("name") or "")))
                self.ready_table.setItem(i, 1, QTableWidgetItem(str(rec.get("group") or "")))
                self.ready_table.setItem(i, 2, QTableWidgetItem(str(rec.get("status") or "")))
            fit_columns(self.ready_table)
        else:
            _message_row(
                self.ready_table,
                "Readiness status (PID 01) was not reported."
                if answered
                else "No answer from the vehicle.",
            )

        lines: list[str] = []
        if demo:
            lines += [DEMO_NOTE, ""]
        lines += [f"Note: {n}" for n in notes] + ([""] if notes else [])
        if not answered:
            lines.append("Nothing to show: the vehicle did not answer.")
        else:
            ff = report.get("freeze_frame")
            if ff:
                trigger = ff.get("dtc") or "—"
                name = ff.get("name") or ""
                extra = f"  {name}" if name else ""
                lines.append(f"Freeze frame  trigger {trigger}{extra}")
                for v in (ff.get("values") or {}).values():
                    if v.get("text"):
                        lines.append("  " + _value_line(v["text"]))
            else:
                lines.append("No freeze frame reported.")
            live = report.get("live") or {}
            texts = [_value_line(v.get("text") or "") for v in live.values() if v.get("text")]
            lines.append("")
            lines.append("Live values at scan time")
            if texts:
                lines += ["  " + t for t in texts]
            else:
                lines.append("  No live values on this pass.")
        self.detail.setPlainText("\n".join(lines))
        self._sync()
