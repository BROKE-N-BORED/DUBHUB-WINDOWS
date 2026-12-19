"""Glass, vision blur and the 3D hive. Visual material only.

Qt on Linux has no cheap true backdrop blur, and this runs on an 8 GB
CPU-only computer, so the blur is baked: the hive glow is painted small,
scaled up smooth once, and cached as a pixmap. Panels paint their own
glass (shadow, rim, sheen) in one pass. Nothing repaints at rest; the
hive only pulses while a task is actually running.
"""
import math

from PySide6.QtCore import QPointF, QRectF, Qt, QTimer
from PySide6.QtGui import (QBrush, QColor, QFont, QImage, QLinearGradient,
                           QPainter, QPainterPath, QPen, QPixmap,
                           QRadialGradient)
from PySide6.QtWidgets import QWidget

CREAM = QColor(240, 246, 231)
TEAL = QColor(34, 188, 172)
CREEP = QColor(88, 208, 108)
AMBER = QColor(255, 190, 84)
RED = QColor(255, 110, 96)

STYLE = """
QWidget { background:transparent; color:#eef4e7; font-size:16px; }
QMainWindow, QSplitter, QTabWidget, QTabWidget::pane, QStatusBar {
  background:transparent; border:0; }
QSplitter::handle { background:transparent; width:10px; }
QMenuBar { background:transparent; color:#d9e6d2; padding:2px 8px; }
QMenuBar::item { background:transparent; padding:4px 10px; border-radius:7px; }
QMenuBar::item:selected { background:rgba(64,224,196,42); color:#ffffff; }
QMenu, QDialog, QMessageBox, QInputDialog { background:#0c1a17; color:#eef4e7; }
QMenu { border:1px solid rgba(150,240,214,90); border-radius:10px; padding:5px; }
QMenu::item { padding:5px 16px; border-radius:6px; }
QMenu::item:selected { background:rgba(64,224,196,55); }
QTabBar { background:transparent; }
QTabBar::tab {
  background:qlineargradient(x1:0,y1:0,x2:0,y2:1,
    stop:0 rgba(190,240,224,46), stop:0.45 rgba(38,66,62,120),
    stop:1 rgba(10,24,24,150));
  color:#c4d6c2; padding:7px 12px; margin:0 4px 7px 0;
  border:1px solid rgba(170,240,220,78); border-radius:11px; }
QTabBar::tab:hover { color:#ffffff; border-color:rgba(170,240,220,150); }
QTabBar::tab:selected {
  background:qlineargradient(x1:0,y1:0,x2:0,y2:1,
    stop:0 rgba(210,255,238,105), stop:0.4 rgba(34,112,100,190),
    stop:1 rgba(10,52,50,215));
  color:#eafff4; font-weight:bold;
  border:1px solid rgba(150,255,226,190); }
QTreeWidget, QTableWidget, QPlainTextEdit, QTextBrowser, QListWidget {
  background:qlineargradient(x1:0,y1:0,x2:0,y2:1,
    stop:0 rgba(6,18,18,178), stop:1 rgba(3,10,12,196));
  alternate-background-color:rgba(120,220,196,18);
  border:1px solid rgba(150,240,218,66); border-radius:13px;
  padding:4px; selection-background-color:rgba(38,140,124,180);
  selection-color:#ffffff; }
QTreeWidget::item, QListWidget::item { padding:3px 4px; border-radius:6px; }
QTreeWidget::item:hover, QListWidget::item:hover {
  background:rgba(120,230,205,30); }
QTableWidget { gridline-color:rgba(150,230,210,34); }
QTableWidget::item { padding:3px 6px; }
QHeaderView { background:transparent; }
QHeaderView::section {
  background:qlineargradient(x1:0,y1:0,x2:0,y2:1,
    stop:0 rgba(190,245,228,58), stop:1 rgba(16,42,42,170));
  color:#d8f2e2; padding:6px 8px; border:0;
  border-bottom:1px solid rgba(150,255,226,95); font-weight:bold; }
QPushButton {
  background:qlineargradient(x1:0,y1:0,x2:0,y2:1,
    stop:0 rgba(225,255,244,88), stop:0.42 rgba(52,96,90,165),
    stop:0.55 rgba(22,58,56,190), stop:1 rgba(10,34,36,205));
  color:#eafff3; border:1px solid rgba(170,250,228,125);
  border-top:1px solid rgba(235,255,248,190);
  border-bottom:1px solid rgba(4,16,16,230);
  padding:6px 13px; border-radius:10px; }
QPushButton:hover {
  background:qlineargradient(x1:0,y1:0,x2:0,y2:1,
    stop:0 rgba(235,255,248,130), stop:0.42 rgba(42,130,116,185),
    stop:1 rgba(12,62,60,215));
  border-color:rgba(170,255,232,200); }
QPushButton:pressed {
  background:qlineargradient(x1:0,y1:0,x2:0,y2:1,
    stop:0 rgba(6,26,28,220), stop:0.6 rgba(16,58,58,205),
    stop:1 rgba(70,150,136,150));
  padding-top:7px; padding-bottom:5px; }
QPushButton:disabled { color:rgba(220,235,220,120);
  border-color:rgba(170,240,220,45); }
QPushButton#send {
  background:qlineargradient(x1:0,y1:0,x2:0,y2:1,
    stop:0 #ffe3a3, stop:0.38 #ffbe54, stop:0.58 #e88f22, stop:1 #9a5510);
  color:#2a1602; font-weight:bold; font-size:14px; padding:9px 22px;
  border:1px solid rgba(255,225,165,230);
  border-bottom:1px solid rgba(70,36,2,255); border-radius:11px; }
QPushButton#send:hover {
  background:qlineargradient(x1:0,y1:0,x2:0,y2:1,
    stop:0 #fff0c2, stop:0.4 #ffcb70, stop:1 #b06a16); }
QPushButton#send:pressed {
  background:qlineargradient(x1:0,y1:0,x2:0,y2:1,
    stop:0 #9a5510, stop:0.6 #d9831c, stop:1 #ffbe54);
  padding-top:10px; padding-bottom:8px; }
QLineEdit, QComboBox, QSpinBox, QDoubleSpinBox {
  background:rgba(4,14,15,190); color:#eef4e7;
  border:1px solid rgba(150,240,218,80); border-radius:9px; padding:5px 8px; }
QLineEdit:focus, QComboBox:focus, QPlainTextEdit:focus,
QTreeWidget:focus, QTableWidget:focus, QListWidget:focus {
  border:1px solid rgba(120,255,224,200); }
QPushButton:focus { border:1px solid rgba(255,207,125,225); }
QTabBar::tab:focus { border:1px solid rgba(255,207,125,200); }
QTableWidget::item:selected, QTreeWidget::item:selected,
QListWidget::item:selected { background:rgba(38,140,124,185); color:#ffffff; }
QComboBox::drop-down { border:0; width:22px; }
QComboBox QAbstractItemView { background:#0c1a17; color:#eef4e7;
  selection-background-color:#175e54; }
QLabel#title { font-size:24px; font-weight:bold; color:#f2f7e9; }
QLabel#wordmark { font-size:21px; font-weight:bold; color:#f5f9ec; }
QLabel#hint { color:#b9cbb6; }
QLabel#activity { color:#a9e8cf; padding-right:10px; }
QScrollBar:vertical { background:rgba(10,30,28,200); width:14px; margin:2px; border:1px solid rgba(120,220,190,70); border-radius:7px; }
QScrollBar:horizontal { background:rgba(6,18,18,90); height:9px; margin:2px; }
QScrollBar::handle { background:rgba(120,230,205,190); border-radius:6px;
  min-height:28px; min-width:28px; }
QScrollBar::handle:hover { background:rgba(130,240,212,170); }
QScrollBar::add-line, QScrollBar::sub-line { height:0; width:0; }
QScrollBar::add-page, QScrollBar::sub-page { background:transparent; }
QToolTip { background:#0c1a17; color:#eef4e7;
  border:1px solid rgba(150,240,214,110); }
QFrame#card {
  background:qlineargradient(x1:0,y1:0,x2:0,y2:1,
    stop:0 rgba(18,44,40,242), stop:0.5 rgba(9,28,26,242),
    stop:1 rgba(6,19,17,246));
  border:1px solid rgba(150,240,218,82); border-radius:14px; }
QFrame#next {
  background:qlineargradient(x1:0,y1:0,x2:0,y2:1,
    stop:0 rgba(34,36,22,244), stop:0.5 rgba(14,28,24,244),
    stop:1 rgba(7,20,18,248));
  border:1px solid rgba(255,207,125,165); border-radius:14px; }
QLabel#cardTitle { font-size:20px; font-weight:bold; color:#f2f7e9; }
QLabel#guide { color:#d8e8d2; }
QLabel#evidence { color:#a9e8cf; }
QLabel#plainBig { font-size:30px; font-weight:bold; color:#f5f9ec; }
QLabel#plainNumber { font-size:24px; font-weight:bold; color:#f5f9ec; }
QLabel#plainLabel { font-size:15px; font-weight:bold; color:#a9e8cf; }
QLabel#plainText { font-size:19px; color:#e6f0df; }
QLabel#accountMoney { font-size:27px; font-weight:bold; color:#f5f9ec; }
QScrollArea { background:transparent; border:0; }
QScrollArea > QWidget > QWidget { background:transparent; }
QProgressBar { background:rgba(4,14,15,190); color:#eef4e7;
  border:1px solid rgba(150,240,218,90); border-radius:9px;
  text-align:center; min-height:20px; }
QProgressBar::chunk {
  background:qlineargradient(x1:0,y1:0,x2:1,y2:0,
    stop:0 #1b7a6a, stop:0.7 #63dcc2, stop:1 #ffcf7d);
  border-radius:8px; }
QCheckBox { spacing:8px; }
QCheckBox::indicator { width:17px; height:17px; border-radius:5px;
  background:rgba(4,14,15,210);
  border:1px solid rgba(170,250,228,170); }
QCheckBox::indicator:checked { background:#2fae93;
  border:1px solid #a9f2dc; }
QPushButton#send:disabled {
  background:rgba(20,42,42,170); color:rgba(220,235,220,120);
  border:1px solid rgba(170,240,220,45); }
QPushButton#modeSwitch {
  font-size:14px; font-weight:bold; color:#eafff3;
  padding:6px 16px; border-radius:13px;
  border:1px solid rgba(170,250,228,170); }
QPushButton#modeSwitch:checked {
  background:qlineargradient(x1:0,y1:0,x2:0,y2:1,
    stop:0 rgba(255,120,100,235), stop:0.5 rgba(196,30,30,240),
    stop:1 rgba(120,8,8,245));
  color:#ffffff; border:2px solid rgba(255,150,130,255); }

/* DUBHUB home: four screens, one stop, trade cards. */
QPushButton#nav { padding:7px 20px; border-radius:12px; font-size:14px; }
QPushButton#nav:checked {
  background:qlineargradient(x1:0,y1:0,x2:0,y2:1,
    stop:0 rgba(210,255,238,130), stop:0.4 rgba(34,130,116,205),
    stop:1 rgba(10,62,60,225));
  color:#ffffff; font-weight:bold;
  border:1px solid rgba(150,255,226,215); }
QPushButton#stopButton {
  background:qlineargradient(x1:0,y1:0,x2:0,y2:1,
    stop:0 rgba(150,52,42,190), stop:1 rgba(80,20,16,215));
  color:#ffe3dc; font-weight:bold;
  border:1px solid rgba(255,150,130,190); border-radius:12px;
  padding:7px 16px; }
QPushButton#stopButton:hover { border-color:rgba(255,190,175,240); }
QLabel#realBanner { font-size:17px; font-weight:bold; color:#ffffff;
  background:qlineargradient(x1:0,y1:0,x2:0,y2:1,
    stop:0 rgba(196,30,30,235), stop:1 rgba(120,8,8,245));
  border:2px solid rgba(255,120,110,255); border-radius:10px;
  padding:8px 14px; }
QPushButton#needsButton {
  background:qlineargradient(x1:0,y1:0,x2:0,y2:1,
    stop:0 #ffe3a3, stop:1 #b06a16);
  color:#2a1602; font-weight:bold; border-radius:11px; padding:7px 16px; }
QLabel#statusLine { font-size:19px; font-weight:bold; }
QLabel#mathLine { font-size:13px; color:#cfe3cf; }
QLabel#filterBanner { font-size:16px; font-weight:bold; color:#eafff4;
  background:rgba(6,19,17,238); border:1px solid rgba(120,220,190,110);
  border-radius:12px; padding:6px 14px; }
QSlider::groove:horizontal { height:10px; border-radius:5px;
  background:rgba(120,200,180,60); }
QSlider::handle:horizontal { width:26px; margin:-8px 0; border-radius:13px;
  background:#5eead4; border:2px solid #d9fff4; }
QCheckBox { font-size:15px; font-weight:bold; }
QLabel#laneLine { font-size:14px; font-weight:bold; }
QLabel#watchingText { font-size:13px; color:#d8f2e2; }
QLabel#activityText { font-size:12.5px; color:#b9cbb6; }
QLabel#chatResult { font-size:14px; color:#e6f0df; }
QLabel#tradeName { font-size:15px; font-weight:bold; color:#f2f7e9; }
QLabel#tradeAmount { font-size:16px; font-weight:bold; color:#ffcf7d; }
QLabel#laneTag { font-size:10px; font-weight:bold; color:#0b201d;
  background:rgba(120,235,205,200); border-radius:7px; padding:2px 7px; }
QFrame#tradeCard {
  background:qlineargradient(x1:0,y1:0,x2:0,y2:1,
    stop:0 rgba(14,36,32,240), stop:1 rgba(6,19,17,244));
  border:1px solid rgba(150,240,218,60); border-radius:12px; }
"""

