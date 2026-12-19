"""The living screens: animated, interactive, real data only.

Dark glass panels (near-opaque, so big type stays readable over the
vision-blur backdrop), creep green and teal, amber core light --
the recorder look, at a glance. Every number, line, tile and pulse
is drawn from saved facts: the countdown is the real close time,
the chart is saved snapshots, a hive pulse only travels when a
real check just landed in the database, and the money bar is the
one allowance split to the cent. Nothing here invents activity,
a price, or a profit.

Animation is cheap on purpose: one 30 fps timer per visible
widget, paused while hidden, no blur per frame, dots capped.
"""
import math
import time
from datetime import datetime

from PySide6.QtCore import QRectF, Qt, QTimer, Signal
from PySide6.QtGui import (QBrush, QColor, QFont, QFontMetrics, QLinearGradient,
                           QPainter, QPainterPath, QPen, QRadialGradient)
from PySide6.QtWidgets import QToolTip, QWidget

from .plain import format_time
from .timeutil import format_clock, local_datetime

INK = QColor("#f4f8ec")
MUTED = QColor("#c3d8c6")
DIM = QColor("#93ad9c")
GREEN = QColor("#8fd14f")
TEAL = QColor("#5eead4")
AMBER = QColor("#ffcf7d")
RED = QColor("#ff8a7a")
SKY = QColor("#7dd3fc")
PANEL = QColor(6, 19, 17, 238)
EDGE = QColor(120, 220, 190, 110)


def money(v, cents=True):
    if v is None:
        return "—"
    v = float(v)
    fmt = ",.2f" if cents else ",.0f"
    return ("-$" if v < 0 else "$") + format(abs(v), fmt)


def signed(v):
    if v is None:
        return "—"
    return ("+$" + format(float(v), ",.2f")) if float(v) > 0 else money(v)


