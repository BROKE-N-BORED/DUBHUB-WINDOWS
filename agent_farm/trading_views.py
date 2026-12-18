"""Painted trading views in the hive material: dark glass, creep
green and teal, amber core light. Adapted from your recorder.
Dots and lines are cached pixmaps, rebuilt only when data changes."""
from .timeutil import format_time as _local_time, local_datetime
import math
from datetime import datetime, timezone
from zoneinfo import ZoneInfo
from datetime import datetime

from PySide6.QtCore import Qt, Signal
from PySide6.QtGui import QBrush, QColor, QPainter, QPen, QPixmap
from PySide6.QtWidgets import QWidget

GREEN = QColor("#8fd14f")
TEAL = QColor("#63dcc2")
AMBER = QColor("#ffcf7d")
RED = QColor("#ff7b72")
ORANGE = QColor("#ffb35c")
MUTED = QColor("#9db3a4")
LINE = QColor(120, 170, 150, 70)
GLASS = QColor(5, 18, 17, 205)


def _glass(p, rect):
    p.setBrush(QBrush(GLASS))
    p.setPen(QPen(QColor(150, 230, 200, 90), 1))
    p.drawRoundedRect(rect.adjusted(1, 1, -1, -1), 14, 14)


class PriceChart(QWidget):
    def __init__(self):
        super().__init__()
        self.setMinimumHeight(190)
        self.rows, self.target = [], None

    def set_data(self, rows, target):
        self.rows = [r for r in rows if r["standin"] is not None]
        self.target = target
        self.update()

    def paintEvent(self, _):
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        _glass(p, self.rect())
        if len(self.rows) < 2:
            p.setPen(MUTED)
            p.drawText(self.rect(), Qt.AlignCenter,
                       "No price line yet. The hive draws it from the "
                       "prices it saves every minute.")
            return
        vals = [r["standin"] for r in self.rows]
        if self.target:
            vals.append(self.target)
        lo, hi = min(vals), max(vals)
        pad = max((hi - lo) * 0.18, 5)
        lo -= pad; hi += pad
        t0, t1 = self.rows[0]["ts"], self.rows[-1]["ts"]
        left, right, top, bottom = 82, self.width() - 18, 16, self.height() - 28
        X = lambda t: left + (right - left) * (t - t0) / max(1, t1 - t0)
        Y = lambda v: top + (bottom - top) * (hi - v) / (hi - lo)
        for i in range(5):
            v = lo + (hi - lo) * i / 4
            p.setPen(QPen(LINE, 1))
            p.drawLine(left, int(Y(v)), right, int(Y(v)))
            p.setPen(MUTED)
            p.drawText(6, int(Y(v)) + 4, "${:,.0f}".format(v))
        if self.target:
            p.setPen(QPen(AMBER, 2, Qt.DashLine))
            p.drawLine(left, int(Y(self.target)), right, int(Y(self.target)))
            p.setPen(AMBER)
            p.drawText(left + 6, int(Y(self.target)) - 6,
                       "target ${:,.2f}".format(self.target))
        pts = [(X(r["ts"]), Y(r["standin"])) for r in self.rows]
        p.setPen(QPen(QColor(99, 220, 194, 70), 7))  # creep glow under
        for a, b in zip(pts, pts[1:]):
            p.drawLine(int(a[0]), int(a[1]), int(b[0]), int(b[1]))
        p.setPen(QPen(TEAL, 2.5))
        for a, b in zip(pts, pts[1:]):
            p.drawLine(int(a[0]), int(a[1]), int(b[0]), int(b[1]))
        p.setBrush(QBrush(AMBER)); p.setPen(Qt.NoPen)
        p.drawEllipse(int(pts[-1][0]) - 5, int(pts[-1][1]) - 5, 10, 10)
        p.setPen(MUTED)
        fmt = lambda t: _local_time(t, with_zone=True)
        p.drawText(left, self.height() - 7, fmt(t0))
        p.drawText(right - 70, self.height() - 7, fmt(t1))


