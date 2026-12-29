"""Dark professional chrome — Fusion palette, check PNGs in data/."""

from __future__ import annotations

from PySide6.QtGui import QColor, QPalette
from PySide6.QtWidgets import QApplication, QStyleFactory

from scantool_public.paths import DATA_DIR

BG = "#070b12"
PANEL = "#0e1520"
CARD = "#141c2b"
GRID = "#1e2a3c"
FG = "#e2e8f0"
MUTED = "#64748b"
ACCENT = "#38bdf8"
OK = "#22c55e"
WARN = "#f59e0b"
BAD = "#ef4444"
DIM = "#94a3b8"
# 2026-12-28: text colours measured against the backgrounds they sit on.
# MUTED on BG is 4.1:1 and on CARD 3.6:1, too low for text people must read.
# SUBTLE is 5.6:1 on BG and 4.9:1 on CARD. BAD_TEXT is 7.1:1 on BG and
# 5.4:1 on the danger button. MUTED stays for disabled controls only.
SUBTLE = "#7c8aa0"
BAD_TEXT = "#f87171"

_CHECK_ON = (DATA_DIR / "check_on.png").resolve().as_posix()
_CHECK_OFF = (DATA_DIR / "check_off.png").resolve().as_posix()

SHEET = f"""
QMainWindow, QWidget {{
    background: {BG}; color: {FG};
    font-family: 'Segoe UI'; font-size: 9.5pt;
}}
QDialog {{ background: {PANEL}; }}
QLabel, QCheckBox, QRadioButton {{ background: transparent; }}
QMessageBox {{ messagebox-text-interaction-flags: 5; }}
QScrollArea#controlScroll, QScrollArea#dialogScroll {{ background: transparent; border: none; }}
QScrollArea#dialogScroll > QWidget > QWidget {{ background: transparent; }}
QMenuBar {{ background: {PANEL}; color: {FG}; border-bottom: 1px solid {GRID}; }}
QMenu {{ background: {PANEL}; color: {FG}; border: 1px solid {GRID}; }}
QMenu::item:selected {{ background: {GRID}; }}
QTabWidget::pane {{ border: 1px solid {GRID}; background: {BG}; }}
QTabBar::tab {{
    background: {CARD}; color: {DIM}; padding: 7px 14px;
    border: 1px solid {GRID}; border-bottom: none; margin-right: 2px;
}}
QTabBar::tab:selected {{ background: {GRID}; color: {FG}; font-weight: 600; }}
QPushButton {{
    background: {CARD}; color: {FG}; border: 1px solid {GRID};
    border-radius: 3px; padding: 4px 12px; min-height: 22px;
}}
QPushButton:hover {{ border-color: {ACCENT}; }}
QPushButton:focus {{ border: 1px solid {ACCENT}; }}
QPushButton#primary {{
    background: {ACCENT}; color: #041018; border-color: {ACCENT}; font-weight: 600;
}}
QPushButton#primary:hover {{ background: #7dd3fc; }}
QPushButton#primary:focus {{ border: 2px solid {FG}; padding: 3px 11px; }}
QPushButton#danger {{
    background: #3f1d1d; color: {BAD_TEXT}; border-color: #7f1d1d;
}}
QPushButton#danger:focus {{ border: 1px solid {BAD_TEXT}; }}
QPushButton#connected {{
    background: {OK}; color: #041018; border-color: {OK}; font-weight: 600;
}}
QPushButton#active {{
    background: {WARN}; color: #041018; border-color: {WARN}; font-weight: 600;
}}
QPushButton:disabled {{ color: {MUTED}; background: {PANEL}; }}
QPushButton#primary:disabled, QPushButton#danger:disabled {{
    color: {MUTED}; background: {PANEL}; border-color: {GRID}; font-weight: 400;
}}
QPushButton#connected:disabled {{
    background: {OK}; color: #041018; border-color: {OK};
}}
QPushButton#active:disabled {{
    background: {WARN}; color: #041018; border-color: {WARN};
}}
QLineEdit, QComboBox, QSpinBox, QDoubleSpinBox {{
    background: {CARD}; color: {FG}; border: 1px solid {GRID};
    border-radius: 3px; padding: 3px 6px; min-height: 22px;
}}
QLineEdit:focus, QComboBox:focus, QSpinBox:focus, QDoubleSpinBox:focus {{
    border-color: {ACCENT};
}}
QLineEdit:disabled, QComboBox:disabled, QSpinBox:disabled, QDoubleSpinBox:disabled {{
    color: {MUTED}; background: {PANEL};
}}
QComboBox QAbstractItemView {{
    background: {PANEL}; color: {FG}; selection-background-color: {GRID};
}}
QTableWidget, QTreeWidget, QListWidget, QPlainTextEdit, QTextEdit {{
    background: {CARD}; color: {FG}; border: 1px solid {GRID};
    gridline-color: {GRID}; alternate-background-color: {PANEL};
    selection-background-color: {GRID}; selection-color: {FG};
}}
QTableWidget:focus, QTreeWidget:focus, QListWidget:focus, QPlainTextEdit:focus {{
    border-color: {ACCENT};
}}
QTableWidget::item, QTreeWidget::item {{ padding: 2px 6px; }}
QAbstractScrollArea::corner {{ background: {PANEL}; border: none; }}
QPlainTextEdit#outputLog {{
    font-family: 'Cascadia Mono', 'Consolas', 'Courier New', monospace; font-size: 9pt;
}}
QHeaderView::section {{
    background: {PANEL}; color: {DIM}; padding: 4px 8px;
    border: none; border-bottom: 1px solid {GRID}; border-right: 1px solid {GRID};
}}
QProgressBar {{
    border: 1px solid {GRID}; border-radius: 3px; height: 14px;
    background: {PANEL}; color: {FG}; text-align: center;
}}
QProgressBar::chunk {{ background: {ACCENT}; }}
QStatusBar {{ background: {PANEL}; border-top: 1px solid {GRID}; color: {DIM}; }}
QWidget#sessionBar {{ background: {PANEL}; border-bottom: 1px solid {GRID}; }}
QWidget#controlColumn, QWidget#controlColumnInner {{ background: {BG}; }}
QWidget#outputPane {{ background: {BG}; }}
QLabel#muted {{ color: {SUBTLE}; }}
QLabel#hint {{ color: {DIM}; }}
QLabel#ok {{ color: {OK}; font-weight: 600; }}
QLabel#warn {{ color: {WARN}; font-weight: 600; }}
QLabel#bad {{ color: {BAD_TEXT}; font-weight: 600; }}
QLabel#pageTitle {{ font-size: 11pt; }}
QLabel#dialogQuestion {{ font-size: 10.5pt; font-weight: 600; }}
QLabel#dialogPinned {{
    background: {CARD}; border: 1px solid {GRID}; border-radius: 4px; padding: 8px 10px;
}}
QLabel#fieldName {{ color: {DIM}; }}
QFrame#card {{
    background: {CARD}; border: 1px solid {GRID}; border-radius: 6px;
}}
QGroupBox {{
    color: {DIM}; border: 1px solid {GRID}; border-radius: 6px;
    margin-top: 10px; background: {CARD}; font-weight: 600;
}}
QGroupBox::title {{ subcontrol-origin: margin; left: 8px; padding: 0 4px; }}
QCheckBox {{ color: {FG}; spacing: 8px; padding: 1px 2px; }}
QCheckBox:disabled {{ color: {MUTED}; }}
QCheckBox:focus {{ border: 1px solid {ACCENT}; border-radius: 3px; padding: 0px 1px; }}
QCheckBox::indicator, QListWidget::indicator, QListView::indicator {{
    width: 16px; height: 16px;
    border: none;
    background: transparent;
}}
QCheckBox::indicator:unchecked, QListWidget::indicator:unchecked,
QListView::indicator:unchecked {{
    image: url("{_CHECK_OFF}");
}}
QCheckBox::indicator:checked, QListWidget::indicator:checked,
QListView::indicator:checked {{
    image: url("{_CHECK_ON}");
}}
QScrollBar:vertical {{ background: {PANEL}; width: 12px; margin: 0; }}
QScrollBar::handle:vertical {{ background: #33445c; min-height: 24px; border-radius: 4px; }}
QScrollBar:horizontal {{ background: {PANEL}; height: 12px; margin: 0; }}
QScrollBar::handle:horizontal {{ background: #33445c; min-width: 24px; border-radius: 4px; }}
QScrollBar::add-line, QScrollBar::sub-line {{ width: 0; height: 0; border: none; background: none; }}
QScrollBar::add-page, QScrollBar::sub-page {{ background: none; }}
QWidget#liveChart {{ background: {CARD}; }}
QToolTip {{ background: {PANEL}; color: {FG}; border: 1px solid {GRID}; }}
"""