def ago(ts, now=None):
    if not ts:
        return "never"
    s = max(0, int((now or time.time()) - ts))
    if s < 60:
        return "%ds ago" % s
    if s < 3600:
        return "%dm %02ds ago" % divmod(s, 60)
    if s < 86400:
        return "%dh %02dm ago" % (s // 3600, (s % 3600) // 60)
    return "%dd ago" % (s // 86400)


def _duration(seconds):
    if seconds is None:
        return "time not saved"
    seconds = max(0, int(round(float(seconds))))
    if seconds < 60:
        return "%ds old" % seconds
    if seconds < 3600:
        return "%dm %02ds old" % divmod(seconds, 60)
    if seconds < 86400:
        return "%dh %02dm old" % (seconds // 3600,
                                  (seconds % 3600) // 60)
    return "%dd old" % (seconds // 86400)


def trade_value(trade):
    """The unified position value, never a second calculation."""
    if not trade:
        return 0.0
    if trade.get("worth") is not None:
        return float(trade["worth"])
    if trade.get("in_value") is not None:
        return float(trade["in_value"]) + float(trade.get("waiting") or 0)
    return float(trade.get("cost") or 0)


def value_label(trade):
    state = (trade or {}).get("valuation_state")
    if state == "closed_waiting":
        return "CLOSED — WAITING"
    if state == "unknown" or (trade or {}).get("price_known") is False:
        return "CARRIED VALUE"
    return "SELL NOW"


def valuation_words(trade):
    """What the open value is, where it came from, and how old it is."""
    t = trade or {}
    state = t.get("valuation_state")
    source = str(t.get("price_source") or "saved real buyers")
    source = source.replace("orderbook", "real buyers")
    source = source.replace("Orderbook", "Real buyers")
    when = _duration(t.get("price_age_seconds"))
    if state == "closed_waiting":
        return ("Closed, waiting for the result — not a live sell "
                "price. Last saved buyers: %s, %s." % (source, when))
    if state == "unknown" or t.get("price_known") is False:
        note = t.get("valuation_note") or (
            "No saved real buyers yet, so sell-now value is "
            "unknown and this is carried at money in.")
        return (note.replace("depth-walked", "saved-buyer")
                .replace("per-market exit fees out", "exit fees out"))
    bits = ["Estimate until sold: saved real buyers through the whole size",
            "%s, %s" % (source, when)]
    if t.get("exit_fees") is not None:
        bits.append("exit fees %s already out" % money(t["exit_fees"]))
    if float(t.get("unsellable") or 0) > 1e-9:
        bits.append("only %g of %g could sell now; the rest counts $0"
                    % (float(t.get("sellable") or 0),
                       float(t.get("quantity") or 0)))
    if t.get("stale"):
        bits.append("OLD PRICE — not live")
    return " · ".join(bits) + "."


def font(size, bold=False):
    f = QFont()
    f.setPixelSize(int(size))
    f.setBold(bold)
    return f


def panel(p, rect, title=None, accent=TEAL):
    r = QRectF(rect).adjusted(1, 1, -1, -1)
    p.setBrush(QBrush(PANEL))
    p.setPen(QPen(EDGE, 1.2))
    p.drawRoundedRect(r, 16, 16)
    # rim light along the top, the glass signature, baked in paint
    p.setPen(QPen(QColor(200, 255, 235, 70), 1.4))
    p.drawArc(QRectF(r.x() + 2, r.y() + 2, 30, 30), 90 * 16, 90 * 16)
    p.drawLine(int(r.x() + 17), int(r.y() + 2),
               int(r.right() - 17), int(r.y() + 2))
    if title:
        p.setFont(font(13, True))
        p.setPen(accent)
        p.drawText(QRectF(r.x() + 16, r.y() + 8, r.width() - 32, 20),
                   Qt.AlignLeft | Qt.AlignVCenter, title)


def text(p, rect, s, size=14, color=INK, bold=False,
         align=Qt.AlignLeft | Qt.AlignVCenter, wrap=False):
    p.setFont(font(size, bold))
    p.setPen(color)
    flags = align | (Qt.TextWordWrap if wrap else 0)
    p.drawText(QRectF(rect), flags, str(s))


def _elide(value, size, width, bold=False):
    return QFontMetrics(font(size, bold)).elidedText(
        str(value or ""), Qt.ElideRight, int(width))


def chip(p, rect, fill, edge=None, radius=9):
    p.setBrush(QBrush(fill))
    p.setPen(QPen(edge, 1.2) if edge else Qt.NoPen)
    p.drawRoundedRect(QRectF(rect), radius, radius)


def glow_dot(p, cx, cy, r, color, alpha=255):
    g = QRadialGradient(cx, cy, r * 2.6)
    c = QColor(color); c.setAlpha(min(160, alpha)); g.setColorAt(0, c)
    c = QColor(color); c.setAlpha(0); g.setColorAt(1, c)
    p.setPen(Qt.NoPen); p.setBrush(QBrush(g))
    p.drawEllipse(QRectF(cx - r * 2.6, cy - r * 2.6, r * 5.2, r * 5.2))
    c = QColor(color); c.setAlpha(alpha)
    p.setBrush(QBrush(c))
    p.drawEllipse(QRectF(cx - r, cy - r, r * 2, r * 2))


class Anim(QWidget):
    """30 fps while visible, still while hidden."""

    def __init__(self):
        super().__init__()
        self.setMouseTracking(True)
        self._t0 = time.monotonic()
        self._timer = QTimer(self)
        self._timer.timeout.connect(self._tick)
        self._timer.start(33)
        self.frame_ms = 0.0

    @property
    def t(self):
        return time.monotonic() - self._t0

    def _tick(self):
        if self.isVisible():
            self.on_tick()
            self.update()

    def on_tick(self):
        pass

    def paintEvent(self, _event):
        started = time.monotonic()
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        self.draw(p)
        p.end()
        self.frame_ms = (time.monotonic() - started) * 1000.0

    def draw(self, p):
        panel(p, self.rect())


def _lerp(a, b, k=0.14):
    # Printed prices, worth, counts and needles never pass through
    # invented in-between values.  New saved data snaps exact.
    return b


# -- top live strip -------------------------------------------------------

class LiveStrip(Anim):
    """Price, target, real countdown, Yes/No cost, feeds, clock,
    and proof the screen itself is updating."""

    def __init__(self):
        super().__init__()
        self.setFixedHeight(76)
        self.live, self.running, self.stopped = {}, False, False
        self.last_refresh = None
        self.next_refresh = None
        self._shown_price = None

    def set_data(self, live, running, stopped, last_refresh,
                 next_refresh):
        self.live = live or {}
        self.running, self.stopped = running, stopped
        self.last_refresh, self.next_refresh = last_refresh, next_refresh
        self._shown_price = self.live.get("price")

    def on_tick(self):
        price = self.live.get("price")
        if price is not None and self._shown_price is not None:
            self._shown_price = _lerp(self._shown_price, price, 0.10)

    def plain(self):
        d = self.live
        state = "STOPPED" if self.stopped else \
            "RUNNING" if self.running else "NOT RUNNING"
        if not d.get("have"):
            return state + " · Watching: no Bitcoin price saved yet."
        if not d.get("fresh"):
            return ("%s · Old saved price, not live: Bitcoin %s · "
                    "target %s · price %s · %d/3 sources saved then"
                    % (state, money(d.get("price"), False),
                       money(d.get("target"), False),
                       ago(d.get("snap_ts")),
                       d.get("feeds_saved") or 0))
        return ("%s · Watching: Bitcoin %s · target %s · %d/3 price "
                "sources" % (state, money(d.get("price"), False),
                             money(d.get("target"), False),
                             d.get("feeds_live") or 0))

    def draw(self, p):
        panel(p, self.rect())
        now = time.time()
        d, w, h = self.live, self.width(), self.height()
        # running state, big and unmissable
        if self.stopped:
            word, col = "STOPPED", RED
        elif self.running:
            word, col = "RUNNING", GREEN
        else:
            word, col = "NOT RUNNING", AMBER
        glow_dot(p, 24, 30, 7, col)
        text(p, QRectF(38, 12, 150, 34), word,
             16.5 if len(word) > 8 else 19, col, True)
        if self.last_refresh:
            nxt = max(0, int(round((self.next_refresh or now) - now)))
            text(p, QRectF(16, 46, 215, 24),
                 "Updated %s · next in %ds"
                 % (ago(self.last_refresh, now), nxt), 13, MUTED)
            span = max(1.0, (self.next_refresh or now) - self.last_refresh)
            frac = min(1.0, max(0.0, (now - self.last_refresh) / span))
            # Refresh ring in its own space, never over the word.
            p.setPen(QPen(QColor(120, 180, 160, 90), 3))
            p.setBrush(Qt.NoBrush)
            p.drawEllipse(QRectF(188, 17, 22, 22))
            p.setPen(QPen(TEAL, 3.2, Qt.SolidLine, Qt.RoundCap))
            p.drawArc(QRectF(188, 17, 22, 22), 90 * 16,
                      int(-360 * 16 * frac))
        x = 226
        p.setPen(QPen(QColor(120, 180, 160, 60), 1))
        p.drawLine(x - 12, 12, x - 12, h - 12)
        if not d.get("have"):
            text(p, QRectF(x, 10, w - x - 16, h - 20),
                 "No Bitcoin price saved yet — the first check draws "
                 "this strip by itself.", 16, MUTED, wrap=True)
            return
        price, target = self._shown_price, d.get("target")
        fresh = bool(d.get("fresh"))
        ended = bool(d.get("close_ts") and d["close_ts"] <= now)
        stale = not fresh or ended
        text(p, QRectF(x, 6, 250, 18),
             "BITCOIN" if fresh else "BITCOIN — OLD PRICE", 11,
             DIM if fresh else AMBER, True)
        text(p, QRectF(x, 22, 260, 40),
             money(price) if price else "—", 31,
             INK if fresh else MUTED, True)
        x += 228
        if target:
            dist = (d.get("price") or target) - target
            col = (GREEN if dist >= 0 else RED) if fresh else MUTED
            text(p, QRectF(x, 6, 210, 18), "TARGET", 11, DIM, True)
            text(p, QRectF(x, 22, 220, 32), money(target, False),
                 22, AMBER, True)
            text(p, QRectF(x, 52, 220, 20),
                 "%s %s%s" % ("▲ above by" if dist >= 0 else "▼ below by",
                              money(abs(dist), False),
                              "" if fresh else " then"), 14, col, True)
        x += 178
        # countdown ring from the real close time
        close, opened = d.get("close_ts"), d.get("open_ts")
        if close:
            left = close - now
            span = (close - opened) if opened and close > opened else 900
            frac = min(1.0, max(0.0, left / span))
            cx, cy, r = x + 34, h / 2, 30
            p.setPen(QPen(QColor(120, 180, 160, 80), 5))
            p.setBrush(Qt.NoBrush)
            p.drawEllipse(QRectF(cx - r, cy - r, r * 2, r * 2))
            col = TEAL if left > 120 else AMBER if left > 0 else DIM
            p.setPen(QPen(col, 5.5, Qt.SolidLine, Qt.RoundCap))
            p.drawArc(QRectF(cx - r, cy - r, r * 2, r * 2), 90 * 16,
                      int(-360 * 16 * frac))
            label = ("%d:%02d" % divmod(int(left), 60)) if left > 0 \
                else "ended"
            text(p, QRectF(cx - 34, cy - 13, 68, 26), label,
                 16 if left > 0 else 12, INK, True,
                 Qt.AlignCenter)
            text(p, QRectF(x + 74, 10, 130, 20), "WINDOW", 11, DIM, True)
            text(p, QRectF(x + 74, 28, 140, 24),
                 "closes " + format_time(close) if left > 0
                 else "closed " + format_time(close), 15, INK, True)
            text(p, QRectF(x + 74, 50, 150, 20),
                 "price %s" % ago(d.get("snap_ts"), now), 12.5,
                 MUTED if fresh else AMBER, not fresh)
        x += 202
        for name, ask, live_col in (("YES", d.get("yes_ask"), GREEN),
                                    ("NO", d.get("no_ask"), RED)):
            # An ended or old window never shows a live-looking cost.
            col = MUTED if stale else live_col
            chip(p, QRectF(x, 14, 88, 48), QColor(10, 30, 27, 255),
                 QColor(col.red(), col.green(), col.blue(),
                        80 if stale else 150), 12)
            text(p, QRectF(x, 17, 88, 16),
                 name + (" WAS · OLD" if stale else " COSTS"), 9.5,
                 AMBER if stale else DIM, True, Qt.AlignCenter)
            text(p, QRectF(x, 31, 88, 28),
                 "%.0f¢" % (ask * 100) if ask is not None else "—",
                 21, col, True, Qt.AlignCenter)
            x += 95
        # feeds + clock, right edge
        fx = w - 158
        text(p, QRectF(fx, 6, 142, 18),
             "%d/3 PRICE SOURCES" % (d.get("feeds_live") or 0)
             if fresh else
             "%d/3 SAVED · OLD" % (d.get("feeds_saved") or 0), 11,
             TEAL if fresh else AMBER, True)
        for i, (name, value) in enumerate(d.get("feeds") or []):
            glow_dot(p, fx + 8 + i * 48, 36, 5,
                     GREEN if value and fresh else QColor("#5a6b60"))
            text(p, QRectF(fx + i * 48 - 8, 44, 56, 14), name,
                 8.5, DIM, False, Qt.AlignCenter)
        text(p, QRectF(fx, 56, 142, 18),
             format_clock(seconds=True, with_zone=True), 13, MUTED, True)


# -- settlement tape ------------------------------------------------------

class Tape(Anim):
    """Recent settled windows scrolling by. Hover pauses, click
    opens that window. Real records only."""
    picked = Signal(object)

    def __init__(self):
        super().__init__()
        self.setFixedHeight(44)
        self.rows = []
        self._offset = 0.0
        self._hover = False
        self._boxes = []

    def set_data(self, rows):
        self.rows = list(rows or [])[:30]

    def on_tick(self):
        if not self._hover:
            self._offset += 1.1

    def enterEvent(self, _e):
        self._hover = True

    def leaveEvent(self, _e):
        self._hover = False

    def mousePressEvent(self, e):
        for rect, row in self._boxes:
            if rect.contains(e.position()):
                self.picked.emit(row)
                return

    def draw(self, p):
        panel(p, self.rect())
        self._boxes = []
        text(p, QRectF(14, 4, 224, 18), "PAST BITCOIN WINDOWS",
             12, TEAL, True)
        text(p, QRectF(14, 22, 224, 17),
             "green up · red down · scrolling", 11.5, MUTED)
        if not self.rows:
            text(p, QRectF(248, 0, self.width() - 264, self.height()),
                 "None saved yet.", 13, MUTED)
            return
        bw, gap = 196, 10
        total = len(self.rows) * (bw + gap)
        x = 248 - (self._offset % total)
        p.setClipRect(self.rect().adjusted(244, 3, -4, -3))
        while x < self.width():
            for row in self.rows:
                if x + bw > 0 and x < self.width():
                    up = row.get("result") == "yes"
                    col = GREEN if up else RED
                    rect = QRectF(x, 8, bw, 28)
                    chip(p, rect, QColor(12, 34, 28, 255) if up
                         else QColor(40, 18, 16, 255),
                         QColor(col.red(), col.green(), col.blue(), 170),
                         8)
                    text(p, QRectF(x + 10, 8, bw - 16, 28),
                         "%s  %s  %s" % (
                             format_time(row.get("close_ts")),
                             "▲ UP" if up else "▼ DOWN",
                             money(row.get("expiration_value"), False)
                             if row.get("expiration_value") else ""),
                         13, col, True)
                    self._boxes.append((rect, row))
                x += bw + gap
                if x >= self.width():
                    break
        p.setClipping(False)
        # Fade the moving cut edge so a part tile reads as a tape
        # scrolling past, not as a clipped card.
        fade = QLinearGradient(self.width() - 54, 0, self.width(), 0)
        fade.setColorAt(0, QColor(6, 19, 17, 0))
        fade.setColorAt(1, QColor(6, 19, 17, 255))
        p.fillRect(QRectF(self.width() - 54, 3, 51, self.height() - 6),
                   QBrush(fade))
        text(p, QRectF(self.width() - 24, 0, 18, self.height()), "›",
             20, TEAL, True, Qt.AlignCenter)


# -- the one money bar ----------------------------------------------------

class MoneyBar(Anim):
    """ONE bar for the whole allowance, readable across the room.

    Cash + waiting to buy + actually in trades + set aside = worth,
    drawn at real size against what was started with; lost or
    gained is the honest end slice. Tiny slices keep big callouts
    with leader lines. Click a slice for what it means.
    """
    picked = Signal(object)

    def __init__(self):
        super().__init__()
        self.m = {}
        self._shown = {}
        self._boxes = []
        self.selected = None
        self._hover = None

    def set_data(self, m):
        self.m = dict(m or {})
        for k in ("cash", "waiting", "in_trades", "vault", "worth"):
            self._shown[k] = float(self.m.get(k) or 0)

    def on_tick(self):
        for k in self._shown:
            self._shown[k] = _lerp(self._shown[k],
                                   float(self.m.get(k) or 0), 0.12)

    def segments(self):
        m = self.m
        return [
            ("cash", "CASH", float(m.get("cash") or 0), TEAL,
             "ready to use", "Cash: %s ready to use." % money(m.get("cash"))),
            ("waiting", "WAITING TO BUY", float(m.get("waiting") or 0),
             SKY, "$0 bought yet",
             "Waiting to buy: %s. $0 of it is bought yet."
             % money(m.get("waiting"))),
            ("in_trades", "IN TRADES — WORTH NOW",
             float(m.get("in_trades") or 0),
             AMBER, "worth now, not what was put in",
             "In trades: %s. That is what the open trades are worth "
             "right now at real buyers — not what was put in. %s"
             % (money(m.get("in_trades")), self.price_words())),
            ("vault", "SET ASIDE", float(m.get("vault") or 0), GREEN,
             self.locked_short(), self.locked_words()),
        ]

    def shown_segments(self):
        """The segments that get a card under the bar. A segment
        at $0 normally earns no card -- except SET ASIDE once a
        set-aside percent has been chosen: then it stays on the
        screen at $0.00, the way it shows on Joshua's PC, instead
        of vanishing until the first win sweeps."""
        return [x for x in self.segments()
                if x[2] > 0 or (x[0] == "vault"
                                and self.m.get("vault_chosen"))]

    def summary(self):
        return self.m.get("finished_summary") or {}

    def finished_words(self):
        d = self.summary()
        if not d:
            return "Finished %s" % signed(self.m.get("finished"))
        bits = []
        if d.get("wins"):
            bits.append("%d win%s %s" % (d["wins"], "" if d["wins"] == 1 else "s",
                                         signed(d.get("win_total"))))
        if d.get("losses"):
            bits.append("%d loss%s %s" % (d["losses"],
                                          "" if d["losses"] == 1 else "es",
                                          signed(d.get("loss_total"))))
        if d.get("even"):
            bits.append("%d even" % d["even"])
        if not bits:
            return "No trade has finished yet"
        return " · ".join(bits) + " · finished net " + signed(
            self.m.get("finished") if self.m.get("finished") is not None
            else d.get("net"))

    def locked_short(self):
        if self.m.get("vault_sweeps_on"):
            pct = float(self.summary().get("vault_pct") or 25)
            return "sweeps on — %g%% of each win" % pct
        if self.m.get("vault_chosen"):
            return "sweeps off — percent is 0"
        return "sweeps off"

    def locked_words(self):
        vault = float(self.m.get("vault") or 0)
        pct = float(self.summary().get("vault_pct") or 25)
        if self.m.get("vault_sweeps_on"):
            if self.m.get("vault_pct_origin") == "joshua":
                who = "Joshua set that %g%% himself" % pct
            else:
                who = ("The %g%% was the assistant's default, "
                       "not a number Joshua picked" % pct)
            return ("%s set aside. Sweeps are on: %g%% of each "
                    "win's profit is set aside. %s — it is not "
                    "overall profit."
                    % (money(vault), pct, who))
        if not vault and not self.m.get("vault_chosen"):
            return ""
        if self.m.get("vault_chosen"):
            # A percent was chosen and it is 0: sweeps off, on
            # the record -- a different fact from never set up.
            return ("%s set aside. Sweeps are off: the set-aside "
                    "percent is set to 0, so no part of a win is "
                    "set aside. It is not overall profit."
                    % money(vault))
        return ("%s set aside. Sweeps are off right now — no new "
                "set-asides until they are turned on. It is not "
                "overall profit." % money(vault))

    def plain(self):
        m = self.m
        return ("YOUR BALANCE · Worth %s · Started %s · Net %s · "
                "%s · Cash %s · In trades %s · %s %s No profit is proven."
                % (money(m.get("worth")), money(m.get("started")),
                   signed(float(m.get("worth") or 0)
                          - float(m.get("started") or 0)),
                   self.finished_words(), money(m.get("cash")),
                   money(m.get("in_trades")), self.locked_words(),
                   self.price_words()))

    def equation_words(self):
        # Kept for repair/detail callers; not shown on Home.
        m = self.m
        return ("%s cash + %s waiting + %s in trades + %s locked "
                "= %s worth" % (money(m.get("cash")),
                                money(m.get("waiting")),
                                money(m.get("in_trades")),
                                money(m.get("vault")),
                                money(m.get("worth"))))

    def check_words(self):
        return self.equation_words()

    def price_words(self):
        m = self.m
        if m.get("reconciliation_problem"):
            return "Broken: " + str(m["reconciliation_problem"])
        if not float(m.get("in_trades") or 0):
            return "No open trade needs a market price."
        bits = []
        if m.get("closed_waiting_count"):
            bits.append("%d closed, waiting for the result"
                        % int(m["closed_waiting_count"]))
        if m.get("valuation_complete") is False:
            bits.append("current sell price unknown")
        if m.get("price_age_seconds") is not None:
            bits.append("oldest saved buyers %s"
                        % _duration(m["price_age_seconds"]))
        if m.get("prices_stale"):
            bits.append("OLD PRICE — not live")
        return ("Estimate until sold: saved real buyers, exit fees out"
                + ((" · " + " · ".join(bits)) if bits else "") + ".")

    def mouseMoveEvent(self, e):
        self._hover = next((k for rect, k, _d in self._boxes
                            if rect.contains(e.position())), None)
        for rect, _k, detail in self._boxes:
            if rect.contains(e.position()):
                QToolTip.showText(e.globalPosition().toPoint(), detail,
                                  self)
                return
        QToolTip.hideText()

    def mousePressEvent(self, e):
        for rect, key, detail in self._boxes:
            if rect.contains(e.position()):
                self.selected = key
                self.picked.emit({"title": key.replace("_", " ").title(),
                                  "body": detail})
                return

    def draw(self, p):
        panel(p, self.rect())
        m, w, h = self.m, self.width(), self.height()
        started = float(m.get("started") or 0)
        worth = float(m.get("worth") or 0)
        net = worth - started
        if m.get("reconciliation_problem"):
            text(p, QRectF(18, 18, w - 36, 34),
                 "BROKEN — MONEY DOES NOT ADD UP", 22, RED, True)
            text(p, QRectF(18, 62, w - 36, 90),
                 str(m["reconciliation_problem"]),
                 16, INK, False, Qt.AlignTop | Qt.AlignLeft, wrap=True)
            return
        # A wallet, not a report card: the big number is the total
        # balance right now.  What he started with lives in Records.
        text(p, QRectF(16, 7, 400, 18), "YOUR BALANCE", 12.5,
             TEAL, True)
        text(p, QRectF(16, 24, w - 200, 46), money(worth), 40, INK, True)
        text(p, QRectF(w - 190, 34, 174, 30),
             "all fake money", 12, DIM, False, Qt.AlignRight)
        text(p, QRectF(16, 74, w - 32, 22), self.finished_words(),
             14.5, INK, True)
        # One linear bar.  No words inside it and no second copy of
        # the same amount in an equation.
        bx, by, bw, bh = 16, 102, w - 32, 20
        scale = max(sum(max(0.0, x[2]) for x in self.segments()), 1.0)
        chip(p, QRectF(bx - 2, by - 2, bw + 4, bh + 4),
             QColor(3, 10, 9, 255), QColor(140, 220, 195, 90), 11)
        self._boxes = []
        show = self.shown_segments()
        x = bx
        p.save()
        clip = QPainterPath()
        clip.addRoundedRect(QRectF(bx, by, bw, bh), 9, 9)
        p.setClipPath(clip)
        for key, name, value, col, note, detail in show:
            seg_w = bw * max(0.0, value) / scale
            p.fillRect(QRectF(x, by, seg_w, bh), QBrush(QColor(col)))
            p.setPen(QPen(QColor(3, 12, 10, 220), 2))
            p.drawLine(int(x), by, int(x), by + bh)
            self._boxes.append((QRectF(x, by - 3, max(seg_w, 10),
                                       bh + 6), key, detail))
            x += seg_w
        p.restore()
        if show:
            box_w = (w - 24) / len(show)
            for i, (key, name, value, col, note, detail) in enumerate(show):
                rect = QRectF(12 + i * box_w + 3, 130, box_w - 6, 52)
                chip(p, rect, QColor(10, 28, 25, 255),
                     QColor(col.red(), col.green(), col.blue(), 130), 10)
                text(p, QRectF(rect.x() + 6, 134, rect.width() - 12, 15),
                     name, 10, col, True, Qt.AlignCenter)
                text(p, QRectF(rect.x() + 4, 148, rect.width() - 8, 24),
                     money(value), 18, INK, True, Qt.AlignCenter)
                text(p, QRectF(rect.x() + 4, 170, rect.width() - 8, 12),
                     note, 9, DIM, False, Qt.AlignCenter)
                self._boxes.append((rect, key, detail))
        y = 192
        if self.locked_words():
            text(p, QRectF(16, y, w - 32, 20), self.locked_words(),
                 12, AMBER, True)
            y += 19
        if y < h - 8:
            text(p, QRectF(16, y, w - 32, h - y - 4), self.price_words(),
                 11, AMBER if m.get("prices_stale") else DIM, True,
                 Qt.AlignTop | Qt.AlignLeft, wrap=True)

# -- open / waiting trade, with real outcomes -----------------------------

def trade_outcomes(trade):
    """(win_back, lose_back, note) for a bought binary trade, from
    its real contracts. Coins have no win/lose line, and none is
    invented for them."""
    if not trade or trade.get("state") == "pending" \
            or trade.get("waiting") and not trade.get("bought"):
        return None
    left = trade.get("remaining")
    if left is None:
        left = trade.get("filled")
    if trade.get("lane") in ("kalshi", "polymarket") and left:
        return (round(float(left) * 1.0, 2), 0.0,
                "%s contracts pay $1 each if it wins"
                % format(float(left), ",.0f"))
    return None


class OpenTradePanel(Anim):
    """What is actually in play right now, one big card at a time.
    Waiting to buy looks nothing like bought."""
    picked = Signal(object)

    def __init__(self):
        super().__init__()
        self.trades = []
        self.index = 0
        self.empty_note = ""
        self._arrows = []

    def set_data(self, trades, empty_note=""):
        self.trades = list(trades or [])
        self.index = min(self.index, max(0, len(self.trades) - 1))
        self.empty_note = empty_note

    def plain(self):
        if not self.trades:
            return "No open trades — the hive is looking. " \
                + self.empty_note
        return " · ".join(
            "%s %s %s %s %s %s" % (
                t.get("lane_label"), t.get("label"),
                t.get("side") or "", value_label(t),
                money(trade_value(t)), t.get("plan") or "")
            for t in self.trades)

    def mousePressEvent(self, e):
        for rect, step in self._arrows:
            if rect.contains(e.position()) and self.trades:
                self.index = (self.index + step) % len(self.trades)
                return
        if self.trades:
            self.picked.emit(self.trades[self.index])

    def draw(self, p):
        panel(p, self.rect(), "IN PLAY RIGHT NOW")
        w, h = self.width(), self.height()
        self._arrows = []
        if not self.trades:
            glow_dot(p, w / 2, 74, 9, TEAL)
            text(p, QRectF(20, 96, w - 40, 30),
                 "No open trades — the hive is looking.", 17, INK,
                 True, Qt.AlignCenter)
            text(p, QRectF(24, 128, w - 48, h - 136), self.empty_note,
                 13, MUTED, False, Qt.AlignHCenter | Qt.AlignTop,
                 wrap=True)
            return
        t = self.trades[self.index]
        waiting = t.get("state") == "pending" or (
            t.get("waiting") and not t.get("bought"))
        col = SKY if waiting else AMBER
        if len(self.trades) > 1:
            text(p, QRectF(w - 150, 6, 80, 20),
                 "%d of %d" % (self.index + 1, len(self.trades)), 12,
                 MUTED, True, Qt.AlignRight | Qt.AlignVCenter)
            for i, (glyph, step) in enumerate((("‹", -1), ("›", 1))):
                rect = QRectF(w - 64 + i * 30, 4, 26, 24)
                chip(p, rect, QColor(14, 38, 33, 255), EDGE, 8)
                text(p, rect, glyph, 17, TEAL, True, Qt.AlignCenter)
                self._arrows.append((rect, step))
        if waiting:
            a = int(140 + 100 * (0.5 + 0.5 * math.sin(self.t * 3.4)))
            p.setPen(QPen(QColor(SKY.red(), SKY.green(), SKY.blue(), a),
                          2.4, Qt.DashLine))
            p.setBrush(Qt.NoBrush)
            p.drawRoundedRect(QRectF(8, 32, w - 16, h - 40), 13, 13)
        text(p, QRectF(16, 34, w - 32, 20),
             ("%s · WAITING TO BUY" % t.get("lane_label", "")).upper()
             if waiting else
             ("%s · BOUGHT" % t.get("lane_label", "")).upper(),
             12, col, True)
        label = t.get("label") or "Trade"
        if t.get("side") and t["side"].lower() not in label.lower():
            label += " — " + t["side"]
        text(p, QRectF(16, 50, w - 32, 36), label,
             18 if len(label) <= 38 else 14.5, INK, True,
             Qt.AlignTop | Qt.AlignLeft, wrap=True)
        if waiting:
            text(p, QRectF(16, 88, w - 32, 36),
                 "$0 bought yet", 27, SKY, True)
            text(p, QRectF(16, 126, w - 32, 52),
                 "%s is set aside for it. It buys only at the next "
                 "real price that still passes — otherwise the money "
                 "goes back to cash."
                 % money(t.get("waiting") or t.get("cost")), 14,
                 MUTED, False, Qt.AlignTop | Qt.AlignLeft, wrap=True)
            return
        cost = float(t.get("cost") or t.get("bought") or 0)
        worth = trade_value(t)
        change = worth - cost
        text(p, QRectF(16, 86, 190, 18), "MONEY IN", 11, DIM, True)
        text(p, QRectF(16, 103, 190, 34), money(cost), 26, INK, True)
        text(p, QRectF(200, 92, 40, 34), "→", 24, TEAL, True,
             Qt.AlignCenter)
        text(p, QRectF(244, 86, 190, 18), value_label(t), 11, DIM, True)
        text(p, QRectF(244, 103, 200, 34), money(worth), 26,
             GREEN if change >= 0 else RED, True)
        text(p, QRectF(w - 150, 86, 134, 18), "SO FAR", 11, DIM, True,
             Qt.AlignRight | Qt.AlignVCenter)
        text(p, QRectF(w - 170, 103, 154, 34), signed(change), 22,
             GREEN if change >= 0 else RED, True,
             Qt.AlignRight | Qt.AlignVCenter)
        # money-in vs worth bar
        top = max(cost, worth, 1.0)
        chip(p, QRectF(16, 142, w - 32, 12), QColor(4, 12, 10, 255),
             None, 6)
        chip(p, QRectF(16, 142, (w - 32) * cost / top, 12),
             QColor(150, 120, 70, 255), None, 6)
        chip(p, QRectF(16, 142, max(6, (w - 32) * worth / top), 12),
             GREEN if change >= 0 else RED, None, 6)
        out = trade_outcomes(t)
        ends = t.get("ends")
        when = ""
        if ends:
            left = ends - time.time()
            when = ("ends %s (%s left)" % (
                format_time(ends),
                "%d:%02d" % divmod(int(left), 60) if 0 < left < 7200
                else ago(time.time() - left).replace(" ago", ""))
                if left > 0 else "ended %s" % format_time(ends))
        if out:
            win, lose, note = out
            half = (w - 40) / 2
            chip(p, QRectF(16, 162, half, 44), QColor(14, 40, 24, 255),
                 QColor(143, 209, 79, 160), 10)
            text(p, QRectF(28, 166, half - 16, 18), "IF IT WINS",
                 11, GREEN, True)
            text(p, QRectF(28, 182, half - 16, 24),
                 "%s back  (%s)" % (money(win), signed(win - cost)),
                 16.5, INK, True)
            chip(p, QRectF(24 + half, 162, half, 44),
                 QColor(44, 18, 15, 255), QColor(255, 138, 122, 150), 10)
            text(p, QRectF(36 + half, 166, half - 16, 18),
                 "IF IT LOSES", 11, RED, True)
            text(p, QRectF(36 + half, 182, half - 16, 24),
                 "$0 back  (%s)" % signed(-cost), 16.5, INK, True)
            if t.get("chance_line"):
                text(p, QRectF(16, 209, w - 32, 15),
                     _elide(t.get("chance_short") or t["chance_line"],
                            11, w - 32, True),
                     11, TEAL, True)
            text(p, QRectF(16, 224, w - 32, 13),
                 "%s%s" % (when + " · " if when else "",
                           valuation_words(t)), 10,
                 AMBER if t.get("stale") else MUTED, False,
                 Qt.AlignTop | Qt.AlignLeft, wrap=True)
        else:
            text(p, QRectF(16, 162, w - 32, 42),
                 "%s %s" % (when + " ·" if when else "",
                            t.get("plan") or "Planned sells are "
                            "automatic."), 13, MUTED, False,
                 Qt.AlignTop | Qt.AlignLeft, wrap=True)
            if t.get("chance_line"):
                text(p, QRectF(16, 200, w - 32, 15),
                     _elide(t.get("chance_short") or t["chance_line"],
                            11, w - 32, True),
                     11, TEAL, True)
            text(p, QRectF(16, 206, w - 32, 20), valuation_words(t),
                 11.5, AMBER if t.get("stale") else MUTED, False,
                 Qt.AlignTop | Qt.AlignLeft, wrap=True)


# -- live price chart -----------------------------------------------------

class LiveChart(Anim):
    """Saved Bitcoin prices against the dotted target, glowing,
    with a hover crosshair. New data eases in; nothing is drawn
    that was not saved."""

    def __init__(self):
        super().__init__()
        self.live = {}
        self._hover_x = None
        self._range = None
        self._born = time.monotonic()

    def set_data(self, live):
        new = live or {}
        if (new.get("chart") or [None])[-1] != \
                (self.live.get("chart") or [None])[-1]:
            self._born = time.monotonic()
        self.live = new

    def mouseMoveEvent(self, e):
        self._hover_x = e.position().x()

    def leaveEvent(self, _e):
        self._hover_x = None

    def draw(self, p):
        panel(p, self.rect(), "BITCOIN PRICE — DOTTED LINE IS TARGET")
        d, w, h = self.live, self.width(), self.height()
        rows = d.get("chart") or []
        if len(rows) < 2:
            text(p, QRectF(24, 40, w - 48, h - 60),
                 "No price line yet. The hive draws it from the "
                 "prices it saves every minute.", 15, MUTED, False,
                 Qt.AlignCenter, wrap=True)
            return
        text(p, QRectF(16, 24, w - 32, 16),
             "%s · %d/3 price sources" % (d.get("chart_scope") or "",
                                  d.get("feeds_live") or 0)
             if d.get("fresh") else
             "%s · old, not live · %d/3 sources saved then"
             % (d.get("chart_scope") or "", d.get("feeds_saved") or 0),
             11.5, DIM if d.get("fresh") else AMBER, True)
        vals = [v for _t, v in rows] + ([d["target"]] if d.get("target")
                                       else [])
        lo, hi = min(vals), max(vals)
        pad = max((hi - lo) * 0.16, 8)
        lo, hi = lo - pad, hi + pad
        if self._range is None:
            self._range = [lo, hi]
        self._range = [_lerp(self._range[0], lo, 0.08),
                       _lerp(self._range[1], hi, 0.08)]
        lo, hi = self._range
        left, right, top, bottom = 74, w - 86, 48, h - 30
        t0, t1 = rows[0][0], rows[-1][0]
        X = lambda t: left + (right - left) * (t - t0) / max(1, t1 - t0)
        Y = lambda v: top + (bottom - top) * (hi - v) / max(1e-9, hi - lo)
        for i in range(5):
            v = lo + (hi - lo) * i / 4
            p.setPen(QPen(QColor(120, 180, 160, 42), 1))
            p.drawLine(left, int(Y(v)), right, int(Y(v)))
            text(p, QRectF(4, Y(v) - 9, 66, 18), money(v, False),
                 11.5, DIM, False, Qt.AlignRight | Qt.AlignVCenter)
        if d.get("target"):
            y = Y(d["target"])
            p.setPen(QPen(AMBER, 2, Qt.DashLine))
            p.drawLine(left, int(y), right, int(y))
            chip(p, QRectF(right + 6, y - 13, 76, 26),
                 QColor(70, 50, 12, 255), QColor(255, 207, 125, 180), 8)
            text(p, QRectF(right + 6, y - 13, 76, 26),
                 money(d["target"], False), 12.5, AMBER, True,
                 Qt.AlignCenter)
            text(p, QRectF(left + 6, y - 22, 160, 16), "target",
                 11, AMBER, True)
        pts = [(X(t), Y(v)) for t, v in rows]
        paths, path = [], QPainterPath()
        path.moveTo(*pts[0])
        for i, pt in enumerate(pts[1:], 1):
            if rows[i][0] - rows[i - 1][0] > 150:
                paths.append(path); path = QPainterPath(); path.moveTo(*pt)
            else:
                path.lineTo(*pt)
        paths.append(path)
        p.setBrush(Qt.NoBrush)
        for width, alpha in ((9, 36), (5, 70), (2.6, 255)):
            p.setPen(QPen(QColor(94, 234, 212, alpha), width,
                          Qt.SolidLine, Qt.RoundCap, Qt.RoundJoin))
            for path in paths:
                p.drawPath(path)
        lx, ly = pts[-1]
        glow_dot(p, lx, ly, 5.5, AMBER)
        chip(p, QRectF(right + 6, min(max(ly - 13, top), bottom - 26),
                       76, 26), QColor(10, 44, 40, 255),
             QColor(94, 234, 212, 200), 8)
        text(p, QRectF(right + 6, min(max(ly - 13, top), bottom - 26),
                       76, 26), money(rows[-1][1], False), 12.5, TEAL,
             True, Qt.AlignCenter)
        text(p, QRectF(left, h - 24, 140, 16), format_time(t0), 11, DIM)
        text(p, QRectF(right - 140, h - 24, 140, 16), format_time(t1),
             11, DIM, False, Qt.AlignRight | Qt.AlignVCenter)
        if self._hover_x is not None and left <= self._hover_x <= right:
            i = min(range(len(rows)),
                    key=lambda j: abs(X(rows[j][0]) - self._hover_x))
            hx, hy = X(rows[i][0]), Y(rows[i][1])
            p.setPen(QPen(QColor(240, 255, 245, 130), 1, Qt.DashLine))
            p.drawLine(int(hx), top, int(hx), bottom)
            p.drawLine(left, int(hy), right, int(hy))
            glow_dot(p, hx, hy, 5, INK)
            label = "%s   %s" % (format_time(rows[i][0]),
                                 money(rows[i][1]))
            bx = min(max(hx - 85, 8), w - 182)
            chip(p, QRectF(bx, 34, 174, 30), QColor(8, 26, 23, 250),
                 QColor(94, 234, 212, 190), 9)
            text(p, QRectF(bx, 34, 174, 30), label, 13.5, INK, True,
                 Qt.AlignCenter)


# -- the living hive ------------------------------------------------------

_STATE_WORD = {"alive": ("CHECKED", GREEN), "running": ("WORKING NOW", GREEN), "paused": ("PAUSED", AMBER),
               "problem": ("PROBLEM", RED), "stale": ("BEHIND", AMBER),
               "stopped": ("STOPPED", RED), "waiting": ("WAITING", DIM)}


class HiveLive(Anim):
    """One coordinator, a lead per real lane, drones parked at their
    lead. A pulse only travels when a real check just landed in the
    database -- no fake activity. Click a lead to see its work."""
    picked = Signal(object)

    def __init__(self):
        super().__init__()
        self.leads = []
        self.selected = None
        self._seen = {}
        self._bursts = {}          # key -> monotonic start
        self._nodes = []
        self.big = False

    def set_data(self, leads):
        self.leads = list(leads or [])
        now = time.time()
        for lead in self.leads:
            ev = lead.get("last_event")
            if ev and self._seen.get(lead["key"]) not in (None, ev):
                self._bursts[lead["key"]] = time.monotonic()
            elif ev and lead["key"] not in self._seen \
                    and now - ev <= 20:
                self._bursts[lead["key"]] = time.monotonic()
            if ev:
                self._seen[lead["key"]] = ev

    def mousePressEvent(self, e):
        for cx, cy, r, lead in self._nodes:
            if (e.position().x() - cx) ** 2 + \
                    (e.position().y() - cy) ** 2 <= (r + 14) ** 2:
                self.selected = lead["key"]
                self.picked.emit(lead)
                return

    def mouseMoveEvent(self, e):
        for cx, cy, r, lead in self._nodes:
            if (e.position().x() - cx) ** 2 + \
                    (e.position().y() - cy) ** 2 <= (r + 14) ** 2:
                word = _STATE_WORD.get(lead["state"], ("", DIM))[0]
                nxt = lead.get("paused_until") or lead.get("next_due")
                when = ("resumes " + format_time(nxt)
                        if lead.get("paused_until") else
                        "next check due now" if nxt and nxt <= time.time()
                        else "next check about " + format_time(nxt)
                        if nxt else "no next check saved")
                QToolTip.showText(
                    e.globalPosition().toPoint(),
                    "%s — %s\n%s\nChecked %s · %s. Click for detail."
                    % (lead["name"], word,
                       lead.get("doing") or lead.get("what") or "",
                       ago(lead.get("last_check")), when), self)
                return
        QToolTip.hideText()

    def draw(self, p):
        panel(p, self.rect(), "THE HIVE — CLICK A BASE" if self.big else "THE HIVE — WHO IS WORKING")
        w, h = self.width(), self.height()
        if not self.leads:
            text(p, QRectF(20, 40, w - 40, 60),
                 "No lane has checked yet.", 15, MUTED, False,
                 Qt.AlignCenter)
            return
        # Label blocks live wholly outside their orb, so the orbit
        # is sized from the space the labels need -- never the
        # other way round, which put words under the orbs.
        if self.big:
            cx, cy = w / 2, h / 2 + 6
            rx, ry = w / 2 - 92, max(60, h / 2 - 100)
        else:
            cx, cy = w / 2, h / 2 + 14
            rx, ry = w / 2 - 62, max(30, h / 2 - 58)
        total = sum((l.get("counts") or {}).get("judged", 0)
                    for l in self.leads)
        creep = min(1.0, math.log10(total + 10) / 4.0)
        # creep glow grows with real recorded work
        g = QRadialGradient(cx, cy, max(rx, ry) * (0.55 + 0.6 * creep))
        g.setColorAt(0, QColor(70, 220, 150, int(38 + 60 * creep)))
        g.setColorAt(0.65, QColor(40, 180, 150, 18))
        g.setColorAt(1, QColor(40, 180, 150, 0))
        p.setPen(Qt.NoPen); p.setBrush(QBrush(g))
        R = max(rx, ry) * (0.55 + 0.6 * creep)
        p.drawEllipse(QRectF(cx - R, cy - R, R * 2, R * 2))
        self._nodes = []
        now = time.time()
        for i, lead in enumerate(self.leads):
            a = -math.pi / 2 + i * 2 * math.pi / len(self.leads)
            x, y = cx + rx * math.cos(a), cy + ry * math.sin(a)
            word, col = _STATE_WORD.get(lead["state"], ("", DIM))
            alive = lead["state"] == "alive"
            # tendril path
            path = QPainterPath()
            path.moveTo(cx, cy)
            mx = (cx + x) / 2 + 26 * math.sin(a + 1.2)
            my = (cy + y) / 2 - 26 * math.cos(a + 1.2)
            path.quadTo(mx, my, x, y)
            p.setBrush(Qt.NoBrush)
            p.setPen(QPen(QColor(col.red(), col.green(), col.blue(),
                                 120 if alive else 55),
                          2.4 if alive else 1.4, Qt.SolidLine,
                          Qt.RoundCap))
            p.drawPath(path)
            # real-event burst: packets run the path, then stop
            started = self._bursts.get(lead["key"])
            if started is not None:
                age = time.monotonic() - started
                if age < 7:
                    for k in range(3):
                        frac = ((age * 0.55 + k / 3.0) % 1.0)
                        pt = path.pointAtPercent(frac)
                        glow_dot(p, pt.x(), pt.y(), 3.4, col,
                                 int(255 * (1 - age / 7)))
                    ring = (age % 1.4) / 1.4
                    p.setPen(QPen(QColor(col.red(), col.green(),
                                         col.blue(),
                                         int(180 * (1 - ring))), 2))
                    p.setBrush(Qt.NoBrush)
                    rr = 20 + 26 * ring
                    p.drawEllipse(QRectF(x - rr, y - rr, rr * 2, rr * 2))
                else:
                    self._bursts.pop(lead["key"], None)
            # Only saved crew workers are drawn; none are seeded.
            crew = [c for c in lead.get("crew") or []
                    if not str(c.get("name") or "").startswith("No saved")]
            for k in range(min(7, len(crew))):
                da = a + k * 2 * math.pi / max(1, min(7, len(crew))) + 0.5
                _orbit = 25 if self.big else 18
                dx, dy = (x + _orbit * math.cos(da),
                          y + _orbit * math.sin(da))
                p.setPen(Qt.NoPen)
                p.setBrush(QBrush(QColor(180, 240, 215,
                                         200 if alive else 80)))
                p.drawEllipse(QRectF(dx - 2.4, dy - 2.4, 4.8, 4.8))
            r = (19 if alive else 16) if self.big else 12
            if self.selected == lead["key"]:
                p.setPen(QPen(INK, 2.2)); p.setBrush(Qt.NoBrush)
                p.drawEllipse(QRectF(x - r - 7, y - r - 7,
                                     (r + 7) * 2, (r + 7) * 2))
            glow_dot(p, x, y, r * 0.62, col, 255 if alive else 170)
            sg = QRadialGradient(x - 6, y - 7, r * 1.5)
            sg.setColorAt(0, QColor(255, 255, 255, 210))
            sg.setColorAt(0.35, QColor(col).lighter(115))
            sg.setColorAt(1, QColor(col).darker(210))
            p.setPen(QPen(QColor(220, 255, 240, 130), 1))
            p.setBrush(QBrush(sg))
            p.drawEllipse(QRectF(x - r, y - r, r * 2, r * 2))
            text(p, QRectF(x - r, y - 11, r * 2, 22),
                 lead["name"][:1], 16 if self.big else 13,
                 QColor("#07231b"), True, Qt.AlignCenter)
            # One block, clear of the orb and its crew dots: above
            # the orb in the top half, below it in the bottom half.
            block = 36 if self.big else 28
            clear = 29 if self.big else 16
            ly = y + clear if y >= cy else y - clear - block
            ly = min(max(ly, 29), max(29, h - block - 2))
            if self.big:
                # Name and state only: what it is doing lives on
                # its clicked card, so labels can never pile up.
                text(p, QRectF(x - 78, ly, 156, 18), lead["name"],
                     14, INK, True, Qt.AlignCenter)
                text(p, QRectF(x - 78, ly + 18, 156, 16),
                     "%s · %s" % (word, ago(lead.get("last_check"), now)
                                  if lead.get("last_check")
                                  else "no check"),
                     10.5, col, True, Qt.AlignCenter)
            else:
                text(p, QRectF(x - 66, ly, 132, 15), lead["name"],
                     12.5, INK, True, Qt.AlignCenter)
                text(p, QRectF(x - 66, ly + 14, 132, 14),
                     "%s · %s" % (word, ago(lead.get("last_check"), now)
                                  if lead.get("last_check")
                                  else "no check"),
                     9.5, col, True, Qt.AlignCenter)
            self._nodes.append((x, y, r, lead))
        # coordinator core, smaller on Home so its name fits
        # between the orb and the bottom lead, in the open.
        core = 24 if self.big else 16
        glow_dot(p, cx, cy, core * 0.82, AMBER)
        sg = QRadialGradient(cx - 8, cy - 9, core * 1.7)
        sg.setColorAt(0, QColor("#fff3d6"))
        sg.setColorAt(0.4, QColor("#ffc46b"))
        sg.setColorAt(1, QColor("#8a5410"))
        p.setPen(QPen(QColor(255, 230, 180, 170), 1.4))
        p.setBrush(QBrush(sg))
        p.drawEllipse(QRectF(cx - core, cy - core, core * 2, core * 2))
        text(p, QRectF(cx - core, cy - 12, core * 2, 24), "⬢",
             19 if self.big else 15, QColor("#3a2203"), True,
             Qt.AlignCenter)
        text(p, QRectF(cx - 110, cy + core + 3, 220, 15),
             "COORDINATOR", 11 if self.big else 10, AMBER, True,
             Qt.AlignCenter)
        if h >= 250:
            text(p, QRectF(12, h - 22, w - 24, 16),
                 "A pulse = a real check just landed. Click a lead.",
                 11, DIM, False, Qt.AlignCenter)


# -- windows: latest tiles / torus / spiral ------------------------------

class WindowsPanel(Anim):
    """The recorder's own views, in the main screen: latest 35 as
    green/red tiles, the torus, the spiral. Slow real rotation,
    click any tile or dot."""
    picked = Signal(object)
    MODES = ("Finished", "Windows", "Torus", "Spiral")

    def __init__(self):
        super().__init__()
        self.data = {}
        self.mode = "Finished"
        self.finished, self.finished_total = [], 0.0
        self._seen_ids, self._new_at = None, {}
        self._boxes = []
        self._points = []
        self._tabs = []
        self._hover = None

    def set_data(self, data):
        self.data = data or {}

    def set_finished(self, trades, total):
        self.finished = sorted(trades or [],
                               key=lambda t: -(t.get("ts") or 0))
        self.finished_total = float(total or 0)
        ids = {t.get("id") for t in self.finished}
        if self._seen_ids is not None:
            for i in ids - self._seen_ids:
                self._new_at[i] = time.monotonic()   # real finish
        self._seen_ids = ids

    def mousePressEvent(self, e):
        for rect, mode in self._tabs:
            if rect.contains(e.position()):
                self.mode = mode
                return
        for rect, row in self._boxes:
            if rect.contains(e.position()):
                self.picked.emit(row)
                return
        best, dist = None, 18 ** 2
        for x, y, row in self._points:
            dd = (x - e.position().x()) ** 2 + (y - e.position().y()) ** 2
            if dd < dist:
                best, dist = row, dd
        if best:
            self.picked.emit(best)

    def mouseMoveEvent(self, e):
        self._hover = e.position()

    def draw(self, p):
        panel(p, self.rect(), "FINISHED" if self.mode == "Finished" else "PAST BITCOIN MARKETS — NOT YOUR TRADES")
        w, h, d = self.width(), self.height(), self.data
        self._boxes, self._points, self._tabs = [], [], []
        x = w - 16
        for mode in reversed(self.MODES):
            tw = 72 if mode in ("Finished", "Windows") else 54
            x -= tw + 5
            rect = QRectF(x, 6, tw, 22)
            on = self.mode == mode
            chip(p, rect, QColor(16, 70, 62, 255) if on
                 else QColor(10, 28, 25, 255),
                 QColor(94, 234, 212, 200 if on else 70), 8)
            text(p, rect, mode, 11.5, TEAL if on else MUTED, True,
                 Qt.AlignCenter)
            self._tabs.append((rect, mode))
        if self.mode == "Finished":
            self._finished_feed(p, w, h)
            return
        if not d.get("count"):
            text(p, QRectF(20, 44, w - 40, h - 70),
                 "No finished 15-minute Bitcoin markets yet. They fill this "
                 "in by themselves.", 14, MUTED, False, Qt.AlignCenter,
                 wrap=True)
            return
        text(p, QRectF(16, 30, w - 32, 36),
             "%s past 15-minute markets · %s to %s · "
             "%s up, %s down"
             % (format(d.get("shown") or d.get("count") or 0, ","),
                format_time(d.get("from_ts"), with_date=True),
                format_time(d.get("to_ts"), with_date=True),
                format(d.get("up") or 0, ","),
                format(d.get("down") or 0, ",")),
             12.5, MUTED, True, Qt.AlignTop | Qt.AlignLeft, wrap=True)
        if self.mode == "Windows":
            self._tiles(p, w, h)
        elif self.mode == "Torus":
            self._torus(p, w, h)
        else:
            self._spiral(p, w, h)

    def _finished_feed(self, p, w, h):
        """Latest finished trades, live. A new finish slides in
        glowing -- only when one really landed."""
        col = GREEN if self.finished_total > 0 else \
            RED if self.finished_total < 0 else INK
        text(p, QRectF(16, 30, w - 32, 24),
             "%d finished · %s total — same number as the bar"
             % (len(self.finished), signed(self.finished_total)),
             14, col, True)
        if not self.finished:
            text(p, QRectF(20, 70, w - 40, 70),
                 "No fake trade has finished yet. The first one "
                 "lands here by itself.", 15, MUTED, False,
                 Qt.AlignCenter, wrap=True)
            return
        y = 60
        count = 3 if h < 235 else 4
        th = min(56, (h - y - 8) / min(count, len(self.finished)) - 6)
        for t in self.finished[:count]:
            v = float(t.get("pnl") or 0)
            c = GREEN if v >= 0 else RED
            born = self._new_at.get(t.get("id"))
            slide, glow = 0.0, 0
            if born is not None:
                age = time.monotonic() - born
                if age < 0.7:
                    slide = (1 - age / 0.7) ** 2 * 60
                glow = max(0, int(200 * (1 - age / 6))) if age < 6 else 0
            rect = QRectF(14 + slide, y, w - 28, th)
            chip(p, rect, QColor(16, 46, 28, 255) if v >= 0
                 else QColor(52, 22, 19, 255),
                 QColor(c.red(), c.green(), c.blue(), 150 + glow // 3),
                 11)
            if glow:
                p.setPen(QPen(QColor(255, 255, 255, glow), 2.4))
                p.setBrush(Qt.NoBrush)
                p.drawRoundedRect(rect.adjusted(-2, -2, 2, 2), 12, 12)
                text(p, QRectF(rect.right() - 92, y + 4, 80, 16),
                     "JUST FINISHED", 9.5, INK, True, Qt.AlignRight)
            label = t.get("label") or "Trade"
            if t.get("side") and t["side"].lower() not in label.lower():
                label += " — " + t["side"]
            text(p, QRectF(rect.x() + 12, y + 4, rect.width() - 130, 19),
                 label[:36], 14, INK, True)
            text(p, QRectF(rect.right() - 122, y + 4, 110, 28),
                 signed(v), 19, c, True,
                 Qt.AlignRight | Qt.AlignVCenter)
            text(p, QRectF(rect.x() + 12, y + th - 21,
                           rect.width() - 20, 18),
                 "%s in → %s back · fees %s · %s"
                 % (money(t.get("cost")), money(t.get("got_back")),
                    money(t.get("fees")), format_time(t.get("ts"))),
                 12, MUTED)
            self._boxes.append((rect, {"trade": t}))
            y += th + 6

    def _tiles(self, p, w, h):
        rows = (self.data.get("latest") or [])[:21]
        cols = 7
        rows_n = max(1, math.ceil(len(rows) / cols))
        tw = (w - 32 - (cols - 1) * 5) / cols
        th = min(46, (h - 102 - (rows_n - 1) * 5) / rows_n)
        for i, row in enumerate(rows):
            x = 16 + (i % cols) * (tw + 5)
            y = 72 + (i // cols) * (th + 5)
            up = row.get("result") == "yes"
            col = GREEN if up else RED
            rect = QRectF(x, y, tw, th)
            hover = self._hover is not None and rect.contains(self._hover)
            if hover:
                rect = rect.adjusted(-2, -3, 2, 1)
            chip(p, rect, QColor(22, 66, 34, 255) if up
                 else QColor(72, 26, 22, 255),
                 QColor(col.red(), col.green(), col.blue(),
                        255 if hover else 150), 8)
            yes = row.get("yes_open")
            text(p, QRectF(rect.x(), rect.y() + 3, rect.width(), 20),
                 "%.0f¢" % (yes * 100) if yes is not None
                 else ("UP" if up else "DN"), 14.5, INK, True,
                 Qt.AlignCenter)
            text(p, QRectF(rect.x(), rect.y() + th - 17, rect.width(), 14),
                 format_time(row.get("close_ts")).replace(" ", ""),
                 9.5, MUTED, False, Qt.AlignCenter)
            self._boxes.append((rect, row))
        text(p, QRectF(16, h - 24, w - 32, 16),
             "One tile = one market, not your trade · number = first saved Yes price", 10.5, DIM, False,
             Qt.AlignCenter)

    def _placed(self, w, h, torus):
        rows = [r for r in (self.data.get("settled") or [])[:620]
                if r.get("close_ts")]
        days = sorted({local_datetime(r["close_ts"]).date()
                       for r in rows})
        day_at = {dd: i for i, dd in enumerate(days)}
        cx, cy = w / 2, (68 + h - 26) / 2
        spin = self.t * 0.07                  # slow, real rotation
        out = []
        for r in rows:
            dt = local_datetime(r["close_ts"])
            theta = 2 * math.pi * (dt.hour * 3600 + dt.minute * 60) \
                / 86400 - math.pi / 2
            if torus:
                # Fill the panel: width allows 2.88R across, the
                # tilted height about 1.36R.  The spin turns the
                # dots around the torus axis, so the shape stays
                # wide and readable instead of rolling into a thin
                # diagonal line.
                R = max(24.0, min((w - 28) / 2.88, (h - 94) / 1.36))
                tube = R * 0.44
                phi = 2 * math.pi * day_at[dt.date()] / max(1, len(days))
                theta = theta + spin
                x = (R + tube * math.cos(phi)) * math.cos(theta)
                y = (R + tube * math.cos(phi)) * math.sin(theta)
                z = tube * math.sin(phi)
                tilt = math.radians(68)
                y, z = (y * math.cos(tilt) - z * math.sin(tilt),
                        y * math.sin(tilt) + z * math.cos(tilt))
                out.append((cx + x, cy + y, z, r))
            else:
                maxr = max(20.0, min(w - 28, h - 94) / 2)
                rr = 14 + (maxr - 14) * (day_at[dt.date()] + 1) \
                    / max(1, len(days))
                a = theta + spin * 0.4
                out.append((cx + rr * math.cos(a),
                            cy + rr * math.sin(a), 0, r))
        return out

    def _dots(self, p, placed, note, w, h):
        p.setPen(QPen(QColor(94, 234, 212, 34), 1))
        ordered = sorted(placed, key=lambda a: a[3]["close_ts"])
        for a, b in zip(ordered, ordered[1:]):
            p.drawLine(int(a[0]), int(a[1]), int(b[0]), int(b[1]))
        for x, y, z, r in sorted(placed, key=lambda a: a[2]):
            col = QColor(GREEN if r.get("result") == "yes" else RED)
            col.setAlpha(130 if z < 0 else 240)
            p.setPen(Qt.NoPen); p.setBrush(QBrush(col))
            s = 7.5 if z >= 0 else 5.5
            p.drawEllipse(QRectF(x - s / 2, y - s / 2, s, s))
            self._points.append((x, y, r))
        text(p, QRectF(12, h - 24, w - 24, 16), note, 11, DIM, False,
             Qt.AlignCenter)

    def _torus(self, p, w, h):
        self._dots(p, self._placed(w, h, True),
                   "Past Bitcoin markets, not your trades · one dot = one market", w, h)

    def _spiral(self, p, w, h):
        self._dots(p, self._placed(w, h, False),
                   "Past Bitcoin markets, not your trades · one loop a day", w, h)


# -- trades screen visuals ------------------------------------------------

class EquityChart(Anim):
    """Finished trades as a running total and per-trade bars.
    Small samples stay honestly small. Click a point or bar."""
    picked = Signal(object)

    def __init__(self):
        super().__init__()
        self.trades = []
        self.total = 0.0
        self.fees = 0.0
        self._points = []
        self._hover_x = None

    def set_data(self, trades, total, fees, empty_text=""):
        self.trades = sorted(trades or [],
                             key=lambda t: t.get("ts") or 0)
        self.total, self.fees = float(total or 0), float(fees or 0)
        self.empty_text = empty_text

    def mouseMoveEvent(self, e):
        self._hover_x = e.position().x()

    def leaveEvent(self, _e):
        self._hover_x = None

    def mousePressEvent(self, e):
        if self._points:
            x, _y, trade = min(
                self._points,
                key=lambda pt: abs(pt[0] - e.position().x()))
            if abs(x - e.position().x()) < 40:
                self.picked.emit(trade)

    def draw(self, p):
        panel(p, self.rect(), "FINISHED TRADES — RUNNING TOTAL")
        w, h = self.width(), self.height()
        wins = sum(1 for t in self.trades if float(t.get("pnl") or 0) > 0)
        losses = sum(1 for t in self.trades
                     if float(t.get("pnl") or 0) < 0)
        col = GREEN if self.total > 0 else RED if self.total < 0 else INK
        text(p, QRectF(16, 30, 220, 40), signed(self.total), 32, col, True)
        text(p, QRectF(210, 36, w - 226, 20),
             "%d actual trades · %d won · %d lost"
             % (len(self.trades), wins, losses), 14.5, INK, True,
             Qt.AlignRight | Qt.AlignVCenter)
        text(p, QRectF(210, 56, w - 226, 18),
             "finished fees %s · too few to prove anything"
             % money(self.fees), 12, MUTED, False,
             Qt.AlignRight | Qt.AlignVCenter)
        self._points = []
        if not self.trades:
            text(p, QRectF(20, 90, w - 40, 60),
                 getattr(self, "empty_text", "") or
                 "No fake trade has finished yet. The first one "
                 "starts this line.", 15, MUTED, False, Qt.AlignCenter,
                 wrap=True)
            return
        left, right, top, bottom = 52, w - 20, 88, h - 34
        run, series = 0.0, []
        for t in self.trades:
            run += float(t.get("pnl") or 0)
            series.append(run)
        pnls = [float(t.get("pnl") or 0) for t in self.trades]
        lo = min([0.0] + series + pnls); hi = max([0.0] + series + pnls)
        pad = max((hi - lo) * 0.2, 0.5)
        lo, hi = lo - pad, hi + pad
        Y = lambda v: top + (bottom - top) * (hi - v) / (hi - lo)
        n = len(series)
        X = lambda i: left + (right - left) * (i + 1) / n
        p.setPen(QPen(QColor(240, 255, 245, 110), 1.4, Qt.DashLine))
        p.drawLine(left, int(Y(0)), right, int(Y(0)))
        text(p, QRectF(4, Y(0) - 9, 44, 18), "$0", 11.5, DIM, False,
             Qt.AlignRight | Qt.AlignVCenter)
        # per-trade bars behind the line
        bw = max(4.0, min(26.0, (right - left) / n * 0.55))
        for i, t in enumerate(self.trades):
            v = float(t.get("pnl") or 0)
            bh = abs(Y(v) - Y(0))
            c = QColor(GREEN if v >= 0 else RED); c.setAlpha(120)
            chip(p, QRectF(X(i) - bw / 2,
                           Y(0) - bh if v >= 0 else Y(0), bw,
                           max(2, bh)), c, None, 3)
        path = QPainterPath()
        path.moveTo(left, Y(0))
        for i, v in enumerate(series):
            path.lineTo(X(i), Y(v))
            self._points.append((X(i), Y(v), self.trades[i]))
        p.setBrush(Qt.NoBrush)
        for width, alpha in ((8, 40), (3, 255)):
            p.setPen(QPen(QColor(255, 207, 125, alpha), width,
                          Qt.SolidLine, Qt.RoundCap, Qt.RoundJoin))
            p.drawPath(path)
        for x, y, t in self._points:
            glow_dot(p, x, y, 4.2,
                     GREEN if float(t.get("pnl") or 0) >= 0 else RED)
        text(p, QRectF(16, h - 26, w - 32, 16),
             "Gold line = running total · bars = each trade, same dollar scale", 11, DIM, False, Qt.AlignCenter)
        if self._hover_x is not None and self._points:
            x, y, t = min(self._points,
                          key=lambda pt: abs(pt[0] - self._hover_x))
            if abs(x - self._hover_x) < 46:
                glow_dot(p, x, y, 7, INK)
                label = "%s · %s · %s" % (
                    format_time(t.get("ts")), t.get("lane_label"),
                    signed(t.get("pnl")))
                bx = min(max(x - 100, 8), w - 208)
                chip(p, QRectF(bx, 80, 200, 30), QColor(8, 26, 23, 250),
                     QColor(255, 207, 125, 190), 9)
                text(p, QRectF(bx, 80, 200, 30), label, 13, INK, True,
                     Qt.AlignCenter)


class RefusedShield(Anim):
    """Refusals are the shield working, not trades. One count and
    reason bars; click a reason for the newest real example."""
    picked = Signal(object)

    def __init__(self):
        super().__init__()
        self.data = {}
        self._boxes = []
        self.selected = None

    def set_data(self, data):
        self.data = data or {}

    def plain(self):
        return ("NOT TRADES — lifetime possible trades kept out %s "
                "(%s passed on + %s could not buy; same market can be "
                "checked more than once) %s" % (
            self.data.get("total") or 0,
            self.data.get("passed", self.data.get("total") or 0),
            self.data.get("could_not_buy") or 0,
            " · ".join("%s %s %s" % (g.get("name"), g.get("count"),
                                     g.get("example") or "")
                       for g in self.data.get("groups") or [])))

    def mousePressEvent(self, e):
        for rect, group in self._boxes:
            if rect.contains(e.position()):
                self.selected = group["name"]
                self.picked.emit(group)
                return

    def draw(self, p):
        panel(p, self.rect(), "NOT TRADES — POSSIBLE TRADES KEPT OUT", SKY)
        w, h, d = self.width(), self.height(), self.data
        total = int(d.get("total") or 0)
        passed = int(d.get("passed", total) or 0)
        nobuy = int(d.get("could_not_buy") or 0)
        text(p, QRectF(16, 27, w - 32, 20),
             "Lifetime: %s passed on · %s could not buy · $0 in"
             % (format(passed, ","), format(nobuy, ",")), 13.5, INK, True)
        text(p, QRectF(16, 47, w - 32, 15),
             "Same market can be checked more than once. Not losses.",
             10.5, MUTED, True)
        groups = d.get("groups") or []
        self._boxes = []
        if not groups:
            text(p, QRectF(16, 82, w - 32, 30), "Nothing passed on yet.",
                 14, MUTED)
            return
        biggest = max(g["count"] for g in groups) or 1
        y = 66
        row_h = (h - y - 6) / len(groups)
        for group in groups:
            rect = QRectF(12, y, w - 24, row_h - 2)
            if self.selected == group["name"]:
                chip(p, rect, QColor(16, 44, 52, 255),
                     QColor(125, 211, 252, 180), 7)
            text(p, QRectF(16, y, w - 92, 15), group["name"], 12,
                 INK, True, Qt.AlignLeft | Qt.AlignVCenter)
            text(p, QRectF(w - 76, y, 58, 15),
                 format(group["count"], ","), 12.5, SKY, True,
                 Qt.AlignRight | Qt.AlignVCenter)
            bar_y = y + 15
            chip(p, QRectF(16, bar_y, w - 32, 4),
                 QColor(6, 18, 20, 255), None, 2)
            chip(p, QRectF(16, bar_y,
                           (w - 32) * group["count"] / biggest, 4),
                 SKY, None, 2)
            self._boxes.append((rect, group))
            y += row_h


class GapGauge(Anim):
    """Plain saved arbitrage status; coin and Kalshi separate."""

    def __init__(self):
        super().__init__()
        self.data = {}
        self._shown = None

    def set_data(self, data):
        self.data = data or {}
        self._shown = self.data.get("best_recent") or 0.0

    def on_tick(self):
        target = self.data.get("best_recent")
        if target is not None and self._shown is not None:
            self._shown = _lerp(self._shown, target, 0.08)

    def plain(self):
        d, c, k = self.data, self.data.get("coin"), self.data.get("kalshi")
        bits = ["PRICE GAPS — buy low, sell high at the same time"]
        if c:
            bits.append("Last coin check %s: %s. Closest %s, %s, %s "
                        "after both fees on about %s of coin."
                        % (ago(c["ts"]), ", ".join(c["checked"]),
                           c["product"], c["direction"], signed(c["net"]),
                           money(c["coin_value"], False)))
        if k:
            bits.append("Kalshi Yes+No %s: %.2f¢ per $1 pair after fees."
                        % (ago(k["ts"]), 100 * k["net_per_pair"]))
        bits.append("%s saved checks · %d trades"
                    % (format(d.get("scans") or 0, ","), d.get("trades") or 0))
        return " ".join(bits)

    def draw(self, p):
        panel(p, self.rect(), "PRICE GAPS — BUY LOW, SELL HIGH")
        w, h, d = self.width(), self.height(), self.data
        if not d.get("scans"):
            text(p, QRectF(16, 40, w - 32, 90),
                 "No saved price-gap check yet.\n\nThis looks for "
                 "the same coin cheaper in one place than another, "
                 "after both fees.", 14, MUTED, False,
                 Qt.AlignTop | Qt.AlignLeft, wrap=True)
            return
        y = 30
        c = d.get("coin")
        if c:
            text(p, QRectF(16, y, w - 32, 34),
                 "Last coin check %s\n%s"
                 % (ago(c["ts"]), ", ".join(c["checked"])),
                 12.5, TEAL, True, Qt.AlignTop | Qt.AlignLeft, wrap=True)
            y += 34
            text(p, QRectF(16, y, w - 32, 36),
                 "Closest: %s\n%s" % (c["product"], c["direction"]),
                 14, INK, True, Qt.AlignTop | Qt.AlignLeft, wrap=True)
            y += 36
            col = GREEN if c["net"] > 0 else RED
            text(p, QRectF(16, y, w - 32, 28),
                 "%s after both fees" % signed(c["net"]), 20, col, True)
            y += 27
            allow = c.get("allowances") or []
            extra = (" Also had to clear %s price movement + "
                     "%s safety." % (money(allow[0]), money(allow[1]))
                     if len(allow) >= 2 else "")
            why = (("No trade: it would lose %s on about %s of coin.%s"
                    % (money(abs(c["net"])), money(c["coin_value"], False), extra))
                   if c["net"] <= 0 else
                   "Above $0 after fees on about %s of coin.%s"
                   % (money(c["coin_value"], False), extra))
            text(p, QRectF(16, y, w - 32, 42), why, 11.5, MUTED, False,
                 Qt.AlignTop | Qt.AlignLeft, wrap=True)
            y += 40
        k = d.get("kalshi")
        if k:
            text(p, QRectF(16, y, w - 32, 32),
                 "Kalshi Yes+No, %s: %.2f¢ per $1 pair after fees."
                 % (ago(k["ts"]), 100 * k["net_per_pair"]),
                 11.5, MUTED, True, Qt.AlignTop | Qt.AlignLeft, wrap=True)
            y += 32
        text(p, QRectF(16, h - 22, w - 32, 16),
             "%s saved checks · %d trades · updates when a check saves"
             % (format(d.get("scans") or 0, ","), d.get("trades") or 0),
             10.5, DIM, True)


class TradeTiles(Anim):
    """Actual trades only, as big tiles. Open and waiting first,
    then finished. Click any tile for its full money story."""
    picked = Signal(object)

    def __init__(self):
        super().__init__()
        self.open_trades, self.finished = [], []
        self.total = 0.0
        self._boxes = []
        self._hover = None
        self.selected_id = None
        self.page = 0
        self._arrows = []
        self.empty_finished = ""

    def set_data(self, open_trades, finished, total):
        self.open_trades = list(open_trades or [])
        self.finished = sorted(finished or [],
                               key=lambda t: -(t.get("ts") or 0))
        self.total = float(total or 0)

    def plain(self):
        bought = [t for t in self.open_trades
                  if t.get("state") != "pending"]
        return ("Open now (%d) · finished (%d) %s %s %s"
                % (len(bought), len(self.finished),
                   self.empty_finished,
                   " ".join("%s %s" % (t.get("label") or "",
                                       t.get("plan") or "")
                            for t in self.open_trades),
                   " ".join("%s %s" % (t.get("label"),
                                       signed(t.get("pnl")))
                            for t in self.finished)))

    def mouseMoveEvent(self, e):
        self._hover = e.position()

    def mousePressEvent(self, e):
        for rect, step in self._arrows:
            if rect.contains(e.position()):
                self.page = max(0, self.page + step)
                return
        for rect, trade in self._boxes:
            if rect.contains(e.position()):
                self.selected_id = trade.get("id")
                self.picked.emit(trade)
                return

    def draw(self, p):
        panel(p, self.rect())
        w, h = self.width(), self.height()
        self._boxes, self._arrows = [], []
        bought = [t for t in self.open_trades
                  if t.get("state") != "pending"
                  and not (t.get("waiting") and not t.get("bought"))]
        waiting = [t for t in self.open_trades if t not in bought]
        text(p, QRectF(16, 7, 520, 22),
             "ACTUAL TRADES — open now (%d)%s"
             % (len(bought),
                " · waiting to buy (%d)" % len(waiting) if waiting
                else ""), 13, TEAL, True)
        y = 34
        live = bought + waiting
        if live:
            cols = min(3, len(live))
            tw = (w - 32 - (cols - 1) * 8) / cols
            for i, t in enumerate(live[:3]):
                self._live_card(p, QRectF(16 + i * (tw + 8), y, tw, 98), t)
            if len(live) > 3:
                text(p, QRectF(16, y + 100, w - 32, 16),
                     "…and %d more in play — the Home card steps "
                     "through them." % (len(live) - 3), 11.5, DIM)
                y += 18
            y += 108
        else:
            text(p, QRectF(16, y, w - 32, 26),
                 "Nothing bought right now — the hive is looking.",
                 15.5, MUTED, True)
            y += 36
        shown_sum = sum(float(t.get("pnl") or 0) for t in self.finished)
        text(p, QRectF(16, y, w - 170, 22),
             "FINISHED (%d) — tiles add up to %s"
             % (len(self.finished), signed(shown_sum)), 13, TEAL, True)
        if abs(shown_sum - self.total) > 0.02:
            text(p, QRectF(16, y + 20, w - 32, 16),
                 "These are the newest saved tiles; the full finished "
                 "total is %s." % signed(self.total),
                 11, DIM)
            y += 16
        y += 28
        if not self.finished:
            text(p, QRectF(16, y, w - 32, 54),
                 self.empty_finished
                 or "No fake trade has finished yet.", 16,
                 AMBER if self.empty_finished else MUTED, True,
                 Qt.AlignTop | Qt.AlignLeft, wrap=True)
            return
        cols = 5
        tw = (w - 32 - (cols - 1) * 7) / cols
        th = 64
        per = cols * max(1, int((h - y - 8) // (th + 7)))
        pages = max(1, math.ceil(len(self.finished) / per))
        self.page = min(self.page, pages - 1)
        if pages > 1:
            text(p, QRectF(w - 190, y - 28, 104, 20),
                 "page %d of %d" % (self.page + 1, pages), 12, MUTED,
                 True, Qt.AlignRight | Qt.AlignVCenter)
            for i, (glyph, step) in enumerate((("‹", -1), ("›", 1))):
                rect = QRectF(w - 80 + i * 32, y - 30, 28, 24)
                chip(p, rect, QColor(14, 38, 33, 255), EDGE, 8)
                text(p, rect, glyph, 17, TEAL, True, Qt.AlignCenter)
                self._arrows.append((rect, step))
        biggest = max(abs(float(t.get("pnl") or 0))
                      for t in self.finished) or 1
        for i, t in enumerate(
                self.finished[self.page * per:(self.page + 1) * per]):
            x = 16 + (i % cols) * (tw + 7)
            ty = y + (i // cols) * (th + 7)
            v = float(t.get("pnl") or 0)
            col = GREEN if v >= 0 else RED
            strength = 0.35 + 0.65 * abs(v) / biggest
            rect = QRectF(x, ty, tw, th)
            hover = self._hover is not None and rect.contains(self._hover)
            if hover:
                rect = rect.adjusted(-2, -3, 2, 1)
            base = QColor(18, 58, 30) if v >= 0 else QColor(66, 24, 20)
            base = QColor(int(base.red() * strength + 8),
                          int(base.green() * strength + 14),
                          int(base.blue() * strength + 12), 255)
            chip(p, rect, base,
                 QColor(255, 255, 255, 230)
                 if t.get("id") == self.selected_id else
                 QColor(col.red(), col.green(), col.blue(),
                        255 if hover else 140), 10)
            text(p, QRectF(rect.x() + 10, rect.y() + 5, rect.width() - 16,
                           16), (t.get("lane_label") or "").upper(),
                 10.5, MUTED, True)
            text(p, QRectF(rect.x() + 10, rect.y() + 19,
                           rect.width() - 16, 26), signed(v), 20,
                 INK, True)
            text(p, QRectF(rect.x() + 10, rect.y() + 42,
                           rect.width() - 16, 13),
                 _elide(t.get("label"), 10.5, rect.width() - 16),
                 10.5, MUTED)
            text(p, QRectF(rect.x() + 10, rect.y() + 52,
                           rect.width() - 16, 12),
                 "%s in · %s" % (money(t.get("cost")),
                                 format_time(t.get("ts"))),
                 10, DIM)
            self._boxes.append((rect, t))

    def _live_card(self, p, rect, t):
        waiting = t.get("state") == "pending" or (
            t.get("waiting") and not t.get("bought"))
        col = SKY if waiting else AMBER
        chip(p, rect, QColor(10, 30, 34, 255) if waiting
             else QColor(34, 30, 14, 255),
             QColor(col.red(), col.green(), col.blue(), 190), 12)
        if waiting:
            a = int(120 + 120 * (0.5 + 0.5 * math.sin(self.t * 3.4)))
            p.setPen(QPen(QColor(SKY.red(), SKY.green(), SKY.blue(), a),
                          2.2, Qt.DashLine))
            p.setBrush(Qt.NoBrush)
            p.drawRoundedRect(rect.adjusted(3, 3, -3, -3), 10, 10)
        text(p, QRectF(rect.x() + 12, rect.y() + 7, rect.width() - 20, 16),
             ("%s · WAITING TO BUY" % t.get("lane_label", "")).upper()
             if waiting else
             ("%s · BOUGHT" % t.get("lane_label", "")).upper(),
             11, col, True)
        label = t.get("label") or "Trade"
        if t.get("side") and t["side"].lower() not in label.lower():
            label += " — " + t["side"]
        text(p, QRectF(rect.x() + 12, rect.y() + 21, rect.width() - 20,
                       38), label, 12.5 if len(label) > 30 else 14.5,
             INK, True, Qt.AlignTop | Qt.AlignLeft, wrap=True)
        if waiting:
            text(p, QRectF(rect.x() + 12, rect.y() + 48,
                           rect.width() - 20, 30),
                 "$0 bought · %s set aside"
                 % money(t.get("waiting") or t.get("cost")), 15.5, SKY,
                 True)
        else:
            cost = float(t.get("cost") or t.get("bought") or 0)
            worth = trade_value(t)
            text(p, QRectF(rect.x() + 12, rect.y() + 62,
                           rect.width() - 20, 22),
                 "%s in → %s  (%s)" % (money(cost), money(worth),
                                       signed(worth - cost)),
                 15.5, GREEN if worth >= cost else RED, True)
            top = max(cost, worth, 1.0)
            chip(p, QRectF(rect.x() + 12, rect.y() + 86,
                           rect.width() - 24, 8), QColor(4, 12, 10, 255),
                 None, 4)
            chip(p, QRectF(rect.x() + 12, rect.y() + 86,
                           max(6, (rect.width() - 24) * worth / top), 8),
                 GREEN if worth >= cost else RED, None, 4)
        self._boxes.append((rect, t))


class DetailPanel(Anim):
    """The drawer: whatever was clicked, in big plain words."""

    def __init__(self, title="CLICK ANYTHING"):
        super().__init__()
        self.heading = title
        self.title = ""
        self.lines = []            # (label, value, color)
        self.body = ""

    def show(self, title, lines=(), body=""):
        self.title = title or ""
        self.lines = list(lines or [])
        self.body = body or ""
        self.update()

    def draw(self, p):
        panel(p, self.rect(), self.heading)
        w, h = self.width(), self.height()
        if not self.title:
            text(p, QRectF(22, 44, w - 44, h - 70),
                 self.body or "Click a trade, a slice, a lead or a "
                 "tile and its full story lands here.", 15, MUTED,
                 False, Qt.AlignHCenter | Qt.AlignTop, wrap=True)
            return
        text(p, QRectF(16, 32, w - 32, 34), self.title, 19, INK, True,
             Qt.AlignTop | Qt.AlignLeft, wrap=True)
        y = 66
        for label, value, col in self.lines:
            text(p, QRectF(16, y, w * 0.46, 26), label, 13.5, DIM, True,
                 Qt.AlignLeft | Qt.AlignVCenter)
            text(p, QRectF(w * 0.40, y, w * 0.57 - 12, 26), value,
                 17, col or INK, True, Qt.AlignRight | Qt.AlignVCenter)
            y += 25
            p.setPen(QPen(QColor(120, 180, 160, 46), 1))
            p.drawLine(16, int(y - 5), w - 16, int(y - 5))
        if self.body:
            text(p, QRectF(16, y + 6, w - 32, h - y - 12), self.body,
                 12, MUTED, False, Qt.AlignTop | Qt.AlignLeft, wrap=True)


# -- one trade, in full ---------------------------------------------------

def _saved_numbers(facts):
    numbers = (facts or {}).get("numbers")
    if isinstance(numbers, dict):
        return numbers
    import json
    try:
        numbers = json.loads(((facts or {}).get("row") or {})
                             .get("numbers") or "{}")
    except Exception:
        return {}
    return numbers if isinstance(numbers, dict) else {}


def _hive_estimate(row):
    """(estimate, plain label); old test-book raw model stays raw."""
    raw_lane = str((row or {}).get("lane") or "")
    calibrated = (row or {}).get("calibrated_prob")
    model = (row or {}).get("model_prob")
    if calibrated is not None and raw_lane == "kalshi":
        return float(calibrated), "Hive estimate, corrected by past results"
    if model is not None:
        return float(model), "Hive estimate, not corrected yet"
    return None, "Hive estimate"


def trade_ev(trade, facts, cost=None, win_back=None):
    """Saved fill EV when present; otherwise the same market-anchored
    math from the saved entry, clearly an estimate."""
    from . import ev as ev_mod
    row = (facts or {}).get("row") or {}
    numbers = _saved_numbers(facts)
    saved = numbers.get("ev")
    if isinstance(saved, dict) and saved.get("p_used") is not None:
        out = dict(saved)
        out["saved"] = True
        return out
    entry = trade.get("avg_price") or row.get("avg_price") or row.get("price")
    estimate, _label = _hive_estimate(row)
    if entry is None or estimate is None or not win_back:
        return {}
    entry, cost, win_back = float(entry), float(cost or 0), float(win_back)
    used, weight = ev_mod.p_used(estimate, entry, None, 0)
    return {"p_used": used, "model_weight": weight,
            "calibrated_prob": estimate, "market_prob": entry,
            "contracts": win_back, "cost": cost,
            "fees": float(row.get("fee") or trade.get("fees") or 0),
            "win_dollars": round(win_back - cost, 4),
            "lose_dollars": round(cost, 4),
            "ev_dollars": round(used * win_back - cost, 4),
            "ev_if_market_right": round(entry * win_back - cost, 4),
            "ev_if_model_right": round(estimate * win_back - cost, 4),
            "breakeven_prob": round(cost / win_back, 6) if win_back else None,
            "ev_basis": "held to the end; a planned early sell can change it",
            "saved": False}


def ev_words(record):
    """The chance math in plain words, with the gap explained.

    The hive number, the market price and the cautious number
    between them are three different numbers; say which is which
    and why the cautious one sits close to the market.  An older
    trade that never saved its sizing chance says so instead of
    dressing today's math up as what happened then.
    """
    used = float(record["p_used"])
    hive = record.get("calibrated_prob")
    market = record.get("market_prob")
    break_even = record.get("breakeven_prob")
    gap = ""
    if hive is not None and market is not None:
        gap = (" The hive said %.0f%% and the price paid said "
               "%.0f%%; the cautious number trusts the price most, "
               "because the market has forecast better than the "
               "hive so far." % (float(hive) * 100,
                                 float(market) * 100))
    if record.get("saved"):
        head = "Cautious chance used to size it: %.1f%%." % (used * 100)
    else:
        head = ("Older trade — its sizing chance was not saved. "
                "Today's cautious math would use %.1f%%."
                % (used * 100))
    room = ""
    if break_even is not None:
        cents = (used - float(break_even)) * 100
        room = (" That is %.1f¢ a contract better than break-even."
                % cents if cents >= 0 else
                " That is %.1f¢ a contract worse than break-even."
                % abs(cents))
    return ("%s%s At that chance it was worth about %s after the "
            "entry fee; if the market was right, %s; if the hive "
            "was right, %s. It needs %.1f%% to break even.%s "
            "Estimate, not a guarantee — %s."
            % (head, gap, signed(record.get("ev_dollars")),
               signed(record.get("ev_if_market_right")),
               signed(record.get("ev_if_model_right")),
               float(break_even or 0) * 100, room,
               record.get("ev_basis") or "held to the end"))


def success_bars(trade, facts):
    """Separate numbers, never blended into a fake certainty."""
    from . import ev as ev_mod
    row = (facts or {}).get("row") or {}
    bars = []
    if trade.get("lane") == "coins":
        import json
        campaign = (facts or {}).get("campaign") or {}
        try:
            cfg = (json.loads(campaign.get("params") or "{}")
                   .get("cfg") or {})
        except Exception:
            cfg = {}
        needed = ev_mod.coin_break_even(cfg.get("goal_pct"),
                                        cfg.get("drawdown_pct"))
        bars.append(("Coin chance", None, TEAL,
                     "not invented — no honest percent was saved"))
        bars.append(("Wins needed to break even", needed, AMBER,
                     "" if needed is not None else "plan numbers not saved"))
    elif trade.get("lane") == "gaps":
        bars.append(("Chance", None, TEAL,
                     "both sides together; profit depends on fees and fills"))
    else:
        # Model, market and corrected chance are three different
        # numbers.  Each gets its own bar and its own label; a value
        # the record never held says so instead of borrowing another.
        model = row.get("model_prob")
        bars.append(("Model said", float(model) if model is not None
                     else None, TEAL,
                     "" if model is not None else "not recorded"))
        market = row.get("price")
        if market is not None and 0 < float(market) < 1:
            bars.append(("Market price when it decided", float(market),
                         AMBER, "the real ask for this side"))
        corrected = row.get("calibrated_prob")
        bars.append(("Corrected chance", float(corrected)
                     if corrected is not None else None, GREEN,
                     "" if corrected is not None
                     else "not recorded for this trade"))
        entry = trade.get("avg_price") or row.get("avg_price")
        if entry is not None and 0 < float(entry) <= 1:
            bars.append(("Price actually paid", float(entry),
                         AMBER, ""))
        if trade.get("best_bid") is not None and \
                trade.get("valuation_state") == "executable":
            bars.append(("Best buyer now", float(trade["best_bid"]),
                         AMBER, _duration(trade.get("price_age_seconds"))))
    hist = (facts or {}).get("history") or {}
    n = int(hist.get("n") or 0)
    wins, losses = int(hist.get("wins") or 0), int(hist.get("losses") or 0)
    if n >= 20:
        low, high = ev_mod.wilson(wins, n)
        bars.append(("Similar past trades (n=%d)" % n, wins / n, SKY,
                     "%d won / %d lost · likely %.0f–%.0f%%"
                     % (wins, losses, low * 100, high * 100)))
    else:
        bars.append(("Similar past trades", None, SKY,
                     "too few yet (n=%d, %d won / %d lost)"
                     % (n, wins, losses)))
    return bars

def _plain_row_reason(row):
    import re as _re
    out = _re.sub(r"\bKX[A-Z0-9]{2,}(?:-[A-Z0-9.]+)*\b",
                  "a Bitcoin market", str((row or {}).get("reason") or ""))
    out = _re.sub(r"\s+", " ", out).strip()
    return out[:320]


class TradeDetail(Anim):
    """Plan, why, prices, countdown, win/lose, three success bars
    and the expected-value math. Estimates labelled estimates."""

    def __init__(self):
        super().__init__()
        self.trade, self.facts = {}, {}

    def set_data(self, trade, facts):
        self.trade, self.facts = trade or {}, facts or {}

    def draw(self, p):
        panel(p, self.rect())
        t, f = self.trade, self.facts
        row, plan = f.get("row") or {}, f.get("plan") or {}
        w, h = self.width(), self.height()
        waiting = t.get("state") == "pending" or (
            t.get("waiting") and not t.get("bought"))
        finished = t.get("state") == "settled"
        label = t.get("label") or "Trade"
        if t.get("side") and t["side"].lower() not in label.lower():
            label += " — " + t["side"]
        text(p, QRectF(18, 10, w - 220, 20),
             ("%s · %s" % (t.get("lane_label", ""),
                           "WAITING TO BUY" if waiting else
                           "FINISHED" if finished else "BOUGHT")).upper(),
             12.5, SKY if waiting else AMBER, True)
        text(p, QRectF(18, 30, w - 200, 34), label, 23, INK, True)
        ends = t.get("ends")
        if ends and not finished:
            left = ends - time.time()
            cx, cy, r = w - 78, 52, 38
            p.setPen(QPen(QColor(120, 180, 160, 80), 6))
            p.setBrush(Qt.NoBrush)
            p.drawEllipse(QRectF(cx - r, cy - r, r * 2, r * 2))
            frac = max(0.0, min(1.0, left / 900.0))
            p.setPen(QPen(TEAL if left > 120 else AMBER, 6.5,
                          Qt.SolidLine, Qt.RoundCap))
            p.drawArc(QRectF(cx - r, cy - r, r * 2, r * 2), 90 * 16,
                      int(-360 * 16 * frac))
            text(p, QRectF(cx - 44, cy - 14, 88, 28),
                 "%d:%02d" % divmod(int(left), 60) if 0 < left < 7200
                 else "ended" if left <= 0 else format_time(ends),
                 17, INK, True, Qt.AlignCenter)
            text(p, QRectF(cx - 60, cy + 42, 120, 16),
                 "ends " + format_time(ends), 11.5, MUTED, False,
                 Qt.AlignCenter)
        cost = float(t.get("cost") or t.get("bought") or 0)
        # money row
        y = 76
        cells = []
        if waiting:
            cells = [("BOUGHT", "$0.00", SKY),
                     ("SET ASIDE", money(t.get("waiting")
                                         or t.get("cost")), INK)]
        elif finished:
            v = float(t.get("pnl") or 0)
            cells = [("MONEY IN", money(cost), INK),
                     ("GOT BACK", money(t.get("got_back")), INK),
                     ("FEES", money(t.get("fees")), MUTED),
                     ("RESULT", signed(v), GREEN if v >= 0 else RED)]
        else:
            worth = trade_value(t)
            cells = [("MONEY IN", money(cost), INK),
                     (value_label(t), money(worth),
                      GREEN if worth >= cost else RED),
                     ("SO FAR", signed(worth - cost),
                      GREEN if worth >= cost else RED),
                     ("ENTRY FEE", money(row.get("fee")
                                         or t.get("fees")), MUTED)]
        cw = (w - 36) / max(1, len(cells))
        for i, (name, value, col) in enumerate(cells):
            x = 18 + i * cw
            chip(p, QRectF(x, y, cw - 8, 58), QColor(10, 28, 25, 255),
                 EDGE, 11)
            text(p, QRectF(x + 12, y + 6, cw - 20, 16), name, 11, DIM,
                 True)
            text(p, QRectF(x + 12, y + 22, cw - 20, 32), value, 24,
                 col, True)
        y += 66
        if not finished and not waiting:
            text(p, QRectF(18, y, w - 36, 20), valuation_words(t),
                 12.5, AMBER if t.get("stale") else MUTED, True)
            y += 24
        out = None if finished or waiting else trade_outcomes(t)
        if out:
            win, _lose, note = out
            half = (w - 44) / 2
            chip(p, QRectF(18, y, half, 52), QColor(14, 40, 24, 255),
                 QColor(143, 209, 79, 170), 11)
            text(p, QRectF(32, y + 6, half - 20, 16), "IF IT WINS",
                 11.5, GREEN, True)
            text(p, QRectF(32, y + 22, half - 20, 28),
                 "%s back   %s" % (money(win), signed(win - cost)),
                 20, INK, True)
            chip(p, QRectF(26 + half, y, half, 52),
                 QColor(44, 18, 15, 255), QColor(255, 138, 122, 160), 11)
            text(p, QRectF(40 + half, y + 6, half - 20, 16),
                 "IF IT LOSES", 11.5, RED, True)
            text(p, QRectF(40 + half, y + 22, half - 20, 28),
                 "$0 back   %s" % signed(-cost), 20, INK, True)
            y += 62
            record = trade_ev(t, f, cost, win)
            if record:
                text(p, QRectF(18, y, w - 36, 72), ev_words(record),
                     13.5, MUTED, False, Qt.AlignTop | Qt.AlignLeft,
                     wrap=True)
                y += 76
        if not out and not finished and not waiting:
            text(p, QRectF(18, y, w - 36, 38),
                 "No success percent or expected profit is invented "
                 "for this trade. Its plan, fees and real sell price "
                 "are the honest numbers." if t.get("lane") == "coins"
                 else "Both sides and both fees decide this result; "
                 "no one-side success percent is invented.",
                 13.5, MUTED, False, Qt.AlignTop | Qt.AlignLeft, wrap=True)
            y += 44
        # success bars
        text(p, QRectF(18, y, w - 36, 18),
             "CHANCE — EACH NUMBER SHOWN SEPARATELY", 11.5,
             TEAL, True)
        y += 20
        for name, value, col, note in success_bars(t, f):
            text(p, QRectF(18, y, 330, 20), name, 13.5, INK, True)
            bx, bw = 356, w - 356 - 150
            chip(p, QRectF(bx, y + 3, bw, 14), QColor(5, 15, 13, 255),
                 None, 7)
            if value is not None:
                chip(p, QRectF(bx, y + 3, max(8, bw * value), 14),
                     col, None, 7)
                text(p, QRectF(bx + bw + 10, y, 130, 20),
                     "%.0f%%" % (value * 100), 16, col, True)
            else:
                text(p, QRectF(bx + 8, y, bw + 130, 20), note, 13,
                     MUTED, True)
            if note and value is not None:
                text(p, QRectF(bx + bw + 58, y, 210, 20), note, 11,
                     MUTED)
            y += 23
        hist = f.get("history") or {}
        text(p, QRectF(18, y, w - 36, 16),
             "Similar = %s. No number here is a guarantee."
             % (hist.get("similarity") or "same lane and side"),
             11.5, DIM)
        y += 20
        if t.get("accuracy_line"):
            text(p, QRectF(18, y, w - 36, 16), t["accuracy_line"],
                 12, AMBER, True)
            y += 20
        # prices + plan + why, two calm columns
        entry = t.get("avg_price") or row.get("price")
        now_price = (float(t["best_bid"])
                     if t.get("best_bid") is not None
                     and t.get("valuation_state") == "executable"
                     else None)
        bits = []
        if entry and t.get("lane") in ("kalshi", "polymarket"):
            bits.append("entry %.0f¢" % (entry * 100))
        if now_price is not None:
            shown = ("%.0f¢" % (now_price * 100)
                     if t.get("lane") in ("kalshi", "polymarket")
                     else money(now_price))
            bits.append("best buyer %s (%s)" %
                        (shown, _duration(t.get("price_age_seconds"))))
        if f.get("target"):
            bits.append("Bitcoin target %s" % money(f["target"], False))
        if plan.get("stop_loss_dollars") is not None:
            bits.append("stop at %s lost" % money(
                plan["stop_loss_dollars"]))
        if plan.get("profit_dollars") is not None:
            bits.append("take profit at %s made" % money(
                plan["profit_dollars"]))
        if bits:
            text(p, QRectF(18, y, w - 36, 20), "  ·  ".join(bits),
                 14, AMBER, True)
            y += 22
        plan_words = t.get("plan") or ""
        if plan.get("exit_plan"):
            plan_words = ("Planned exit: %s. %s"
                          % (plan["exit_plan"],
                             plan.get("loss_plan") or "")).strip()
        if not plan_words:
            plan_words = "Plan not saved with this trade."
        caps = row.get("caps")
        saved_ev = _saved_numbers(f).get("ev") or {}
        reason = saved_ev.get("size_reason") if isinstance(saved_ev, dict) else {}
        if isinstance(reason, dict) and reason:
            size_why = " This trade only: its chance, real book, exact fees, time, learning records, actual cash and competing picks set the size%s." % ("; bound by " + ", ".join(reason["caps_hit"]) if reason.get("caps_hit") else "")
        elif caps:
            size_why = " Size was held by: %s." % caps
        elif row:
            size_why = " The exact size reason was not saved on this older trade."
        else:
            size_why = ""
        half = (w - 48) / 2
        text(p, QRectF(18, y, half, 16), "THE PLAN", 11.5, TEAL, True)
        text(p, QRectF(18, y + 18, half, h - y - 26),
             plan_words + size_why, 13.5, MUTED, False,
             Qt.AlignTop | Qt.AlignLeft, wrap=True)
        text(p, QRectF(30 + half, y, half, 16), "WHY IT WAS PICKED",
             11.5, TEAL, True)
        why_bits = list(t.get("why_lines") or [])
        if t.get("contract_line"):
            why_bits.append(t["contract_line"])
        base_why = t.get("why") or _plain_row_reason(row) or ""
        if base_why and base_why not in " ".join(why_bits):
            why_bits.append(base_why)
        if t.get("accuracy_line"):
            why_bits.append(t["accuracy_line"])
        text(p, QRectF(30 + half, y + 18, half, h - y - 26),
             "\n".join(why_bits)
             or "Why was not saved in plain words.", 13, MUTED,
             False, Qt.AlignTop | Qt.AlignLeft, wrap=True)


LANE_COLORS = {"kalshi": TEAL, "polymarket": SKY, "coins": AMBER,
               "gaps": GREEN, "shared": MUTED}
LANE_NAMES = {"kalshi": "Kalshi", "polymarket": "Polymarket",
              "coins": "Coins", "gaps": "Price gaps",
              "shared": "Shared"}


class LearningMap(Anim):
    """The learning system drawn as a living map, per platform.

    v2.4.0: the data is the graph from learning_map.build_map --
    for each platform a band of sources -> analysts ->
    adjustments -> the picks they touched, with lines ONLY
    where a recorded influence exists (an adjustment whose own
    record names its evidence and its targets).  Pulses mark
    the nodes of the newest recorded learning events (a review
    completed, an adjustment applied, a pick graded) -- the
    records decide what pulses, never a timer picking a box.
    Tap any node for its plain words: what was reviewed, what
    was found, what changed, which picks it touched, and the
    results since the change.

    Data without a "platforms" key (the pre-v2.4.0 shape) is
    still rendered by the legacy layout below."""
    picked = Signal(object)

    _COLS = ("source", "analyst", "adjustment", "pick")
    _HEADS = ("DATA IT LEARNED FROM", "THE ANALYSTS",
              "WHAT CHANGED", "PICKS IT TOUCHED")

    def __init__(self):
        super().__init__()
        self.data = {}
        self.nodes = []
        self.edges = []
        self.bands = []
        self.selected = None
        # Level of detail (v2.4.2): the map opens on one big
        # box per platform -- never every node at once -- and a
        # tap opens that platform's crew at full height.  The
        # old single-view layout squeezed ~17 boxes per platform
        # into a third of the screen each; Joshua's verdict was
        # "everything's crammed in like stuffed on top of each
        # other."  Staged reveal instead of stuffing.
        self.focus = None

    def set_data(self, data):
        self.data = data or {}
        platforms = (self.data or {}).get("platforms") or {}
        if self.focus and self.focus not in platforms:
            self.focus = None
        self.update()

    # -- graph layout -------------------------------------------------
    def _graph_layout(self, w, h):
        d = self.data
        platforms = d.get("platforms") or {}
        order = [p for p in ("kalshi", "polymarket", "coins")
                 if p in platforms]
        for p in platforms:
            if p not in order:
                order.append(p)
        nodes, edges, bands = [], [], []
        if not order:
            self.nodes, self.edges, self.bands = nodes, edges, bands
            return nodes
        if self.focus is None:
            return self._overview_layout(w, h, order, platforms)
        if self.focus in platforms:
            order = [self.focus]
        pulse_ids = set()
        for ev in (d.get("events") or [])[:3]:
            if ev.get("node_id"):
                pulse_ids.add(ev["node_id"])
        top = 76.0 if self.focus else 40.0
        band_h = (h - top - 8) / len(order)
        col_x0 = 118.0
        col_w = (w - col_x0 - 16) / 4.0
        for bi, platform in enumerate(order):
            by = top + bi * band_h
            bands.append((platform, by, band_h))
            slot = platforms.get(platform) or {}
            by_kind = {}
            for n in slot.get("nodes") or []:
                by_kind.setdefault(n.get("kind"), []).append(n)
            rects = {}
            for ci, kind in enumerate(self._COLS):
                group = by_kind.get(kind) or []
                if not group:
                    continue
                avail = band_h - 34
                step = min(58.0, avail / len(group))
                x = col_x0 + ci * col_w
                for i, n in enumerate(group):
                    rect = QRectF(x + 4, by + 26 + i * step,
                                  col_w - 10, max(24.0, step - 6))
                    rects[n["id"]] = rect
                    nodes.append({
                        "kind": kind, "lane": platform,
                        "id": n["id"],
                        "title": str(n.get("title") or kind),
                        "sub": str(n.get("sub") or ""),
                        "detail": str(n.get("detail") or ""),
                        "pulse": n["id"] in pulse_ids,
                        "rect": rect})
            for a, b in slot.get("edges") or []:
                if a in rects and b in rects:
                    edges.append((rects[a], rects[b], platform))
        if self.focus:
            nodes.append({
                "kind": "back", "lane": self.focus, "id": "__back__",
                "title": "‹ All platforms", "sub": "",
                "detail": "Back to the platform view: one box "
                          "per platform, tap one to open its crew.",
                "pulse": False,
                "rect": QRectF(14, 36, 150, 26)})
        self.nodes, self.edges, self.bands = nodes, edges, bands
        return nodes

    def _overview_layout(self, w, h, order, platforms):
        """Level 0 of the map: one large box per platform --
        what it learned from, who judges it, how much changed,
        and its newest recorded learning event.  Nothing else
        competes for the space; the crew is one tap in."""
        d = self.data
        nodes, bands = [], []
        pulse_ids = set()
        for ev in (d.get("events") or [])[:3]:
            if ev.get("node_id"):
                pulse_ids.add(ev["node_id"])
        top = 46.0
        band_h = (h - top - 10) / len(order)
        newest = {}
        for ev in d.get("events") or []:
            p = ev.get("platform")
            if p and p not in newest:
                newest[p] = ev
        for bi, platform in enumerate(order):
            by = top + bi * band_h
            bands.append((platform, by, band_h))
            slot = platforms.get(platform) or {}
            counts = {}
            for n in slot.get("nodes") or []:
                counts[n.get("kind")] = counts.get(n.get("kind"),
                                                   0) + 1
            sub = ("%d sources · %d analysts · %d changes · "
                   "%d picks touched"
                   % (counts.get("source", 0),
                      counts.get("analyst", 0),
                      counts.get("adjustment", 0),
                      counts.get("pick", 0)))
            ev = newest.get(platform)
            if ev:
                sub += "\nNewest: %s" % (ev.get("label") or "")
            sub += "\nTap to open %s's crew." % LANE_NAMES.get(
                platform, platform)
            detail = ("%s's learning, from its own records: %s. "
                      "Tap the box to see the sources, analysts, "
                      "changes and picks themselves."
                      % (LANE_NAMES.get(platform, platform), sub))
            nodes.append({
                "kind": "platform", "lane": platform,
                "id": "platform:%s" % platform,
                "title": LANE_NAMES.get(platform, platform),
                "sub": sub, "detail": detail,
                "pulse": any((n.get("id") in pulse_ids)
                             for n in slot.get("nodes") or []),
                "focus": platform,
                "rect": QRectF(118, by + 14, w - 134,
                               band_h - 28)})
        self.nodes, self.edges, self.bands = nodes, [], bands
        return nodes

    def _layout(self, w, h):
        if "platforms" in (self.data or {}):
            return self._graph_layout(w, h)
        return self._legacy_layout(w, h)

    # -- legacy layout (pre-v2.4.0 data shape) ------------------------
    def _legacy_layout(self, w, h):
        d = self.data
        nodes = []
        top = 64
        col_w = (w - 48) / 3.0
        def col_x(i):
            return 16 + i * (col_w + 8)
        sources = d.get("sources") or []
        n = max(len(sources), 1)
        step = min(64, (h - top - 16) / n)
        for i, s in enumerate(sources):
            nodes.append({
                "kind": "source", "lane": s.get("lane") or "shared",
                "title": str(s.get("name") or "source"),
                "sub": "%s saved" % format(int(s.get("count") or 0), ","),
                "detail": ("Data it learned from: %s — %s records saved "
                           "and reviewed." % (s.get("name"),
                                              format(int(s.get("count") or 0), ","))),
                "rect": QRectF(col_x(0), top + i * step, col_w, step - 8)})
        patterns = d.get("patterns") or []
        n = max(len(patterns), 1)
        step = min(120, (h - top - 16) / n)
        for i, ptn in enumerate(patterns):
            found = " · ".join(ptn.get("found") or [])
            changed = " · ".join(ptn.get("changed") or [])
            detail = ("Pattern: %s\nFound: %s\nChanged: %s"
                      % (ptn.get("name"), found or "—",
                         ptn.get("changed_text") or changed or "—"))
            if ptn.get("results_since"):
                detail += "\nResults since: %s" % ptn["results_since"]
            nodes.append({
                "kind": "pattern", "lane": ptn.get("lane") or "shared",
                "title": str(ptn.get("name") or "Pattern"),
                "sub": changed or "no change",
                "detail": detail,
                "rect": QRectF(col_x(1), top + i * step, col_w, step - 8)})
        touched = d.get("touched") or []
        n = max(len(touched), 1)
        step = min(88, (h - top - 16) / n)
        newest = max((t.get("ts") or 0 for t in touched), default=0)
        for i, t in enumerate(touched):
            nodes.append({
                "kind": "touched", "lane": t.get("lane") or "shared",
                "title": str(t.get("title") or "Finished trade"),
                "sub": ("%s · %s" % (signed(t.get("pnl") or 0),
                                     t.get("next_short") or ""))[:64],
                "detail": ("Finished trade: %s\nResult: %s on %s in.\n"
                           "What it changed: %s"
                           % (t.get("title"), signed(t.get("pnl") or 0),
                              money(t.get("cost") or 0),
                              t.get("next_text") or "no change recorded")),
                "pulse": bool(t.get("ts") and t.get("ts") == newest),
                "rect": QRectF(col_x(2), top + i * step, col_w, step - 8)})
        self.nodes = nodes
        self.edges = []
        self.bands = []
        return nodes

    def mousePressEvent(self, e):
        for node in self.nodes:
            if node["rect"].contains(e.position()):
                self.selected = node
                if node.get("kind") == "platform":
                    self.focus = node.get("focus")
                elif node.get("kind") == "back":
                    self.focus = None
                self.picked.emit(node)
                self.update()
                return

    def plain(self):
        d = self.data or {}
        if "platforms" in d:
            parts = []
            total = 0
            for p in ("kalshi", "polymarket", "coins"):
                slot = d["platforms"].get(p) or {}
                n = len(slot.get("nodes") or [])
                total += n
                parts.append("%s %d" % (LANE_NAMES.get(p, p), n))
            if self.focus:
                return ("Learning map · %s open · %d nodes (%s) · "
                        "%d recorded learning events"
                        % (LANE_NAMES.get(self.focus, self.focus),
                           total, " · ".join(parts),
                           len(d.get("events") or [])))
            return ("Learning map · %d platforms, one box each "
                    "(tap one to open its crew) · %d nodes (%s) · "
                    "%d recorded learning events"
                    % (len([p for p in
                            ("kalshi", "polymarket", "coins")
                            if d["platforms"].get(p)]),
                       total, " · ".join(parts),
                       len(d.get("events") or [])))
        return ("Learning map · %s sources · %s patterns · %s picks touched"
                % (len(d.get("sources") or []),
                   len(d.get("patterns") or []),
                   len(d.get("touched") or [])))

    def draw(self, p):
        panel(p, self.rect())
        if "platforms" in (self.data or {}):
            self._draw_graph(p)
        else:
            self._draw_legacy(p)

    def _draw_graph(self, p):
        w, h = self.width(), self.height()
        nodes = self._layout(w, h)
        if self.focus:
            text(p, QRectF(16, 8, w - 32, 20),
                 "LEARNING MAP — %s's crew; tap any box for the "
                 "plain words" % LANE_NAMES.get(
                     self.focus, self.focus).upper(), 13, TEAL, True)
        else:
            text(p, QRectF(16, 8, w - 32, 20),
                 "LEARNING MAP — one box per platform; tap one "
                 "to open its crew", 13, TEAL, True)
        col_x0 = 118.0
        col_w = (w - col_x0 - 16) / 4.0
        if self.focus:
            for ci, head in enumerate(self._HEADS):
                text(p, QRectF(col_x0 + ci * col_w + 4, 82,
                               col_w - 8, 13), head, 9.5, DIM, True)
        # Lines first, under the boxes: only the recorded edges.
        p.save()
        for ra, rb, platform in self.edges:
            col = LANE_COLORS.get(platform, MUTED)
            p.setPen(QPen(QColor(col.red(), col.green(),
                                 col.blue(), 110), 1.6))
            p.drawLine(int(ra.right()), int(ra.center().y()),
                       int(rb.left()), int(rb.center().y()))
        p.restore()
        for platform, by, band_h in self.bands:
            col = LANE_COLORS.get(platform, MUTED)
            p.save()
            p.setPen(QPen(QColor(col.red(), col.green(),
                                 col.blue(), 60), 1.0))
            p.drawLine(12, int(by + band_h - 2), w - 12,
                       int(by + band_h - 2))
            p.restore()
            text(p, QRectF(14, by + 26, 96, 20),
                 (LANE_NAMES.get(platform, platform) or "").upper(),
                 12, col, True)
        for node in nodes:
            col = LANE_COLORS.get(node["lane"], MUTED)
            rect = node["rect"]
            sel = self.selected is node
            chip(p, rect, QColor(10, 26, 23, 255),
                 QColor(col.red(), col.green(), col.blue(),
                        230 if sel else 120), 9)
            if node.get("pulse"):
                a = int(120 + 110 * (0.5 + 0.5 * math.sin(self.t * 3.2)))
                p.setPen(QPen(QColor(col.red(), col.green(),
                                     col.blue(), a), 2.2))
                p.setBrush(Qt.NoBrush)
                p.drawRoundedRect(rect.adjusted(-3, -3, 3, 3), 11, 11)
            if node.get("kind") == "platform":
                text(p, QRectF(rect.x() + 16, rect.y() + 12,
                               rect.width() - 32, 24),
                     node["title"], 17, col, True)
                text(p, QRectF(rect.x() + 16, rect.y() + 42,
                               rect.width() - 32, rect.height() - 52),
                     node["sub"], 12.5, MUTED, False,
                     Qt.AlignTop | Qt.AlignLeft, wrap=True)
            elif node.get("kind") == "back":
                text(p, QRectF(rect.x() + 9, rect.y() + 5,
                               rect.width() - 18, 20),
                     node["title"], 12, col, True)
            else:
                text(p, QRectF(rect.x() + 9, rect.y() + 4, rect.width() - 18, 16),
                     node["title"], 11, col, True)
                text(p, QRectF(rect.x() + 9, rect.y() + 21, rect.width() - 18,
                               rect.height() - 24),
                     node["sub"], 10, MUTED, False,
                     Qt.AlignTop | Qt.AlignLeft, wrap=True)
        if not nodes:
            text(p, QRectF(16, 90, w - 32, 30),
                 "No learning record yet — the map fills in from "
                 "the first real review.", 13, MUTED, False,
                 Qt.AlignCenter)

    def _draw_legacy(self, p):
        w, h = self.width(), self.height()
        nodes = self._layout(w, h)
        text(p, QRectF(16, 8, w - 32, 20),
             "LEARNING MAP — tap any box for the plain words", 13,
             TEAL, True)
        coord = QRectF(w / 2 - 210, 32, 420, 24)
        chip(p, coord, QColor(16, 34, 30, 255),
             QColor(MUTED.red(), MUTED.green(), MUTED.blue(), 140), 9)
        text(p, coord,
             "COORDINATOR — shared top: one allowance, one money truth",
             10.5, MUTED, True, Qt.AlignCenter)
        for i, head in enumerate(("DATA IT LEARNED FROM",
                                  "PATTERNS → WHAT CHANGED",
                                  "PICKS IT TOUCHED")):
            x = 16 + i * ((w - 48) / 3.0 + 8)
            text(p, QRectF(x, 60, (w - 48) / 3.0, 14), head, 10,
                 DIM, True)
        by_kind = {}
        for node in nodes:
            by_kind.setdefault(node["kind"], []).append(node)
        p.save()
        for pat in by_kind.get("pattern", []):
            col = LANE_COLORS.get(pat["lane"], MUTED)
            pen = QPen(QColor(col.red(), col.green(), col.blue(), 90), 1.6)
            p.setPen(pen)
            for src in by_kind.get("source", []):
                if src["lane"] == pat["lane"]:
                    p.drawLine(int(src["rect"].right()),
                               int(src["rect"].center().y()),
                               int(pat["rect"].left()),
                               int(pat["rect"].center().y()))
            for t in by_kind.get("touched", []):
                if t["lane"] == pat["lane"]:
                    p.drawLine(int(pat["rect"].right()),
                               int(pat["rect"].center().y()),
                               int(t["rect"].left()),
                               int(t["rect"].center().y()))
            p.setPen(QPen(QColor(MUTED.red(), MUTED.green(),
                                 MUTED.blue(), 55), 1.2, Qt.DashLine))
            p.drawLine(int(coord.center().x()), int(coord.bottom()),
                       int(pat["rect"].center().x()),
                       int(pat["rect"].top()))
        p.restore()
        for node in nodes:
            col = LANE_COLORS.get(node["lane"], MUTED)
            rect = node["rect"]
            sel = self.selected is node
            chip(p, rect, QColor(10, 26, 23, 255),
                 QColor(col.red(), col.green(), col.blue(),
                        230 if sel else 120), 9)
            if node.get("pulse"):
                a = int(120 + 110 * (0.5 + 0.5 * math.sin(self.t * 3.2)))
                p.setPen(QPen(QColor(col.red(), col.green(),
                                     col.blue(), a), 2.2))
                p.setBrush(Qt.NoBrush)
                p.drawRoundedRect(rect.adjusted(-3, -3, 3, 3), 11, 11)
            text(p, QRectF(rect.x() + 9, rect.y() + 5, rect.width() - 18, 17),
                 "%s · %s" % (LANE_NAMES.get(node["lane"], ""),
                              node["title"]), 11.5, col, True)
            text(p, QRectF(rect.x() + 9, rect.y() + 23, rect.width() - 18,
                           rect.height() - 27),
                 node["sub"], 10.5, MUTED, False,
                 Qt.AlignTop | Qt.AlignLeft, wrap=True)
        if not nodes:
            text(p, QRectF(16, 90, w - 32, 30),
                 "No learning review saved yet — the map fills in from "
                 "the first real review.", 13, MUTED, False,
                 Qt.AlignCenter)


class BaseDetail(Anim):
    """One base in plain words, its crew as drones you can click."""
    drone_picked = Signal(object)

    def __init__(self):
        super().__init__()
        self.base = None
        self.drone = None
        self._drones = []

    def set_base(self, base):
        self.base, self.drone = base, None
        self.update()

    def mousePressEvent(self, e):
        for cx, cy, r, drone in self._drones:
            if (e.position().x() - cx) ** 2 + \
                    (e.position().y() - cy) ** 2 <= (r + 10) ** 2:
                self.drone = drone
                self.drone_picked.emit(drone)
                self.update()
                return

    def draw(self, p):
        panel(p, self.rect(), "CLICK A BASE, THEN A WORKER")
        w, h, b = self.width(), self.height(), self.base
        self._drones = []
        if not b:
            text(p, QRectF(24, 60, w - 48, 120),
                 "You talk to the coordinator. It hands the work to "
                 "these bases, each with its own crew.\n\nClick any "
                 "base to see what it does.", 16, MUTED, False,
                 Qt.AlignHCenter | Qt.AlignTop, wrap=True)
            return
        word, col = _STATE_WORD.get(b.get("state"), ("", DIM))
        glow_dot(p, 34, 58, 10, col)
        text(p, QRectF(56, 38, w - 72, 36), b["name"], 26, INK, True)
        text(p, QRectF(56, 74, w - 72, 20),
             "%s%s" % (word, " · checked " + ago(b["last_check"])
                       if b.get("last_check") else ""),
             13.5, col, True)
        text(p, QRectF(18, 104, w - 36, 52), b.get("what") or "",
             15, INK, False, Qt.AlignTop | Qt.AlignLeft, wrap=True)
        now = time.time()
        nxt = b.get("next_due")
        doing = b.get("doing") or ""
        if b.get("paused_until"):
            doing += " at " + format_time(b["paused_until"])
        if b.get("last_check"):
            doing += " — checked %s" % ago(b["last_check"], now)
            if nxt and not b.get("paused_until"):
                doing += (", next check due now" if nxt <= now else
                          ", next in about %ds" % int(nxt - now))
        chip(p, QRectF(16, 162, w - 32, 46), QColor(10, 30, 27, 255),
             EDGE, 11)
        text(p, QRectF(30, 162, w - 60, 46), doing + ".", 14.5, TEAL,
             True, Qt.AlignVCenter | Qt.AlignLeft, wrap=True)
        counts = b.get("counts") or {}
        tiles = [("CHECKED", format(int(counts.get("judged") or 0), ","))]
        if counts.get("refused"):
            tiles.append(("PASSED ON", format(int(counts["refused"]), ",")))
        tiles.append(("FINISHED",
                      format(int(counts.get("finished") or 0), ",")))
        tw = (w - 32) / len(tiles)
        for i, (name, value) in enumerate(tiles):
            x = 16 + i * tw
            chip(p, QRectF(x, 220, tw - 8, 58), QColor(10, 28, 25, 255),
                 EDGE, 11)
            text(p, QRectF(x + 12, 226, tw - 20, 15), name, 10.5, DIM,
                 True)
            text(p, QRectF(x + 12, 242, tw - 20, 30), value, 23, INK,
                 True)
        text(p, QRectF(18, 292, w - 36, 18), "ITS CREW — CLICK A WORKER",
             11.5, TEAL, True)
        crew = b.get("crew") or []
        for i, drone in enumerate(crew):
            cx = 16 + (w - 32) * (i + 0.5) / max(1, len(crew))
            cy = 344 + 5 * math.sin(self.t * 1.6 + i) \
                if b.get("state") == "alive" else 344
            r = 21
            on = self.drone is drone
            if on:
                p.setPen(QPen(INK, 2.4)); p.setBrush(Qt.NoBrush)
                p.drawEllipse(QRectF(cx - r - 6, cy - r - 6,
                                     (r + 6) * 2, (r + 6) * 2))
            sg = QRadialGradient(cx - 6, cy - 7, r * 1.6)
            sg.setColorAt(0, QColor(255, 255, 255, 220))
            sg.setColorAt(0.35, QColor(col).lighter(110))
            sg.setColorAt(1, QColor(col).darker(210))
            p.setPen(QPen(QColor(220, 255, 240, 140), 1))
            p.setBrush(QBrush(sg))
            p.drawEllipse(QRectF(cx - r, cy - r, r * 2, r * 2))
            text(p, QRectF(cx - r, cy - 11, r * 2, 22),
                 "".join(x[0] for x in drone["name"].split()), 13,
                 QColor("#07231b"), True, Qt.AlignCenter)
            text(p, QRectF(cx - 52, cy + r + 6, 104, 30), drone["name"],
                 11, INK, True, Qt.AlignHCenter | Qt.AlignTop, wrap=True)
            self._drones.append((cx, cy, r, drone))
        if self.drone:
            extra = ""
            if self.drone["name"] == "Records Keeper":
                extra = " %s checks saved here." % format(
                    int(counts.get("judged") or 0), ",")
            chip(p, QRectF(16, 416, w - 32, 64), QColor(12, 34, 30, 255),
                 QColor(94, 234, 212, 160), 11)
            text(p, QRectF(30, 416, w - 60, 64),
                 "%s: %s.%s" % (self.drone["name"], self.drone["job"],
                                extra),
                 15, INK, True, Qt.AlignVCenter | Qt.AlignLeft, wrap=True)
        elif b.get("detail"):
            text(p, QRectF(18, 420, w - 36, 60), b["detail"], 13,
                 MUTED, False, Qt.AlignTop | Qt.AlignLeft, wrap=True)


class WorkLivePanel(Anim):
    """The Work screen's living half: pictures first, detail on click.

    Live shows who is working, what real data was reviewed and what
    learning changed.  Choices, Crews and Log are one clear click
    away -- never a scroll hunt and never a wall of backend text.
    Every number comes from load_live_work's saved rows; a pulse
    only appears for a check that really just landed.
    """
    MODES = (("live", "●  Live"), ("choices", "Choices"),
             ("crews", "Crews"), ("log", "Log"))

    def __init__(self):
        super().__init__()
        self.state, self.view, self.base = {}, {}, None
        self.mode, self.worker = "live", None
        self._hits, self._born = [], time.monotonic()

    def set_data(self, state):
        fresh = ((state or {}).get("live_work") or {}).get("view") or {}
        if fresh != self.view:
            self._born = time.monotonic()
        self.state, self.view = state or {}, fresh
        if self.base:
            bases = ((self.state.get("visual") or {}).get("bases")
                     or [])
            self.base = next((b for b in bases
                              if b.get("key") == self.base.get("key")),
                             self.base)
        self.update()

    def show_base(self, base):
        self.base, self.worker, self.mode = base, None, "crews"
        self.update()

    def plain_text(self):
        """Visible words, for checks that no jargon reached the screen."""
        v, out = self.view, [label for _k, label in self.MODES]
        out += [d.get("name", "") + " " + d.get("detail", "")
                for d in v.get("lanes") or []]
        out += [d.get("title", "") + " " + d.get("why", "")
                for d in v.get("choices") or []]
        out += [d.get("lead", "") + " " + d.get("job", "")
                for d in v.get("crews") or []]
        out += [d.get("text", "") for d in v.get("logged") or []]
        if v.get("review"):
            out.append("Learning reviewed %s saved records. Open Learning for pattern, before and after, picks affected, and results since." % format(v["review"]["total"], ","))
        return "\n".join(str(x) for x in out if x)

    def mousePressEvent(self, event):
        pos=event.position()
        for rect,kind,data in reversed(self._hits):
            if rect.contains(pos):
                if kind=="mode": self.mode=data
                elif kind=="all-crews": self.base=None; self.worker=None
                elif kind=="worker": self.worker=data
                elif kind=="tip": self.setToolTip(str(data))
                self.update(); return
        super().mousePressEvent(event)

    def _card(self,p,r,accent=EDGE):
        chip(p,r,QColor(8,27,24,242),accent,13)
    def _bar(self,p,r,frac,color=TEAL,marker=None):
        chip(p,r,QColor(255,255,255,26),None,int(r.height()/2))
        w=max(0.0,min(1.0,frac))*r.width()
        if w>3: chip(p,QRectF(r.x(),r.y(),w,r.height()),color,None,int(r.height()/2))
        if marker is not None:
            mx=r.x()+max(0.0,min(1.0,marker))*r.width();p.setPen(QPen(INK,2.2));p.drawLine(int(mx),int(r.y()-3),int(mx),int(r.bottom()+3))
    def _tabs(self,p,w):
        x=16
        for key,label in self.MODES:
            r=QRectF(x,34,118,34);on=self.mode==key
            chip(p,r,QColor(18,82,72,255) if on else QColor(10,30,27,255),QColor(94,234,212,210) if on else EDGE,11)
            text(p,r,label,14,INK if on else MUTED,True,Qt.AlignCenter);self._hits.append((r,"mode",key));x+=126
        text(p,QRectF(w-250,34,234,34),"Only the money is paper",12,DIM,True,Qt.AlignRight)
    def draw(self,p):
        panel(p,self.rect(),"LIVE WORK");self._hits=[]
        self._tabs(p,self.width())
        body=QRectF(16,78,self.width()-32,self.height()-92)
        {"live":self._live,"choices":self._choices,"crews":self._crews,"log":self._log}[self.mode](p,body)
    def _live(self,p,r):
        v,lanes=self.view,self.view.get("lanes") or []
        bases=((self.state.get("visual") or {}).get("bases") or []);counts={}
        for d in bases: counts[d["state"]]=counts.get(d["state"],0)+1
        if self.state.get("stopped"): head,col="Emergency Stop is on",RED
        else:
            bits=[]
            if v.get("running"): bits.append("%d working now"%len(v["running"]))
            bits.append("%d checked recently"%counts.get("alive",0))
            for key,word in (("paused","paused"),("problem","with a problem"),("stale","behind"),("stopped","stopped"),("waiting","waiting")):
                if counts.get(key): bits.append("%d %s"%(counts[key],word))
            head="  ·  ".join(bits);col=RED if counts.get("problem") else GREEN
        glow_dot(p,r.x()+10,r.y()+18,7,col)
        text(p,QRectF(r.x()+28,r.y(),r.width()-270,38),_elide(head,18,r.width()-270,True),18,INK,True)
        text(p,QRectF(r.right()-230,r.y(),230,24),money(self.state.get("worth")),24,AMBER,True,Qt.AlignRight)
        text(p,QRectF(r.right()-230,r.y()+25,230,16),"%d open · %d finished"%(len(self.state.get("open_trades") or []),(self.state.get("counts") or {}).get("finished") or 0),11.5,MUTED,True,Qt.AlignRight)
        y=r.y()+46;running=v.get("running") or []
        newest=max(lanes,key=lambda d:d.get("ts") or 0,default=None)
        if running:
            d=running[0];title="WORKING NOW — %s"%d["lead"];detail=d["job"];ts,col=d.get("ts"),GREEN
        elif newest:
            title="NEWEST REAL CHECK — %s · %s"%(newest["name"],ago(newest.get("ts")));detail,ts=newest.get("detail") or "",newest.get("ts");col=_STATE_WORD.get(newest["state"],("",DIM))[1]
        else: title,detail,ts,col="WAITING FOR THE FIRST CHECK","",None,DIM
        if len(detail)>270: detail=detail[:270].rsplit(" ",1)[0].rstrip(" ·,;")+"…"
        detail_h=QFontMetrics(font(13.5)).boundingRect(QRectF(0,0,r.width()-60,400).toRect(),Qt.AlignLeft|Qt.TextWordWrap,detail).height()
        card=QRectF(r.x(),y,r.width(),max(54,31+detail_h));self._card(p,card,QColor(94,234,212,150))
        glow_dot(p,card.x()+24,card.y()+card.height()/2,6,col)
        text(p,QRectF(card.x()+44,card.y()+5,card.width()-60,18),title,12.5,TEAL,True)
        text(p,QRectF(card.x()+44,card.y()+23,card.width()-60,card.height()-27),detail,13.5,INK,False,Qt.AlignLeft|Qt.AlignVCenter,wrap=True)
        y += card.height() + 12
        text(p, QRectF(r.x(), y, r.width(), 20), "LANES — LAST REAL CHECK", 12, TEAL, True)
        y += 24
        for d in lanes[:8]:
            word, col = _STATE_WORD.get(d.get("state"), ("WAITING", DIM))
            glow_dot(p, r.x()+8, y+9, 5, col)
            text(p, QRectF(r.x()+22,y,170,18), d.get("name"), 13, INK, True)
            text(p, QRectF(r.x()+195,y,130,18), word, 11.5, col, True)
            text(p, QRectF(r.x()+325,y,r.width()-325,18),
                 ago(d.get("ts")) if d.get("ts") else "never", 12, MUTED, True)
            y += 23
        y += 8
        review = v.get("review")
        self._card(p, QRectF(r.x(), y, r.width(), max(72, r.bottom()-y)))
        words = ("Learning reviewed %s saved records %s. Open the Learning tab "
                 "to see the pattern, before → after, picks affected, and results since. "
                 "DUBHUB sets it itself; no sliders."
                 % (format(review["total"], ","), ago(review["ts"]))) if review else \
                "No learning review saved yet. The Learning tab will show it when one saves."
        text(p, QRectF(r.x()+16,y+12,r.width()-32,max(48,r.bottom()-y-20)), words,
             14, INK, False, Qt.AlignTop | Qt.AlignLeft, wrap=True)

    # -- Choices ------------------------------------------------------------
    def _choices(self, p, r):
        rows = (self.view.get("choices") or [])[:6]
        text(p, QRectF(r.x(), r.y(), r.width(), 24),
             "Newest choices — taken or passed on, and why",
             17, INK, True)
        if not rows:
            text(p, QRectF(r.x(), r.y() + 50, r.width(), 60),
                 "No choice saved yet.", 15, MUTED, False, Qt.AlignCenter)
            return
        col_w = (r.width() - 12) / 2
        card_h = (r.height() - 36 - 16) / 3
        for i, d in enumerate(rows):
            c = QRectF(r.x() + (i % 2) * (col_w + 12),
                       r.y() + 34 + (i // 2) * (card_h + 8),
                       col_w, card_h)
            col = {"open": GREEN, "settled": SKY,
                   "pending": AMBER}.get(d["raw_state"], AMBER
                                         if d["raw_state"] == "no_fill"
                                         else DIM)
            self._card(p, c)
            chip(p, QRectF(c.x(), c.y() + 10, 5, c.height() - 20),
                 col, None, 2)
            text(p, QRectF(c.x() + 16, c.y() + 8, c.width() - 150, 22),
                 d["title"], 15.5, INK, True)
            text(p, QRectF(c.right() - 142, c.y() + 8, 128, 20),
                 d["state"], 11.5, col, True, Qt.AlignRight)
            bits = [d["lane"], d.get("price"), ago(d.get("ts"))]
            if d.get("role"):
                bits.append(d["role"] + " said so")
            text(p, QRectF(c.x() + 16, c.y() + 32, c.width() - 30, 16),
                 " · ".join(b for b in bits if b), 11.5, TEAL, True)
            text(p, QRectF(c.x() + 16, c.y() + 52, c.width() - 30,
                           c.height() - 100),
                 d.get("why") or "", 12.5, MUTED, False,
                 Qt.AlignLeft | Qt.AlignTop, wrap=True)
            if d.get("bar") is not None:
                unit = "%" if d["lane"] == "Coins" else "¢"
                total = float(d["bar"] or 0)
                text(p, QRectF(c.x() + 16, c.bottom() - 42,
                               c.width() - 30, 16),
                     "Learning: had to look +%.2f%s better · "
                     "%.0f%% of normal size" % (100 * total, unit,
                                      100 * float(d["size"] or 1)),
                     11.5, AMBER, True)
                if d.get("all_data_bar") is not None:
                    wide = float(d["all_data_bar"] or 0)
                    rest = total - wide
                    note = ("All recorded data +%.2f%s" % (100 * wide, unit)
                            + (" · similar picks %+.2f%s"
                               % (100 * rest, unit)
                               if abs(rest) > 0.00005 else
                               " · no extra similar-pick change"))
                    if d.get("all_data_size") is not None and \
                            abs(float(d["size"] or 1)
                                - float(d["all_data_size"])) > 0.005:
                        note += " · size cut"
                    text(p, QRectF(c.x() + 16, c.bottom() - 24,
                                   c.width() - 30, 16),
                         note, 11, MUTED, True)

    # -- Crews ----------------------------------------------------------------
    def _crew_chips(self, p, r, workers, clickable=False):
        x, y = r.x(), r.y()
        for d in workers:
            label = d["name"] + (" ×%d" % d["copies"]
                                 if d.get("copies", 1) > 1 else "")
            w = 38 + len(label) * 7.4
            if x + w > r.right():
                x, y = r.x(), y + 36
            if y + 30 > r.bottom():
                break
            c = QRectF(x, y, w, 30)
            bad = str(d.get("state") or "").lower() in ("error", "failed")
            on = clickable and self.worker is d
            chip(p, c, QColor(18, 82, 72, 255) if on
                 else QColor(12, 38, 34, 255),
                 RED if bad else QColor(94, 234, 212, 150), 15)
            glow_dot(p, c.x() + 13, c.y() + 15, 4,
                     RED if bad else GREEN)
            text(p, QRectF(c.x() + 22, c.y(), c.width() - 26, 30),
                 label, 11.5, INK, True)
            if clickable:
                self._hits.append((c, "worker", d))
            x += w + 8
        return y + 36

    def _crews(self, p, r):
        if self.base:
            b = self.base
            word, col = _STATE_WORD.get(b.get("state"), ("", DIM))
            glow_dot(p, r.x() + 12, r.y() + 18, 8, col)
            text(p, QRectF(r.x() + 32, r.y(), 420, 36), b["name"],
                 26, INK, True)
            back = QRectF(r.right() - 132, r.y() + 2, 132, 32)
            chip(p, back, QColor(10, 30, 27, 255), EDGE, 10)
            text(p, back, "All crews", 13, TEAL, True, Qt.AlignCenter)
            self._hits.append((back, "all-crews", None))
            text(p, QRectF(r.x() + 32, r.y() + 38, r.width() - 32, 18),
                 "%s%s" % (word, " · checked " + ago(b["last_check"])
                           if b.get("last_check") else ""),
                 12.5, col, True)
            text(p, QRectF(r.x(), r.y() + 64, r.width(), 44),
                 b.get("what") or "", 14.5, INK, False,
                 Qt.AlignLeft | Qt.AlignTop, wrap=True)
            c = QRectF(r.x(), r.y() + 112, r.width(), 46)
            self._card(p, c, QColor(94, 234, 212, 150))
            text(p, QRectF(c.x() + 16, c.y(), c.width() - 32, 46),
                 b.get("doing") or "", 14.5, TEAL, True,
                 Qt.AlignLeft | Qt.AlignVCenter, wrap=True)
            counts = b.get("counts") or {}
            tiles = (("CHECKED", counts.get("judged")),
                     ("PASSED ON", counts.get("refused")),
                     ("FINISHED", counts.get("finished")))
            tw = (r.width() - 16) / 3
            for i, (name, value) in enumerate(tiles):
                c = QRectF(r.x() + i * (tw + 8), r.y() + 170, tw, 64)
                self._card(p, c)
                text(p, QRectF(c.x() + 14, c.y() + 8, tw - 28, 15),
                     name, 10.5, DIM, True)
                text(p, QRectF(c.x() + 14, c.y() + 24, tw - 28, 32),
                     format(int(value or 0), ","), 24, INK, True)
            text(p, QRectF(r.x(), r.y() + 250, r.width(), 18),
                 "ITS CREW — CLICK A WORKER", 12, TEAL, True)
            crew = [{"name": d.get("name") or "Worker",
                     "job": d.get("job") or "",
                     "state": d.get("state"), "copies": 1}
                    for d in b.get("crew") or []]
            y = self._crew_chips(
                p, QRectF(r.x(), r.y() + 274, r.width(), 82), crew,
                clickable=True)
            if self.worker:
                c = QRectF(r.x(), y + 6, r.width(),
                           max(52, r.bottom() - y - 6))
                self._card(p, c, QColor(94, 234, 212, 170))
                text(p, QRectF(c.x() + 16, c.y() + 8, c.width() - 32,
                               c.height() - 16),
                     "%s — %s" % (self.worker["name"],
                                  self.worker.get("job") or ""),
                     14, INK, False, Qt.AlignLeft | Qt.AlignTop,
                     wrap=True)
            return
        rows = (self.view.get("crews") or [])[:4]
        text(p, QRectF(r.x(), r.y(), r.width(), 24),
             "Leads and their core crews  ·  click the hive for a base",
             17, INK, True)
        if not rows:
            text(p, QRectF(r.x(), r.y() + 50, r.width(), 60),
                 "No crew job saved yet.", 15, MUTED, False,
                 Qt.AlignCenter)
            return
        col_w = (r.width() - 12) / 2
        card_h = (r.height() - 42) / 2
        for i, d in enumerate(rows):
            c = QRectF(r.x() + (i % 2) * (col_w + 12),
                       r.y() + 34 + (i // 2) * (card_h + 8),
                       col_w, card_h)
            self._card(p, c)
            glow_dot(p, c.x() + 20, c.y() + 24, 6,
                     GREEN if d["state"] in ("done", "running") else AMBER)
            text(p, QRectF(c.x() + 38, c.y() + 8, c.width() - 150, 26),
                 d["lead"] + " lead", 17, INK, True)
            text(p, QRectF(c.right() - 130, c.y() + 10, 116, 18),
                 ago(d.get("ts")), 11.5, MUTED, True, Qt.AlignRight)
            text(p, QRectF(c.x() + 16, c.y() + 40, c.width() - 32, 20),
                 d["job"], 13, TEAL, True)
            self._crew_chips(p, QRectF(c.x() + 16, c.y() + 70,
                                       c.width() - 32,
                                       c.height() - 82),
                             d.get("workers") or [])

    # -- Log --------------------------------------------------------------------
    def _log(self, p, r):
        rows = (self.view.get("logged") or [])[:8]
        text(p, QRectF(r.x(), r.y(), r.width(), 24),
             "Just logged — newest first, copies removed", 17, INK, True)
        if not rows:
            text(p, QRectF(r.x(), r.y() + 50, r.width(), 60),
                 "Nothing logged yet.", 15, MUTED, False, Qt.AlignCenter)
            return
        y = r.y() + 42
        row_h = min(58, (r.height() - 46) / len(rows))
        p.setPen(QPen(QColor(94, 234, 212, 90), 2))
        p.drawLine(int(r.x() + 104), int(y + 8),
                   int(r.x() + 104), int(y + row_h * len(rows) - 14))
        for d in rows:
            text(p, QRectF(r.x(), y, 92, 20), ago(d.get("ts")),
                 11.5, MUTED, True, Qt.AlignRight)
            glow_dot(p, r.x() + 104, y + 10, 5, TEAL)
            text(p, QRectF(r.x() + 126, y - 3, r.width() - 126,
                           row_h - 4),
                 d["text"], 13.5, INK, False,
                 Qt.AlignLeft | Qt.AlignTop, wrap=True)
            y += row_h


class LossChart(Anim):
    """Exact finished results in order; linear dollars, no motion."""
    def __init__(self):
        super().__init__(); self.trades = []
    def set_data(self, trades):
        self.trades = list(trades or []); self.update()
    def plain(self):
        return "Each bar is one finished trade in order, same dollar scale."
    def draw(self, p):
        panel(p, self.rect(), "FINISHED TRADES OVER TIME")
        w, h = self.width(), self.height()
        if not self.trades:
            text(p, QRectF(16, 50, w-32, 30), "No finished trade yet.", 14, MUTED); return
        vals=[float(t.get("pnl") or 0) for t in self.trades]
        lo,hi=min(0,min(vals)),max(0,max(vals)); span=(hi-lo) or 1
        top,bottom=38,h-28
        Y=lambda v: bottom-(v-lo)/span*(bottom-top)
        p.setPen(QPen(QColor(180,220,210,150),1)); p.drawLine(52,int(Y(0)),w-12,int(Y(0)))
        text(p,QRectF(4,Y(hi)-8,46,16),money(hi,False),10,DIM,True,Qt.AlignRight)
        text(p,QRectF(4,Y(lo)-8,46,16),money(lo,False),10,DIM,True,Qt.AlignRight)
        bw=max(3,(w-70)/len(vals)-3)
        for i,v in enumerate(vals):
            x=56+i*(w-70)/len(vals)
            chip(p,QRectF(x,min(Y(0),Y(v)),bw,max(2,abs(Y(v)-Y(0)))),GREEN if v>=0 else RED,None,2)
        text(p,QRectF(52,h-22,w-64,16),"Oldest → newest · red is a loss",10.5,MUTED,True,Qt.AlignCenter)
