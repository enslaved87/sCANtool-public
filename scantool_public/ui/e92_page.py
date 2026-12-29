"""E92 full-read tab — early/late, read kernel only."""

from __future__ import annotations

from PySide6.QtCore import Qt, QTimer
from PySide6.QtWidgets import (
    QCheckBox,
    QLabel,
    QMessageBox,
    QVBoxLayout,
    QWidget,
)

from scantool_public.features.e92_read import kernel_present
from scantool_public.paths import READ_KERNEL, READS_DIR
from scantool_public.ui.widgets import (
    ActivityBar,
    PageBody,
    busy_elsewhere,
    button_row,
    compact_button,
    confirm,
    group,
    hint_label,
    note_label,
    output_log,
    route_activity,
    set_button_role,
    set_label_role,
    short_path,
    title_label,
)

OWN_OPS = ("e92_read", "e92_shadow")
# Share of the bar given to the read itself. The rest is the reset to stock
# software and the reconnect, which have no measured progress.
READ_SHARE = 0.95
# The reader always skips the two 8-byte ECC holes of a full read.
EXPECTED_SKIPS = 2


def ecm_answered(info: dict | None) -> bool:
    """True when an identity probe got anything back from the vehicle."""
    info = info or {}
    return bool(
        (info.get("vin") or "").strip()
        or info.get("cal_ids")
        or info.get("ecu_name")
        or isinstance(info.get("voltage_v"), (int, float))
    )


def skipped_text(skipped: int, *, shadow: bool) -> str:
    """Line about blocks that were not read, or ''.

    2026-12-28: they hold FF in the file, so it is not byte-for-byte the chip.
    """
    if skipped <= 0:
        return ""
    holes = "the 8-byte ECC holes at 0x1FFF8 and 0x2FFF8"
    if not shadow and skipped == EXPECTED_SKIPS:
        return f"\n{skipped} blocks were not read and hold FF: {holes}. This is expected."
    more = "" if shadow else f" Only two are expected ({holes})."
    return (
        f"\n{skipped} block(s) were not read and hold FF in the file.{more} "
        "The file is not a complete dump. Do not write it to an ECU."
    )


def read_progress_pct(info: dict, *, verify_double: bool) -> int:
    """Whole-job percentage for one progress report of the reader.

    2026-12-28: the reader counts each pass from 0 to 100. With the second
    read on, the bar hit 100 % half way, and in every case it was full before
    the ECM had been reset and the adapter reopened. The value returned here
    never reaches 100; only a finished job fills the bar.
    """
    try:
        pct = max(0, min(100, int(info.get("pct") or 0)))
    except (TypeError, ValueError):
        pct = 0
    phase = str(info.get("phase") or "read")
    if "shadow" in phase or not verify_double:
        return min(99, int(pct * READ_SHARE))
    half = READ_SHARE / 2
    if phase == "verify":
        return min(99, int(100 * half + pct * half))
    return min(99, int(pct * half))


