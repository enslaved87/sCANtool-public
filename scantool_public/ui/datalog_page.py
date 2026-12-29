"""Datalog tab — PID picker on the left, table/chart on the right."""

from __future__ import annotations

import time

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QComboBox,
    QDoubleSpinBox,
    QLabel,
    QListWidget,
    QListWidgetItem,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)

from scantool_public.features.datalog import (
    pid_catalog,
    pid_meta,
    pids_for_preset,
    preset_names,
)
from scantool_public.paths import LOGS_DIR, ensure_user_dirs
from scantool_public.prefs import load_prefs, save_prefs
from scantool_public.ui.chart import LiveChart
from scantool_public.ui.widgets import (
    OP_LABELS,
    ActivityBar,
    PageBody,
    button_row,
    compact_button,
    fit_columns,
    hint_label,
    note_label,
    output_table,
    set_button_role,
    set_label_role,
    short_path,
    title_label,
)

CHART_TRACES = 4
DEMO_NOTE = "Demo adapter: the values are made up by the tool."


def value_text(text: str) -> str:
    """'Engine RPM: 902 rpm' -> '902 rpm'. '—' (no answer) -> 'no answer'.

    2026-12-28: the Value column used to hold the whole 'name: value' text in
    a 100 px cell, so the number itself was cut off.
    """
    if not text or text == "—":
        return "no answer"
    value = text.split(": ", 1)[1] if ": " in text else text
    return "no answer" if value.strip() == "—" else value