class DotView(QWidget):
    """Real windows as dots. Click a dot to see that window."""
    picked = Signal(str)

    def __init__(self, height=320):
        super().__init__()
        self.setMinimumHeight(height)
        self.rows, self.missed, self.current = [], set(), None
        self.points = []
        self._cache = None

    def set_data(self, rows, missed, current):
        self.rows, self.missed, self.current = rows, missed, current
        self._cache = None
        self.update()

    def resizeEvent(self, e):
        self._cache = None
        super().resizeEvent(e)

    def color(self, w):
        if w["ticker"] == self.current:
            return QColor(AMBER)
        if w["ticker"] in self.missed:
            return QColor(ORANGE)
        return QColor(GREEN if w["result"] == "yes" else RED)

    def mousePressEvent(self, e):
        best, dist = None, 16 ** 2
        for x, y, w in self.points:
            d = (x - e.position().x()) ** 2 + (y - e.position().y()) ** 2
            if d < dist:
                best, dist = w, d
        if best:
            self.picked.emit(best["ticker"])

    def paintEvent(self, _):
        if self._cache is None or self._cache.size() != self.size():
            self._cache = QPixmap(self.size())
            self._cache.fill(Qt.transparent)
            p = QPainter(self._cache)
            p.setRenderHint(QPainter.Antialiasing)
            _glass(p, self.rect())
            if self.rows:
                self.draw(p)
            else:
                p.setPen(MUTED)
                p.drawText(self.rect(), Qt.AlignCenter,
                           "Nothing to draw yet. Recorded windows fill "
                           "this in by themselves.")
            p.end()
        QPainter(self).drawPixmap(0, 0, self._cache)


class Torus(DotView):
    """Around the ring is the time of day, around the tube is the day."""
    def draw(self, p):
        rows = [w for w in self.rows if w["close_ts"]]
        days = sorted({local_datetime(w["close_ts"]).date() for w in rows})
        day_at = {d: i for i, d in enumerate(days)}
        cx, cy = self.width() / 2, self.height() / 2
        R = min(self.width() * 0.34, self.height() * 0.40)
        r = R * 0.42
        tilt, spin = math.radians(62), math.radians(-18)
        placed = []
        for w in rows:
            d = local_datetime(w["close_ts"])
            theta = 2 * math.pi * (d.hour * 3600 + d.minute * 60) / 86400 - math.pi / 2
            phi = 2 * math.pi * day_at[d.date()] / max(1, len(days))
            x = (R + r * math.cos(phi)) * math.cos(theta)
            y = (R + r * math.cos(phi)) * math.sin(theta)
            z = r * math.sin(phi)
            y, z = (y * math.cos(tilt) - z * math.sin(tilt),
                    y * math.sin(tilt) + z * math.cos(tilt))
            x, y = (x * math.cos(spin) - y * math.sin(spin),
                    x * math.sin(spin) + y * math.cos(spin))
            placed.append((cx + x, cy + y, z, w))
        p.setPen(QPen(QColor(99, 220, 194, 42), 1))
        ordered = sorted(placed, key=lambda a: a[3]["close_ts"])
        for a, b in zip(ordered, ordered[1:]):
            p.drawLine(int(a[0]), int(a[1]), int(b[0]), int(b[1]))
        self.points = []
        for x, y, z, w in sorted(placed, key=lambda a: a[2]):
            c = self.color(w)
            if w["ticker"] != self.current:
                c.setAlpha(120 if z < 0 else 235)
            p.setBrush(QBrush(c)); p.setPen(Qt.NoPen)
            s = 8 if w["ticker"] == self.current else 4
            p.drawEllipse(int(x - s / 2), int(y - s / 2), s, s)
            self.points.append((x, y, w))


class Spiral(DotView):
    """One loop per day, midnight at the top, oldest in the middle."""
    def draw(self, p):
        rows = [w for w in self.rows if w["close_ts"]]
        days = sorted({local_datetime(w["close_ts"]).date() for w in rows})
        day_at = {d: i for i, d in enumerate(days)}
        cx, cy = self.width() / 2, self.height() / 2
        maxr = min(self.width(), self.height()) / 2 - 24
        p.setPen(QPen(LINE, 1))
        for i in range(len(days)):
            rr = 18 + (maxr - 18) * (i + 1) / max(1, len(days))
            p.drawEllipse(int(cx - rr), int(cy - rr), int(2 * rr), int(2 * rr))
        p.setPen(MUTED)
        p.drawText(int(cx) - 28, 16, "midnight")
        self.points = []
        for w in sorted(rows, key=lambda x: x["close_ts"]):
            d = local_datetime(w["close_ts"])
            a = 2 * math.pi * (d.hour * 3600 + d.minute * 60) / 86400 - math.pi / 2
            rr = 18 + (maxr - 18) * (day_at[d.date()] + 1) / max(1, len(days))
            x, y = cx + rr * math.cos(a), cy + rr * math.sin(a)
            p.setBrush(QBrush(self.color(w))); p.setPen(Qt.NoPen)
            s = 8 if w["ticker"] == self.current else 4
            p.drawEllipse(int(x - s / 2), int(y - s / 2), s, s)
            self.points.append((x, y, w))