def apply(app: QApplication) -> None:
    app.setStyle(QStyleFactory.create("Fusion"))
    pal = QPalette()
    window = QColor(BG)
    base = QColor(CARD)
    text = QColor(FG)
    hi = QColor(ACCENT)
    pal.setColor(QPalette.ColorRole.Window, window)
    pal.setColor(QPalette.ColorRole.WindowText, text)
    pal.setColor(QPalette.ColorRole.Base, base)
    pal.setColor(QPalette.ColorRole.AlternateBase, QColor(PANEL))
    pal.setColor(QPalette.ColorRole.ToolTipBase, QColor(PANEL))
    pal.setColor(QPalette.ColorRole.ToolTipText, text)
    pal.setColor(QPalette.ColorRole.Text, text)
    pal.setColor(QPalette.ColorRole.Button, QColor(CARD))
    pal.setColor(QPalette.ColorRole.ButtonText, text)
    pal.setColor(QPalette.ColorRole.Highlight, hi)
    pal.setColor(QPalette.ColorRole.HighlightedText, QColor("#041018"))
    pal.setColor(QPalette.ColorRole.PlaceholderText, QColor(MUTED))
    pal.setColor(QPalette.ColorRole.BrightText, QColor(BAD))
    app.setPalette(pal)
    app.setStyleSheet(SHEET)