class E92Page(QWidget):
    def __init__(self, session, parent=None):
        super().__init__(parent)
        self._s = session
        self._busy = False
        self._connected = False
        self._op = ""
        self._job_open = False
        self._verify_double = False
        self._read_started = False
        self._post_identity: dict | None = None
        self._drops = 0  # times the adapter was reported closed
        self._drops_at_start = 0
        self._pct: int | None = None
        self._await_error = False
        self.status_line = ""  # closing text for the window's status bar

        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        body = self._body = PageBody()
        outer.addWidget(body)

        body.add_control(title_label("E92 full read"))
        # 2026-12-28: the hint called the read kernel "proven". The release
        # notes support that for LATE hardware only, so the word is gone and
        # the line below says what was run.
        hint = hint_label(
            "Reads the whole 4 MiB flash of a GM E92 engine computer (EARLY or "
            "LATE type) to a .bin file, or the 16 KiB shadow block that holds "
            "the flash password (NVPWD). The tool loads its own read kernel "
            "into the ECM's RAM, reads, then resets the ECM to its stock "
            "software. Needs a raw CAN adapter. Serial OBD dongles cannot do this."
        )
        hint.setToolTip(
            "EARLY modules use a 2-byte security seed (algorithm 513). "
            "LATE modules use a 5-byte seed (algorithm 146)."
        )
        body.add_control(hint)
        tested = hint_label(
            "Tested, per the release notes: this kernel version was run on a "
            "LATE ECM on the bench and in a car. For EARLY it was checked by "
            "replaying an earlier EARLY dump, not on an EARLY ECM."
        )
        self.tested_lbl = tested
        body.add_control(tested)

        ok_kernel = kernel_present()
        k = QLabel(
            f"Read kernel: {'ready (SCPB-R2e)' if ok_kernel else 'missing'} · {READ_KERNEL.name}"
        )
        k.setWordWrap(True)
        if not ok_kernel:
            k.setObjectName("bad")
        body.add_control(k)
        dest = note_label(f"Saves to {short_path(READS_DIR)}")
        dest.setToolTip(str(READS_DIR))
        body.add_control(dest)

        pf, play = group("Preflight")
        self.pf_tools = QCheckBox("Other scan tools unplugged")
        self.pf_key = QCheckBox("Key ON, engine OFF")
        self.verify = QCheckBox("Read twice and compare (about 14 min instead of 7)")
        self.verify.setToolTip("Option. It is not needed to enable the buttons.")
        self.pf_tools.stateChanged.connect(self._sync)
        self.pf_key.stateChanged.connect(self._sync)
        play.addWidget(self.pf_tools)
        play.addWidget(self.pf_key)
        play.addWidget(self.verify)
        body.add_control(pf)

        self.btn_read = compact_button("Full read", primary=True)
        self.btn_read.clicked.connect(self._start)
        self.btn_shadow = compact_button("Shadow password")
        self.btn_shadow.setToolTip(
            "Read 16 KiB shadow flash and show NVPWD (censorship password). Read-only."
        )
        self.btn_shadow.clicked.connect(self._start_shadow)
        self.btn_cancel = compact_button("Cancel", danger=True)
        self.btn_cancel.clicked.connect(self._s.cancel_e92_read)
        body.add_control(button_row(self.btn_read, self.btn_shadow, self.btn_cancel))
        self.why = note_label("")
        body.add_control(self.why)

        self.nvpwd_lbl = QLabel("Shadow NVPWD: not read yet.")
        self.nvpwd_lbl.setObjectName("muted")
        self.nvpwd_lbl.setWordWrap(True)
        self.nvpwd_lbl.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        body.add_control(self.nvpwd_lbl)
        body.control_layout.addStretch(1)

        self.activity = ActivityBar()
        body.add_footer(self.activity)

        self.log = output_log()
        self.log.setPlaceholderText("The read log appears here.")
        body.add_output(self.log, 1)

        QWidget.setTabOrder(self.pf_tools, self.pf_key)
        QWidget.setTabOrder(self.pf_key, self.verify)
        QWidget.setTabOrder(self.verify, self.btn_read)
        QWidget.setTabOrder(self.btn_read, self.btn_shadow)
        QWidget.setTabOrder(self.btn_shadow, self.btn_cancel)
        QWidget.setTabOrder(self.btn_cancel, self.log)

        session.log_line.connect(self._append)
        session.e92_progress.connect(self._on_prog)
        session.e92_done.connect(self._on_done)
        session.connected_changed.connect(self._on_conn)
        session.busy_changed.connect(self._on_busy)
        session.activity.connect(self._on_activity)
        session.identity_ready.connect(self._on_identity)
        session.error.connect(self._on_error)
        self._connected = False
        self._sync()

    def _open_job(self) -> None:
        """A read of this tab has started. Called from the Start handlers, and
        from the session signals as a fallback. The session's current_op is
        not read for this: by the time a queued signal arrives here, a job
        that failed at once is already over and current_op is empty."""
        if self._job_open:
            return
        self._job_open = True
        self._read_started = False
        self._post_identity = None
        self._pct = None
        # Opened late and already closed: that close belongs to this job.
        self._drops_at_start = self._drops - (0 if self._connected else 1)
        # Keep Cancel in view on a short screen, where the column scrolls.
        QTimer.singleShot(0, self, lambda: self._body.scroll.ensureWidgetVisible(self.btn_cancel))

    def job_running(self) -> bool:
        """A read was started here and has not reported a result yet."""
        return self._job_open

    @property
    def _bus_released(self) -> bool:
        return self._drops > self._drops_at_start

    def _on_busy(self, busy: bool) -> None:
        self._busy = busy
        if busy:
            self._op = self._s.current_op
            if self._op in OWN_OPS:
                self._open_job()
        self._await_error = busy_elsewhere(self.activity, busy, self._op, OWN_OPS)
        if not busy:
            self._job_open = False
            self._op = ""
        self._sync()

    def _on_error(self, msg: str) -> None:
        if self._await_error:
            self._await_error = False
            self.activity.failed(msg)

    def _on_conn(self, ok: bool) -> None:
        self._connected = ok
        if not ok:
            self._drops += 1
        self._sync()

    def _on_identity(self, info: dict) -> None:
        # The identity probe that runs when the adapter is reopened after a read.
        if self._job_open:
            self._post_identity = dict(info or {})

    def _reading(self) -> bool:
        return self._busy and (self._job_open or self._s.current_op in OWN_OPS)

    def _why_off(self) -> str:
        if self._busy:
            return ""
        kind = self._s.kind
        if not self._connected:
            return "Full read and Shadow password are off: no adapter is connected."
        if kind == "demo":
            return "Off: the demo adapter has no vehicle behind it."
        if kind == "elm327":
            return "Off: a serial OBD dongle can not load the read kernel. Use a raw CAN adapter."
        if not (self.pf_tools.isChecked() and self.pf_key.isChecked()):
            return "Off: tick the first two Preflight boxes."
        return ""

    def _sync(self) -> None:
        raw = self._connected and self._s.kind not in ("demo", "elm327")
        ready = raw and self.pf_tools.isChecked() and self.pf_key.isChecked()
        reading = self._reading()
        self.btn_read.setEnabled(ready and not self._busy)
        self.btn_shadow.setEnabled(ready and not self._busy)
        self.btn_cancel.setEnabled(reading)
        self.btn_cancel.setToolTip(
            "Asks the read to stop at the next block. The tool then resets the "
            "ECM to its stock software. Do not key-off until it says the ECM "
            "answered again."
            if reading
            else "Off: no read is running."
        )
        if reading and self._s.current_op == "e92_shadow":
            set_button_role(self.btn_shadow, "active", text="Reading…")
            set_button_role(self.btn_read, "primary", text="Full read")
        elif reading:
            set_button_role(self.btn_read, "active", text="Reading…")
            set_button_role(self.btn_shadow, "", text="Shadow password")
        else:
            set_button_role(self.btn_read, "primary", text="Full read")
            set_button_role(self.btn_shadow, "", text="Shadow password")
        why = self._why_off()
        self.why.setText(why)
        self.why.setVisible(bool(why))

    def _start(self) -> None:
        if not (self.pf_tools.isChecked() and self.pf_key.isChecked()):
            return
        if self._s.kind in ("demo", "elm327") or not self._connected:
            QMessageBox.information(
                self,
                "Need raw CAN",
                "Connect a raw CAN adapter. Demo and serial OBD cannot dump flash.",
            )
            return
        twice = self.verify.isChecked()
        if not confirm(
            self,
            "Start full read",
            "Start a full read of the ECM?",
            "The tool loads its read kernel into the ECM's RAM and reads 4 MiB of flash"
            + (", twice. About 14 minutes." if twice else ". About 7 minutes.")
            + "\n\nKey ON, engine OFF. Do not key-off until this tab says the ECM "
            "answered again on its stock software.\n\n"
            "The other tabs can not talk to the vehicle while the read runs.",
            proceed="Start read",
        ):
            return
        self._verify_double = twice
        self._open_job()
        self.activity.busy("Starting full read…")
        self._s.e92_full_read(verify_double=twice)

    def _start_shadow(self) -> None:
        if not (self.pf_tools.isChecked() and self.pf_key.isChecked()):
            return
        if self._s.kind in ("demo", "elm327") or not self._connected:
            QMessageBox.information(
                self,
                "Need raw CAN",
                "Connect a raw CAN adapter. Demo and serial OBD cannot read shadow.",
            )
            return
        if not confirm(
            self,
            "Read shadow password",
            "Read the shadow block and show the flash password?",
            "The tool loads its read kernel into the ECM's RAM and reads 16 KiB "
            "of shadow flash.\n\n"
            "This only reads NVPWD (censorship password). It does not write it.\n\n"
            "Key ON, engine OFF. Do not key-off until this tab says the ECM "
            "answered again on its stock software.",
            proceed="Start read",
        ):
            return
        self._verify_double = False
        self._open_job()
        self.activity.busy("Starting shadow read…")
        self._s.e92_shadow_read()

    def _append(self, line: str) -> None:
        self.log.appendPlainText(line)

    def _on_activity(self, info: dict) -> None:
        op = str(info.get("op") or "")
        if op not in OWN_OPS:
            route_activity(self.activity, info, OWN_OPS)
            return
        if info.get("active"):
            self._open_job()
        if not self._job_open:
            # After the result. _on_done has already set the final line; the
            # session's own closing text adds nothing and can overstate it.
            return
        text = str(info.get("text") or "")
        if text.startswith(("Full read (", "Shadow read  ")):
            return  # the reader's progress line; _on_prog shows it
        # A log line, or a step of the reconnect. The job is still open, so it
        # is shown as running whatever pct the session sent with it.
        self.activity.busy(text, self._pct if self._read_started else None)

    def _on_prog(self, info: dict) -> None:
        phase = str(info.get("phase") or "read")
        addr = int(info.get("addr") or 0)
        got = int(info.get("bytes") or 0)
        if not got and not int(info.get("pct") or 0):
            return  # unlock / kernel upload: nothing read yet, keep the log line
        self._read_started = True
        overall = read_progress_pct(info, verify_double=self._verify_double)
        if "shadow" in phase:
            label = "Reading shadow block"
        elif self._verify_double:
            label = f"Reading flash, pass {'2' if phase == 'verify' else '1'} of 2"
        else:
            label = "Reading flash"
        self._pct = overall
        self.activity.busy(f"{label}: 0x{addr:06X}", overall)

    def _back_text(self, result: dict) -> tuple[bool, str]:
        """Whether the ECM was heard after the job, and the sentence for it."""
        if not self._bus_released:
            # Refused before the adapter was handed over. Nothing was sent.
            return True, "The read did not start. The adapter stayed open."
        if not result.get("reconnected"):
            return False, (
                "The adapter could not be reopened, so the tool can not confirm "
                "the ECM is back on its stock software. Press Connect to check."
            )
        if ecm_answered(self._post_identity):
            return True, "The adapter was reopened and the ECM answered the identity request."
        return False, (
            "The adapter was reopened, but the ECM did not answer the identity "
            "request. The tool can not confirm it is back on its stock software. "
            "Try Probe on the Identity tab."
        )

    def _on_done(self, result: dict) -> None:
        self._job_open = False
        back, back_text = self._back_text(result)
        shadow = result.get("region") == "shadow"
        skipped = int(result.get("skipped_blocks") or 0)
        if result.get("ok"):
            path = short_path(result.get("path"))
            if shadow:
                pwd = result.get("nvpwd_hex") or ""
                klass = str(result.get("nvpwd_class") or "").replace("_", " ")
                if pwd:
                    self.nvpwd_lbl.setText(
                        f"Shadow NVPWD: {pwd}" + (f"  ({klass})" if klass else "")
                    )
                    set_label_role(self.nvpwd_lbl, "ok")
                else:
                    self.nvpwd_lbl.setText(
                        "Shadow NVPWD: the block was read, but the password could "
                        "not be found in it."
                    )
                    set_label_role(self.nvpwd_lbl, "warn")
                head = f"Shadow block saved: {path}"
            else:
                head = f"Read saved: {path}"
                if result.get("os_id"):
                    head += f"  ·  OS/CAL tag {result.get('os_id')}"
            head += skipped_text(skipped, shadow=shadow)
            holed = skipped > (0 if shadow else EXPECTED_SKIPS)
            msg = f"{head}\n{back_text}"
            # 2026-12-28: a saved file with a silent ECM used to show a full
            # bar and "Read saved". The bar is full only when the ECM was heard.
            if back and not holed:
                self.activity.done(msg)
            else:
                self.activity.warn(msg)
            self.status_line = (
                "Read saved with unread blocks. Do not write that file."
                if holed
                else "Read saved."
            ) + (
                " The ECM answered afterwards."
                if back
                else " The ECM has not been heard since."
            )
            self._append(msg)
        else:
            err = result.get("error") or ("shadow read failed" if shadow else "read failed")
            head = f"{'Shadow read' if shadow else 'Read'} failed"
            msg = err if err.lower().startswith(head.lower()) else f"{head}: {err}"
            if skipped > (0 if shadow else EXPECTED_SKIPS) and "could not be read" not in err:
                msg += skipped_text(skipped, shadow=shadow)
            kept = short_path(result.get("path") or result.get("partial_path"))
            if kept:
                # 2026-12-28: a failed read can leave a file behind. It was
                # only named in the log.
                msg += f"\nPartial file kept: {kept}"
                if "do not write" not in msg.lower():
                    msg += "\nIt is not a good dump. Do not write it to an ECU."
            msg += f"\n{back_text}"
            self.activity.failed(msg)
            self._append(msg)
        self._sync()
