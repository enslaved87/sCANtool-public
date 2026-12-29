"""EARLY / LATE E92 write tab — one dest at a time on the live helper.

2026-12-28 GUI pass: wording and layout only. Which controls gate a write,
their order and their default state are unchanged. The one behaviour change
is in the confirm boxes: their default button is now the one that does NOT
start the write.
"""

from __future__ import annotations

from pathlib import Path

from PySide6.QtCore import QEvent, QRect, QSize, Qt, QTimer
from PySide6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QFileDialog,
    QLabel,
    QMessageBox,
    QTreeWidgetItem,
    QVBoxLayout,
    QWidget,
)

from scantool_public.features.e92_write import (
    FLASH_SIZE,
    SKIP_TAIL_CLASS,
    calibration_dests,
    clone_confirm_text,
    clone_dests,
    clone_scope,
    describe_image,
    entire_dests,
    estimate_write_minutes,
    find_clone_shadow,
    find_skip_tail_overlay,
    image_ecu_warnings,
    live_module_is_late,
    skip_tail_holes,
    writable_dests,
    write_kernel_present,
)
from scantool_public.features import e92_write
from scantool_public.features.write_gate import WriteBlocked, write_status
from scantool_public.paths import WRITE_KERNEL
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
    output_tree,
    route_activity,
    set_button_role,
    title_label,
)

OWN_OPS = ("write",)
# The write code's own sentence on blank tail blocks, when it has one.
SKIP_TAIL_SCOPE_TEXT = str(getattr(e92_write, "SKIP_TAIL_SCOPE_TEXT", "") or "")

# 2026-12-28: the confirm boxes said every dest is "committed after
# dump-match". The code reads a dest back in full only when it is 128 KiB or
# smaller. For MAS, OS MID and HAS it compares the first and last 4 KiB.
VERIFY_NOTE = (
    "Check after each dest: the tool reads flash back and compares it with the "
    "image. A dest of 128 KiB or less is read back in full. A larger dest (MAS, "
    "OS MID, HAS) is checked at its first and last 4 KiB only."
)


def ecm_answered(info: dict | None) -> bool:
    """True when an identity probe got anything back from the vehicle."""
    info = info or {}
    return bool(
        (info.get("vin") or "").strip()
        or info.get("cal_ids")
        or info.get("ecu_name")
        or isinstance(info.get("voltage_v"), (int, float))
    )


