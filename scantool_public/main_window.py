"""Public shell — compact session bar + five tabs."""

from __future__ import annotations

import time

from PySide6.QtCore import QEvent
from PySide6.QtGui import QAccessible, QGuiApplication, QKeySequence
from PySide6.QtWidgets import (
    QApplication,
    QComboBox,
    QHBoxLayout,
    QLabel,
    QMainWindow,
    QMessageBox,
    QSizePolicy,
    QStatusBar,
    QTabWidget,
    QVBoxLayout,
    QWidget,
)

from scantool_public import PRODUCT_NAME, __version__
from scantool_public.features.identity import vehicle_header
from scantool_public.prefs import load_prefs, match_adapter, save_prefs
from scantool_public.session import Session, adapters
from scantool_public.ui.datalog_page import DatalogPage
from scantool_public.ui.e92_page import E92Page
from scantool_public.ui.identity_page import IdentityPage
from scantool_public.ui.scan_page import ScanPage
from scantool_public.ui.widgets import (
    ElidedLabel,
    compact_button,
    set_button_role,
)
from scantool_public.ui.write_page import WritePage

# Used when the session gives no reason of its own (Session.close_blocker).
CLOSE_REFUSED = {
    "write": "A flash write is running. Closing now can leave the ECM half written.",
    "e92_read": "An E92 read is running. The read kernel must be removed from the ECM first.",
    "e92_shadow": "A shadow read is running. The read kernel must be removed from the ECM first.",
}

