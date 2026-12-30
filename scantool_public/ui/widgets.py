"""Compact two-column page chrome. Buttons hug content; output panes scroll."""

from __future__ import annotations

import re
from pathlib import Path

from PySide6.QtCore import QSize, Qt
from PySide6.QtGui import QGuiApplication, QPainter
from PySide6.QtWidgets import (
    QAbstractItemView,
    QDialog,
    QFrame,
    QGroupBox,
    QHBoxLayout,
    QLabel,
    QPlainTextEdit,
    QProgressBar,
    QPushButton,
    QScrollArea,
    QSizePolicy,
    QStyle,
    QStyleOption,
    QTableWidget,
    QTreeWidget,
    QVBoxLayout,
    QWidget,
)

# 2026-12-28: one column width for every tab, so the output pane does not jump
# sideways when the tab changes.
CONTROL_WIDTH = 392
BUTTON_MAX = 220
_SCROLL_GUTTER = 14

# What the session is doing, in words a tab can show when it is not that tab's job.
OP_LABELS = {
    "connect": "the adapter is being opened",
    "identity": "identity is being read",
    "scan": "a scan is running",
    "clear": "codes are being cleared",
    "e92_read": "an E92 full read is running",
    "e92_shadow": "a shadow read is running",
    "write": "a flash write is running",
}

# 2026-12-28: session texts that are sent with pct=100 although the step did
# not happen. The bar must not render them as a finished job.
NOT_DONE_TEXTS = ("Clear not acknowledged", "No identity reply")


def restyle(widget) -> None:
    widget.style().unpolish(widget)
    widget.style().polish(widget)
    widget.update()


def set_label_role(label: QLabel, role: str) -> None:
    """role: '', muted, hint, ok, warn, bad — colours come from the theme."""
    if label.objectName() != role:
        label.setObjectName(role)
        restyle(label)


def set_button_role(btn: QPushButton, role: str, *, text: str | None = None) -> None:
    if text is not None:
        btn.setText(text)
    btn.setObjectName(role)
    restyle(btn)


def compact_button(text: str, *, primary: bool = False, danger: bool = False) -> QPushButton:
    btn = QPushButton(text)
    btn.setSizePolicy(QSizePolicy.Policy.Maximum, QSizePolicy.Policy.Fixed)
    btn.setMaximumWidth(BUTTON_MAX)
    # 2026-12-28: no page button is a default button. Enter in the main window
    # must never start a scan, a read, a write or an erase.
    btn.setAutoDefault(False)
    btn.setDefault(False)
    if primary:
        btn.setObjectName("primary")
    if danger:
        btn.setObjectName("danger")
    return btn


def button_row(*widgets: QWidget, spacing: int = 6) -> QWidget:
    """A row of controls that starts at the column's left edge."""
    wrap = QWidget()
    row = QHBoxLayout(wrap)
    row.setContentsMargins(0, 0, 0, 0)
    row.setSpacing(spacing)
    for w in widgets:
        row.addWidget(w)
    row.addStretch(1)
    return wrap


def hint_label(text: str) -> QLabel:
    lab = QLabel(text)
    # 2026-12-28: hints carry instructions (do not key-off, what a clone
    # writes). They use the brighter secondary colour so they can be read.
    lab.setObjectName("hint")
    lab.setWordWrap(True)
    lab.setSizePolicy(QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Minimum)
    return lab


def note_label(text: str = "", role: str = "muted") -> QLabel:
    """Wrapping one-line status under a control (why a button is off, a path)."""
    lab = QLabel(text)
    lab.setObjectName(role)
    lab.setWordWrap(True)
    lab.setSizePolicy(QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Minimum)
    return lab


def title_label(text: str) -> QLabel:
    lab = QLabel(f"<b>{text}</b>")
    lab.setObjectName("pageTitle")
    return lab


def short_path(path) -> str:
    """Path as shown on screen, relative to the user's home folder.

    2026-12-28: the full path holds the Windows account name. A screenshot of
    the tool should not carry it.
    """
    if not path:
        return ""
    p = Path(str(path))
    try:
        return str(p.relative_to(Path.home()))
    except ValueError:
        return str(p)


