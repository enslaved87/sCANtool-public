"""Identity tab — VIN and split calibration IDs."""

from __future__ import annotations

import time

from PySide6.QtCore import Qt
from PySide6.QtWidgets import QFormLayout, QLabel, QVBoxLayout, QWidget

from scantool_public.ui.widgets import (
    ActivityBar,
    PageBody,
    busy_elsewhere,
    button_row,
    compact_button,
    group,
    hint_label,
    note_label,
    output_log,
    route_activity,
    set_button_role,
    set_label_role,
    title_label,
)

OWN_OPS = ("identity", "connect")
NOT_READ = "—"
# 2026-12-28: after a probe an empty field used to keep the dash it had before
# any probe. The two cases now read differently.
NOT_REPORTED = "not reported"
DEMO_NOTE = "Demo adapter: these values are made up by the tool. No vehicle was asked."


class IdentityPage(QWidget):
    def __init__(self, session, parent=None):
        super().__init__(parent)
        self._s = session
        self._connected = False
        self._busy = False
        self._op = ""
        self._await_error = False

        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        body = PageBody()
        outer.addWidget(body)

        body.add_control(title_label("Identity"))
        body.add_control(
            hint_label(
                "Reads the VIN, calibration IDs, and ECU name with OBD-II Mode 09, "
                "plus module voltage and engine speed. Each calibration ID is "
                "listed as the module reports it. The tool does not make an OS "
                "number out of them."
            )
        )

        self.btn = compact_button("Probe", primary=True)
        self.btn.setToolTip("Ask the engine module (0x7E0) for its identity again.")
        self.btn.clicked.connect(self._s.probe_identity)
        body.add_control(button_row(self.btn))
        self.why = note_label("")
        body.add_control(self.why)

        box, form_host = group("Module")
        form = QFormLayout()
        form.setContentsMargins(0, 0, 0, 0)
        form.setHorizontalSpacing(14)
        form.setVerticalSpacing(6)
        form.setLabelAlignment(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignTop)
        self.vin = QLabel(NOT_READ)
        self.cal = QLabel(NOT_READ)
        self.name = QLabel(NOT_READ)
        self.volt = QLabel(NOT_READ)
        self.rpm = QLabel(NOT_READ)
        self.cvn = QLabel(NOT_READ)
        for label, w, tip in (
            ("VIN", self.vin, "Mode 09 PID 02. If that is not answered, the GM VIN request."),
            ("Calibration IDs", self.cal, "Mode 09 PID 04, one line per ID."),
            (
                "CVN reply (raw hex)",
                self.cvn,
                "Mode 09 PID 06 answer as hex bytes, as stored in the module. Not decoded.",
            ),
            ("ECU name", self.name, "Mode 09 PID 0A."),
            ("Module voltage", self.volt, "Mode 01 PID 42, control module voltage."),
            ("Engine speed", self.rpm, "Mode 01 PID 0C at the moment of the probe."),
        ):
            w.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
            w.setWordWrap(True)
            w.setToolTip(tip)
            name = QLabel(label)
            name.setObjectName("fieldName")
            name.setToolTip(tip)
            form.addRow(name, w)
        form_host.addLayout(form)
        self.note = QLabel("")
        self.note.setObjectName("muted")
        self.note.setWordWrap(True)
        self.note.setVisible(False)
        form_host.addWidget(self.note)
        body.add_control(box)
        body.control_layout.addStretch(1)
        self.activity = ActivityBar()
        body.add_footer(self.activity)

        self.log = output_log()
        self.log.setPlainText("The last probe result is also listed here.")
        body.add_output(self.log, 1)

        session.identity_ready.connect(self._on_id)
        session.connected_changed.connect(self._on_conn)
        session.busy_changed.connect(self._on_busy)
        session.activity.connect(self._on_activity)
        session.error.connect(self._on_error)
        self._sync()

    def _set_note(self, text: str, role: str = "muted") -> None:
        self.note.setText(text)
        set_label_role(self.note, role)
        self.note.setVisible(bool(text))

    def _on_conn(self, ok: bool) -> None:
        self._connected = ok
        if not ok and not self._s.last_identity:
            for w in (self.vin, self.cal, self.name, self.volt, self.rpm, self.cvn):
                w.setText(NOT_READ)
            self._set_note("")
        self._sync()

    def _on_busy(self, busy: bool) -> None:
        self._busy = busy
        if busy and self._s.current_op:
            self._op = self._s.current_op
        self._await_error = busy_elsewhere(self.activity, busy, self._op, OWN_OPS)
        if not busy:
            self._op = ""
        self._sync()

    def _on_error(self, msg: str) -> None:
        if self._await_error:
            self._await_error = False
            self.activity.failed(msg)

    def _sync(self) -> None:
        probing = self._busy and self._op in OWN_OPS
        self.btn.setEnabled(self._connected and not self._busy)
        if probing:
            set_button_role(self.btn, "active", text="Probing…")
        else:
            set_button_role(self.btn, "primary", text="Probe")
        if not self._connected and not self._busy:
            self.why.setText("Probe is off: no adapter is connected.")
        else:
            self.why.setText("")
        self.why.setVisible(bool(self.why.text()))

    def _on_activity(self, info: dict) -> None:
        text = str(info.get("text") or "")
        op = str(info.get("op") or "")
        if op in OWN_OPS and info.get("active") and self._op != op:
            self._op = op
            self._sync()
        if (
            op in OWN_OPS
            and not info.get("active")
            and text == "No identity reply"
        ):
            # 2026-12-28: the session sends this with pct=100. Nothing was read.
            self.activity.warn("No identity reply: the vehicle did not answer.")
            return
        route_activity(self.activity, info, OWN_OPS)

    def _on_id(self, info: dict) -> None:
        self.vin.setText(info.get("vin") or NOT_REPORTED)
        cals = info.get("cal_ids") or []
        if cals:
            self.cal.setText("\n".join(cals))
        else:
            self.cal.setText(info.get("cal_id") or NOT_REPORTED)
        self.name.setText(info.get("ecu_name") or NOT_REPORTED)
        v = info.get("voltage_v")
        self.volt.setText(f"{v:.2f} V" if isinstance(v, (int, float)) else NOT_REPORTED)
        r = info.get("rpm")
        # 2026-12-28: the number had no unit.
        self.rpm.setText(f"{r:.0f} rpm" if isinstance(r, (int, float)) else NOT_REPORTED)
        self.cvn.setText(info.get("cvn") or NOT_REPORTED)

        got_any = bool(
            info.get("vin")
            or cals
            or info.get("cal_id")
            or info.get("ecu_name")
            or isinstance(v, (int, float))
            or isinstance(r, (int, float))
            or info.get("cvn")
        )
        demo = self._s.kind == "demo"
        if not got_any:
            self._set_note(
                "The vehicle did not answer any identity request. Check that the "
                "ignition is on and the bit rate is right.",
                "warn",
            )
        elif demo:
            self._set_note(DEMO_NOTE, "warn")
        else:
            self._set_note("")

        lines = [f"Identity read at {time.strftime('%H:%M:%S')}"]
        if demo and got_any:
            lines.append(DEMO_NOTE)
        lines += [
            f"VIN              {self.vin.text()}",
            f"Calibration IDs  {self.cal.text().replace(chr(10), ' · ')}",
            f"ECU name         {self.name.text()}",
            f"CVN reply (hex)  {self.cvn.text()}",
            f"Module voltage   {self.volt.text()}",
            f"Engine speed     {self.rpm.text()}",
        ]
        if not got_any:
            lines.append("The vehicle did not answer any identity request.")
        self.log.setPlainText("\n".join(lines))
