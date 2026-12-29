"""Tiny live chart — QPainter only, no QtCharts / matplotlib."""

from __future__ import annotations

from PySide6.QtCore import QPointF, QRectF, Qt
from PySide6.QtGui import QColor, QFont, QFontMetricsF, QPainter, QPainterPath, QPen
from PySide6.QtWidgets import QWidget

from scantool_public.theme import ACCENT, CARD, DIM, GRID, OK, SUBTLE, WARN

_COLORS = (
    QColor(ACCENT),
    QColor(OK),
    QColor(WARN),
    QColor("#c084fc"),
)
_MAX_POINTS = 240
_MAX_TRACES = 4


def _num(v: float) -> str:
    if abs(v) >= 100:
        return f"{v:.0f}"
    if abs(v) >= 10:
        return f"{v:.1f}"
    return f"{v:.2f}"


class LiveChart(QWidget):
    def __init__(self, parent=None):
        super().__init__(parent)
        self.setObjectName("liveChart")
        self.setMinimumHeight(140)
        self._series: dict[str, list[tuple[float, float]]] = {}
        self._names: dict[str, str] = {}
        self._units: dict[str, str] = {}
        self._marks: list[float] = []
        self._t0: float | None = None
        self._waiting = False
        # 2026-12-28: the chart has no value axis. Say how it is scaled.
        self.setToolTip(
            "Live values of the first four ticked channels. Each trace is scaled "
            "to its own lowest and highest value in the window, so heights of "
            "different traces can not be compared. Dashed lines are marks."
        )

    def reset(
        self,
        pids: list[str],
        names: dict[str, str] | None = None,
        units: dict[str, str] | None = None,
    ) -> None:
        self._series = {p.upper(): [] for p in pids[:_MAX_TRACES]}
        self._names = {k.upper(): (names or {}).get(k, k) for k in self._series}
        self._units = {k.upper(): (units or {}).get(k, "") for k in self._series}
        self._marks = []
        self._t0 = None
        self._waiting = bool(self._series)
        self.update()

    def set_waiting(self, waiting: bool) -> None:
        """True while a log runs. Changes the empty-state text only."""
        self._waiting = bool(waiting)
        self.update()

    def add_row(self, ts: float, values: dict[str, float | None]) -> None:
        if self._t0 is None:
            self._t0 = ts
        t = ts - self._t0
        for pid, series in self._series.items():
            v = values.get(pid)
            if v is None:
                continue
            series.append((t, float(v)))
            if len(series) > _MAX_POINTS:
                del series[: len(series) - _MAX_POINTS]
        self.update()

    def add_mark(self, ts: float) -> None:
        if self._t0 is None:
            self._t0 = ts
        self._marks.append(ts - self._t0)
        if len(self._marks) > 40:
            self._marks = self._marks[-40:]
        self.update()

    def legend_entries(self) -> list[str]:
        """Legend text per drawn trace: name, latest value, range in the window."""
        out = []
        for pid, pts in self._series.items():
            if len(pts) < 2:
                continue
            ys = [v for _, v in pts]
            unit = self._units.get(pid, "")
            unit_s = f" {unit}" if unit else ""
            out.append(
                f"{self._names.get(pid, pid)}  {_num(ys[-1])}{unit_s}"
                f"  ({_num(min(ys))} to {_num(max(ys))})"
            )
        return out

    def paintEvent(self, event) -> None:  # noqa: ARG002
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        r = self.rect().adjusted(8, 6, -8, -6)
        p.fillRect(self.rect(), QColor(CARD))
        p.setPen(QPen(QColor(GRID)))
        p.drawRoundedRect(self.rect().adjusted(0, 0, -1, -1), 6, 6)

        series = [(pid, pts) for pid, pts in self._series.items() if len(pts) >= 2]
        if not series:
            p.setPen(QColor(SUBTLE))
            if self._waiting and self._series:
                text = "Waiting for values. Nothing to draw yet."
            else:
                text = "Start a log to see the chart."
            p.drawText(r, int(Qt.AlignmentFlag.AlignCenter | Qt.TextFlag.TextWordWrap), text)
            p.end()
            return

        # Legend: laid out with font metrics, wraps to as many lines as needed.
        font = QFont(p.font())
        font.setPointSizeF(max(7.5, font.pointSizeF() - 1.0))
        p.setFont(font)
        fm = QFontMetricsF(font)
        line_h = fm.height() + 2
        swatch = fm.height() * 0.6
        gap = fm.horizontalAdvance("    ")
        entries = self.legend_entries()
        placed: list[tuple[float, float, str, QColor]] = []
        x, y = float(r.left()), float(r.top())
        for i, text in enumerate(entries):
            w = swatch + 6 + fm.horizontalAdvance(text)
            if x > r.left() and x + w > r.right():
                x = float(r.left())
                y += line_h
            placed.append((x, y, text, _COLORS[i % len(_COLORS)]))
            x += w + gap
        legend_h = (y - r.top()) + line_h
        for lx, ly, text, color in placed:
            p.setPen(Qt.PenStyle.NoPen)
            p.setBrush(color)
            p.drawRoundedRect(QRectF(lx, ly + (line_h - swatch) / 2, swatch, swatch), 2, 2)
            p.setPen(QColor(DIM))
            p.drawText(
                QRectF(lx + swatch + 6, ly, fm.horizontalAdvance(text) + 2, line_h),
                int(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter),
                text,
            )
        p.setBrush(Qt.BrushStyle.NoBrush)

        t_min = min(pts[0][0] for _, pts in series)
        t_max = max(pts[-1][0] for _, pts in series)
        if t_max <= t_min:
            t_max = t_min + 1.0
        span = t_max - t_min
        foot = f"Last {span:.0f} s. Each trace is scaled to its own range."
        foot_h = line_h
        plot = QRectF(
            r.left(),
            r.top() + legend_h + 4,
            r.width(),
            max(10.0, r.height() - legend_h - 4 - foot_h - 2),
        )
        p.setPen(QColor(SUBTLE))
        p.drawText(
            QRectF(r.left(), plot.bottom() + 2, r.width(), foot_h),
            int(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter),
            fm.elidedText(foot, Qt.TextElideMode.ElideRight, r.width()),
        )

        p.setPen(QPen(QColor(GRID), 1))
        for i in range(0, 5):
            gy = plot.top() + plot.height() * i / 4
            p.drawLine(QPointF(plot.left(), gy), QPointF(plot.right(), gy))

        p.setPen(QPen(QColor("#fdba74"), 1, Qt.PenStyle.DashLine))
        for mt in self._marks:
            if mt < t_min or mt > t_max:
                continue
            mx = plot.left() + (mt - t_min) / span * plot.width()
            p.drawLine(QPointF(mx, plot.top()), QPointF(mx, plot.bottom()))

        inner = plot.adjusted(0, 3, 0, -3)
        for i, (_pid, pts) in enumerate(series):
            color = _COLORS[i % len(_COLORS)]
            ys = [v for _, v in pts]
            lo, hi = min(ys), max(ys)
            flat = hi <= lo
            path = QPainterPath()
            for j, (t, v) in enumerate(pts):
                px = inner.left() + (t - t_min) / span * inner.width()
                if flat:
                    # 2026-12-28: a value that does not change used to sit on
                    # the bottom edge, under every other flat trace.
                    py = inner.center().y() + (i - (len(series) - 1) / 2) * 3
                else:
                    py = inner.bottom() - (v - lo) / (hi - lo) * inner.height()
                pt = QPointF(px, py)
                if j == 0:
                    path.moveTo(pt)
                else:
                    path.lineTo(pt)
            pen = QPen(color, 2.0)
            pen.setCapStyle(Qt.PenCapStyle.RoundCap)
            p.setPen(pen)
            p.drawPath(path)
        p.end()