class ElidedLabel(QLabel):
    """One-line label that shortens its text with '…' instead of forcing the
    window wider. The full text stays in text() and in the tooltip."""

    def __init__(self, text: str = "", parent=None, mode=Qt.TextElideMode.ElideRight):
        super().__init__(text, parent)
        self._mode = mode
        self.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Fixed)
        self.setMinimumWidth(40)
        self._apply_tip()

    def minimumSizeHint(self) -> QSize:
        return QSize(40, self.fontMetrics().height() + 2)

    def sizeHint(self) -> QSize:
        fm = self.fontMetrics()
        return QSize(fm.horizontalAdvance(self.text()) + 4, fm.height() + 2)

    def setText(self, text: str) -> None:
        super().setText(text)
        self._apply_tip()

    def resizeEvent(self, event) -> None:
        super().resizeEvent(event)
        self._apply_tip()

    def _apply_tip(self) -> None:
        # The full line is the tooltip only when the bar actually shortens it.
        # Doing this from paintEvent re-entered Qt on every progress line. A
        # read emits one of those per block. That re-entry is new as of the
        # 1.0.13 review and is not safe while a kernel is in the ECM.
        full = self.text()
        shown = self.fontMetrics().elidedText(full, self._mode, max(0, self.contentsRect().width()))
        tip = full if shown != full else ""
        if tip != self.toolTip():
            super().setToolTip(tip)

    def paintEvent(self, event) -> None:  # noqa: ARG002
        opt = QStyleOption()
        opt.initFrom(self)
        painter = QPainter(self)
        self.style().drawPrimitive(QStyle.PrimitiveElement.PE_Widget, opt, painter, self)
        rect = self.contentsRect()
        full = self.text()
        shown = self.fontMetrics().elidedText(full, self._mode, max(0, rect.width()))
        self.style().drawItemText(
            painter,
            rect,
            int(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter),
            opt.palette,
            self.isEnabled(),
            shown,
            self.foregroundRole(),
        )
        painter.end()


def output_log(*, min_height: int = 120) -> QPlainTextEdit:
    log = QPlainTextEdit()
    log.setObjectName("outputLog")
    log.setReadOnly(True)
    log.setMaximumBlockCount(2000)
    log.setLineWrapMode(QPlainTextEdit.LineWrapMode.WidgetWidth)
    log.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOn)
    log.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAsNeeded)
    log.setMinimumHeight(min_height)
    log.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Expanding)
    return log


def output_table(headers: list[str]) -> QTableWidget:
    table = QTableWidget(0, len(headers))
    table.setHorizontalHeaderLabels(headers)
    table.setAlternatingRowColors(True)
    table.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOn)
    table.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAsNeeded)
    table.horizontalHeader().setStretchLastSection(True)
    table.horizontalHeader().setDefaultAlignment(
        Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter
    )
    table.horizontalHeader().setHighlightSections(False)
    # 2026-12-28: results are what the vehicle answered. A cell must not be
    # editable by a double-click, and row numbers are not vehicle data.
    table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
    table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
    table.verticalHeader().setVisible(False)
    table.setTabKeyNavigation(False)
    table.setMinimumHeight(84)
    table.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Expanding)
    return table


def fit_columns(table: QTableWidget, *, pad: int = 18) -> None:
    """Size every column but the last to its text, measured with font metrics."""
    table.resizeColumnsToContents()
    for col in range(table.columnCount() - 1):
        table.setColumnWidth(col, table.columnWidth(col) + pad)


def output_tree(headers: list[str]) -> QTreeWidget:
    tree = QTreeWidget()
    tree.setHeaderLabels(headers)
    tree.setRootIsDecorated(False)
    tree.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOn)
    tree.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAsNeeded)
    tree.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Expanding)
    return tree


def group(title: str) -> tuple[QGroupBox, QVBoxLayout]:
    box = QGroupBox(title)
    box.setSizePolicy(QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Maximum)
    lay = QVBoxLayout(box)
    lay.setContentsMargins(10, 14, 10, 10)
    lay.setSpacing(6)
    return box, lay


def card() -> tuple[QFrame, QVBoxLayout]:
    box = QFrame()
    box.setObjectName("card")
    box.setSizePolicy(QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Maximum)
    lay = QVBoxLayout(box)
    lay.setContentsMargins(10, 8, 10, 8)
    lay.setSpacing(6)
    return box, lay