class WritePage(QWidget):
    def __init__(self, session, parent=None):
        super().__init__(parent)
        self._s = session
        self._path: Path | None = None
        self._busy = False
        self._connected = False
        self._op = ""
        self._job_open = False
        self._drops = 0  # times the adapter was reported closed
        self._drops_at_start = 0
        self._post_identity: dict | None = None
        self._pct: int | None = None
        self._await_error = False
        self.status_line = ""  # closing text for the window's status bar

        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        body = self._body = PageBody()
        outer.addWidget(body)

        body.add_control(title_label("Write"))
        body.add_control(
            hint_label(
                "Writes a 4 MiB image file into a GM E92 engine computer (EARLY "
                "or LATE type). A dest is one flash block that is erased and "
                "written as a unit. A failed or interrupted write can leave the "
                "ECM unable to start. Do not key-off while a write runs."
            )
        )

        ok_kernel = write_kernel_present()
        k = QLabel(
            f"Write kernel: {'ready (SCPB-W1)' if ok_kernel else 'missing'} · {WRITE_KERNEL.name}"
        )
        k.setWordWrap(True)
        if not ok_kernel:
            k.setObjectName("bad")
        body.add_control(k)

        self.btn_browse = compact_button("Open image…")
        self.btn_browse.setToolTip("Choose the 4 MiB .bin file to write. Nothing is sent yet.")
        self.btn_browse.clicked.connect(self._browse)
        body.add_control(button_row(self.btn_browse))

        self.file_lbl = QLabel("No image selected.")
        self.file_lbl.setObjectName("muted")
        self.file_lbl.setWordWrap(True)
        body.add_control(self.file_lbl)
        self.preview_lbl = QLabel("")
        self.preview_lbl.setObjectName("hint")
        self.preview_lbl.setWordWrap(True)
        self.preview_lbl.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        self.preview_lbl.setVisible(False)
        body.add_control(self.preview_lbl)

        self.advanced = QCheckBox("Advanced — write one dest")
        self.advanced.stateChanged.connect(self._sync)
        body.add_control(self.advanced)

        dest_lbl = QLabel("Dest")
        self.dest = QComboBox()
        self.dest.setObjectName("writeDest")
        self.dest.setAccessibleName("Dest")
        self.dest.setMaximumWidth(280)
        for d in writable_dests():
            self.dest.addItem(f"{d.name}  {d.size // 1024} KiB", d.addr)
        dest_lbl.setBuddy(self.dest)
        self.dest_wrap = button_row(dest_lbl, self.dest, spacing=8)
        body.add_control(self.dest_wrap)

        pf, play = group("Confirm")
        self.pf_early = QCheckBox("This ECM is EARLY or LATE E92")
        self.pf_tools = QCheckBox("Other scan tools unplugged, key ON, engine OFF")
        self.pf_brick = QCheckBox("I understand a failed write can brick the module")
        # 2026-12-28: this box is an option, not a fourth confirmation, and it
        # said "Fix calibration checksums". The code recalculates four segment
        # checksums in LAS 0x40000 and leaves the Engine segment alone.
        self.pf_cs = QCheckBox("Option: recalculate checksums (Write calibration)")
        self.pf_cs.setToolTip(
            "Used by Write calibration only. Before the write, the checksums of "
            "the System, Fuel, Speedo and EngineDiag segments in the image are "
            "recalculated. The Engine segment is not. If the recalculation "
            "fails, the log says so. Read there whether the write was refused "
            "or went on with the image as it is."
        )
        self.pf_cs.setChecked(True)
        self.pf_early.stateChanged.connect(self._sync)
        self.pf_tools.stateChanged.connect(self._sync)
        self.pf_brick.stateChanged.connect(self._sync)
        play.addWidget(self.pf_early)
        play.addWidget(self.pf_tools)
        play.addWidget(self.pf_brick)
        play.addWidget(self.pf_cs)
        body.add_control(pf)

        self.btn_cal = compact_button("Write calibration", primary=True)
        self.btn_cal.setToolTip(
            "Writes the calibration dests (LAS 0x40000, LAS 0x60000, MAS). "
            "You are asked to confirm first."
        )
        self.btn_cal.clicked.connect(lambda: self._start("calibration"))
        self.btn_entire = compact_button("Write entire", primary=True)
        self.btn_entire.setToolTip(
            "Writes calibration, OS, and HAS. Boot, VIN, and 0x1F000 stay on the ECU."
        )
        self.btn_entire.clicked.connect(lambda: self._start("entire"))
        self.btn_clone = compact_button("Clone to this ECU")
        self.btn_clone.setToolTip(clone_scope()["summary"])
        self.btn_clone.clicked.connect(lambda: self._start("clone"))
        self.btn_write = compact_button("Write dest", primary=True)
        self.btn_write.clicked.connect(lambda: self._start("dest"))
        self.btn_cancel = compact_button("Cancel", danger=True)
        self.btn_cancel.clicked.connect(self._s.cancel_write)
        body.add_control(
            button_row(self.btn_cal, self.btn_entire, self.btn_write, self.btn_cancel)
        )
        self.clone_wrap = button_row(self.btn_clone)
        body.add_control(self.clone_wrap)
        self.why = note_label("")
        body.add_control(self.why)
        # 2026-12-28: the hint used to say this line shows "what this module's
        # family writes". The family is not read from the ECM. It is taken from
        # the model-year character of the VIN the ECU reported.
        self.family_lbl = hint_label("")
        body.add_control(self.family_lbl)
        self.clone_scope_lbl = hint_label(clone_scope()["summary"])
        body.add_control(self.clone_scope_lbl)
        body.control_layout.addStretch(1)

        self.activity = ActivityBar()
        body.add_footer(self.activity)

        # 2026-12-28: this table read "Gate / Status: ready", as if checks had
        # been run on the connected ECM. The rows are constants of the build.
        self.tree_caption = QLabel(
            "Fixed rules of this build's write code. They are not checks run on your ECM."
        )
        self.tree_caption.setObjectName("fieldName")
        self.tree_caption.setWordWrap(True)
        self.tree = output_tree(["Built-in rule", "In this build", "What it means"])
        self.tree.setWordWrap(True)
        self.tree.setUniformRowHeights(False)
        self.tree.setTextElideMode(Qt.TextElideMode.ElideNone)
        self.tree.header().sectionResized.connect(lambda *_: self._wrap_tree())
        self.log_caption = QLabel("Log")
        self.log_caption.setObjectName("fieldName")
        self.log = output_log()
        dest_lines = "Dests this build can write, one at a time:\n" + "\n".join(
            f"  {d.name}  {d.size // 1024} KiB" for d in writable_dests()
        )
        self.log.setPlainText(dest_lines)
        body.add_output(self.tree_caption, 0)
        body.add_output(self.tree, 2)
        self.tree.viewport().installEventFilter(self)
        body.add_output(self.log_caption, 0)
        body.add_output(self.log, 3)

        QWidget.setTabOrder(self.btn_browse, self.advanced)
        QWidget.setTabOrder(self.advanced, self.dest)
        QWidget.setTabOrder(self.dest, self.pf_early)
        QWidget.setTabOrder(self.pf_early, self.pf_tools)
        QWidget.setTabOrder(self.pf_tools, self.pf_brick)
        QWidget.setTabOrder(self.pf_brick, self.pf_cs)
        QWidget.setTabOrder(self.pf_cs, self.btn_cal)
        QWidget.setTabOrder(self.btn_cal, self.btn_entire)
        QWidget.setTabOrder(self.btn_entire, self.btn_write)
        QWidget.setTabOrder(self.btn_write, self.btn_cancel)
        QWidget.setTabOrder(self.btn_cancel, self.btn_clone)
        QWidget.setTabOrder(self.btn_clone, self.tree)
        QWidget.setTabOrder(self.tree, self.log)

        session.write_status_ready.connect(self._fill)
        session.write_progress.connect(self._on_prog)
        session.write_done.connect(self._on_done)
        session.log_line.connect(self._append)
        session.connected_changed.connect(self._on_conn)
        session.busy_changed.connect(self._on_busy)
        session.activity.connect(self._on_activity)
        if hasattr(session, "identity_ready"):
            session.identity_ready.connect(self._on_identity)
        if hasattr(session, "error"):
            session.error.connect(self._on_error)
        self._fill(write_status())
        self._sync()

    def _on_conn(self, ok: bool) -> None:
        self._connected = ok
        if not ok:
            self._drops += 1
        self._sync()

    def _open_job(self) -> None:
        """A write of this tab has started (display state only). Called from
        _start, and from the session signals as a fallback. The session's
        current_op is not read for this: by the time a queued signal arrives
        here, a job that failed at once is already over."""
        if self._job_open:
            return
        self._job_open = True
        self._post_identity = None
        self._pct = None
        # Opened late and already closed: that close belongs to this job.
        self._drops_at_start = self._drops - (0 if self._connected else 1)
        # Keep Cancel in view on a short screen, where the column scrolls.
        QTimer.singleShot(0, self, lambda: self._body.scroll.ensureWidgetVisible(self.btn_cancel))

    def job_running(self) -> bool:
        """A write was started here and has not reported a result yet."""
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

    def _on_identity(self, info: dict) -> None:
        # The identity probe that runs when the adapter is reopened after a write.
        if self._job_open:
            self._post_identity = dict(info or {})
        self._sync()

    def _on_error(self, msg: str) -> None:
        # 2026-12-28: a write that stopped on an error before its first dest
        # sent no result, and the bar kept moving over "Starting write…".
        if not self._await_error:
            return
        self._await_error = False
        if self._bus_released and not self._connected:
            msg += "\nThe adapter was closed for the write and is still closed. Press Connect."
        self.activity.failed(msg)
        self._append(msg)

    def _why_off(self, shipped: bool) -> str:
        """Why the write buttons are disabled. Display only."""
        if self._busy:
            return ""
        kind = self._s.kind
        if not shipped:
            return "Write buttons are off: flash write is disabled in this build."
        if not self._connected:
            return "Write buttons are off: no adapter is connected."
        if kind == "demo":
            return "Off: the demo adapter has no vehicle behind it."
        if kind == "elm327":
            return "Off: a serial OBD dongle can not load the write kernel. Use a raw CAN adapter."
        if self._path is None:
            return "Off: open a 4 MiB image first."
        if not self._confirmed():
            return "Off: tick the first three Confirm boxes."
        return ""

    def _writing(self) -> bool:
        return self._busy and (self._job_open or self._s.current_op == "write")

    def _confirmed(self) -> bool:
        return (
            self.pf_early.isChecked()
            and self.pf_tools.isChecked()
            and self.pf_brick.isChecked()
        )

    def _sync(self) -> None:
        shipped = bool(write_status().get("shipped"))
        adv = self.advanced.isChecked()
        self.dest_wrap.setVisible(adv)
        self.btn_write.setVisible(adv)
        self.btn_cal.setVisible(not adv)
        self.btn_entire.setVisible(not adv)
        self.btn_clone.setVisible(not adv)
        self.clone_scope_lbl.setVisible(not adv)
        ident = getattr(self._s, "last_identity", None) or getattr(
            self._s, "_last_identity", {}
        ) or {}
        late = live_module_is_late(ident)
        scope = clone_scope(late=late)
        self.clone_scope_lbl.setText(scope["summary"])
        self.btn_clone.setToolTip(scope["summary"])
        live_vin = str(ident.get("vin") or "").strip()
        if len(live_vin) >= 10:
            basis = (
                "the connected ECU's VIN is model year 2018 or later"
                if late
                else "the connected ECU's VIN is older than model year 2018"
            )
        else:
            basis = "no VIN has been read from an ECU"
        self.family_lbl.setText(
            f"Clone would use the {'LATE' if late else 'EARLY'} list, because {basis}. "
            "The tool takes the family from the VIN's model-year character. It "
            "does not read it from the ECM."
        )
        self.family_lbl.setVisible(not adv)
        self.clone_wrap.setVisible(not adv)
        ready = (
            shipped
            and self._connected
            and not self._busy
            and self._path is not None
            and self._confirmed()
            and self._s.kind not in ("demo", "elm327")
        )
        writing = self._writing()
        self.btn_cal.setEnabled(ready)
        self.btn_entire.setEnabled(ready)
        self.btn_clone.setEnabled(ready)
        self.btn_write.setEnabled(ready)
        self.btn_cancel.setEnabled(writing)
        self.btn_cancel.setToolTip(
            "Asks the job to stop. It stops before the next dest, or right after "
            "an erase (the old contents are then written back). A dest that is "
            "already being programmed runs to its end. Do not key-off until the "
            "tool reports the result."
            if writing
            else "Off: no write is running."
        )
        why = self._why_off(shipped)
        if not why and not self._busy and live_vin.upper().startswith("1G1"):
            # The write code refuses this VIN group after the confirm boxes.
            why = (
                "Note: this build refuses to write when the ECU's VIN starts "
                "with 1G1. The job would stop with 'Write refused for this module'."
            )
        self.why.setText(why)
        self.why.setVisible(bool(why))
        if writing:
            set_button_role(self.btn_cal, "active", text="Writing…")
            set_button_role(self.btn_entire, "active", text="Writing…")
            set_button_role(self.btn_clone, "active", text="Writing…")
            set_button_role(self.btn_write, "active", text="Writing…")
        else:
            set_button_role(self.btn_cal, "primary", text="Write calibration")
            set_button_role(self.btn_entire, "primary", text="Write entire")
            set_button_role(self.btn_clone, "", text="Clone to this ECU")
            set_button_role(self.btn_write, "primary", text="Write dest")

    def _browse(self) -> None:
        path, _ = QFileDialog.getOpenFileName(
            self, "Open 4 MiB flash image", "", "BIN (*.bin);;All files (*.*)"
        )
        if not path:
            return
        p = Path(path)
        size = p.stat().st_size if p.is_file() else 0
        self._path = p
        ok = size == FLASH_SIZE
        self.file_lbl.setText(
            f"{p.name}  ({size:,} bytes)" + ("" if ok else f"  — need exactly {FLASH_SIZE:,}")
        )
        self.file_lbl.setObjectName("ok" if ok else "bad")
        self.file_lbl.style().unpolish(self.file_lbl)
        self.file_lbl.style().polish(self.file_lbl)
        if not ok:
            self._path = None
            self.preview_lbl.setText("")
        else:
            try:
                data = p.read_bytes()
                info = describe_image(data)
            except Exception:
                data = b""
                info = {}
            lines = []
            ids = [f"Image VIN {info.get('vin') or 'not found in the image'}"]
            if info.get("os_ascii"):
                ids.append(f"OS {info['os_ascii']}")
            if info.get("cal_ascii"):
                ids.append(f"calibration (LAS) {info['cal_ascii']}")
            lines.append("  ·  ".join(ids))
            if info.get("skip_tail_splice"):
                # 2026-12-28: was "R2 skip-tails will be filled from live
                # flash" for every mode. Only Clone does that; the other two
                # modes refuse an image with the two marker tails in FF.
                holes = skip_tail_holes(data) if data else ()
                ov = find_skip_tail_overlay(data, p) if data else None
                text = (
                    f"{len(holes)} tail block(s) (…F800, 2 KiB each) are all FF in this image. "
                )
                if SKIP_TAIL_SCOPE_TEXT:
                    # The write code states its own rule. Show that one.
                    text += f"On Clone: {SKIP_TAIL_SCOPE_TEXT} " + (
                        "A same-OS SKIP_TAILS file is present."
                        if ov
                        else "No same-OS SKIP_TAILS file was found."
                    )
                else:
                    text += "On Clone each one is taken from the connected ECU's own flash" + (
                        ", then from the same-OS SKIP_TAILS file if the ECU has FF there too."
                        if ov
                        else "."
                    )
                if any(a in holes for a in SKIP_TAIL_CLASS):
                    text += (
                        " Write calibration, Write entire and Write dest refuse this "
                        "image: it looks like an older read that skipped the tails."
                    )
                lines.append(text)
            lo, hi = info.get("cal_minutes") or (3, 5)
            loe, hie = info.get("entire_minutes") or (12, 16)
            lok, hik = info.get("clone_minutes") or (loe, hie)
            lines.append(
                f"Estimated time: calibration {lo}–{hi} min, entire {loe}–{hie} min, "
                f"clone {lok}–{hik} min. Clone is not a full-chip copy."
            )
            self.preview_lbl.setText("\n".join(lines))
        self.preview_lbl.setVisible(bool(self.preview_lbl.text()))
        self._sync()

    def _start(self, mode: str) -> None:
        if self._path is None or not self._confirmed():
            return
        if self._s.kind in ("demo", "elm327") or not self._connected:
            QMessageBox.information(
                self,
                "Need raw CAN",
                "Connect a raw CAN adapter. Demo cannot flash.",
            )
            return
        if mode == "calibration":
            dests = calibration_dests()
            title = "Write calibration"
            lo, hi = estimate_write_minutes(dests)
            detail = (
                "Programs the calibration dests on one write helper:\n"
                + "\n".join(f"  • {d.name}  {d.size // 1024} KiB" for d in dests)
                + f"\n\nExpect about {lo}–{hi} minutes. Solid B+ (steady battery "
                "supply). Do not key-off.\n\n"
                + VERIFY_NOTE
                + "\n\nIf a later dest fails, "
                "the tool tries to put already-written dests back. "
                "Boot / VIN / 0x1F000 are not written."
            )
        elif mode == "clone":
            ident0 = getattr(self._s, "_last_identity", {}) or {}
            late = live_module_is_late(ident0)
            have_shadow = bool(self._path and find_clone_shadow(self._path))
            try:
                dests = clone_dests(late=late, shadow=have_shadow)
            except WriteBlocked as exc:
                QMessageBox.warning(self, "Clone to this ECU", str(exc))
                return
            title = "Clone to this ECU"
            lo, hi = estimate_write_minutes(dests)
            detail = clone_confirm_text(
                minutes=(lo, hi), late=late, shadow=have_shadow
            )
            detail += "\n\n" + VERIFY_NOTE
            if late and not have_shadow:
                detail += (
                    "\n\nNo 16 KiB shadow dump next to this image — "
                    "NVPWD on the spare will not be overwritten."
                )
            try:
                preview = describe_image(self._path.read_bytes())
            except Exception:
                preview = {}
            live_vin = ident0.get("vin") or "—"
            cals0 = ident0.get("cal_ids") or []
            live_cal = (
                cals0[0]
                if cals0
                else (ident0.get("cal_id") or ident0.get("os_id") or "—")
            )
            ids_text = (
                f"Image VIN {preview.get('vin') or '—'}  "
                f"OS {preview.get('os_ascii') or '—'}\n"
                f"This ECU VIN {live_vin}  CAL {live_cal}"
            )
            detail += "\n\n" + ids_text
        elif mode == "entire":
            try:
                dests = entire_dests()
            except WriteBlocked as exc:
                QMessageBox.warning(self, "Write entire", str(exc))
                return
            title = "Write entire"
            lo, hi = estimate_write_minutes(dests)
            detail = (
                "Programs calibration, OS MID, and HAS (0x40000–end of flash) "
                "on one write helper:\n"
                + "\n".join(f"  • {d.name}  {d.size // 1024} KiB" for d in dests)
                + "\n\nThis is NOT a full-chip write. Boot, VIN, and 0x1F000 "
                "stay as they are on the ECU.\n\n"
                f"Expect about {lo}–{hi} minutes (HAS tiles dominate). Solid B+ "
                "(steady battery supply). Do not key-off.\n\n"
                + VERIFY_NOTE
                + "\n\nWrite entire is NOT atomic. Each dest is kept once it "
                "has passed that check. If the helper is still alive, a later failure "
                "rolls already-written dests back to the pre-write image. "
                "If the helper is silent (bus drop), rollback cannot run — "
                "power-cycle B+ 8–10 s and run Write entire again with the "
                "same image to repair mixed cal/OS/HAS."
            )
        else:
            addr = int(self.dest.currentData())
            dests = tuple(d for d in writable_dests() if d.addr == addr)
            title = "Write dest"
            name = dests[0].name if dests else self.dest.currentText()
            lo, hi = estimate_write_minutes(dests) if dests else (1, 3)
            detail = (
                f"Program one dest ({name}) from:\n{self._path}\n\n"
                f"Expect about {lo}–{hi} minutes. Do not key-off until this dest finishes."
                "\n\n" + VERIFY_NOTE
            )
        if not dests:
            return
        # Kept in view above the scrolling text: which file, and for a clone
        # which VINs. The same lines are still in the text below.
        pinned = f"Image: {self._path}"
        if mode == "clone":
            pinned += "\n" + ids_text
        # 2026-12-28: was a stock Yes/No box whose default button was Yes, so
        # Enter started the write. On a LATE clone it was also 1236 px tall and
        # its buttons were off a 1080 px screen. Same text, now scrollable, the
        # start button says what it starts, and the default is not to write.
        if not confirm(
            self,
            title,
            f"{title}: erase and program the connected ECM now?",
            f"{detail}\n\nImage:\n{self._path}",
            proceed="Start write",
            cancel="Do not write",
            pinned=pinned,
        ):
            return
        allow_mismatch = False
        try:
            raw = self._path.read_bytes()
        except OSError as exc:
            QMessageBox.warning(self, title, f"Could not read image: {exc}")
            return
        ident = getattr(self._s, "_last_identity", {}) or {}
        cals = ident.get("cal_ids") or []
        live_osid = cals[0] if cals else (ident.get("cal_id") or ident.get("os_id") or "")
        if " · " in str(live_osid):
            live_osid = str(live_osid).split(" · ")[0].strip()
        clone = mode == "clone"
        restamp = mode == "calibration" and self.pf_cs.isChecked()
        warns = image_ecu_warnings(raw, str(ident.get("vin") or ""), str(live_osid or ""))
        if warns and not clone:
            extra = (
                "This image may not match the connected ECU:\n\n"
                + "\n".join(f"  • {w}" for w in warns)
                + "\n\nBoot is not rewritten. A mismatched OS on the old boot "
                "can fail to start. Continue anyway?"
            )
            # 2026-12-28: default button was Yes here too.
            if not confirm(
                self,
                title,
                "This image may not match the connected ECU. Write it anyway?",
                extra,
                proceed="Write anyway",
                cancel="Do not write",
            ):
                return
            allow_mismatch = True
        if clone:
            allow_mismatch = True
        self._open_job()
        self.activity.busy(f"Starting {title.lower()}…")
        self._s.start_write(
            self._path,
            [d.addr for d in dests],
            allow_image_mismatch=allow_mismatch,
            clone=clone,
            restamp=restamp,
        )

    def _fill(self, doc: dict) -> None:
        self.tree.clear()
        for g in doc.get("gates") or []:
            item = QTreeWidgetItem(
                [
                    g.get("title") or g.get("id") or "",
                    "on" if g.get("ready") else "off",
                    g.get("detail") or "",
                ]
            )
            for col in range(3):
                item.setToolTip(col, g.get("detail") or "")
                item.setTextAlignment(
                    col, Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignTop
                )
            self.tree.addTopLevelItem(item)
        self.tree.resizeColumnToContents(1)
        self._wrap_tree()

    def _wrap_tree(self) -> None:
        """Row heights for the wrapped text, measured with the tree's font.

        2026-12-28: long rows ended in '…' with no way to read the rest.
        """
        if not hasattr(self, "tree"):
            return
        # 2026-12-29: on a narrow window the first column wraps as well, so the
        # explanation keeps about 200 px instead of ending in '…'.
        fm = self.tree.fontMetrics()
        rows = [self.tree.topLevelItem(i) for i in range(self.tree.topLevelItemCount())]
        # From the text, not resizeColumnToContents: that reads the hints set below.
        full = max([fm.horizontalAdvance(r.text(0)) for r in rows] or [100]) + 30
        room = self.tree.viewport().width() - self.tree.columnWidth(1) - 200
        self.tree.setColumnWidth(0, min(full, max(150, room)))
        flags = int(Qt.TextFlag.TextWordWrap)
        for item in rows:
            for col in (0, 2):
                width = max(80, self.tree.columnWidth(col) - 26)
                rect = fm.boundingRect(QRect(0, 0, width, 100000), flags, item.text(col))
                item.setSizeHint(col, QSize(width, max(fm.height(), rect.height()) + 8))
        self.tree.scheduleDelayedItemsLayout()

    def eventFilter(self, obj, event) -> bool:
        # The table's own width, not the page's: the pane around it can scroll.
        if (
            event.type() == QEvent.Type.Resize
            and hasattr(self, "tree")
            and obj is self.tree.viewport()
            and event.size().width() != event.oldSize().width()
        ):
            self._wrap_tree()
        return super().eventFilter(obj, event)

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
            # After the result. _on_done has set the final line. The session's
            # closing text ("Write complete (n dests)") can overstate it.
            return
        # 2026-12-28: while the job is open nothing renders as finished. The
        # session sends "Finished <dest>" at 100 % and "Connected" at 100 %
        # before the result is known.
        pct = info.get("pct")
        if info.get("active") and pct is not None:
            self._pct = int(pct)
        self.activity.busy(str(info.get("text") or "Writing…"), self._pct)

    def _on_prog(self, info: dict) -> None:
        text = str(info.get("text") or info.get("dest") or "Writing…")
        self._pct = int(info.get("pct") or 0)
        self.activity.busy(text, self._pct)

    def _back_text(self, result: dict) -> tuple[bool, str]:
        """Whether the ECM was heard after the job, and the sentence for it."""
        if not self._bus_released:
            return True, "The write did not start. The adapter stayed open."
        if not result.get("reconnected"):
            return False, (
                "The adapter could not be reopened, so the tool can not confirm "
                "the ECM is back on its stock software. Do not key-off yet. "
                "Press Connect to check."
            )
        if ecm_answered(self._post_identity):
            return True, "The adapter was reopened and the ECM answered the identity request."
        return False, (
            "The adapter was reopened, but the ECM did not answer the identity "
            "request. The tool can not confirm it is running. Do not key-off "
            "yet. Try Probe on the Identity tab."
        )

    def _on_done(self, result: dict) -> None:
        self._job_open = False
        back, back_text = self._back_text(result)
        n = result.get("dests_done")
        if result.get("ok"):
            # Identity as read after the write, when the ECM answered.
            after = self._post_identity if back and self._bus_released else {}
            after = after or {}
            vin = after.get("vin") or "not reported"
            cals = after.get("cal_ids") or []
            cal = " · ".join(cals[:3]) if cals else "not reported"
            c0 = after.get("did_c0") or ""
            c1 = after.get("did_c1") or ""
            cvn = after.get("cvn") or ""
            head = f"Write finished: {n} dest(s) written and passed the read-back check."
            if back:
                msg = f"{head}\n{back_text}\nECM now reports VIN {vin}  ·  CAL {cal}"
                self.activity.done(msg)
                self.status_line = f"Write finished: {n} dest(s). The ECM answered afterwards."
            else:
                # 2026-12-28: this case showed a full bar and "Write complete"
                # with "VIN —  CAL —".
                msg = f"{head}\n{back_text}"
                self.activity.warn(msg)
                self.status_line = (
                    f"Write finished: {n} dest(s), but the ECM has not been heard since."
                )
            self._append(msg)
            if c0 or c1 or cvn:
                self._append(f"  $1A C0 {c0 or '—'}  C1 {c1 or '—'}  $09 06 {cvn or '—'}")
        else:
            err = result.get("error") or "write failed"
            msg = f"Write failed: {err}\nDests finished before the failure: {n or 0}."
            if "not power off" not in err.lower():
                # When the write code says to keep the power on, that is the
                # last word. No advice to connect or probe is added to it.
                msg += f"\n{back_text}"
            self.activity.failed(msg)
            self._append(msg)
        self._sync()