# Real-money mode: the same glass, shifted red end to end. Appended
# after STYLE so every rule here wins over its paper twin -- the
# whole app changes color when the top switch flips to Real, so the
# mode is unmistakable at a glance, before a single word is read.
REAL_STYLE = """
QMenu, QDialog, QMessageBox, QInputDialog { background:#3d0605; }
QMenu::item:selected { background:rgba(255,90,70,60); }
QTabBar::tab:selected {
  background:qlineargradient(x1:0,y1:0,x2:0,y2:1,
    stop:0 rgba(255,190,170,105), stop:0.4 rgba(150,34,26,190),
    stop:1 rgba(66,8,6,215));
  border:1px solid rgba(255,150,130,200); }
QTreeWidget, QTableWidget, QPlainTextEdit, QTextBrowser, QListWidget {
  alternate-background-color:rgba(255,120,95,18);
  border:1px solid rgba(255,150,130,80);
  selection-background-color:rgba(170,34,26,185); }
QHeaderView::section {
  background:qlineargradient(x1:0,y1:0,x2:0,y2:1,
    stop:0 rgba(255,190,170,58), stop:1 rgba(74,14,10,170));
  border-bottom:1px solid rgba(255,150,130,110); }
QPushButton {
  background:qlineargradient(x1:0,y1:0,x2:0,y2:1,
    stop:0 rgba(255,225,215,80), stop:0.42 rgba(110,40,34,165),
    stop:0.55 rgba(66,18,16,190), stop:1 rgba(40,8,8,205));
  border:1px solid rgba(255,170,150,140);
  border-top:1px solid rgba(255,240,230,190); }
QPushButton:hover { border-color:rgba(255,190,170,210); }
QPushButton#nav:checked {
  background:qlineargradient(x1:0,y1:0,x2:0,y2:1,
    stop:0 rgba(255,200,185,130), stop:0.4 rgba(170,40,30,205),
    stop:1 rgba(80,10,8,225));
  border:1px solid rgba(255,160,140,220); }
QLineEdit:focus, QComboBox:focus, QPlainTextEdit:focus,
QTreeWidget:focus, QTableWidget:focus, QListWidget:focus {
  border:1px solid rgba(255,150,130,210); }
QTableWidget::item:selected, QTreeWidget::item:selected,
QListWidget::item:selected { background:rgba(170,34,26,185); }
QFrame#card {
  background:qlineargradient(x1:0,y1:0,x2:0,y2:1,
    stop:0 rgba(58,18,14,242), stop:0.5 rgba(34,9,8,242),
    stop:1 rgba(22,5,5,246));
  border:1px solid rgba(255,150,130,95); }
QFrame#tradeCard {
  background:qlineargradient(x1:0,y1:0,x2:0,y2:1,
    stop:0 rgba(52,16,13,240), stop:1 rgba(22,5,5,244));
  border:1px solid rgba(255,150,130,70); }
QLabel#activity { color:#ffb59d; }
QLabel#plainLabel { color:#ffb59d; }
QLabel#evidence { color:#ffb59d; }
QProgressBar::chunk {
  background:qlineargradient(x1:0,y1:0,x2:1,y2:0,
    stop:0 #8f1d14, stop:0.7 #ff6a55, stop:1 #ffcf7d); }
QCheckBox::indicator:checked { background:#c22e22;
  border:1px solid #ffc4b5; }
QScrollBar::handle { background:rgba(255,130,110,190); }
QScrollBar::handle:hover { background:rgba(255,150,130,170); }
"""