class PageBody(QWidget):
    """Left control column (fixed width, scrolls when short) + output pane.

    2026-12-28: the column used to be squeezed when the window was short. On a
    1366 x 768 screen the Write tab's confirm boxes were drawn on top of each
    other. The column now scrolls instead, and the progress line is pinned
    under it so it is always in view.
    """

    def __init__(self, parent=None):
        super().__init__(parent)
        row = QHBoxLayout(self)
        row.setContentsMargins(12, 12, 12, 12)
        row.setSpacing(12)

        self.column = QWidget()
        self.column.setObjectName("controlColumn")
        self.column.setFixedWidth(CONTROL_WIDTH)
        col = QVBoxLayout(self.column)
        col.setContentsMargins(0, 0, 0, 0)
        col.setSpacing(8)

        self.controls = QWidget()
        self.controls.setObjectName("controlColumnInner")
        self.control_layout = QVBoxLayout(self.controls)
        # Right margin keeps text clear of the scroll bar when it shows.
        self.control_layout.setContentsMargins(0, 0, _SCROLL_GUTTER, 0)
        self.control_layout.setSpacing(8)

        self.scroll = QScrollArea()
        self.scroll.setObjectName("controlScroll")
        self.scroll.setFrameShape(QFrame.Shape.NoFrame)
        self.scroll.setWidgetResizable(True)
        self.scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.scroll.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAsNeeded)
        self.scroll.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.scroll.setWidget(self.controls)
        col.addWidget(self.scroll, 1)

        self.footer_layout = QVBoxLayout()
        self.footer_layout.setContentsMargins(0, 0, _SCROLL_GUTTER, 0)
        self.footer_layout.setSpacing(6)
        col.addLayout(self.footer_layout, 0)
        row.addWidget(self.column, 0)

        self.output = QWidget()
        self.output.setObjectName("outputPane")
        self.output.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Expanding)
        self.output_layout = QVBoxLayout(self.output)
        self.output_layout.setContentsMargins(0, 0, 0, 0)
        self.output_layout.setSpacing(8)
        # 2026-12-29: at 150 % display scaling a 1366 x 768 screen leaves about
        # 911 x 450. The minimum heights of the tables and the log together
        # made the window taller than that, and its lower edge ended up under
        # the taskbar. The pane scrolls instead.
        self.output_scroll = QScrollArea()
        self.output_scroll.setObjectName("controlScroll")
        self.output_scroll.setFrameShape(QFrame.Shape.NoFrame)
        self.output_scroll.setWidgetResizable(True)
        self.output_scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAsNeeded)
        self.output_scroll.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAsNeeded)
        self.output_scroll.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.output_scroll.setWidget(self.output)
        self.output_scroll.setMinimumSize(160, 120)
        row.addWidget(self.output_scroll, 1)

    def add_control(self, widget: QWidget) -> None:
        self.control_layout.addWidget(widget)

    def add_footer(self, widget: QWidget) -> None:
        """Pinned under the scrolling column (progress line)."""
        self.footer_layout.addWidget(widget)

    def add_output(self, widget: QWidget, stretch: int = 1) -> None:
        self.output_layout.addWidget(widget, stretch)


