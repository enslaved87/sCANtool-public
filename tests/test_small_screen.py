"""The window on small and scaled screens. Offscreen, no adapter, no ECU.

2026-12-29: a 1366 x 768 laptop at 150 % display scaling leaves about 911 x 449
for the window. Its minimum was taller, so the lower edge sat under the taskbar.
"""

from __future__ import annotations

import os
import sys

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest
from PySide6.QtCore import QPoint
from PySide6.QtWidgets import QApplication, QTabWidget

from scantool_public import theme
from scantool_public.main_window import MainWindow


@pytest.fixture(scope="module")
def app():
    a = QApplication.instance() or QApplication(sys.argv[:1])
    theme.apply(a)
    return a


@pytest.mark.parametrize("size", [(1366, 690), (1093, 560), (911, 449), (800, 420)])
def test_every_tab_stays_inside_the_window(app, size):
    win = MainWindow()
    try:
        win.show()
        win.resize(*size)
        app.processEvents()
        assert (win.width(), win.height()) == size
        tabs = win.findChild(QTabWidget)
        for i in range(tabs.count()):
            tabs.setCurrentIndex(i)
            app.processEvents()
            page = tabs.widget(i)
            end = page.mapTo(win, QPoint(page.width(), page.height()))
            assert end.x() <= size[0] and end.y() <= size[1], tabs.tabText(i)
            assert (win.width(), win.height()) == size, tabs.tabText(i)
        end = win.btn_disc.mapTo(win, QPoint(win.btn_disc.width(), 0))
        assert end.x() <= size[0]
    finally:
        win.close()
        win.deleteLater()
        app.processEvents()


def test_the_name_shows_only_when_there_is_room(app):
    win = MainWindow()
    try:
        win.show()
        win.resize(1180, 640)
        app.processEvents()
        assert win._brand.isVisible()
        win.resize(850, 449)
        app.processEvents()
        assert not win._brand.isVisible()
    finally:
        win.close()
        win.deleteLater()
        app.processEvents()


def test_the_rules_table_uses_the_room_it_gets_back(app):
    """Narrow first, then wide: the first column must not stay wrapped."""
    win = MainWindow()
    try:
        win.show()
        tabs = win.findChild(QTabWidget)
        tabs.setCurrentWidget(win._write_page)
        tree = win._write_page.tree
        got = []
        for size in ((1366, 690), (850, 449), (1366, 690)):
            win.resize(*size)
            for _ in range(5):
                app.processEvents()
            got.append((tree.columnWidth(0), tree.topLevelItem(0).sizeHint(0).height()))
        fm = tree.fontMetrics()
        assert got[0] == got[2]
        assert got[0][0] > fm.horizontalAdvance(tree.topLevelItem(0).text(0))
        assert got[0][1] < 2 * fm.height()  # one line
        assert got[1][0] < got[0][0]
    finally:
        win.close()
        win.deleteLater()
        app.processEvents()