class DatalogPage(QWidget):
    def __init__(self, session, parent=None):
        super().__init__(parent)
        self._s = session
        self._running = False
        self._connected = False
        self._busy = False
        self._hydrating = True
        self._file = ""
        self._rows = 0
        self._t_first = 0.0
        self._t_last = 0.0
        self._asked_hz = 0.0
        self._await_error = False
        prefs = load_prefs()

        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        body = PageBody()
        outer.addWidget(body)

        body.add_control(title_label("Datalog"))
        body.add_control(
            hint_label(
                "Tick channels, set a rate, and record a CSV file. Mark writes an "
                f"event row into the file. The chart draws the first {CHART_TRACES} "
                "ticked channels."
            )
        )

        self.preset = QComboBox()
        self.preset.setAccessibleName("Preset")
        self.preset.setMaximumWidth(140)
        for name in preset_names():
            # Shown capitalised; the stored value is the catalogue name.
            self.preset.addItem(name[:1].upper() + name[1:], name)
        want_preset = str(prefs.get("datalog_preset") or "engine")
        idx = self.preset.findData(want_preset)
        if idx >= 0:
            self.preset.setCurrentIndex(idx)
        self.preset.currentIndexChanged.connect(self._on_preset)
        self.hz = QDoubleSpinBox()
        self.hz.setAccessibleName("Rate")
        self.hz.setRange(0.5, 20.0)
        self.hz.setDecimals(1)
        self.hz.setSingleStep(0.5)
        self.hz.setSuffix(" Hz")
        self.hz.setValue(float(prefs.get("datalog_hz") or 5.0))
        self.hz.setMaximumWidth(96)
        # 2026-12-28: the box was labelled "Hz" as if it were the logging rate.
        # The session asks each channel in turn, so it is an upper limit.
        self.hz.setToolTip(
            "Upper limit. The tool asks each ticked channel in turn, so the "
            "real rate can be lower. The measured rate is shown while logging."
        )
        preset_lbl = QLabel("Preset")
        preset_lbl.setBuddy(self.preset)
        rate_lbl = QLabel("Rate (max)")
        rate_lbl.setBuddy(self.hz)
        rate_lbl.setToolTip(self.hz.toolTip())
        body.add_control(button_row(preset_lbl, self.preset, rate_lbl, self.hz, spacing=8))

        self.btn_start = compact_button("Start log", primary=True)
        self.btn_start.clicked.connect(self._start)
        self.btn_stop = compact_button("Stop")
        self.btn_stop.clicked.connect(self._s.stop_datalog)
        self.btn_mark = compact_button("Mark")
        self.btn_mark.clicked.connect(self._mark)
        body.add_control(button_row(self.btn_start, self.btn_stop, self.btn_mark))

        self.plist = QListWidget()
        self.plist.setAccessibleName("Channels")
        self.plist.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOn)
        self.plist.setMinimumHeight(132)
        catalog = pid_catalog().get("pids") or {}
        for hex_pid, spec in catalog.items():
            units = str(spec.get("units") or "")
            unit_s = f"  ({units})" if units else ""
            item = QListWidgetItem(f"{hex_pid}  {spec.get('name') or ''}{unit_s}")
            item.setData(32, hex_pid)
            item.setCheckState(Qt.CheckState.Unchecked)
            self.plist.addItem(item)
        self.plist.itemChanged.connect(self._on_ticks)
        body.add_control(self.plist)
        body.control_layout.setStretch(body.control_layout.count() - 1, 1)

        self.count_lbl = note_label("")
        body.add_control(self.count_lbl)
        self.path_lbl = note_label("")
        self.path_lbl.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        body.add_control(self.path_lbl)
        self.activity = ActivityBar()
        body.add_footer(self.activity)

        self.table = output_table(["PID", "Channel", "Value"])
        self.chart = LiveChart()
        body.add_output(self.table, 3)
        body.add_output(self.chart, 2)

        QWidget.setTabOrder(self.preset, self.hz)
        QWidget.setTabOrder(self.hz, self.btn_start)
        QWidget.setTabOrder(self.btn_start, self.btn_stop)
        QWidget.setTabOrder(self.btn_stop, self.btn_mark)
        QWidget.setTabOrder(self.btn_mark, self.plist)
        QWidget.setTabOrder(self.plist, self.table)

        session.datalog_row.connect(self._on_row)
        session.datalog_stopped.connect(self._on_stop)
        session.connected_changed.connect(self._on_conn)
        session.busy_changed.connect(self._on_busy)
        session.error.connect(self._on_error)
        self._hydrating = True
        self._apply_preset(self._preset_name())
        self._hydrating = False
        self._on_ticks()
        self._sync()

    # --- small helpers
    def _preset_name(self) -> str:
        return str(self.preset.currentData() or self.preset.currentText())

    def _note(self, text: str, role: str = "muted") -> None:
        self.path_lbl.setText(text)
        set_label_role(self.path_lbl, role)
        self.path_lbl.setVisible(bool(text))

    def _on_ticks(self, *_args) -> None:
        n = len(self._checked())
        total = self.plist.count()
        self.count_lbl.setText(f"{n} of {total} channels ticked.")

    def _on_preset(self, *_args) -> None:
        name = self._preset_name()
        self._apply_preset(name)
        if not self._hydrating:
            save_prefs({"datalog_preset": name})

    def _on_conn(self, ok: bool) -> None:
        self._connected = ok
        if not ok and self._running:
            # The session closes the CSV when the adapter closes (E92 read,
            # write, or Disconnect) and sends no stop signal.
            self._running = False
            self.chart.set_waiting(False)
            self._note(
                f"Logging stopped: the adapter was closed. {self._rows} row(s) are in "
                f"{short_path(self._file)}",
                "warn",
            )
            self.activity.warn("Logging stopped: the adapter was closed.")
        self._sync()

    def _on_busy(self, busy: bool) -> None:
        self._busy = busy
        if busy and not self._running:
            op = self._s.current_op
            if op:
                self.activity.other(
                    f"Busy: {OP_LABELS.get(op, op)}. Start log is off until it ends."
                )
        elif not busy and self.activity.state == "other":
            self.activity.idle()
        self._sync()

    def _on_error(self, msg: str) -> None:
        if self._await_error:
            self._await_error = False
            self.activity.failed(f"Log did not start: {msg}")

    def _sync(self) -> None:
        self.btn_start.setEnabled(self._connected and not self._running and not self._busy)
        self.btn_stop.setEnabled(self._running)
        self.btn_mark.setEnabled(self._running)
        # 2026-12-28: channel set and rate are fixed once a log starts. The
        # controls stayed live before, so ticking a channel looked as if it
        # joined the running log. It did not.
        self.plist.setEnabled(not self._running)
        self.preset.setEnabled(not self._running)
        self.hz.setEnabled(not self._running)
        if self._running:
            set_button_role(self.btn_start, "active", text="Logging…")
        else:
            set_button_role(self.btn_start, "primary", text="Start log")
        if self._running:
            self.btn_start.setToolTip("A log is running. Stop it first.")
        elif not self._connected:
            self.btn_start.setToolTip("Off: no adapter is connected.")
        elif self._busy:
            self.btn_start.setToolTip("Off: another job is running.")
        else:
            self.btn_start.setToolTip("Start recording the ticked channels to a new CSV file.")
        off = "" if self._running else "Off: no log is running. "
        self.btn_stop.setToolTip(off + "Stops the log and closes the CSV file.")
        self.btn_mark.setToolTip(
            off + "Writes a numbered MARK row into the CSV and a dashed line on the chart."
        )
        if not self._connected and not self._running and not self.path_lbl.text():
            self._note("Start log is off: no adapter is connected.")
        elif self._connected and self.path_lbl.text().startswith("Start log is off"):
            self._note("")

    def _checked(self) -> list[str]:
        out = []
        for i in range(self.plist.count()):
            item = self.plist.item(i)
            if item.checkState() == Qt.CheckState.Checked:
                out.append(str(item.data(32)))
        return out

    def _apply_preset(self, name: str) -> None:
        want = set(pids_for_preset(name))
        for i in range(self.plist.count()):
            item = self.plist.item(i)
            pid = str(item.data(32))
            item.setCheckState(
                Qt.CheckState.Checked if pid in want else Qt.CheckState.Unchecked
            )

    def _start(self) -> None:
        ensure_user_dirs()
        pids = self._checked()
        if not pids:
            self._note("Tick at least one PID, or pick a preset.", "warn")
            return
        ts = time.strftime("%Y%m%d-%H%M%S")
        path = LOGS_DIR / f"datalog_{ts}.csv"
        hz = float(self.hz.value())
        save_prefs({"datalog_hz": hz, "datalog_preset": self._preset_name()})
        self._s.start_datalog(pids, hz, path)
        self._running = True
        self._file = str(path)
        self._rows = 0
        self._t_first = 0.0
        self._t_last = 0.0
        self._asked_hz = hz
        self._await_error = False
        # 2026-12-28: shown relative to the home folder, not as a full path
        # with the Windows account name in it.
        self._note(f"Recording to {short_path(path)}")
        self.activity.busy("Log started. Waiting for the first sweep…")
        self._sync()
        self.table.clearSpans()
        self.table.setRowCount(len(pids))
        meta = {p: pid_meta(p) for p in pids}
        names = {p: str(meta[p].get("name") or "") for p in pids}
        units = {p: str(meta[p].get("units") or "") for p in pids}
        for i, p in enumerate(pids):
            self.table.setItem(i, 0, QTableWidgetItem(p))
            self.table.setItem(i, 1, QTableWidgetItem(names[p]))
            self.table.setItem(i, 2, QTableWidgetItem("waiting"))
        fit_columns(self.table)
        self.chart.reset(pids[:CHART_TRACES], names, units)

    def _mark(self) -> None:
        self._s.mark_event("")

    def _on_row(self, row: dict) -> None:
        if row.get("event"):
            ts = float(row.get("ts") or time.time())
            self.chart.add_mark(ts)
            self._note(f"Marked {row['event']} in {short_path(self._file)}")
            return
        values = row.get("values") or {}
        texts = row.get("texts") or {}
        for i in range(self.table.rowCount()):
            item = self.table.item(i, 0)
            pid = item.text() if item else ""
            text = value_text(str(texts.get(pid) or ""))
            cell = self.table.item(i, 2)
            if cell is None:
                self.table.setItem(i, 2, QTableWidgetItem(text))
            elif cell.text() != text:
                cell.setText(text)
        ts = float(row.get("ts") or time.time())
        self.chart.add_row(ts, values)
        if not self._running:
            return
        self._rows += 1
        if self._rows == 1:
            self._t_first = ts
        self._t_last = ts
        answered = sum(1 for v in values.values() if v is not None)
        span = self._t_last - self._t_first
        rate = f"{(self._rows - 1) / span:.1f} rows/s measured" if span > 0 else "rate not measured yet"
        line = f"Logging: {self._rows} row(s), {rate} (limit {self._asked_hz:g} Hz)."
        if values and answered == 0:
            # 2026-12-28: rows with no answers are still written to the CSV as
            # empty cells. Say so instead of looking like a healthy log.
            self.activity.warn(
                line + " No channel answered in the last sweep. Empty cells are being written."
            )
        else:
            if self._s.kind == "demo":
                line += " " + DEMO_NOTE
            self.activity.busy(line)

    def _on_stop(self, path: str) -> None:
        was_running = self._running
        self._running = False
        self.chart.set_waiting(False)
        self._sync()
        if path:
            self._file = path
            text = f"Log stopped. {self._rows} row(s) saved to {short_path(path)}"
            if self._rows == 0:
                text = f"Log stopped. No rows were recorded. File: {short_path(path)}"
                self._note(text, "warn")
                self.activity.warn("Log stopped with no rows.")
            else:
                self._note(text)
                self.activity.done(f"Log stopped. {self._rows} row(s) saved.")
        else:
            self._note("Log did not start.", "bad")
            self.activity.failed("Log did not start.")
            self._await_error = was_running