class ActivityBar(QWidget):
    """Progress + one sentence about this tab's job.

    States: idle, busy, done, failed, warn, other (another tab's job).
    2026-12-28: the bar is full only in state 'done'. A step that failed, was
    refused, or did not run can not render as a full bar.
    """

    def __init__(self, parent=None):
        super().__init__(parent)
        lay = QVBoxLayout(self)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(4)
        self.bar = QProgressBar()
        self.bar.setRange(0, 100)
        self.bar.setValue(0)
        self.bar.setTextVisible(False)
        self.label = QLabel("Ready.")
        self.label.setObjectName("muted")
        self.label.setWordWrap(True)
        self.label.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        lay.addWidget(self.bar)
        lay.addWidget(self.label)
        self.state = "idle"

    # --- states
    def _show(self, state: str, text: str, role: str, pct: int | None) -> None:
        self.state = state
        # The percentage is written in the sentence, not on the bar: light
        # text on the light-blue fill was 1.9:1 and could not be read.
        shown = f"{int(pct)} %  ·  {text}" if state == "busy" and pct is not None else text
        set_label_role(self.label, role)
        self.label.ensurePolished()
        fitted = self._fit_words(shown)
        self.label.setText(fitted)
        self.label.setToolTip(shown if fitted != shown else "")
        if pct is None:
            self.bar.setRange(0, 0)
            return
        self.bar.setRange(0, 100)
        self.bar.setValue(max(0, min(100, int(pct))))

    def _fit_words(self, text: str) -> str:
        """Shorten a word that is wider than the column in its middle.

        2026-12-28: a label can not break a long file name. It was cut off at
        the edge. The full text is in the tooltip and in the tab's log.
        """
        fm = self.label.fontMetrics()
        room = CONTROL_WIDTH - _SCROLL_GUTTER - 8

        def fit(m: re.Match) -> str:
            return fm.elidedText(m.group(0), Qt.TextElideMode.ElideMiddle, room)

        return re.sub(r"[^\s/\\]+", fit, text)

    def idle(self, text: str = "Ready.") -> None:
        self._show("idle", text or "Ready.", "muted", 0)

    def busy(self, text: str, pct: int | None = None) -> None:
        """Job running. pct None = no measured progress (moving bar)."""
        if pct is not None:
            pct = max(0, min(99, int(pct)))
        self._show("busy", text or "Working…", "", pct)

    def done(self, text: str) -> None:
        self._show("done", text, "", 100)

    def failed(self, text: str) -> None:
        self._show("failed", text or "Failed.", "bad", 0)

    def warn(self, text: str) -> None:
        self._show("warn", text, "warn", 0)

    def other(self, text: str) -> None:
        """Another tab's job is running."""
        self._show("other", text, "muted", 0)

    def settle(self) -> bool:
        """Session went idle. A bar still in 'busy' means the job ended without
        reporting a result. Returns True when that happened."""
        if self.state == "other":
            self.idle()
            return False
        if self.state == "busy":
            self.failed("Stopped before it finished. No result was reported.")
            return True
        return False

    # --- old entry point, same arguments
    def set_activity(self, text: str, *, pct: int | None = None, active: bool = False) -> None:
        if active:
            self.busy(text, pct)
        elif text in NOT_DONE_TEXTS:
            self.warn(text)
        elif pct is not None and int(pct) >= 100:
            self.done(text)
        elif not text or text == "Ready.":
            self.idle()
        else:
            self.failed(text)


def route_activity(bar: ActivityBar, info: dict, own_ops: tuple[str, ...]) -> None:
    """Show a session activity message on a tab's bar.

    The message is shown in full when it belongs to one of this tab's jobs.
    For another tab's job the bar only says that the session is busy, which is
    also why this tab's buttons are off.
    """
    op = str(info.get("op") or "")
    active = bool(info.get("active"))
    text = str(info.get("text") or "")
    if op in own_ops:
        bar.set_activity(text, pct=info.get("pct"), active=active)
        return
    if active and op:
        bar.other(f"Busy: {OP_LABELS.get(op, op)}. This tab's buttons are off until it ends.")
    elif bar.state == "other":
        bar.idle()


def busy_elsewhere(bar: ActivityBar, busy: bool, op: str, own_ops: tuple[str, ...]) -> bool:
    """busy_changed handler shared by the tabs.

    Returns True when the session went idle while this tab's bar still showed a
    running job, i.e. the job ended without a result. The session reports the
    reason on its error signal right after.
    """
    if busy:
        if op and op not in own_ops:
            bar.other(
                f"Busy: {OP_LABELS.get(op, op)}. This tab's buttons are off until it ends."
            )
        return False
    return bar.settle()