def stylesheet(real=False):
    """The app's full stylesheet for the mode: paper (the normal
    glass) or real (the same glass shifted red, end to end)."""
    return STYLE + REAL_STYLE if real else STYLE


_backdrop_cache = {}


def _glow(p, cx, cy, radius, color, alpha):
    g = QRadialGradient(cx, cy, radius)
    c = QColor(color); c.setAlpha(alpha); g.setColorAt(0, c)
    c = QColor(color); c.setAlpha(alpha // 3); g.setColorAt(0.55, c)
    c = QColor(color); c.setAlpha(0); g.setColorAt(1, c)
    p.setPen(Qt.NoPen); p.setBrush(g)
    p.drawEllipse(QRectF(cx - radius, cy - radius, radius * 2, radius * 2))


def backdrop(width, height, real=False):
    """The vision-blur background, baked once per size and cached.

    Painted at a seventh of the size and scaled up smooth, which is a
    real blur of a real painted hive glow, at no per-frame cost.
    In real-money mode the same painting is lit red instead of teal:
    the whole room changes color with the mode.
    """
    width, height = max(width, 64), max(height, 64)
    key = (width, height, bool(real))
    if key in _backdrop_cache:
        return _backdrop_cache[key]
    w, h = max(150, width // 7), max(84, height // 7)
    img = QImage(w, h, QImage.Format_RGB32)
    p = QPainter(img)
    p.setRenderHint(QPainter.Antialiasing)
    if real:
        base_cols = (QColor(30, 9, 8), QColor(20, 5, 7),
                     QColor(26, 8, 5))
        glow_cols = (QColor(255, 176, 66), QColor(226, 54, 38),
                     QColor(196, 44, 30), QColor(214, 74, 40),
                     QColor(240, 150, 52), QColor(255, 110, 80))
        tendril_cols = (QColor(255, 120, 95), QColor(226, 70, 50),
                        QColor(255, 140, 105), QColor(255, 190, 84),
                        QColor(255, 100, 80))
        spore_teal = QColor(255, 110, 90)
        spore_creep = QColor(255, 170, 80)
        spore_amber = AMBER
    else:
        base_cols = (QColor(7, 22, 22), QColor(5, 15, 17),
                     QColor(9, 18, 12))
        glow_cols = (QColor(255, 176, 66), QColor(18, 190, 160),
                     QColor(62, 190, 92), QColor(16, 150, 170),
                     QColor(240, 150, 52), QColor(40, 220, 190))
        tendril_cols = (QColor(70, 230, 150), QColor(30, 200, 180),
                        QColor(40, 210, 190), QColor(255, 190, 84),
                        QColor(90, 230, 140))
        spore_teal, spore_creep, spore_amber = TEAL, CREEP, AMBER
    base = QLinearGradient(0, 0, w, h)
    base.setColorAt(0, base_cols[0])
    base.setColorAt(0.45, base_cols[1])
    base.setColorAt(1, base_cols[2])
    p.fillRect(0, 0, w, h, QBrush(base))
    # Depth of field: big soft hive light behind everything.
    _glow(p, w * 0.13, h * 0.18, w * 0.30, glow_cols[0], 215)
    _glow(p, w * 0.10, h * 0.92, w * 0.38, glow_cols[1], 230)
    _glow(p, w * 0.55, h * 1.02, w * 0.42, glow_cols[2], 190)
    _glow(p, w * 0.96, h * 0.10, w * 0.34, glow_cols[3], 205)
    _glow(p, w * 0.82, h * 0.72, w * 0.22, glow_cols[4], 130)
    _glow(p, w * 0.38, h * 0.42, w * 0.20, glow_cols[5], 110)
    # Creep tendrils crawling out of the dark, out of focus.
    for i, (y0, bend, col, thick) in enumerate((
            (0.98, 0.55, tendril_cols[0], 5),
            (1.05, 0.72, tendril_cols[1], 7),
            (0.02, 0.30, tendril_cols[2], 4),
            (1.0, 0.38, tendril_cols[3], 3),
            (0.08, 0.62, tendril_cols[4], 3))):
        path = QPainterPath(QPointF(-10, h * y0))
        path.cubicTo(QPointF(w * 0.3, h * bend),
                     QPointF(w * 0.65, h * (y0 + bend) / 2),
                     QPointF(w + 10, h * (1 - bend * 0.7)))
        c = QColor(col); c.setAlpha(150)
        p.setPen(QPen(c, thick, Qt.SolidLine, Qt.RoundCap))
        p.setBrush(Qt.NoBrush); p.drawPath(path)
    # Bokeh spores, near and far.
    spores = ((0.06, 0.55, 9, spore_teal), (0.2, 0.08, 6, spore_amber),
              (0.3, 0.88, 12, spore_creep), (0.47, 0.16, 5, spore_teal),
              (0.62, 0.9, 8, spore_amber), (0.74, 0.3, 13, spore_teal),
              (0.88, 0.58, 6, spore_creep), (0.95, 0.9, 10, spore_teal),
              (0.52, 0.62, 5, spore_amber), (0.16, 0.76, 5, spore_amber),
              (0.68, 0.08, 7, spore_creep), (0.36, 0.34, 4, spore_amber))
    for x, y, r, col in spores:
        _glow(p, w * x, h * y, r * 2.2, col, 235)
        c = QColor(col); c.setAlpha(200)
        p.setPen(Qt.NoPen); p.setBrush(c)
        p.drawEllipse(QRectF(w * x - r / 2, h * y - r / 2, r, r))
    p.end()
    big = img.scaled(width, height, Qt.IgnoreAspectRatio,
                     Qt.SmoothTransformation)
    p = QPainter(big)
    # A breath of dark in the middle so text on glass stays readable,
    # and a vignette so the edges fall away.
    shade = QRadialGradient(width / 2, height / 2, max(width, height) * 0.72)
    shade.setColorAt(0, QColor(2, 8, 9, 128))
    shade.setColorAt(0.7, QColor(2, 8, 9, 96))
    shade.setColorAt(1, QColor(0, 4, 5, 150))
    p.fillRect(0, 0, width, height, QBrush(shade))
    p.end()
    pix = QPixmap.fromImage(big)
    _backdrop_cache.clear()
    _backdrop_cache[key] = pix
    return pix


class GlassPanel(QWidget):
    """A frosted glass slab: shadow, body, rim light, sheen."""

    def __init__(self, parent=None, warm=False):
        super().__init__(parent)
        self.warm = warm
        self.setAttribute(Qt.WA_TranslucentBackground)

    def paintEvent(self, _event):
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        r = QRectF(self.rect()).adjusted(5, 3, -5, -8)
        radius = 18
        # Soft drop shadow, painted, not an effect that re-renders.
        for i in range(6, 0, -1):
            p.setPen(Qt.NoPen)
            p.setBrush(QColor(0, 4, 5, 16 + (6 - i) * 7))
            p.drawRoundedRect(r.adjusted(-i * 0.7, i * 1.1, i * 0.7, i * 1.4),
                              radius + i, radius + i)
        body = QLinearGradient(r.topLeft(), r.bottomLeft())
        if self.warm:
            body.setColorAt(0, QColor(46, 52, 42, 186))
            body.setColorAt(0.5, QColor(16, 30, 28, 202))
            body.setColorAt(1, QColor(7, 18, 18, 216))
        else:
            body.setColorAt(0, QColor(34, 58, 58, 182))
            body.setColorAt(0.5, QColor(13, 30, 32, 200))
            body.setColorAt(1, QColor(6, 17, 20, 214))
        path = QPainterPath()
        path.addRoundedRect(r, radius, radius)
        p.fillPath(path, QBrush(body))
        p.save()
        p.setClipPath(path)
        # Light falling through the top of the glass.
        sheen = QLinearGradient(r.topLeft(), QPointF(r.left(), r.top() + r.height() * 0.42))
        sheen.setColorAt(0, QColor(230, 255, 246, 52))
        sheen.setColorAt(1, QColor(230, 255, 246, 0))
        p.fillRect(r, QBrush(sheen))
        # Diagonal specular streak, the bit that says glass.
        streak = QPainterPath()
        x, y, w, h = r.left(), r.top(), r.width(), r.height()
        streak.moveTo(x + w * 0.06, y + h)
        streak.lineTo(x + w * 0.42, y)
        streak.lineTo(x + w * 0.60, y)
        streak.lineTo(x + w * 0.24, y + h)
        streak.closeSubpath()
        grad = QLinearGradient(QPointF(x, y), QPointF(x + w * 0.65, y))
        grad.setColorAt(0, QColor(220, 255, 242, 0))
        grad.setColorAt(0.55, QColor(220, 255, 242, 20))
        grad.setColorAt(1, QColor(220, 255, 242, 0))
        p.fillPath(streak, QBrush(grad))
        # Creep glow licking the bottom edge.
        foot = QLinearGradient(QPointF(x, r.bottom() - 46), QPointF(x, r.bottom()))
        foot.setColorAt(0, QColor(50, 220, 170, 0))
        foot.setColorAt(1, QColor(50, 220, 170, 34))
        p.fillRect(r, QBrush(foot))
        p.restore()
        # Rim: bright where the light hits, dark underneath.
        rim = QLinearGradient(r.topLeft(), r.bottomLeft())
        rim.setColorAt(0, QColor(225, 255, 244, 215))
        rim.setColorAt(0.35, QColor(150, 240, 218, 105))
        rim.setColorAt(1, QColor(70, 160, 150, 60))
        p.setPen(QPen(QBrush(rim), 1.4))
        p.setBrush(Qt.NoBrush)
        p.drawRoundedRect(r, radius, radius)
        p.setPen(QPen(QColor(255, 255, 255, 30), 1))
        p.drawRoundedRect(r.adjusted(2, 2, -2, -2), radius - 2, radius - 2)
        p.end()


def _sphere(p, cx, cy, r, color, dark=None, glow=0):
    """One shaded 3D orb: ground shadow, body, rim, specular dot."""
    dark = dark or QColor(5, 22, 22)
    if glow:
        _glow(p, cx, cy, r * 2.6, color, glow)
    p.setPen(Qt.NoPen)
    p.setBrush(QColor(0, 5, 6, 130))
    p.drawEllipse(QRectF(cx - r * 0.92, cy + r * 0.72, r * 1.84, r * 0.42))
    g = QRadialGradient(cx - r * 0.38, cy - r * 0.42, r * 1.75)
    lite = QColor(color).lighter(190)
    g.setColorAt(0, QColor(245, 255, 248))
    g.setColorAt(0.18, lite)
    g.setColorAt(0.52, QColor(color))
    g.setColorAt(0.85, QColor(color).darker(260))
    g.setColorAt(1, dark)
    p.setBrush(g)
    p.drawEllipse(QRectF(cx - r, cy - r, r * 2, r * 2))
    # Bounce light off the creep below.
    p.setPen(QPen(QColor(120, 255, 205, 130), max(1.0, r * 0.09)))
    p.setBrush(Qt.NoBrush)
    p.drawArc(QRectF(cx - r + 1, cy - r + 1, r * 2 - 2, r * 2 - 2),
              205 * 16, 110 * 16)
    p.setPen(Qt.NoPen)
    p.setBrush(QColor(255, 255, 255, 215))
    p.drawEllipse(QRectF(cx - r * 0.52, cy - r * 0.62, r * 0.30, r * 0.18))


class HiveView(QWidget):
    """The hive in 3D, driven by the real bases, drones and status.

    Core in the middle, production spots on a creep disc around it,
    drone orbs at each base, light for status. No data is invented:
    set_data() gets the rows straight from the database.
    """

    def __init__(self, parent=None, compact=False):
        super().__init__(parent)
        self.compact = compact
        self.bases = []
        self.phase = 0.0
        self.setMinimumHeight(104 if compact else 196)
        self._timer = QTimer(self)
        self._timer.setInterval(90)
        self._timer.timeout.connect(self._pulse)

    def set_data(self, bases):
        self.bases = list(bases)
        running = any(b.get("running") for b in self.bases)
        if running and not self._timer.isActive():
            self._timer.start()
        elif not running:
            self._timer.stop()          # at rest, nothing repaints
        self.update()

    def _pulse(self):
        self.phase += 0.35
        self.update()

    def paintEvent(self, _event):
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        w, h = self.width(), self.height()
        cx, cy = w / 2, h * (0.56 if self.compact else 0.46)
        rx = min(w * (0.40 if self.compact else 0.405), h * 2.35)
        ry = h * (0.31 if self.compact else 0.25)
        self._ground(p, cx, cy, rx * 1.22, ry * 1.30)
        spots = []
        n = max(len(self.bases), 1)
        for i, base in enumerate(self.bases):
            a = -math.pi / 2 + i * 2 * math.pi / n + 0.32
            x, y = cx + math.cos(a) * rx, cy + math.sin(a) * ry
            depth = (math.sin(a) + 1) / 2          # 0 back, 1 front
            spots.append((y, x, depth, base))
        for _y, x, depth, base in spots:
            self._tendril(p, cx, cy + 6, x, _y + 4, base, depth)
        for y, x, depth, base in sorted(spots):
            if y < cy:
                self._base_node(p, x, y, depth, base)
        self._core(p, cx, cy, min(h * 0.30, 62) if self.compact else min(h * 0.27, 68))
        for y, x, depth, base in sorted(spots):
            if y >= cy:
                self._base_node(p, x, y, depth, base)
        if not self.compact and len(self.bases) <= 6:
            p.setFont(self._font(10, True, 2))
            self._text(p, QRectF(cx - 80, cy + min(h * 0.27, 68) + 10, 160, 16),
                       "MAIN BASE", QColor(255, 222, 168))
        p.end()

    def _font(self, size, bold=False, spacing=0):
        f = QFont()
        f.setPointSize(size)
        f.setBold(bold)
        if spacing:
            f.setLetterSpacing(QFont.AbsoluteSpacing, spacing)
        return f

    def _text(self, p, rect, text, color):
        p.setPen(QColor(0, 6, 7, 220))
        p.drawText(rect.translated(0, 1), Qt.AlignCenter, text)
        p.setPen(color)
        p.drawText(rect, Qt.AlignCenter, text)

    def _ground(self, p, cx, cy, rx, ry):
        # The creep disc: a lit, wet-looking ellipse with depth rings.
        p.save()
        p.translate(cx, cy + 8)
        p.scale(1, ry / rx if rx else 1)
        g = QRadialGradient(0, 0, rx)
        g.setColorAt(0, QColor(38, 120, 88, 150))
        g.setColorAt(0.45, QColor(16, 74, 66, 128))
        g.setColorAt(0.8, QColor(8, 40, 42, 80))
        g.setColorAt(1, QColor(6, 26, 30, 0))
        p.setPen(Qt.NoPen); p.setBrush(g)
        p.drawEllipse(QRectF(-rx, -rx, rx * 2, rx * 2))
        for i, frac in enumerate((0.98, 0.78, 0.57, 0.36)):
            p.setPen(QPen(QColor(110, 240, 196, 66 - i * 10), 1.4))
            p.setBrush(Qt.NoBrush)
            p.drawEllipse(QRectF(-rx * frac, -rx * frac,
                                 rx * 2 * frac, rx * 2 * frac))
        p.restore()

    def _tendril(self, p, x0, y0, x1, y1, base, depth):
        live = bool(base.get("running"))
        color = AMBER if live else TEAL
        mx, my = (x0 + x1) / 2, (y0 + y1) / 2
        sway = (y1 - y0) * 0.22
        path = QPainterPath(QPointF(x0, y0))
        path.cubicTo(QPointF(mx - sway, my + 10),
                     QPointF(mx + sway, my - 6), QPointF(x1, y1))
        for thick, alpha in ((7, 26), (3.4, 62), (1.4, 190 if live else 140)):
            c = QColor(color); c.setAlpha(alpha)
            p.setPen(QPen(c, thick * (0.7 + depth * 0.5),
                          Qt.SolidLine, Qt.RoundCap))
            p.setBrush(Qt.NoBrush); p.drawPath(path)
        if live:   # light running out along the creep to the working base
            t = (self.phase * 0.14) % 1.0
            pt = path.pointAtPercent(t)
            _glow(p, pt.x(), pt.y(), 17, AMBER, 235)
            p.setPen(Qt.NoPen); p.setBrush(QColor(255, 238, 196))
            p.drawEllipse(QRectF(pt.x() - 3, pt.y() - 3, 6, 6))

    def _core(self, p, cx, cy, r):
        _glow(p, cx, cy, r * 3.1, QColor(255, 170, 60), 165)
        _glow(p, cx, cy + r * 0.5, r * 2.2, TEAL, 90)
        # Carapace spires curving up around the egg.
        for side, lean, tall in ((-1, 1.15, 1.55), (1, 1.15, 1.55),
                                 (-1, 0.72, 1.95), (1, 0.72, 1.95),
                                 (0, 0.0, 2.15)):
            base_x = cx + side * r * lean * 0.72
            tip_x = cx + side * r * lean * 0.30
            tip_y = cy - r * tall * 0.62
            path = QPainterPath(QPointF(base_x - r * 0.20, cy + r * 0.78))
            path.cubicTo(QPointF(base_x - r * 0.30, cy - r * 0.2),
                         QPointF(tip_x - r * 0.10, tip_y + r * 0.4),
                         QPointF(tip_x, tip_y))
            path.cubicTo(QPointF(tip_x + r * 0.22, tip_y + r * 0.55),
                         QPointF(base_x + r * 0.28, cy),
                         QPointF(base_x + r * 0.20, cy + r * 0.78))
            path.closeSubpath()
            g = QLinearGradient(QPointF(base_x - r * 0.3, cy),
                                QPointF(base_x + r * 0.3, cy))
            g.setColorAt(0, QColor(16, 58, 58))
            g.setColorAt(0.45, QColor(38, 116, 104))
            g.setColorAt(1, QColor(5, 22, 24))
            p.setPen(QPen(QColor(140, 245, 216, 110), 1))
            p.setBrush(g); p.drawPath(path)
        # The amber egg itself, with a living core inside the glass.
        _sphere(p, cx, cy, r * 0.72, QColor(240, 150, 44),
                dark=QColor(46, 20, 4), glow=120)
        inner = QRadialGradient(cx, cy + r * 0.08, r * 0.46)
        inner.setColorAt(0, QColor(255, 246, 205, 235))
        inner.setColorAt(0.55, QColor(255, 196, 84, 150))
        inner.setColorAt(1, QColor(255, 170, 60, 0))
        p.setPen(Qt.NoPen); p.setBrush(inner)
        p.drawEllipse(QRectF(cx - r * 0.46, cy - r * 0.38, r * 0.92, r * 0.92))
        # Orbit rings, tilted, so it reads as a thing in space.
        for tilt, alpha, thick in ((0.30, 170, 1.8), (0.42, 80, 1.1)):
            p.save(); p.translate(cx, cy + r * 0.10); p.rotate(-9)
            p.scale(1, tilt)
            p.setPen(QPen(QColor(170, 255, 230, alpha), thick))
            p.setBrush(Qt.NoBrush)
            rr = r * 1.28
            p.drawEllipse(QRectF(-rr, -rr, rr * 2, rr * 2))
            p.restore()
        # Glass dome sheen over the whole core.
        dome = QRectF(cx - r * 0.86, cy - r * 0.92, r * 1.72, r * 1.72)
        p.setPen(QPen(QColor(220, 255, 244, 95), 1.2))
        p.setBrush(Qt.NoBrush)
        p.drawArc(dome, 25 * 16, 140 * 16)
        p.setPen(Qt.NoPen)
        p.setBrush(QColor(255, 255, 255, 60))
        p.save(); p.translate(cx - r * 0.40, cy - r * 0.58); p.rotate(-32)
        p.drawEllipse(QRectF(-r * 0.34, -r * 0.09, r * 0.68, r * 0.18))
        p.restore()

    def _base_node(self, p, x, y, depth, base):
        running, failed = base.get("running", 0), base.get("failed", 0)
        done, drones = base.get("done", 0), base.get("drones", 0)
        if running:
            color = AMBER
        elif failed:
            color = RED
        elif done:
            color = CREEP
        else:
            color = TEAL
        r = (13 if self.compact else 17) * (0.78 + depth * 0.42)
        r += min(drones, 6) * 0.9
        if running:
            ring = r * (1.55 + 0.18 * math.sin(self.phase))
            p.setPen(QPen(QColor(255, 200, 100, 150), 1.6))
            p.setBrush(Qt.NoBrush)
            p.drawEllipse(QRectF(x - ring, y - ring * 0.42 + r * 0.55,
                                 ring * 2, ring * 0.84))
        # A little production mound under the orb.
        mound = QPainterPath(QPointF(x - r * 1.35, y + r * 0.95))
        mound.cubicTo(QPointF(x - r * 0.9, y + r * 0.15),
                      QPointF(x + r * 0.9, y + r * 0.15),
                      QPointF(x + r * 1.35, y + r * 0.95))
        mound.closeSubpath()
        g = QLinearGradient(QPointF(x, y), QPointF(x, y + r))
        g.setColorAt(0, QColor(30, 92, 84, 235))
        g.setColorAt(1, QColor(6, 28, 30, 235))
        p.setPen(QPen(QColor(140, 245, 216, 80), 1))
        p.setBrush(g); p.drawPath(mound)
        _sphere(p, x, y, r, color, glow=150 if (running or done) else 70)
        # Drone orbs, one per real drone, hovering at their base.
        for i in range(min(drones, 8)):
            a = math.pi * (0.95 + i * 0.30)
            dx = x + math.cos(a) * r * 1.55
            dy = y + math.sin(a) * r * 0.72 - r * 0.55
            _sphere(p, dx, dy, max(3.2, r * 0.20),
                    AMBER if running else QColor(150, 235, 214))
        if not self.compact:
            name = str(base.get("name", ""))
            many = len(getattr(self, "bases", [])) > 6
            if many and len(name) > 24:
                name = name[:23] + "…"
            label_y = y - r - 24 if depth < 0.5 else y + r + 8
            p.setFont(self._font(9 if many else 10, True))
            self._text(p, QRectF(x - 85, label_y, 170, 15), name, CREAM)
            bits = ["%d drone%s" % (drones, "" if drones == 1 else "s")]
            if running:
                bits.append("%d running" % running)
            if done:
                bits.append("%d done" % done)
            if failed:
                bits.append("%d failed" % failed)
            if not many:
                p.setFont(self._font(8))
                self._text(p, QRectF(x - 70, label_y + 14, 140, 13),
                           "  ·  ".join(bits), QColor(168, 200, 182))