class MainWindow(QMainWindow):
    def __init__(self):
        super().__init__()
        self.setWindowTitle(f"{PRODUCT_NAME}  {__version__}")
        # 2026-12-28: open no larger than the screen. 1180 x 760 did not fit a
        # 1366 x 768 laptop once the title bar and taskbar are counted.
        screen = QGuiApplication.primaryScreen()
        avail = screen.availableGeometry() if screen is not None else None
        width = min(1180, avail.width() - 40) if avail is not None else 1180
        height = min(760, avail.height() - 60) if avail is not None else 760
        if avail is None:
            width, height = max(820, width), max(520, height)
        self.resize(width, height)
        self._session = Session()
        self._adapters: list[dict] = []
        self._busy = False
        self._bar_connected = False

        central = QWidget()
        self.setCentralWidget(central)
        root = QVBoxLayout(central)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(0)

        bar = QWidget()
        bar.setObjectName("sessionBar")
        brow = QHBoxLayout(bar)
        brow.setContentsMargins(10, 6, 10, 6)
        brow.setSpacing(8)
        brand = self._brand = QLabel(f"<b>{PRODUCT_NAME}</b>")
        brand.setSizePolicy(QSizePolicy.Policy.Maximum, QSizePolicy.Policy.Fixed)
        brand.setMinimumWidth(1)  # resizeEvent hides it before it would be cut
        brow.addWidget(brand)
        self.adapter = QComboBox()
        self.adapter.setMinimumWidth(165)
        self.adapter.setMaximumWidth(360)
        self.adapter.setAccessibleName("Adapter")
        self.adapter.setToolTip(
            "Adapter to open. Demo plays back made-up answers and talks to no vehicle."
        )
        # A long adapter name must not be cut in the drop-down list.
        self.adapter.setSizeAdjustPolicy(
            QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon
        )
        self.adapter.currentIndexChanged.connect(self._sync_adapter_tip)
        brow.addWidget(self.adapter)
        self.bitrate = QComboBox()
        self.bitrate.addItem("500 kbit/s", 500_000)
        self.bitrate.addItem("250 kbit/s", 250_000)
        self.bitrate.addItem("33.3 kbit/s", 33_333)
        self.bitrate.setCurrentIndex(0)
        self.bitrate.setMaximumWidth(120)
        self.bitrate.setAccessibleName("CAN bit rate")
        self.bitrate.setToolTip("CAN bus speed the adapter is opened with.")
        brow.addWidget(self.bitrate)
        self.btn_refresh = compact_button("Refresh")
        self.btn_refresh.setToolTip("Look for adapters again. Use it after plugging one in.")
        self.btn_refresh.clicked.connect(self._refresh_adapters)
        brow.addWidget(self.btn_refresh)
        self.btn_connect = compact_button("Connect", primary=True)
        self.btn_connect.clicked.connect(self._connect)
        brow.addWidget(self.btn_connect)
        self.btn_disc = compact_button("Disconnect")
        self.btn_disc.clicked.connect(self._session.disconnect)
        brow.addWidget(self.btn_disc)
        # 2026-12-28: eliding labels. A long VIN line or error text used to
        # set the window's minimum width and could push it off the screen.
        self.ident = ElidedLabel("No vehicle")
        self.ident.setObjectName("hint")
        brow.addWidget(self.ident, stretch=1)
        root.addWidget(bar)

        tabs = QTabWidget()
        tabs.setDocumentMode(False)
        self._scan_page = ScanPage(self._session)
        self._e92_page = E92Page(self._session)
        self._write_page = WritePage(self._session)
        tabs.addTab(self._scan_page, "Scan")
        tabs.addTab(IdentityPage(self._session), "Identity")
        tabs.addTab(DatalogPage(self._session), "Datalog")
        tabs.addTab(self._e92_page, "E92 read")
        tabs.addTab(self._write_page, "Write")
        root.addWidget(tabs, stretch=1)

        status = QStatusBar()
        self.setStatusBar(status)
        status.setSizeGripEnabled(False)
        self._status = ElidedLabel("Not connected")
        self._status.setContentsMargins(8, 0, 8, 0)
        status.addWidget(self._status, stretch=1)

        self._session.connected_changed.connect(self._on_conn)
        self._session.status_changed.connect(self._on_status)
        self._session.identity_ready.connect(self._on_ident)
        self._session.e92_progress.connect(self._refresh_ident)
        self._session.busy_changed.connect(self._on_busy)
        self._session.error.connect(self._on_error)

        # Menus can be opened and used from the keyboard (Alt+F, Alt+H).
        file_menu = self.menuBar().addMenu("&File")
        self._act_refresh = file_menu.addAction("&Refresh adapters", self._refresh_adapters)
        self._act_refresh.setShortcut(QKeySequence(QKeySequence.StandardKey.Refresh))
        file_menu.addSeparator()
        quit_act = file_menu.addAction("&Quit", self.close)
        quit_act.setShortcut(QKeySequence("Ctrl+Q"))
        help_menu = self.menuBar().addMenu("&Help")
        help_menu.addAction("&About", self._about)

        # Keyboard order follows the bar left to right, then the tabs.
        QWidget.setTabOrder(self.adapter, self.bitrate)
        QWidget.setTabOrder(self.bitrate, self.btn_refresh)
        QWidget.setTabOrder(self.btn_refresh, self.btn_connect)
        QWidget.setTabOrder(self.btn_connect, self.btn_disc)
        QWidget.setTabOrder(self.btn_disc, tabs)

        self._refresh_adapters()
        self._on_conn(False)
        app = QApplication.instance()
        if app is not None:
            app.setQuitOnLastWindowClosed(False)
            app.installEventFilter(self)

    def resizeEvent(self, event) -> None:
        super().resizeEvent(event)
        # On a narrow window the room goes to the adapter and the vehicle line.
        # The product name is in the title bar as well.
        self._brand.setVisible(self.width() >= 960)

    def _refresh_adapters(self) -> None:
        prefs = load_prefs()
        current = self.adapter.currentText()
        self._adapters = adapters()
        self.adapter.clear()
        for a in self._adapters:
            self.adapter.addItem(a["label"])
        idx = match_adapter(self._adapters, prefs)
        if idx == 0 and current:
            for i, a in enumerate(self._adapters):
                if a.get("label") == current:
                    idx = i
                    break
        if 0 <= idx < self.adapter.count():
            self.adapter.setCurrentIndex(idx)
        self._sync_adapter_tip()
        br = int(prefs.get("bitrate") or 500_000)
        br_idx = self.bitrate.findData(br)
        if br_idx >= 0:
            self.bitrate.setCurrentIndex(br_idx)

    def _sync_adapter_tip(self, *_args) -> None:
        for i in range(self.adapter.count()):
            self.adapter.setItemData(i, self.adapter.itemText(i), 3)  # Qt.ToolTipRole

    def _on_status(self, text: str) -> None:
        # 2026-12-28: the session's closing lines can say more than is known:
        # "Scan complete · 0 code(s) · MIL off" when nothing answered, and
        # "Write complete" / "Read saved" when the ECM did not come back. The
        # tab that owns the job has the checked wording; use it here too.
        text = text or ""
        for prefix, page in (
            ("Scan complete", self._scan_page),
            ("Write complete", self._write_page),
            ("Read saved", self._e92_page),
        ):
            if text.startswith(prefix) and getattr(page, "status_line", ""):
                text = page.status_line
                break
        self._status.setText(text)

    def _selected(self) -> dict:
        i = self.adapter.currentIndex()
        if 0 <= i < len(self._adapters):
            return self._adapters[i]
        return {"kind": "demo", "channel": 0}

    def _connect(self) -> None:
        a = self._selected()
        raw_rate = self.bitrate.currentData()
        try:
            bitrate = int(raw_rate)
        except (TypeError, ValueError):
            bitrate = 500_000
        save_prefs(
            {
                "adapter_kind": a.get("kind") or "",
                "adapter_interface": a.get("interface") or a.get("kind") or "",
                "adapter_channel": str(a.get("channel") if a.get("channel") is not None else ""),
                "bitrate": bitrate,
            }
        )
        self._session.connect_adapter(a, bitrate=bitrate)

    def _sync_connect_button(self) -> None:
        connecting = self._busy and self._session.current_op == "connect"
        connected = self._bar_connected
        self.btn_connect.setEnabled((not connected) and not self._busy)
        self.btn_disc.setEnabled(connected and not self._busy)
        if self._busy and not connecting:
            why = "Wait for the running job to end."
        elif connected:
            why = "Closes the adapter. The vehicle is not changed."
        else:
            why = "No adapter is open."
        self.btn_disc.setToolTip(why)
        self.btn_connect.setToolTip(
            "The adapter is open." if connected else "Open the selected adapter and read identity."
        )
        self.adapter.setEnabled((not connected) and not self._busy)
        self.bitrate.setEnabled((not connected) and not self._busy)
        self.btn_refresh.setEnabled((not connected) and not self._busy)
        if hasattr(self, "_act_refresh"):
            # Same rule as the Refresh button. The menu entry used to stay
            # live and could rebuild the adapter list under an open adapter.
            self._act_refresh.setEnabled((not connected) and not self._busy)
        if connected:
            set_button_role(self.btn_connect, "connected", text="Connected")
        elif connecting:
            set_button_role(self.btn_connect, "active", text="Connecting…")
        else:
            set_button_role(self.btn_connect, "primary", text="Connect")

    def _on_busy(self, busy: bool) -> None:
        self._busy = busy
        # 2026-12-29: a UI Automation client hooked to this window, including a
        # watcher that only meant to click Start, made Qt raise 0x8001010D on
        # the GUI thread during the read. That exception killed the process
        # and left the kernel in the ECM. Accessibility events stay off until
        # the job is done.
        # Leave the accessibility bridge off for the life of the process.
        # Turning it back on when the job ends puts the same hole back: a
        # client walking the window raises 0x8001010D on the GUI thread and
        # the process ends with no crash record.
        try:
            QAccessible.setActive(False)
        except Exception:
            pass
        self._sync_connect_button()
        self._refresh_ident()

    def _on_conn(self, ok: bool) -> None:
        self._bar_connected = bool(ok)
        self._sync_connect_button()
        self._refresh_ident()

    def _on_ident(self, _info: dict) -> None:
        self._refresh_ident()

    def _refresh_ident(self, *_args) -> None:
        # 2026-12-28: the header used to say "reading" whenever the adapter was
        # closed and an identity was still remembered. That was also shown
        # during a write, and for ever after a failed reconnect, when nothing
        # was being read. It now says what the session is doing.
        connected = self._bar_connected
        info = self._session.last_identity
        op = self._session.current_op if self._busy else ""
        reading = (not connected) and op in ("e92_read", "e92_shadow")
        text = vehicle_header(info, connected=connected, reading=reading)
        has_id = bool((info.get("vin") or "").strip() or info.get("cal_ids") or info.get("cal_id"))
        if has_id and not connected and not reading:
            if op == "write":
                text += "  ·  writing"
            else:
                text += "  ·  adapter closed, identity is from the last read"
        elif connected and not has_id:
            if info:
                text = "Adapter open  ·  the vehicle did not answer the identity request"
            elif not self._busy:
                text = "Adapter open  ·  identity not read"
        if connected and self._session.kind == "demo":
            # The demo adapter makes its answers up. Say so next to them.
            text = "Demo data, no vehicle  ·  " + text
        self.ident.setText(text)

    def _on_error(self, msg: str) -> None:
        self._status.setText(msg)
        QMessageBox.warning(self, PRODUCT_NAME, msg)

    def _about(self) -> None:
        # 2026-12-28: the adapter line read as a list of adapters that work.
        # The tool lists whatever python-can reports; this text now says so.
        QMessageBox.information(
            self,
            f"About {PRODUCT_NAME}",
            f"{PRODUCT_NAME} {__version__}\n\n"
            "Generic OBD-II scan (MIL, readiness, freeze frame, multi-ECU), "
            "VIN/identity, configurable datalog, E92 full-read, and EARLY/LATE E92 flash write "
            "(one dest at a time on a shared write helper).\n\n"
            "Adapter types the tool looks for: Kvaser, PEAK, Vector, CANable "
            "(SLCAN/gs_usb), ELM327/OBDLink, SocketCAN, USB2CAN, IXXAT, J2534, "
            "neoVI, and others that python-can reports. Being listed does not "
            "mean a type was tested with this tool.\n"
            "ELM327 is scan/log only. E92 read/write needs raw CAN.\n\n"
            "Write is EARLY or LATE E92. LATE clone writes the chip except "
            "4 KiB at 0x1F000 (left FF) and immobilizer/BCM. EARLY clone is "
            "still cal, OS, HAS, and VIN only. A failed write can leave the "
            "module unable to start.\n\n"
            f"Copyright (C) 2026 enslaved87\n"
            "This program is free software under the GNU GPL v3 or later. "
            "It comes with ABSOLUTELY NO WARRANTY. See LICENSE in the source "
            "tree (https://github.com/enslaved87/sCANtool-public).",
        )

    def _close_blocker(self) -> str:
        """Why the window must stay open right now, or ''."""
        asked = getattr(self._session, "close_blocker", None)
        if callable(asked):
            reason = str(asked() or "")
            if reason:
                return reason
        # Also asked when the session says nothing: it may not have this
        # method, and a job that was just started may still wait in its queue.
        op = self._session.current_op
        if op not in CLOSE_REFUSED:
            if self._write_page.job_running():
                op = "write"
            elif self._e92_page.job_running():
                op = "e92_read"
        return CLOSE_REFUSED.get(op, "")

    def eventFilter(self, obj, event) -> bool:
        # 2026-12-29: the process exited 0 during a full read. That is the
        # GUI loop returning, which kills the read thread and leaves the
        # kernel in the ECU. A Quit event is refused for the same reasons a
        # window close is refused. There is no "quit anyway".
        if event.type() == QEvent.Type.Quit:
            reason = self._close_blocker()
            if reason:
                self._note_stayed_open(reason)
                return True
        return super().eventFilter(obj, event)

    def closeEvent(self, event) -> None:
        # 2026-12-28: closing the window ended the worker thread at once. In
        # the middle of a flash write that leaves a dest erased or half
        # written. In a read it leaves the read kernel in the ECM. The window
        # now stays open until the job has ended. There is no "close anyway".
        reason = self._close_blocker()
        if reason:
            event.ignore()
            self._note_stayed_open(reason)
            QMessageBox.warning(
                self,
                f"{PRODUCT_NAME} stays open",
                f"{reason}\n\n"
                "Wait for the result, or press Cancel on the tab that runs the "
                "job. Close the program after the tab shows the result. "
                "Do not key-off.",
            )
            return
        self._session.shutdown()
        super().closeEvent(event)
        app = QApplication.instance()
        if (
            app is not None
            and app.property("sc_quit_on_close")
            and not self._close_blocker()
        ):
            app.quit()

    def _note_stayed_open(self, reason: str) -> None:
        try:
            from scantool_public.paths import LOGS_DIR, ensure_user_dirs

            ensure_user_dirs()
            line = time.strftime("%Y-%m-%d %H:%M:%S") + " stayed open: " + reason + "\n"
            with (LOGS_DIR / "stay_open.txt").open("a", encoding="utf-8") as fh:
                fh.write(line)
        except Exception:
            pass