class ConfirmDialog(QDialog):
    """Yes/no question before a job that changes the vehicle or the ECM.

    2026-12-28: replaces the stock question box.
    - The default button and the Escape key are 'do not do it'. Enter can not
      start a write, an erase or a code clear.
    - The button that starts the job says what it starts.
    - Long detail text scrolls, and the dialog is never taller than the screen.
      The stock box grew to 1236 px on a LATE clone and pushed its buttons off
      a 1080 px screen.
    - 'pinned' text stays in view above the scrolling part (which file is
      written, which ECU it goes to).
    """

    def __init__(
        self,
        parent,
        title: str,
        question: str,
        detail: str = "",
        *,
        proceed: str = "Yes",
        cancel: str = "Cancel",
        pinned: str = "",
    ):
        super().__init__(parent)
        self.setWindowTitle(title)
        self.setModal(True)
        self.accepted_by_user = False
        lay = QVBoxLayout(self)
        lay.setContentsMargins(16, 14, 16, 12)
        lay.setSpacing(10)

        self.question = QLabel(question)
        self.question.setObjectName("dialogQuestion")
        self.question.setWordWrap(True)
        self.question.setTextFormat(Qt.TextFormat.PlainText)
        lay.addWidget(self.question)

        self.pinned = QLabel(pinned)
        self.pinned.setObjectName("dialogPinned")
        self.pinned.setWordWrap(True)
        self.pinned.setTextFormat(Qt.TextFormat.PlainText)
        self.pinned.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        self.pinned.setVisible(bool(pinned))
        lay.addWidget(self.pinned)

        self.detail = QLabel(detail)
        self.detail.setWordWrap(True)
        self.detail.setTextFormat(Qt.TextFormat.PlainText)
        self.detail.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        self.detail.setAlignment(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignTop)
        self.detail.setContentsMargins(0, 0, _SCROLL_GUTTER, 0)
        self.scroll = QScrollArea()
        self.scroll.setObjectName("dialogScroll")
        self.scroll.setFrameShape(QFrame.Shape.NoFrame)
        self.scroll.setWidgetResizable(True)
        self.scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.scroll.setWidget(self.detail)
        self.scroll.setVisible(bool(detail))
        lay.addWidget(self.scroll, 1)

        row = QHBoxLayout()
        row.setSpacing(8)
        row.addStretch(1)
        self.cancel_btn = QPushButton(cancel)
        self.cancel_btn.setObjectName("primary")
        self.proceed_btn = QPushButton(proceed)
        self.proceed_btn.setAutoDefault(False)
        self.proceed_btn.setDefault(False)
        self.cancel_btn.setAutoDefault(True)
        self.cancel_btn.setDefault(True)
        self.cancel_btn.clicked.connect(self.reject)
        self.proceed_btn.clicked.connect(self._proceed)
        row.addWidget(self.proceed_btn)
        row.addWidget(self.cancel_btn)
        lay.addLayout(row)
        self.cancel_btn.setFocus()
        self._fit(bool(detail))

    def _fit(self, has_detail: bool) -> None:
        width = 540
        screen = self.screen() or QGuiApplication.primaryScreen()
        avail_h = screen.availableGeometry().height() if screen else 720
        avail_w = screen.availableGeometry().width() if screen else 1024
        width = min(width, max(320, avail_w - 80))
        self.setFixedWidth(width)
        inner = width - 32 - _SCROLL_GUTTER
        want = self.detail.heightForWidth(inner) if has_detail else 0
        chrome = (
            self.question.heightForWidth(width - 32)
            + self.cancel_btn.sizeHint().height()
            + 14
            + 12
            + 2 * 10
        )
        if self.pinned.text():
            chrome += self.pinned.heightForWidth(width - 32 - 20) + 10 + 16
        limit = max(240, avail_h - 120)
        if has_detail:
            self.scroll.setMinimumHeight(min(want + 4, max(80, limit - chrome)))
        self.resize(width, min(chrome + want + 8, limit))

    def _proceed(self) -> None:
        self.accepted_by_user = True
        self.accept()

    def default_button(self) -> QPushButton | None:
        for b in (self.cancel_btn, self.proceed_btn):
            if b.isDefault():
                return b
        return None


def confirm(
    parent,
    title: str,
    question: str,
    detail: str = "",
    *,
    proceed: str,
    cancel: str = "Cancel",
    pinned: str = "",
) -> bool:
    """True only when the user pressed the proceed button."""
    dlg = ConfirmDialog(
        parent, title, question, detail, proceed=proceed, cancel=cancel, pinned=pinned
    )
    dlg.exec()
    ok = bool(dlg.accepted_by_user)
    dlg.deleteLater()
    return ok
