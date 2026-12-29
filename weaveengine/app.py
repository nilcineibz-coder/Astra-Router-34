"""WeaveEngine desktop application (design section 23).

Import a DSN, watch it being routed, export the SES. The window never routes
itself: a ``session.Job`` does that in another process and this module draws
what it reports.
"""
import io
import copy
import math
import os
import queue
import sys
import threading
import time
from dataclasses import asdict

from PySide6.QtCore import QEvent, QPoint, QPointF, QRectF, Qt, QTimer, Signal
from shapely.geometry import Point
from PySide6.QtGui import QAction, QBrush, QColor, QKeySequence, QPainter, QPainterPath, QPen, QPolygonF
from PySide6.QtWidgets import (QApplication, QCheckBox, QComboBox, QDialog, QDialogButtonBox, QDockWidget, QDoubleSpinBox,
                               QFileDialog, QFormLayout, QFrame, QGraphicsScene, QGraphicsView, QGridLayout,
                               QGroupBox, QHBoxLayout, QHeaderView, QLabel, QLineEdit, QListWidget, QListWidgetItem,
                               QMainWindow, QMessageBox, QPlainTextEdit, QProgressBar,
                               QPushButton, QScrollArea, QSpinBox, QTableWidget, QTableWidgetItem,
                               QTabWidget, QVBoxLayout, QWidget)

from weaveengine import HOME, __version__, accel, features, safe_output
from weaveengine.config_text import CONFIG_TEXT, INTERACTIONS, NATIVE_INTEGRATIONS_NOTE, REPULSION_RANGES
from weaveengine.cli import narrowed_note, plane_left_note, unreachable_note
from weaveengine.io.check import measure
from weaveengine.io.dsn import read_dsn
from weaveengine.io.ses import write_ses
from weaveengine.progress import Estimator, Timings, clock, phrase
from weaveengine.session import Job
from weaveengine.manual_host30 import ManualHost
from weaveengine.plan.context import DRAWN, thin
from weaveengine.settings import (AUTOMATIC, CHOICES, DESCRIPTIONS, FANOUT_REACH_RANGE, LAYER_COST_RANGE, LIMITE_LOCAL_RANGE, LIMITE_MEDIO_RANGE, MAX_VIAS_RANGE, PRESETS, RULES,
                                  VIA_COST_FACTOR_RANGE, Settings, default_path, detected_rules, project_path, undetected)
from weaveengine.viz.svg import export_result

LAYER_COLORS = ["#e0483c", "#3c7be0", "#35b56a", "#c9a227", "#b06cff", "#22cfcf"]
BACKGROUND = "#121212"
BOARD = "#1b2a1f"


def _reading_size(minimum):
    """Qt re-polishes the tab bar when it is reparented. Give it a point
    size in its own style, preserving larger platform fonts and DPI scaling."""
    font = QApplication.font()
    if font.pointSizeF() > 0:
        return f"{max(minimum, font.pointSizeF()):g}pt"
    dpi = QApplication.primaryScreen().logicalDotsPerInchY()
    return f"{max(font.pixelSize(), math.ceil(minimum * dpi / 72))}px"


def _readable_tabs(tabs):
    # Constant weight and padding prevent a jump when the selected label changes.
    bar = tabs.tabBar()
    tabs.setUsesScrollButtons(True)
    tabs.setElideMode(Qt.ElideNone)
    bar.setStyleSheet("QTabBar { font-size: " + _reading_size(11) + "; font-weight: 600; }" + """
        QTabBar::tab {
            padding: 6px 9px;
            border: 0;
            border-bottom: 3px solid palette(mid);
            background: palette(window);
            color: palette(window-text);
        }
        QTabBar::tab:selected {
            background: palette(base);
            color: palette(text);
            border-bottom: 3px solid palette(highlight);
        }
        QTabBar::tab:hover:!selected { background: palette(alternate-base); }
        QTabBar::tab:disabled { color: palette(mid); }
    """)


class _AdvancedTabRows(QWidget):
    """Keep the actual tab pages and expose their titles without horizontal scrolling."""
    def __init__(self, tabs, primary_count):
        super().__init__()
        self.tabs = tabs
        self.primary_count = primary_count
        self.rows = QVBoxLayout(self)
        self.rows.setContentsMargins(0, 0, 0, 0)
        self.rows.setSpacing(2)
        self.titles = []
        self.buttons = []
        self.setStyleSheet("QPushButton {font-size: " + _reading_size(11) + """; font-weight: 600;
           color: palette(window-text); background: palette(window);
           border: 0; border-bottom: 2px solid palette(mid); padding: 5px 7px; }
           QPushButton:hover {background: palette(alternate-base);}
           QPushButton:focus {border-bottom: 2px solid palette(highlight);}
           QPushButton:checked {color: palette(highlighted-text); background: palette(highlight);
                                border-bottom-color: palette(highlight);}
        """)
        for index in range(tabs.count()):
            title = tabs.tabText(index)
            self.titles.append(title)
            button = QPushButton(title, self)
            button.setAutoDefault(False)
            button.setCheckable(True)
            button.setAccessibleName(title)
            button.clicked.connect(lambda _, i=index: self.select(i))
            self.buttons.append(button)
        tabs.currentChanged.connect(self.highlight)
        self.highlight(tabs.currentIndex())
        self._last_width = 0
        self._refresh = QTimer(self)
        self._refresh.setSingleShot(True)
        self._refresh.timeout.connect(self.reflow)

    def event(self, event):
        result = super().event(event)
        # Wait for Qt to apply the new font to the children before remeasuring.
        if hasattr(self, "_refresh") and event.type() in (
            QEvent.FontChange, QEvent.StyleChange, QEvent.ApplicationFontChange,
            getattr(QEvent, "DevicePixelRatioChange", None),
        ):
            self._last_width = 0
            if self.isVisible():
                self._refresh.start(0)
        return result

    def select(self, index):
        self.tabs.setCurrentIndex(index)
        self.highlight(self.tabs.currentIndex())

    def highlight(self, index):
        for i, button in enumerate(self.buttons):
            button.setChecked(i == index)

    def toggle(self, show):
        self.tabs.tabBar().setVisible(not show)
        self.setVisible(show)
        if show:
            self.reflow()

    def minimumSizeHint(self):
        size = super().minimumSizeHint()
        size.setWidth(0)  # allow reflow after shrinking a previously wide window
        return size

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self.reflow()

    def reflow(self):
        width = self.width()
        if width <= 1 or width == self._last_width:
            return
        self._last_width = width
        while self.rows.count():
            line = self.rows.takeAt(0).layout()
            while line.count():
                line.takeAt(0)
            line.deleteLater()
        metrics = self.buttons[0].fontMetrics()

        def span(text):
            # Include the horizontal padding, gap and rounding at fractional scales.
            return max(metrics.horizontalAdvance(part) for part in text.splitlines()) + 18

        def split(text):
            choices = [text[:i] + "\n" + text[i+1:] for i, c in enumerate(text) if c == " "]
            return min(choices, key=span) if choices else text

        for start, end in ((0, self.primary_count), (self.primary_count, len(self.buttons))):
            titles = self.titles[start:end]
            if sum(span(title) for title in titles) > width:
                titles = [split(t) if span(t) > 115 else t for t in titles]
            used = 0
            # Give both lines about the same number of items on narrow panels.
            count = len(titles)
            while count > 1 and any(sum(span(t) for t in titles[j:j+count]) > width
                                    for j in range(0, len(titles), count)):
                count -= 1
            per_row = math.ceil(len(titles) / math.ceil(len(titles) / count))
            for i, title in enumerate(titles, start):
                if (i-start) % per_row == 0 or used + span(title) > width:
                    row = QHBoxLayout()
                    row.setSpacing(1)
                    self.rows.addLayout(row)
                    used = 0
                button = self.buttons[i]
                button.setText(title)
                button.setMinimumWidth(span(title) - 3)
                row.addWidget(button, 1)
                used += span(title)
        for i in range(self.rows.count()):
            row = self.rows.itemAt(i).layout()
            height = max(row.itemAt(j).widget().sizeHint().height() for j in range(row.count()))
            for j in range(row.count()):
                row.itemAt(j).widget().setFixedHeight(height)


class BoardView(QGraphicsView):
    """Picture of the board and its traces. Scene units are millimetres.

    Scroll (wheel or two fingers) or pinch: zoom, about the point under the
    cursor, by an amount proportional to the movement. Right or middle button
    drag: pan. Left click: select what is under the cursor.
    """

    selected = Signal(object)  # dict describing the selection, or None

    ZOOM_PER_WHEEL_UNIT = 0.0015   # a mouse-wheel notch (120 units) is about 20 %
    ZOOM_PER_PIXEL = 0.004         # trackpad: 100 pixels of travel is about 50 %

    def __init__(self):
        super().__init__()
        self.setScene(QGraphicsScene(self))
        self.setBackgroundBrush(QColor(BACKGROUND))
        self.setRenderHint(QPainter.Antialiasing, True)
        self.setFrameShape(QFrame.NoFrame)
        # The view's own transform does all the moving: no scroll bars, no
        # automatic anchoring (which fights the cursor once a scroll bar hits its end).
        self.setDragMode(QGraphicsView.NoDrag)
        self.setTransformationAnchor(QGraphicsView.NoAnchor)
        self.setResizeAnchor(QGraphicsView.NoAnchor)
        self.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.setVerticalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.setViewportUpdateMode(QGraphicsView.SmartViewportUpdate)
        self.setOptimizationFlag(QGraphicsView.DontSavePainterState, True)
        self.setOptimizationFlag(QGraphicsView.DontAdjustForAntialiasing, True)
        self.setContextMenuPolicy(Qt.NoContextMenu)
        # While the picture is moving it is drawn without smoothing; shortly
        # after it stops, once more with.
        self._settle = QTimer(self)
        self._settle.setSingleShot(True)
        self._settle.setInterval(140)
        self._settle.timeout.connect(self._settled)
        self.trace_items: list = []     # (item, width in mm, colour)
        self.detail_items: list = []    # teardrops: only worth drawing when zoomed in
        self._thin = None               # whether traces are currently drawn as hairlines
        self.gpu = False                # drawing with the graphics card (``draw_on_gpu``)
        self.viewport().grabGesture(Qt.PinchGesture)
        self.board = None
        self.widths: dict[int, float] = {}
        self.heat = {}
        self.heat_items = []
        self.heat_layer = 0
        self.visible: dict[int, bool] = {}
        self.show_outlines = True
        self.show_names = True
        self.static_items: list = []
        self.live_items: list = []
        self.outline_items: list = []
        self.name_items: list = []
        self.selection_items: list = []
        self.selection: dict | None = None
        self.last = None      # what is on screen, so it can be redrawn when a layer is toggled
        self.wire_info: dict = {}  # extra facts per wire for the selection panel: index in ``wires`` -> dict
        self._pan_from = None
        self._fit_scale = 1.0

    # -- the board itself -----------------------------------------------------
    def clear_board(self) -> None:
        """Release every reference to deleted QGraphicsItems before the next repaint."""
        self._settle.stop()
        self.board = None
        self.visible = {}
        self.wire_info = {}
        self.heat_items.clear()
        self.heat.clear()
        self.heat_layer = 0
        self.scene().clear()
        self.static_items, self.live_items, self.last = [], [], None
        self.outline_items, self.name_items, self.selection_items = [], [], []
        self.trace_items, self.detail_items, self._thin = [], [], None
        self.pad_items, self.selection = [], None

    def set_board(self, board) -> None:
        self.clear_board()
        self.board = board
        self.widths = {}  # net -> width drawn, where the routing narrowed it (``router.reach``)
        self.visible = {i: True for i in range(len(board.layers))}
        scene = self.scene()
        x0, y0, x1, y1 = board.outline.bounds
        span = max(x1 - x0, y1 - y0)
        scene.setSceneRect(QRectF(x0 - 20 * span, -y1 - 20 * span, 41 * span, 41 * span))  # room to pan freely
        outline = QPainterPath()  # (odd-even filled: the cutouts are holes)
        for ring in (board.outline.exterior, *board.outline.interiors):
            outline.addPolygon(QPolygonF([QPointF(x, -y) for x, y in ring.coords]))
        scene.addPath(outline, QPen(QColor("#7a8a7d"), 0), QBrush(QColor(BOARD))).setZValue(-10)
        for obs in board.obstacles:
            poly = QPolygonF([QPointF(x, -y) for x, y in obs.shape.exterior.coords])
            pen = QPen(QColor("#ff4d4d"), 0, Qt.DashLine)
            scene.addPolygon(poly, pen, QBrush(QColor(58, 23, 23, 120))).setZValue(-5)
        for area in board.no_via:  # areas only vias are kept out of: blue and hatched, apart from the red keepouts
            for part in getattr(area, "geoms", [area]):
                poly = QPolygonF([QPointF(x, -y) for x, y in part.exterior.coords])
                pen = QPen(QColor("#4da6ff"), 0, Qt.DotLine)
                scene.addPolygon(poly, pen, QBrush(QColor(77, 166, 255, 110), Qt.BDiagPattern)).setZValue(-5)
        for pad in board.pads:
            self._add_pad(pad)
        pen = QPen(QColor("#9fb3a5"), 0)
        for comp in board.components:
            path = QPainterPath()
            for line in comp.outlines:
                path.moveTo(line[0][0], -line[0][1])
                for x, y in line[1:]:
                    path.lineTo(x, -y)
            item = scene.addPath(path, pen)
            item.setZValue(5)
            item.setVisible(self.show_outlines)
            self.outline_items.append(item)
            box = comp.bounds()
            cx, cy, size = ((box[0] + box[2]) / 2, (box[1] + box[3]) / 2, min(box[2] - box[0], box[3] - box[1])) if box else (comp.x, comp.y, 2.0)
            text = scene.addSimpleText(comp.reference)
            text.setBrush(QBrush(QColor("#e8efe9")))
            height = min(1.6, max(0.6, 0.3 * size))          # text height in mm
            rect = text.boundingRect()
            k = height / rect.height()
            text.setScale(k)
            text.setPos(cx - rect.width() * k / 2, -cy - rect.height() * k / 2)
            text.setZValue(65)
            text.setVisible(self.show_names)
            self.name_items.append((text, height))
        self.fit()

    def set_outlines_visible(self, on: bool) -> None:
        self.show_outlines = on
        self._level_of_detail(force=True)
        if not on:
            self._drop_selection("part")

    def set_names_visible(self, on: bool) -> None:
        self.show_names = on
        self._level_of_detail(force=True)

    # -- drawing speed ------------------------------------------------------------
    def draw_on_gpu(self, on: bool) -> str:
        """Draws the picture with the graphics card (OpenGL), or with the
        ordinary painter. Returns "" if it is now as asked, else why the
        ordinary painter is in use. Never raises: a machine without usable
        OpenGL just keeps the ordinary painter."""
        why = ""
        if on:
            try:
                from PySide6.QtGui import QOffscreenSurface, QOpenGLContext, QSurfaceFormat
                from PySide6.QtOpenGLWidgets import QOpenGLWidget
                wanted = QSurfaceFormat()
                wanted.setSamples(4)  # smooth edges: the card's own, in place of the painter's
                # Ask for a context before trusting a widget to get one: a widget that
                # gets none shows nothing at all.
                context, surface = QOpenGLContext(), QOffscreenSurface()
                context.setFormat(wanted)
                surface.setFormat(wanted)
                surface.create()
                if not (context.create() and context.makeCurrent(surface)):
                    raise RuntimeError("this machine gave no OpenGL context")
                context.doneCurrent()
                widget = QOpenGLWidget()
                widget.setFormat(wanted)
            except Exception as error:  # no module, no driver, a remote desktop, ...
                why, on = f"{type(error).__name__}: {error}", False
        if on:
            self.setViewport(widget)
            self.setViewportUpdateMode(QGraphicsView.FullViewportUpdate)  # the card redraws everything anyway
        elif self.gpu:
            self.setViewport(QWidget())
            self.setViewportUpdateMode(QGraphicsView.SmartViewportUpdate)
        self.gpu = on
        self.viewport().grabGesture(Qt.PinchGesture)  # a new viewport has none of the old one's settings
        self.viewport().update()
        return why

    def _level_of_detail(self, force: bool = False) -> None:
        """Match what is drawn to the zoom: detail too small to see costs time and adds nothing."""
        scale = self.transform().m11()          # pixels per millimetre
        for text, height in self.name_items:
            text.setVisible(self.show_names and height * scale >= 7.0)        # legible, or not drawn
        for item in self.outline_items:
            item.setVisible(self.show_outlines and scale >= 2.0)
        for item in self.detail_items:
            item.setVisible(scale >= 6.0)
        rules = self.board.rules if self.board is not None else None
        thin = rules is not None and rules.base_width * scale < 1.6          # traces about a pixel wide
        if thin != self._thin or force:
            self._thin = thin
            for item, width, color in self.trace_items:
                if width * scale < 1.6:
                    pen = QPen(color, 0)       # a hairline: by far the fastest thing to draw
                else:
                    pen = QPen(color, width, Qt.SolidLine, Qt.RoundCap, Qt.RoundJoin)
                item.setPen(pen)

    def _moving(self) -> None:
        if self.renderHints() & QPainter.Antialiasing:
            self.setRenderHint(QPainter.Antialiasing, False)
        self._settle.start()

    def _settled(self) -> None:
        self.setRenderHint(QPainter.Antialiasing, True)
        self.viewport().update()

    def _add_pad(self, pad, live: bool = False) -> None:
        poly = QPolygonF([QPointF(x, -y) for x, y in pad.shape.exterior.coords])
        if pad.is_via:
            fill = "#b8c2cc"
        elif pad.layers is None:
            fill = "#d9b23c"
        else:
            fill = QColor(LAYER_COLORS[min(pad.layers) % len(LAYER_COLORS)]).lighter(150).name()
        item = self.scene().addPolygon(poly, QPen(Qt.NoPen), QBrush(QColor(fill)))
        item.setZValue(50)
        (self.live_items if live else self.static_items).append(item)
        if not live:
            item.setVisible(self._pad_shown(pad))
            self.pad_items.append((item, pad))
        if pad.is_via or pad.layers is None:
            # The hole. A via's drill is a rule. A through-hole pad's is not in a
            # DSN file at all, so it is drawn at half the pad's smaller side: a
            # sign that there is a hole, not its size.
            x0, y0, x1, y1 = pad.shape.bounds
            r = self.board.rules.via_drill / 2.0 if pad.is_via else 0.25 * min(x1 - x0, y1 - y0)
            x, y = pad.centre
            hole = self.scene().addEllipse(QRectF(x - r, -y - r, 2 * r, 2 * r), QPen(Qt.NoPen), QBrush(QColor(BACKGROUND)))
            hole.setZValue(51)
            (self.live_items if live else self.static_items).append(hole)
            if not live:
                hole.setVisible(self._pad_shown(pad))
                self.pad_items.append((hole, pad))

    # -- moving around ----------------------------------------------------------
    def fit(self) -> None:
        """Show the whole board."""
        if self.board is None:
            return
        x0, y0, x1, y1 = self.board.outline.bounds
        pad = 0.03 * max(x1 - x0, y1 - y0)
        w, h = max(1, self.viewport().width()), max(1, self.viewport().height())
        scale = min(w / (x1 - x0 + 2 * pad), h / (y1 - y0 + 2 * pad))
        self._fit_scale = scale
        self.resetTransform()
        self.scale(scale, scale)
        self.centerOn(QPointF((x0 + x1) / 2, -(y0 + y1) / 2))
        self._level_of_detail()

    def zoom_at(self, view_pos, factor: float) -> None:
        """Zoom by ``factor`` keeping the scene point under ``view_pos`` (viewport pixels) where it is."""
        current = self.transform().m11()
        lo, hi = self._fit_scale / 4.0, max(self._fit_scale * 400.0, 2000.0)  # a quarter of the board .. about half a micron per pixel
        factor = max(lo / current, min(hi / current, factor))
        if abs(factor - 1.0) < 1e-9:
            return
        self._moving()
        before = self.mapToScene(view_pos)
        self.scale(factor, factor)
        after = self.mapToScene(view_pos)
        self.translate(after.x() - before.x(), after.y() - before.y())
        self._level_of_detail()

    def pan_by(self, dx: float, dy: float) -> None:
        """Move the picture by this many viewport pixels."""
        self._moving()
        k = self.transform().m11()
        self.translate(dx / k, dy / k)

    def wheelEvent(self, event) -> None:
        pixels = event.pixelDelta()
        if not pixels.isNull():   # a trackpad: many small steps, so scale with the distance moved
            factor = math.exp(self.ZOOM_PER_PIXEL * pixels.y())
        else:                     # a wheel
            factor = math.exp(self.ZOOM_PER_WHEEL_UNIT * event.angleDelta().y())
        self.zoom_at(event.position().toPoint(), factor)
        event.accept()

    def viewportEvent(self, event) -> bool:
        if event.type() == QEvent.Gesture:
            pinch = event.gesture(Qt.PinchGesture)
            if pinch is not None:
                self.zoom_at(self.viewport().mapFromGlobal(pinch.centerPoint().toPoint()), pinch.scaleFactor())
                return True
        if event.type() == QEvent.NativeGesture and event.gestureType() == Qt.ZoomNativeGesture:
            self.zoom_at(event.position().toPoint(), 1.0 + event.value())
            return True
        return super().viewportEvent(event)

    def mousePressEvent(self, event) -> None:
        if event.button() in (Qt.RightButton, Qt.MiddleButton):
            self._pan_from = event.position()
            self.viewport().setCursor(Qt.ClosedHandCursor)
        elif event.button() == Qt.LeftButton:
            self.select_at(self.mapToScene(event.position().toPoint()))
        event.accept()

    def mouseMoveEvent(self, event) -> None:
        if self._pan_from is not None:
            now = event.position()
            self.pan_by(now.x() - self._pan_from.x(), now.y() - self._pan_from.y())
            self._pan_from = now
        event.accept()

    def mouseReleaseEvent(self, event) -> None:
        if event.button() in (Qt.RightButton, Qt.MiddleButton):
            self._pan_from = None
            self.viewport().unsetCursor()
        event.accept()

    def use_rules(self, rules):
        """Update displayed widths without mutating the imported design or zoom."""
        if self.board is not None:
            self.board = copy.copy(self.board)
            self.board.rules = rules
            self.widths = {}

    # -- selection ----------------------------------------------------------------
    def select_at(self, scene_pos) -> dict | None:
        """What is at this scene point: a pad, else a trace, else a part's outline. Highlights it and emits ``selected``."""
        info = self.selection = self.pick(scene_pos.x(), -scene_pos.y())
        self.highlight(info)
        self.selected.emit(info)
        return info

    def _pad_shown(self, pad) -> bool:
        """A pad is drawn while any layer it is on is shown (a through-hole pad is on all of them)."""
        layers = range(len(self.board.layers)) if pad.layers is None else pad.layers
        return any(self.visible.get(layer, True) for layer in layers)

    def _drop_selection(self, *kinds: str) -> None:
        """Clears the selection if it is one of ``kinds`` and has just been hidden."""
        info = self.selection
        if info is None or info["kind"] not in kinds:
            return
        if info["kind"] == "trace" and self.visible.get(info["layer index"], True):
            return
        if info["kind"] in ("pad", "via") and self._pad_shown(info["pad"]):
            return
        self.selection = None
        self.highlight(None)
        self.selected.emit(None)

    def pick(self, x: float, y: float) -> dict | None:
        """Only what is switched on can be picked (design section 23). Detail
        that is merely too small to draw at this zoom still can."""
        board = self.board
        if board is None:
            return None
        reach = 5.0 / self.transform().m11()   # five pixels, in mm
        point = Point(x, y)
        names = board.net_names
        for pad in board.pads:
            if self._pad_shown(pad) and pad.shape.contains(point):
                owner = next((c for c in board.components if pad.pad_id in c.pads), None)
                bx0, by0, bx1, by1 = pad.shape.bounds
                return {"kind": "via" if pad.is_via else "pad", "name": pad.name or str(pad.pad_id),
                        "net": names.get(pad.net_id, "") if pad.net_id >= 0 else "(not connected)",
                        "layers": "all" if pad.layers is None else ", ".join(board.layers[i] for i in sorted(pad.layers)),
                        "size": f"{bx1 - bx0:.2f} × {by1 - by0:.2f} mm",
                        "part": f"{owner.reference} ({owner.value})" if owner and owner.value else (owner.reference if owner else ""),
                        "outline": [list(pad.shape.exterior.coords)], "pad": pad}
        wires = self.last[0] if self.last else []
        best = None
        for index, (layer, net, pts) in enumerate(wires):
            if not self.visible.get(layer, True):
                continue
            limit = max(reach, board.rules.drawn(net) / 2.0)
            for (ax, ay), (bx, by) in zip(pts, pts[1:]):
                if min(ax, bx) - limit > x or max(ax, bx) + limit < x or min(ay, by) - limit > y or max(ay, by) + limit < y:
                    continue
                dx, dy = bx - ax, by - ay
                n2 = dx * dx + dy * dy
                t = 0.0 if n2 == 0 else min(1.0, max(0.0, ((x - ax) * dx + (y - ay) * dy) / n2))
                d = math.hypot(x - ax - t * dx, y - ay - t * dy)
                if d <= limit and (best is None or d < best[0] or (d == best[0] and layer < wires[best[1]][0])):
                    best = (d, index)
        if best is not None:
            layer, net, pts = wires[best[1]]
            length = sum(math.dist(a, b) for a, b in zip(pts, pts[1:]))
            same = [w for w in wires if w[1] == net]
            info = {"kind": "trace", "net": names.get(net, str(net)), "layer": board.layers[layer],
                    "length": f"{length:.2f} mm" + (" (rough, still routing)" if self.last[5] else ""),
                    "width": f"{board.rules.drawn(net):g} mm",
                    "net total": f"{sum(math.dist(a, b) for w in same for a, b in zip(w[2], w[2][1:])):.2f} mm in {len(same)} trace(s)",
                    "outline": [pts], "trace": True, "layer index": layer}
            info.update(self.wire_info.get(best[1], {}))
            return info
        found = None
        for comp in board.components if self.show_outlines else ():
            box = comp.bounds()
            if box and box[0] <= x <= box[2] and box[1] <= y <= box[3]:
                area = (box[2] - box[0]) * (box[3] - box[1])
                if found is None or area < found[0]:
                    found = (area, comp)
        if found is not None:
            comp = found[1]
            return {"kind": "part", "name": comp.reference, "value": comp.value or "(none)", "footprint": comp.footprint,
                    "side": comp.side, "position": f"{comp.x:.2f}, {comp.y:.2f} mm", "rotation": f"{comp.rotation:g}°",
                    "pads": str(len(comp.pads)), "outline": comp.outlines}
        return None

    def highlight(self, info: dict | None) -> None:
        for item in self.selection_items:
            self.scene().removeItem(item)
        self.selection_items = []
        if not info:
            return
        path = QPainterPath()
        for line in info["outline"]:
            path.moveTo(line[0][0], -line[0][1])
            for x, y in line[1:]:
                path.lineTo(x, -y)
        pen = QPen(QColor("#ffe45c"), 0)
        pen.setWidth(3)
        pen.setCosmetic(True)   # three pixels at any zoom
        item = self.scene().addPath(path, pen)
        item.setZValue(90)
        self.selection_items.append(item)

    # -- traces ---------------------------------------------------------------
    def show_routing(self, wires, open_pairs=(), vias=(), teardrops=(), violations=(), rough: bool = False,
                     changed=()) -> None:
        """``wires``: (layer, net, points). ``teardrops``: (layer, outline). ``vias``: centres or Pad objects.
        ``changed``: wires just placed or rerouted, drawn highlighted on top."""
        self.last = (wires, open_pairs, vias, teardrops, violations, rough, changed)
        scene = self.scene()
        for item in self.live_items:
            scene.removeItem(item)
        self.live_items = []
        if self.board is None:
            return
        rules = self.board.rules
        self.trace_items, self.detail_items = [], []
        layers = len(self.board.layers)
        shown = [w for w in wires if self.visible.get(w[0], True) and len(w[2]) >= 2]
        for (layer, net, _), pts in zip(shown, thin([w[2] for w in shown], DRAWN)):  # (arcs come in finer steps than a screen shows)
            path = QPainterPath()
            path.moveTo(pts[0][0], -pts[0][1])
            for x, y in pts[1:]:
                path.lineTo(x, -y)
            color = QColor(LAYER_COLORS[layer % len(LAYER_COLORS)])
            color.setAlpha(150 if rough else 225)
            item = scene.addPath(path)
            item.setZValue(10 + (layers - layer))     # back layers below, the front on top
            self.live_items.append(item)
            # The rough picture while routing is redrawn twice a second: always as
            # hairlines, which draw 25 times faster than traces at their width.
            self.trace_items.append((item, 0.0 if rough else self.widths.get(net, rules.drawn(net)), color))
        if changed:
            glow = QPainterPath()
            for layer, _, pts in changed:
                if self.visible.get(layer, True) and len(pts) >= 2:
                    glow.moveTo(pts[0][0], -pts[0][1])
                    for x, y in pts[1:]:
                        glow.lineTo(x, -y)
            item = scene.addPath(glow, QPen(QColor(255, 255, 200, 230), rules.base_width * 0.6, Qt.SolidLine, Qt.RoundCap, Qt.RoundJoin))
            item.setZValue(40)
            self.live_items.append(item)
        drops: dict[int, QPainterPath] = {}
        for layer, outline in teardrops:
            if self.visible.get(layer, True):
                drops.setdefault(layer, QPainterPath()).addPolygon(QPolygonF([QPointF(x, -y) for x, y in outline] + [QPointF(outline[0][0], -outline[0][1])]))
        for layer, path in drops.items():
            color = QColor(LAYER_COLORS[layer % len(LAYER_COLORS)])
            color.setAlpha(225)
            path.setFillRule(Qt.WindingFill)
            item = scene.addPath(path, QPen(Qt.NoPen), QBrush(color))
            item.setZValue(10 + (layers - layer))
            self.live_items.append(item)
            self.detail_items.append(item)
        if open_pairs:
            air = QPainterPath()
            for (ax, ay), (bx, by) in open_pairs:
                air.moveTo(ax, -ay)
                air.lineTo(bx, -by)
            item = scene.addPath(air, QPen(QColor(255, 255, 255, 170), 0, Qt.DashLine))
            item.setZValue(60)
            self.live_items.append(item)
        known = {p.centre for p in self.board.pads}
        for via in vias:
            if hasattr(via, "shape"):
                if via.centre not in known:
                    self._add_pad(via, live=True)
            elif tuple(via) not in known:
                r = rules.via_diameter / 2.0
                item = scene.addEllipse(QRectF(via[0] - r, -via[1] - r, 2 * r, 2 * r), QPen(Qt.NoPen), QBrush(QColor("#b8c2cc")))
                item.setZValue(50)
                self.live_items.append(item)
        for v in violations:
            r = 4 * rules.pitch
            item = scene.addEllipse(QRectF(v.at[0] - r, -v.at[1] - r, 2 * r, 2 * r), QPen(QColor("#ff00ff"), 0))
            item.setZValue(70)
            self.live_items.append(item)

        self._level_of_detail(force=True)

    def show_heat(self, layer):
        self.heat_layer = layer
        for item in self.heat_items:
            self.scene().removeItem(item)
        self.heat_items.clear()
        if not self.visible.get(layer):
            return
        heat = self.heat.get(layer, ())
        if isinstance(heat, tuple) and len(heat) == 6 and isinstance(heat[-1], bytes):
            from PySide6.QtGui import QImage, QPixmap
            x, y, step, w, h, pixels = heat
            image = QImage(pixels, w, h, w, QImage.Format_Indexed8).copy()
            image.setColorTable([QColor(255, 46, 24, round(i * .55)).rgba() for i in range(256)])
            item = self.scene().addPixmap(QPixmap.fromImage(image))
            item.setScale(step)
            item.setPos(x, y)
            item.setZValue(-7)
            item.setAcceptedMouseButtons(Qt.NoButton)
            self.heat_items.append(item)
            return
        for i, segments in enumerate(heat, 1):
            if not segments:
                continue
            path = QPainterPath()
            for x, y, xx, yy in segments:
                path.moveTo(x, -y)
                path.lineTo(xx, -yy)
            item = self.scene().addPath(path, QPen(QColor(255, 32, 16, i*8), 0.65))
            item.setZValue(-7)
            self.heat_items.append(item)

    def set_layer_visible(self, layer: int, on: bool) -> None:
        self.visible[layer] = on
        if layer == self.heat_layer:
            self.show_heat(layer)
        for item, pad in self.pad_items:
            item.setVisible(self._pad_shown(pad))
        if self.last is not None:
            self.show_routing(*self.last)
        if not on:
            self._drop_selection("trace", "pad", "via")


class NetSelectionDialog(QDialog):
    """Select exact CAD names without interpreting commas or other separators."""

    def __init__(self, available, selected, parent=None):
        super().__init__(parent)
        self.setWindowTitle("Selecionar redes")
        layout = QVBoxLayout(self)
        search = QLineEdit()
        search.setPlaceholderText("Filtrar pelo nome da rede")
        layout.addWidget(search)
        self.list = QListWidget()
        self.list.setObjectName("net_choices")
        known = set(available)
        for name in sorted(known | set(selected)):
            item = QListWidgetItem(name if name in known else name + " (não encontrada no projeto)")
            item.setData(Qt.UserRole, name)
            item.setFlags(item.flags() | Qt.ItemIsUserCheckable)
            item.setCheckState(Qt.Checked if name in selected else Qt.Unchecked)
            self.list.addItem(item)
        search.textChanged.connect(lambda text: [self.list.item(i).setHidden(
            text.casefold() not in self.list.item(i).data(Qt.UserRole).casefold()) for i in range(self.list.count())])
        layout.addWidget(self.list)
        buttons = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
        buttons.button(QDialogButtonBox.Ok).setText("Usar redes selecionadas")
        buttons.button(QDialogButtonBox.Cancel).setText("Cancelar")
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)
        self.resize(480, 420)

    def selected(self):
        return [self.list.item(i).data(Qt.UserRole) for i in range(self.list.count())
                if self.list.item(i).checkState() == Qt.Checked]


class LayerPolicyEditor(QWidget):
    """Physical layers and exact named nets, with no raw JSON in the user flow."""

    MODES = (("free", "Livre"), ("preferred", "Redes preferenciais"),
             ("exclusive", "Somente redes escolhidas"), ("forbidden", "Proibir redes escolhidas"),
             ("blocked", "Bloquear novas trilhas"))

    def __init__(self, parent=None):
        super().__init__(parent)
        self.design = None
        self._rows = []
        self._invalid = False
        self._raw = []
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        self.context = QLabel("Abra uma placa para configurar suas camadas e redes.")
        self.context.setWordWrap(True)
        layout.addWidget(self.context)
        self.error = QLabel()
        self.error.setTextFormat(Qt.PlainText)
        self.error.setWordWrap(True)
        self.error.setStyleSheet("color: #d9534f")
        layout.addWidget(self.error)
        self.table = QTableWidget(0, 4)
        self.table.setObjectName("layer_policies")
        self.table.setHorizontalHeaderLabels(["Camada", "Uso das trilhas", "Redes", "Fator"])
        self.table.horizontalHeader().setSectionResizeMode(QHeaderView.ResizeToContents)
        self.table.horizontalHeader().setSectionResizeMode(2, QHeaderView.Stretch)
        self.table.setMinimumHeight(230)
        self.table.verticalHeader().hide()
        layout.addWidget(self.table)
        self.remove = QPushButton("Limpar regra da camada selecionada")
        self.remove.clicked.connect(self._clear_selected)
        layout.addWidget(self.remove)
        self.reset_invalid = QPushButton("Descartar políticas inválidas")
        self.reset_invalid.clicked.connect(lambda: self.load([]))
        self.reset_invalid.hide()
        layout.addWidget(self.reset_invalid)

    def set_design(self, design):
        self.design = design

    def load(self, rows):
        from weaveengine.layer_policy import validate_policies
        self._raw = copy.deepcopy(rows)
        try:
            normalized = validate_policies(rows)
        except ValueError as error:
            self._invalid = True
            self.error.setText(f"Políticas inválidas: {error}\nO roteamento fica bloqueado até corrigir ou descartar essas políticas.")
            normalized = []
        else:
            self._invalid = False
            self.error.clear()
        self.reset_invalid.setVisible(self._invalid)
        self.table.setEnabled(not self._invalid)
        self.remove.setEnabled(not self._invalid)
        physical = self.design.board.layers + self.design.board.unrouted if self.design else []
        known = {row["layer"]: row for row in normalized}
        names = list(physical) + [name for name in known if name not in physical]
        # Qt defers deletion of replaced cell widgets. Hide them immediately so
        # reopening a project cannot briefly paint old controls over new rows.
        for index in range(self.table.rowCount()):
            for column in (1, 2, 3):
                old = self.table.cellWidget(index, column)
                if old is not None:
                    old.hide()
        self.table.setRowCount(0)
        self.table.setRowCount(len(names))
        self._rows = []
        saved_rows = rows if not self._invalid else []
        for index, name in enumerate(names):
            row = copy.deepcopy(known.get(name, dict(layer=name, mode="free", nets=[], preference_factor=.5)))
            title = QTableWidgetItem(name)
            title.setFlags(title.flags() & ~Qt.ItemIsEditable)
            if self.design and name not in physical:
                title.setText(name + " (não encontrada)")
                title.setForeground(QColor("#d9534f"))
            elif self.design and name in self.design.board.unrouted:
                title.setToolTip("Camada física importada sem roteamento de trilhas. Esta política não a torna roteável.")
            self.table.setItem(index, 0, title)
            mode = QComboBox()
            for key, text in self.MODES:
                mode.addItem(text, key)
            mode.setCurrentIndex(mode.findData(row["mode"]))
            nets = QPushButton()
            # Preserve every finite factor accepted by the core, including
            # small values from saved projects; a bounded spin box would clamp
            # or round them simply by opening the configuration.
            factor = QLineEdit(str(row["preference_factor"]))
            factor.setMaximumWidth(100)
            factor.setPlaceholderText("0,5")
            factor.setToolTip("Multiplica o custo das trilhas das redes preferidas nesta camada. Menor valor favorece mais; 1 não reduz o custo.")
            controls = dict(layer=name, mode=mode, nets=list(row["nets"]), button=nets, factor=factor,
                            explicit=name in known, factor_explicit=any(r.get("layer") == name and "preference_factor" in r for r in saved_rows))
            self._rows.append(controls)
            self.table.setCellWidget(index, 1, mode)
            self.table.setCellWidget(index, 2, nets)
            self.table.setCellWidget(index, 3, factor)
            mode.currentIndexChanged.connect(lambda _, r=controls: self._mode_changed(r))
            factor.textChanged.connect(lambda _, r=controls: r.update(factor_explicit=True))
            nets.clicked.connect(lambda _, r=controls: self._choose_nets(r))
            self._refresh(controls)
        if self.design:
            self.context.setText("Trilhas por camada: preferências alteram o custo; exclusividade e proibições são obrigatórias. "
                                 "Pads e vias podem atravessar respeitando os afastamentos. Isso não cria um plano de cobre automaticamente.")
        else:
            self.context.setText("Abra uma placa para configurar suas camadas e redes. Políticas já salvas permanecem visíveis.")

    def _refresh(self, row):
        has_nets = row["mode"].currentData() in ("preferred", "exclusive", "forbidden")
        row["button"].setEnabled(has_nets and self.design is not None)
        count = len(row["nets"])
        names = ", ".join(row["nets"][:2])
        if len(names) > 44:
            names = names[:41] + "…"
        if count > 2:
            names += f" (+{count - 2})"
        row["button"].setText((names or "Nenhuma rede") + " · selecionar" if has_nets else "Todas as redes")
        row["button"].setToolTip("\n".join(row["nets"]))
        row["factor"].setEnabled(row["mode"].currentData() == "preferred")

    def _mode_changed(self, row):
        row["explicit"] = True
        if row["mode"].currentData() in ("free", "blocked"):
            row["nets"] = []
        self._refresh(row)

    def _choose_nets(self, row):
        available = self.design.net_names.values() if self.design else []
        dialog = NetSelectionDialog(available, row["nets"], self)
        if dialog.exec() == QDialog.Accepted:
            row["nets"] = dialog.selected()
            row["explicit"] = True
            self._refresh(row)

    def _clear_selected(self):
        index = self.table.currentRow()
        if index < 0 or self._invalid:
            return
        name = self._rows[index]["layer"]
        self.load([row for row in self.value() if row["layer"] != name])

    def value(self):
        if self._invalid:
            return copy.deepcopy(self._raw)
        values = []
        for row in self._rows:
            mode = row["mode"].currentData()
            if mode == "free" and not row["explicit"]:
                continue
            value = dict(layer=row["layer"], mode=mode, nets=list(row["nets"]))
            if row["factor_explicit"]:
                try:
                    value["preference_factor"] = float(row["factor"].text().replace(",", "."))
                except ValueError:
                    value["preference_factor"] = float("nan")  # core validation reports the invalid factor
            values.append(value)
        return values


class NativeRegionEditor(QWidget):
    """Explicit native zones with exact layer/net selectors and CAD coordinates."""

    def __init__(self, parent=None):
        super().__init__(parent)
        self.design = None
        self._rows, self._raw, self._invalid = [], [], False
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        note = QLabel("Os planos são criados e verificados em uma cópia KiCad; a placa original é preservada. "
                      "A opção acima permite contar suas conexões durante a execução. As preferências de trilhas não criam planos. "
                      "Retângulos usam coordenadas X/Y do CAD, em mm; recortes da placa são preservados.")
        note.setWordWrap(True)
        layout.addWidget(note)
        self.error = QLabel()
        self.error.setTextFormat(Qt.PlainText)
        self.error.setWordWrap(True)
        self.error.setStyleSheet("color: #d9534f")
        layout.addWidget(self.error)
        self.table = QTableWidget(0, 6)
        self.table.setObjectName("native_regions")
        self.table.setHorizontalHeaderLabels(["Camada", "Rede", "Área", "Limites no CAD (mm)", "Conexão", "Prioridade"])
        self.table.horizontalHeader().setSectionResizeMode(QHeaderView.ResizeToContents)
        self.table.horizontalHeader().setSectionResizeMode(1, QHeaderView.Stretch)
        self.table.setMinimumHeight(260)
        self.table.verticalHeader().hide()
        layout.addWidget(self.table)
        buttons = QHBoxLayout()
        self.add = QPushButton("Adicionar plano")
        self.remove = QPushButton("Remover plano selecionado")
        self.reset_invalid = QPushButton("Descartar regiões inválidas")
        self.add.clicked.connect(self._add)
        self.remove.clicked.connect(self._remove)
        self.reset_invalid.clicked.connect(lambda: self.load([]))
        for button in (self.add, self.remove, self.reset_invalid):
            buttons.addWidget(button)
        layout.addLayout(buttons)

    def set_design(self, design):
        self.design = design

    def _default_bounds(self):
        if not self.design:
            return [0, 0, 1, 1]
        x0, y0, x1, y1 = self.design.board.outline.bounds
        return [x0, -y1, x1, -y0]

    @staticmethod
    def _combo(options, selected):
        combo = QComboBox()
        for key, title in options:
            combo.addItem(title, key)
        if combo.findData(selected) < 0:
            combo.addItem(selected + " (não encontrado)", selected)
        combo.setCurrentIndex(combo.findData(selected))
        return combo

    def load(self, rows):
        from weaveengine.native_regions import validate_regions
        self._raw = copy.deepcopy(rows)
        try:
            normalized = validate_regions(rows)
        except ValueError as error:
            self._invalid = True
            self.error.setText(str(error) + " Corrija a configuração ou descarte as regiões inválidas.")
            normalized = []
        else:
            self._invalid = False
            self.error.clear()
        self.table.setEnabled(not self._invalid)
        self.add.setEnabled(not self._invalid and self.design is not None and bool(self.design.net_names)
                            and bool(self.design.board.layers + self.design.board.unrouted))
        self.remove.setEnabled(not self._invalid)
        self.reset_invalid.setVisible(self._invalid)
        for index in range(self.table.rowCount()):
            for column in range(self.table.columnCount()):
                widget = self.table.cellWidget(index, column)
                if widget is not None:
                    widget.hide()
        self.table.setRowCount(0)
        self.table.setRowCount(len(normalized))
        self._rows = []
        layers = self.design.board.layers + self.design.board.unrouted if self.design else []
        nets = sorted(set(self.design.net_names.values())) if self.design else []
        for index, row in enumerate(normalized):
            layer = self._combo([(name, name) for name in layers], row["layer"])
            net = self._combo([(name, name) for name in nets], row["net"])
            area = self._combo([("board", "Placa inteira"), ("rectangle", "Retângulo")], row["area"])
            connection = self._combo([("thermal", "Térmica"), ("solid", "Sólida")], row["connection"])
            priority = QSpinBox()
            priority.setRange(0, 2147483647)
            priority.setValue(row["priority"])
            priority.setToolTip("Maior prioridade prevalece onde zonas de redes diferentes se sobrepõem.")
            bounds_widget = QWidget()
            grid = QGridLayout(bounds_widget)
            grid.setContentsMargins(2, 2, 2, 2)
            bounds = []
            for pos, (title, value) in enumerate(zip(("X mín", "Y mín", "X máx", "Y máx"), row.get("bounds", self._default_bounds()))):
                entry = QLineEdit(str(value))
                entry.setMinimumWidth(65)
                entry.setMaximumWidth(110)
                entry.setToolTip(title + " (mm, coordenada do CAD)")
                grid.addWidget(QLabel(title), pos // 2, (pos % 2) * 2)
                grid.addWidget(entry, pos // 2, (pos % 2) * 2 + 1)
                bounds.append(entry)
            bounds_widget.setEnabled(row["area"] == "rectangle")
            area.currentIndexChanged.connect(lambda _, a=area, w=bounds_widget: w.setEnabled(a.currentData() == "rectangle"))
            controls = dict(layer=layer, net=net, area=area, bounds=bounds, connection=connection,
                            priority=priority, explicit_connection="connection" in rows[index],
                            explicit_priority="priority" in rows[index])
            connection.currentIndexChanged.connect(lambda _, r=controls: r.update(explicit_connection=True))
            priority.valueChanged.connect(lambda _, r=controls: r.update(explicit_priority=True))
            self._rows.append(controls)
            for column, widget in enumerate((layer, net, area, bounds_widget, connection, priority)):
                self.table.setCellWidget(index, column, widget)
            self.table.setRowHeight(index, 78)

    def value(self):
        if self._invalid:
            return copy.deepcopy(self._raw)
        output = []
        for row in self._rows:
            value = {name: row[name].currentData() for name in ("layer", "net", "area")}
            if row["explicit_connection"]:
                value["connection"] = row["connection"].currentData()
            if row["explicit_priority"]:
                value["priority"] = row["priority"].value()
            if value["area"] == "rectangle":
                value["bounds"] = []
                for entry in row["bounds"]:
                    try:
                        number = float(entry.text().replace(",", "."))
                    except ValueError:
                        number = float("nan")
                    value["bounds"].append(number)
            output.append(value)
        return output

    def _add(self):
        if self._invalid or self.design is None or not self.design.net_names:
            return
        names = sorted(set(self.design.net_names.values()))
        layers = self.design.board.layers + self.design.board.unrouted
        if not layers:
            return
        row = dict(layer=layers[0], net="GND" if "GND" in names else names[0],
                   area="board", connection="thermal", priority=0)
        self.load(self.value() + [row])
        self.table.setCurrentCell(self.table.rowCount() - 1, 0)

    def _remove(self):
        index = self.table.currentRow()
        if index >= 0 and not self._invalid:
            self.load([row for i, row in enumerate(self.value()) if i != index])


class LayerCostEditor(QWidget):
    def __init__(self):
        super().__init__()
        self.setObjectName("layer_cost")
        self.form = QFormLayout(self)
        self.form.setContentsMargins(0, 0, 0, 0)
        self.layers = ()
        self.spins = {}
        self._saved = {}
        self._shown = {}

    def set_design(self, design):
        costs = self.value()
        self.layers = tuple(design.board.layers) if design is not None else ()
        self.load(costs)

    def load(self, costs):
        self._saved = dict(costs)
        self._shown.clear()
        self.spins.clear()
        while self.form.rowCount():
            self.form.removeRow(0)
        if not self.layers:
            self.form.addRow(QLabel("Abra uma placa para ajustar o custo das camadas."))
            return
        for name in self.layers:
            spin = QDoubleSpinBox()
            spin.setRange(*LAYER_COST_RANGE)
            spin.setDecimals(3)
            spin.setSingleStep(0.05)
            spin.setValue(costs.get(name, 1.0))
            spin.setAccessibleName(f"Custo de comprimento: {name}")
            label = QLabel(name)
            label.setTextFormat(Qt.PlainText)
            label.setBuddy(spin)
            self.form.addRow(label, spin)
            self.spins[name] = spin
            self._shown[name] = spin.value()
        absent = [name for name in costs if name not in self.spins]
        if absent:
            note = QLabel("Custos ignorados nesta placa: " + ", ".join(absent))
            note.setTextFormat(Qt.PlainText)
            note.setWordWrap(True)
            self.form.addRow(note)

    def value(self):
        costs = self._saved.copy()
        for name, spin in self.spins.items():
            value = spin.value()
            if value != self._shown[name]:
                if value == 1.0:
                    costs.pop(name, None)
                else:
                    costs[name] = value
        return costs


class SettingsDialog(QDialog):
    """Editor for ``settings.json``: one tab per group, one row per setting.

    On/off settings are switches. A number that can also be left to the program
    ("use every core", "use the DSN's value") is a switch for that plus the
    number, which is only enabled when the switch is off.
    """

    saved = Signal(object)

    def __init__(self, settings: Settings, path: str, parent=None, detected: dict | None = None, board: str = "", embedded=False):
        """``detected``: what the open board gives for each rule (``settings.detected_rules``),
        shown under that rule's row; ``board`` names it. None: no board is open."""
        super().__init__(parent, Qt.Widget if embedded else Qt.Dialog)
        self.embedded = embedded
        self.setStyleSheet("QWidget { font-size: " + _reading_size(10) + "; }")
        self._loading = False
        self.detected_labels = {}
        self.design = None
        self.setWindowTitle("Settings")
        self.path = path
        self.readers: dict[str, object] = {}   # name -> function returning the value
        self.writers: dict[str, object] = {}   # name -> function taking a value
        self.controls = {}
        self.local_rule_rows = []
        self.option_hints = {}
        self.option_warnings = {}
        tabs = QTabWidget()
        _readable_tabs(tabs)
        self.advanced = QCheckBox("Mostrar ajustes avançados")
        self.advanced.setObjectName("advanced")
        primary = ("Metas e fases", "Regras", "DFM", "Fanout inteligente", "Roteamento",
                   "Campo de repulsão", "Acabamento final")
        groups = {
            "Fanout inteligente": ("fanout_to_planes", "fanout_reach", "easyeda_orfaos", "fanout_prioritario",
                                   "saidas_alternativas", "fanout_plano_orfaos"),
            "Roteamento": ("coordenacao37", "icm_marginal", "pendencias_dirigidas", "ordem_ligacoes", "desvio_extra_mm", "recuperacao_local", "reconexao_dinamica33", "ripup"),
            "Campo de repulsão": ("fluxo_residual", "geometria_incremental", "campo_congestionamento", "balanceamento_camadas", "proteger_planos"),
            "Acabamento final": ("acabamento", "humanizacao", "faixas37", "estilo_cantos", "teardrops"),
            "Execution": ("routing_mode", "workers"),
        }
        grouped = {name: group for group, names in groups.items() for name in names}
        forms: dict[str, QFormLayout] = {}
        for name, (label, description, group) in DESCRIPTIONS.items():
            if name == "respiro":
                continue  # the previous during-search setting is load-only
            label, description = CONFIG_TEXT.get(name, (label, description))
            group = grouped.get(name, "Busca avançada" if group == "Routing" else group)
            if name.startswith(("humanizacao_", "acabamento_")) or name in ("remover_angulos_agudos", "respiro_folga_alvo_mm"):
                group = "Acabamento avançado"
            if group not in forms:
                page = QWidget()
                forms[group] = QFormLayout(page)
                forms[group].setVerticalSpacing(4)
                forms[group].setRowWrapPolicy(QFormLayout.WrapLongRows)
                scroll = QScrollArea()   # (a tab taller than the screen scrolls; the buttons stay below it)
                scroll.setWidget(page)
                scroll.setWidgetResizable(True)
                scroll.setFrameShape(QFrame.NoFrame)
                tabs.addTab(scroll, {"Execution": "Metas e fases", "Layers": "Camadas e redes", "Native": "Planos de cobre" if features.NATIVE_INTEGRATIONS_ENABLED else "Planos (integração adiada)", "Speed": "Modo, CPU e memória", "Routing": "Roteamento", "Rules": "Regras",
                                     "View": "Visualização", "Teardrops": "Reforços", "Negotiation": "Negociação e recuperação local"}.get(group, group))
            form = forms[group]
            if name == "modo_completude":
                self.completion_block = QGroupBox("Modo completude")
                self.completion_block.setObjectName("completion41")
                form.addRow(self.completion_block)
                completion_form = QFormLayout(self.completion_block)
                completion_form.setRowWrapPolicy(QFormLayout.WrapLongRows)
                completion_form.setVerticalSpacing(5)
            if name in ("modo_completude", "estagnacao_minutos", "completude_minutos"):
                form = completion_form
            value = getattr(Settings(), name)
            if name == "layer_policies":
                self.layer_editor = LayerPolicyEditor()
                form.addRow(self.layer_editor)
                self.readers[name], self.writers[name] = self.layer_editor.value, self.layer_editor.load
            elif name == "layer_cost":
                self.layer_cost_editor = LayerCostEditor()
                form.addRow(QLabel(label), self.layer_cost_editor)
                self.readers[name], self.writers[name] = self.layer_cost_editor.value, self.layer_cost_editor.load
                self.controls[name] = self.layer_cost_editor
            elif name == "relaxamento_correntes":
                import json
                currents = QLineEdit()
                currents.setObjectName(name)
                currents.setToolTip(description)
                form.addRow(label, currents)

                def read_currents():
                    try:
                        return json.loads(currents.text() or "{}")
                    except ValueError:
                        return currents.text()

                self.readers[name] = read_currents
                self.writers[name] = lambda value: currents.setText(
                    json.dumps(value, ensure_ascii=False) if isinstance(value, dict) else str(value))
                self.controls[name] = currents
            elif name == "native_regions":
                self.native_editor = NativeRegionEditor()
                form.addRow(self.native_editor)
                self.readers[name], self.writers[name] = self.native_editor.value, self.native_editor.load
            elif name in CHOICES:
                combo = QComboBox()
                for key, title in CHOICES[name]:
                    combo.addItem(title, key)
                form.addRow(label, combo)
                self.readers[name] = combo.currentData
                self.writers[name] = lambda v, c=combo: c.setCurrentIndex(c.findData(v))
                if name == "routing_mode":
                    combo.currentIndexChanged.connect(self._mode_changed)
                elif name == "execution_mode":
                    combo.currentIndexChanged.connect(self._execution_mode_changed)
                else:
                    combo.currentIndexChanged.connect(self._dfm_preview)
                combo.setObjectName(name)
                combo.setToolTip(description)
                self.controls[name] = combo
            elif isinstance(value, bool):
                box = QCheckBox(label)
                box.setToolTip(description)
                box.setObjectName(name)
                form.addRow(box)
                self.readers[name], self.writers[name] = box.isChecked, box.setChecked
                self.controls[name] = box
                if name == "require_good_dfm":
                    box.toggled.connect(self._dfm_preview)
                elif name == "native_plane_validation":
                    box.toggled.connect(self._native_availability)
            elif name in AUTOMATIC:
                self._automatic_row(form, name, label, description, isinstance(value, int))
            else:
                spin = self._spin(isinstance(value, int), minimum=0)
                spin.setObjectName(name)
                if name in REPULSION_RANGES:
                    low, high, step = REPULSION_RANGES[name]
                    spin.setRange(low, high)
                    spin.setSingleStep(step)
                limit18 = {"historico_pct": 10, "decaimento_pct": 20, "amortecimento_rodadas": 6, "controle_vias_pct": 100}.get(name)
                if limit18 is not None:
                    spin.setRange(0, limit18)
                if name == "desvio_extra_mm":
                    spin.setMaximum(1000000.0)
                    spin.setSpecialValueText("Sem limite automático")
                    spin.setSingleStep(1.0)
                if name == "workers":
                    spin.setRange(1, 6)
                if name in ("estagnacao_minutos", "completude_minutos"):
                    spin.setRange(1, 1440)
                    spin.setSuffix(" min")
                    spin.setToolTip(description)
                if name in ("negociacao_mesmo_bloqueio", "negociacao_bloqueios_diferentes",
                            "rodadas_estagnacao", "multiplicador_teto_precos"):
                    spin.setMinimum(1)
                if name in ("relaxamento_saida_mm", "relaxamento_rodadas"):
                    spin.setMinimum(.01 if name == "relaxamento_saida_mm" else 1)
                if name in ("limite_local_mm", "limite_medio_mm"):
                    spin.setRange(*(LIMITE_LOCAL_RANGE if name == "limite_local_mm" else LIMITE_MEDIO_RANGE))
                    spin.setSingleStep(0.5)
                    spin.setToolTip(description)
                elif name in ("respiro_folga_alvo_mm", "acabamento_alinhamento_graus"):
                    spin.setRange(*( (1, 3) if name == "respiro_folga_alvo_mm" else (0, 10)))
                    spin.setSingleStep(0.1)
                    spin.setToolTip(description)
                elif name == "fanout_reach":
                    spin.setRange(*FANOUT_REACH_RANGE)
                    spin.setSingleStep(0.1)
                    spin.setToolTip(description)
                elif name == "via_cost_factor":
                    spin.setRange(*VIA_COST_FACTOR_RANGE)
                    spin.setToolTip(description)
                elif name == "max_vias":
                    spin.setRange(*MAX_VIAS_RANGE)
                    spin.setToolTip(description)
                elif name == "connection_target":
                    spin.setMaximum(100)
                    spin.setSingleStep(1)
                    spin.setSuffix(" %")
                    spin.setSpecialValueText("Meta desativada")
                elif name in ("search_time_limit", "optimization_time_limit"):
                    spin.setSingleStep(1)
                    spin.setSuffix(" min")
                    spin.setSpecialValueText("Desativado")
                form.addRow(label, spin)
                self.readers[name], self.writers[name] = spin.value, spin.setValue
                self.controls[name] = spin
            if name in ("max_ripup_rounds", "negociacao_adicional_min"):
                self.__dict__.setdefault("_legacy_limits38", {})[name] = form
            if name in RULES:
                self.detected_labels[name] = self._detected_label(name, detected, board)
                form.addRow(self.detected_labels[name])
            hint = self.option_hints[name] = QLabel(description)
            hint.setTextFormat(Qt.PlainText)
            hint.setStyleSheet("margin-bottom: 6px;")
            hint.setWordWrap(True)
            form.addRow(hint)
            if name in ("repulsao_peso", "estagnacao_minutos") or any(name in targets for _, _, targets, _ in INTERACTIONS):
                notice = self.option_warnings[name] = QLabel()
                notice.setTextFormat(Qt.PlainText)
                notice.setWordWrap(True)
                notice.setStyleSheet("border-left: 3px solid #d59727; padding-left: 6px; margin-bottom: 6px;")
                form.addRow(notice)
            if name in ("relaxamento_maximo", "relaxamento_saida_mm", "relaxamento_rodadas", "relaxamento_correntes"):
                control = self.controls[name]
                self.local_rule_rows.extend((control, hint, form.labelForField(control)))
        for pos, title in enumerate(primary):
            names = [tabs.tabText(i) for i in range(tabs.count())]
            tabs.tabBar().moveTab(names.index(title), pos)
        def show_advanced(visible):
            for index in range(len(primary), tabs.count()):
                tabs.setTabVisible(index, visible)
        self.advanced.toggled.connect(show_advanced)
        show_advanced(False)
        tabs.setCurrentIndex(0)
        for group, title, names in (
            ("Fanout inteligente", "Aplicar fanout integrado", ("fanout_to_planes", "fanout_prioritario",
              "easyeda_orfaos", "saidas_alternativas", "fanout_plano_orfaos")),
            ("Campo de repulsão", "Usar campo e balancear camadas", ("repulsao_peso", "repulsao_modelo03", "fluxo_residual", "geometria_incremental", "campo_congestionamento",
              "balanceamento_camadas")),
            ("Roteamento", "Usar busca adaptativa", ("recuperacao_local", "ripup", "busca_area_crescente")),
            ("Acabamento final", "Ativar acabamento e humanização", ("acabamento", "humanizacao")),
        ):
            button = QPushButton(title)
            button.setObjectName("apply_" + names[0])
            button.clicked.connect(lambda checked=False, keys=names: self._apply_group(keys))
            forms[group].insertRow(0, button)
        self.radius_note = QLabel()
        self.radius_note.setWordWrap(True)
        forms["Campo de repulsão"].addRow(self.radius_note)
        self.controls["require_good_dfm"].toggled.connect(self._local_rules_choices)
        self.controls["relaxamento_congestionado"].toggled.connect(self._local_rules_choices)
        if detected and any(value is None for value, _ in detected.values()):
            for i in range(tabs.count()):
                if tabs.tabText(i) == "Regras":
                    tabs.setTabText(i, "Regras ⚠")
        self.dfm_preview = QLabel()
        self.dfm_preview.setTextFormat(Qt.PlainText)
        self.dfm_preview.setWordWrap(True)
        forms["DFM"].addRow(self.dfm_preview)
        self.dfm_result = QLabel("Última execução: ainda não há resultado DFM.")
        self.dfm_result.setTextFormat(Qt.PlainText)
        self.dfm_result.setWordWrap(True)
        forms["DFM"].addRow(self.dfm_result)
        execution_note = QLabel("A primeira meta atingida encerra a busca. A otimização usa seu próprio tempo e não cria "
                               "novas conexões ou vias. A validação final pode continuar após esses limites.")
        execution_note.setWordWrap(True)
        forms["Execution"].addRow(execution_note)
        if not features.NATIVE_INTEGRATIONS_ENABLED:
            for index in range(forms["Native"].count()):
                widget = forms["Native"].itemAt(index).widget()
                if widget is not None:
                    widget.setEnabled(False)
                    widget.hide()
        dependencies = {row[0] for row in INTERACTIONS}
        dependencies.update(("execution_mode", "search_time_limit", "estagnacao_minutos"))
        dependencies.update(("repulsao_modelo03", "fanout_reach", "repulsao_peso", "repulsao_alcance_mm", "proteger_planos", "desvio_extra_mm"))
        dependencies.update(name for name in self.option_warnings if isinstance(self.controls[name], QCheckBox))
        for source in sorted(dependencies):
            control = self.controls[source]
            if isinstance(control, QCheckBox):
                control.toggled.connect(self._update_interactions)
            elif isinstance(control, QComboBox):
                control.currentIndexChanged.connect(self._update_interactions)
            else:
                control.valueChanged.connect(self._update_interactions)
        self.native_status = QLabel()
        self.native_status.setTextFormat(Qt.PlainText)
        self.native_status.setWordWrap(True)
        forms["Native"].addRow(self.native_status)
        self.load(settings)
        buttons = QDialogButtonBox(QDialogButtonBox.Save | QDialogButtonBox.Cancel | QDialogButtonBox.RestoreDefaults)
        self.buttons = buttons
        buttons.accepted.connect(self._save)
        buttons.rejected.connect(self.reject)
        buttons.button(QDialogButtonBox.RestoreDefaults).clicked.connect(self.restore_defaults)
        buttons.button(QDialogButtonBox.RestoreDefaults).setText("Restaurar padrões")
        buttons.button(QDialogButtonBox.Save).setText("Salvar configuração do projeto" if embedded else "Salvar")
        if embedded:
            buttons.button(QDialogButtonBox.Cancel).hide()
        validate = buttons.addButton("Validar configuração", QDialogButtonBox.ActionRole)
        validate.clicked.connect(self.validate_configuration)
        layout = QVBoxLayout(self)
        intro = QLabel("Escolha o modo e ajuste os parâmetros. Os modos não alteram as regras elétricas. "
                       "Salvar aplica os ajustes à próxima execução.")
        intro.setWordWrap(True)
        layout.addWidget(intro)
        layout.addWidget(self.advanced)
        self.advanced_rows = _AdvancedTabRows(tabs, len(primary))
        self.advanced_rows.hide()
        self.advanced.toggled.connect(self.advanced_rows.toggle)
        layout.addWidget(self.advanced_rows)
        layout.addWidget(tabs)
        where = self.where = QLabel(f"Arquivo de configuração: {path}")
        where.setWordWrap(True)
        layout.addWidget(where)
        self.feedback = QLabel()
        self.feedback.setWordWrap(True)
        layout.addWidget(self.feedback)
        layout.addWidget(buttons)
        # The offscreen Qt plugin can invalidate its synthetic QScreen between dialogs.
        if QApplication.platformName() == "offscreen":
            self.resize(520, 640)
        else:
            screen = (parent.screen() if parent is not None else QApplication.primaryScreen()).availableGeometry()
            self.resize(min(520, screen.width() - 40), min(640, screen.height() - 80))

    def _apply_group(self, names):
        for key in names:
            self.writers[key](PRESETS["complete"].get(key, True))

    def _mode_changed(self):
        if not self._loading:
            for name, value in PRESETS[self.readers["routing_mode"]()].items():
                if name in self.writers:
                    self.writers[name](value)

    def _update_interactions(self):
        if self._loading:
            return
        messages = {name: [] for name in self.option_warnings}
        for source, value, targets, message in INTERACTIONS:
            if self.readers[source]() == value:
                for name in targets:
                    control = self.controls[name]
                    if not isinstance(control, QCheckBox) or control.isChecked():
                        messages[name].append(message)
        read = self.readers
        if read["execution_mode"]() == "phased" and 0 < read["search_time_limit"]() <= read["estagnacao_minutos"]():
            messages["estagnacao_minutos"].append(
                "A busca terminará antes de sobrar tempo para a recuperação. Reduza o tempo sem novas ligações ou amplie o tempo de busca.")
        self.controls["repulsao_paralelismo"].setEnabled(read["repulsao_modelo03"]() and read["repulsao_peso"]() > 0)
        self.controls["repulsao_base_pct"].setEnabled(not read["repulsao_modelo03"]())
        if read["repulsao_peso"]() > 0:
            if read["proteger_planos"]():
                messages["repulsao_peso"].append("Proteger passagens dos planos também pesa na escolha do caminho.")
            if read["desvio_extra_mm"]() > 0:
                messages["repulsao_peso"].append("O comprimento extra definido limita os desvios de congestionamento.")
        from weaveengine._core import repulsion_radius
        radius = repulsion_radius(read["fanout_reach"](), read["repulsao_alcance_mm"]())
        inner, outer = (f"{mm:g}".replace(".", ",") for mm in (radius, radius*2))
        self.radius_note.setText(f"Isenção total até {inner} mm dos terminais da ligação. A repulsão cresce até "
                                 f"{outer} mm. O raio de isenção acompanha o fanout até ¼ do alcance do campo.")
        for name, notice in self.option_warnings.items():
            notice.setText("\n".join(messages[name]))
            notice.setVisible(bool(messages[name]) and not (name in getattr(self, "_legacy_limits38", {}) and read["execution_mode"]() == "phased"))

    def _execution_mode_changed(self):
        if self._loading:
            return
        phased = self.readers["execution_mode"]() == "phased"
        self.completion_block.setEnabled(phased)
        for name in ("search_time_limit", "connection_target", "optimization_time_limit", "native_plane_validation"):
            if name in self.controls:
                self.controls[name].setEnabled(phased and (name != "native_plane_validation" or features.NATIVE_INTEGRATIONS_ENABLED))
        for key, form in getattr(self, "_legacy_limits38", {}).items():
            form.setRowVisible(self.controls[key], not phased)
            form.setRowVisible(self.option_hints[key], not phased)
            if key in self.option_warnings and phased:
                self.option_warnings[key].hide()
        if "time_limit" in self.controls:
            self.controls["time_limit"].setEnabled(not phased)
        self._native_availability()

    def _native_availability(self):
        if self._loading or not hasattr(self, "native_status"):
            return
        if not features.NATIVE_INTEGRATIONS_ENABLED:
            text = NATIVE_INTEGRATIONS_NOTE
        elif self.readers["execution_mode"]() != "phased":
            text = "A verificação dos planos durante a execução está disponível no modo Busca e otimização separadas."
        elif not self.readers["native_plane_validation"]():
            text = "Desativada: planos não contam nas metas da busca. A exportação KiCad continua disponível."
        else:
            status = self.design.board.native_fill_status if self.design is not None else {}
            source = status.get("source_path")
            if source and status.get("source_sha256") and os.path.isfile(source):
                text = "Origem KiCad vinculada. A verificação será usada quando houver planos existentes ou regiões configuradas."
            else:
                text = "Sem origem KiCad vinculada. Abra o DSN com a placa .kicad_pcb correspondente ao lado para validar planos durante a execução."
        self.native_status.setText(text)

    def validate_configuration(self):
        errors = self.settings().validation_errors()
        if not errors and self.design is not None:
            try:
                preview = copy.deepcopy(self.design)
                self.settings().apply_rules(preview)
                if features.NATIVE_INTEGRATIONS_ENABLED:
                    from weaveengine.native_regions import resolve_regions
                    resolve_regions(preview.board, self.settings().native_regions)
            except ValueError as error:
                errors.append(str(error))
        self.feedback.setText("\n".join(errors) if errors else
                              "Configuração válida. Variantes em paralelo: %d." % self.settings().effective_workers())
        self.feedback.setStyleSheet("color: #d9534f" if errors else "color: #389858")
        return not errors

    def _save(self):
        if self.validate_configuration():
            if self.embedded:
                self.saved.emit(self.settings())
            else:
                self.accept()

    def set_context(self, settings, path, detected=None, board="", design=None):
        self.design = design
        self.layer_editor.set_design(design)
        self.layer_cost_editor.set_design(design)
        self.controls["balanceamento_camadas"].setEnabled(
            design is None or (design.board.native_easyeda and len(design.board.layers) > 1))
        self.native_editor.set_design(design)
        self.show_dfm_report(None)
        self.path = path
        self.where.setText(f"Arquivo de configuração: {path}")
        self.feedback.clear()
        self.load(settings)
        for name, label in self.detected_labels.items():
            new = self._detected_label(name, detected, board)
            label.setText(new.text())
            label.setStyleSheet(new.styleSheet())
            new.deleteLater()
        self._dfm_preview()

    def _dfm_preview(self):
        if self._loading or not hasattr(self, "dfm_preview"):
            return
        from weaveengine.fabrication import COLORS, limits, describe_change
        settings = self.settings()
        count = len(self.design.board.layers) + len(self.design.board.unrouted) if self.design else 2
        try:
            low, high = limits(settings, count), limits(settings, count, recommended=True)
            lines = [f"Máscara {COLORS[settings.solder_mask_color]} · {settings.copper_weight} · {count} " + ("camada" if count == 1 else "camadas"),
                     "Bom = alvos conservadores do projeto. Razoável = limites publicados. Ruim = abaixo dos limites.",
                     "Valores em mm — Bom / limite Razoável:",
                     f"Trilhas: {high.trace_width:g} / {low.trace_width:g}; afastamento: {high.clearance:g} / {low.clearance:g}",
                     f"Vias (diâmetro/furo): {high.via_diameter:g}/{high.via_drill:g} / {low.via_diameter:g}/{low.via_drill:g}",
                     f"Espaço entre pads para manter ponte de máscara: {high.mask_pad_gap:g} / {low.mask_pad_gap:g}",
                     "A máscara não altera as regras elétricas. A classificação local é parcial; confirmar os Gerbers no JLCDFM."]
            if self.design:
                preview = copy.deepcopy(self.design)
                settings.apply_rules(preview)
                differences = preview.fabrication.get("changes", [])
                if differences:
                    lines += ["Diferenças em relação ao DSN — escolha acima manter originais ou usar JLCPCB:"]
                    lines += [describe_change(c) for c in differences]
                elif settings.fabrication_profile == "original":
                    lines += ["Regras originais selecionadas. O perfil JLCPCB não será aplicado."]
            self.dfm_preview.setText("\n".join(lines))
        except ValueError as error:
            self.dfm_preview.setText(str(error))

    def show_dfm_report(self, dfm):
        if not dfm:
            self.dfm_result.setText("Última execução: ainda não há resultado DFM.")
            return
        from weaveengine.fabrication import COLORS, GRADES
        lines = [f"Última execução — DFM {dfm['label']} (parcial), máscara {COLORS[dfm['solder_mask_color']]}",
                 f"Conexões: {dfm.get('routed', 0)}/{dfm.get('connections', 0)}. "
                 + ("DFM informativo." if dfm.get("advisory") else
                    "Itens verificados aceitos." if dfm['accepted_checked_items'] else "Fora da exigência selecionada.")]
        for item in dfm["items"]:
            if item["grade"] != "good":
                grade = GRADES[item["grade"]]
                origin = ""
                if dfm.get("advisory"):
                    if item["grade"] == "bad":
                        grade = "Abaixo de Razoável"
                    origin = {"original": " · arquivo original", "generated": " · cobre gerado"}.get(item.get("origin"), "")
                lines.append(f"{grade}{origin} — {item['item']}: {item['measured_mm']:.4f} mm "
                             f"(mínimo {item['minimum_mm']:g}; alvo Bom {item['target_mm']:g}).")
        if dfm.get("advisory"):
            located = sum(map(len, dfm.get("generated_findings", {}).values()))
            if located:
                lines.append(f"{located} ocorrências de cobre gerado localizadas no relatório.")
        lines += dfm.get("problems", [])
        lines += ["Pendente: " + line for line in dfm["pending"]]
        self.dfm_result.setText("\n".join(lines))

    @staticmethod
    def _detected_label(name: str, detected: dict | None, board: str) -> QLabel:
        """What the open board gives for this rule, or a warning that it gives nothing."""
        if detected is None:
            label = QLabel("Open a board to see the value it gives")
        else:
            value, source = detected[name]
            if value is None:
                label = QLabel(f"⚠ Not detected in {board}: {source}")
                label.setStyleSheet("color: palette(window-text); font-weight: bold;")
            else:
                label = QLabel(f"Detected in {board}: {value:g} mm, {source}")
        label.setWordWrap(True)
        return label

    @staticmethod
    def _spin(whole: bool, minimum: float = 0):
        if whole:
            spin = QSpinBox()
            spin.setRange(int(minimum), 100000)
        else:
            spin = QDoubleSpinBox()
            spin.setDecimals(3)
            spin.setRange(minimum, 1000.0)
            spin.setSingleStep(0.05)
        return spin

    def _automatic_row(self, form, name: str, label: str, description: str, whole: bool) -> None:
        """A switch for "let the program decide" and the number used otherwise (stored as 0 = automatic)."""
        text, manual = AUTOMATIC[name]
        text = {"time_limit": "Sem limite", "edge_clearance": "Usar regra importada, quando disponível"}.get(
                    name, "Usar valor importado" if name in RULES else text)
        auto = QCheckBox(text)
        spin = self._spin(whole, minimum=1 if whole else 0.001)
        spin.setMaximumWidth(160)
        spin.setValue(manual)
        auto.toggled.connect(lambda on: spin.setEnabled(not on))
        container = QWidget()
        container.setObjectName(name)
        row = QHBoxLayout(container)
        row.setContentsMargins(0, 0, 0, 0)
        row.addWidget(auto, 1)
        row.addWidget(spin)
        form.addRow(label, container)
        self.controls[name] = container

        def write(value):
            auto.setChecked(value == 0)
            spin.setEnabled(value != 0)
            if value:
                spin.setValue(value)

        self.readers[name] = lambda: 0 if auto.isChecked() else spin.value()
        self.writers[name] = write

    def restore_defaults(self) -> None:
        self.load(Settings.new_project())

    def _local_rules_choices(self):
        good = self.controls["require_good_dfm"]
        local = self.controls["relaxamento_congestionado"]
        if good.isChecked() and local.isChecked():
            local.setChecked(False)
        active = local.isChecked()
        good.setEnabled(not active)
        local.setEnabled(not good.isChecked())
        for item in self.local_rule_rows:
            if item is not None:
                item.setVisible(active)

    def load(self, settings: Settings) -> None:
        self._loading = True
        try:
            for name, write in self.writers.items():
                write(getattr(settings, name))
        finally:
            self._loading = False
        self._local_rules_choices()
        self._execution_mode_changed()
        self._update_interactions()
        self._dfm_preview()

    def settings(self) -> Settings:
        out = Settings()
        for name, read in self.readers.items():
            value = (copy.deepcopy(read()) if name in ("layer_policies", "native_regions", "relaxamento_correntes")
                     else type(getattr(out, name))(read()))
            setattr(out, name, value)
        return out


class MainWindow(ManualHost, QMainWindow):
    def __init__(self, settings_path: str | None = None):
        super().__init__()
        self.setWindowTitle(f"Astra · Modelo 41 · Roteamento assistido — WeaveEngine {__version__}")
        self._pending_editor = False
        self._editing = False
        self.resize(1400, 900)
        self.interactive = True  # False in the self-test: no dialogs that wait for a click
        self.settings_path = settings_path or default_path()
        self.global_settings_path = self.settings_path
        self.settings = Settings.load(self.settings_path)
        self.dsn_path = None
        self.design = None       # as read from the file (shown before routing)
        self.routed_design = None  # as routed (rules applied), for export
        self.routed_settings = None
        self.result = None
        self._ses_checkpoint = None
        self._route_close_pending = False
        self._showing_saved = False
        self._stopping = False
        self.want = None
        self.job = None
        self.native_job = None
        self.native_report = None
        self._native_close_pending = False
        self.started = 0.0
        self.tracker = None
        self.execution = None
        self.resources = None
        self.variants: dict[int, dict] = {}
        self.previous: dict[int, set] = {}
        self.shown_variant = None
        self.snapshots_seen = 0
        self.accel_status = None

        self.view = BoardView()
        self.main_tabs = QTabWidget()
        _readable_tabs(self.main_tabs)
        self.main_tabs.addTab(self.view, "Placa e progresso")
        self.setCentralWidget(self.main_tabs)
        self._build_actions()
        self._build_panel()
        self.configuration = SettingsDialog(self.settings, self.settings_path, self, embedded=True)
        self.configuration.saved.connect(self.save_project_configuration)
        self.main_tabs.addTab(self.configuration, "Configuração do roteamento")
        from weaveengine.live_tab30 import LiveTab
        self.live_tab = LiveTab(self)
        from weaveengine.opencode_view308 import OpenCodePanel
        self.openc_panel = OpenCodePanel(self)
        self.live_tab.layout().insertWidget(1, self.openc_panel)
        self.live_index = self.main_tabs.addTab(self.live_tab, "IA ao vivo")
        self.live_tab.sessionCount.connect(self._live_count)
        from weaveengine.assist_view36 import AssistancePanel
        self.assistance36 = AssistancePanel(self)
        self.main_tabs.addTab(self.assistance36, "Assistência")
        from weaveengine.donations import DonationTab
        self.donation_tab = DonationTab()
        self.main_tabs.addTab(self.donation_tab, "Doações")
        self.main_tabs.currentChanged.connect(self._live_mode)
        self._apply_gpu()

        self.timer = QTimer(self)
        self.timer.timeout.connect(self.pump)
        self.timer.start(40)
        # The compiled-kernel check can take about ten seconds the very first
        # time (it compiles): do it off the GUI thread and show the outcome.
        self.banner.setText("Checking the compiled kernels…")
        self.banner.setStyleSheet("background: #444; color: white; padding: 6px;")
        self.banner.show()
        threading.Thread(target=self._check_accel, daemon=True).start()

    # -- construction -----------------------------------------------------------
    def _live_count(self, count):
        self.main_tabs.setTabText(self.live_index, f"IA ao vivo  •  {count}" if count else "IA ao vivo")

    def _live_mode(self, index):
        local = self.main_tabs.widget(index) in (self.view, self.configuration)
        if index == self.live_index:
            self._sync_live_local()
        self.main_toolbar.setVisible(local)
        self.routing_dock.setVisible(local)

    def _sync_live_local(self):
        if self.design is None:
            return
        cp = self._ses_checkpoint
        source = self.design if cp is None else cp
        identity = (id(source), id(self.design), id(cp[1]) if cp else None)
        if getattr(self, "_live_identity", None) == identity:
            return
        self._live_identity = identity
        self.live_tab.set_local(cp or (self.design, None), self.dsn_path)
        self.openc_panel.local_changed()

    def _build_actions(self) -> None:
        bar = self.addToolBar("Main")
        self.main_toolbar = bar
        bar.setMovable(False)

        def action(text, slot, shortcut=None, enabled=True, tip=""):
            act = QAction(text, self)
            act.setToolTip(tip + (f"  ({shortcut})" if shortcut else ""))
            # Keyboard shortcuts still fire for hidden toolbars. Never send an
            # operation to the operator's board from a non-routing tab.
            def trigger(checked=False):
                if self.main_tabs.currentWidget() in (self.view, self.configuration):
                    slot()
            act.triggered.connect(trigger)
            if shortcut:
                act.setShortcut(QKeySequence(shortcut))
            act.setEnabled(enabled)
            bar.addAction(act)
            return act

        self.act_open = action("Abrir placa…", self.open_dialog, "Ctrl+O", tip="Selecione a placa que será roteada. Confira as camadas e as regras após abrir.")
        self.act_route = action("Rotear", self.route, "Ctrl+R", False, tip="Inicie o roteamento ou retome a busca salva quando disponível.")
        self.act_recovery40 = action("Recuperação intensiva", self.recover40, "Ctrl+Alt+R", False,
                                     tip="Resolva uma pendência de cada vez sobre o resultado validado.")
        self.act_manual = action("Controle manual", self.control_manual, "Ctrl+M", False,
                                 tip="Edite o cobre de uma placa EasyEDA ou pause a busca no último checkpoint.")
        self.act_organize = action("Otimizar roteamento existente", self.optimize_existing, "Ctrl+Alt+O", False,
                                   tip="Reorganize o cobre validado sem executar a busca. Para centralizar nos corredores, use 45°, Simplificar curvas, Barramentos e repulsão acima de zero.")
        self.act_restart = action("Iniciar do zero", self.restart, "Ctrl+Shift+R", False, tip="Descartar a retomada e executar novamente a partir do DSN original")
        self.act_stop = action("Parar", self.stop, "Ctrl+.", False, tip="Parar e preservar o último checkpoint validado para retomar depois")
        bar.addSeparator()
        self.act_ses = action("Export SES…", self.export_ses_dialog, "Ctrl+E", False, tip="Salve as trilhas em uma sessão Specctra para importar no programa de desenho da placa.")
        self.act_native = action("Exportar KiCad…", self.export_native_dialog, None, False,
                                 tip="Criar uma nova cópia KiCad, preencher os planos e executar DRC. Requer o .kicad_pcb de mesmo nome junto ao DSN.")
        self.act_native.setVisible(features.NATIVE_INTEGRATIONS_ENABLED)
        self.act_svg = action("Export SVG…", self.export_svg_dialog, None, False, tip="Salve uma imagem vetorial do resultado para inspeção visual.")
        self.act_mcp = action("OpenCode…", lambda: self.openc_panel.manage(), "Ctrl+Alt+M",
                              tip="Conectar uma cópia validada ao OpenCode aberto, atualizar ou desconectar.")
        bar.addSeparator()
        self.act_settings = action("Settings…", self.edit_settings, "Ctrl+,", tip="Ajuste as opções da próxima execução e confira os avisos de interação.")
        self.act_fit = action("Zoom to Fit", self.view.fit, "Ctrl+0", tip="Enquadre a placa inteira. Use a roda para ampliar e arraste para deslocar.")
        bar.addSeparator()
        self.act_about = action("About", self.about, tip="Consulte a versão, a licença e os créditos do roteador.")

    def _build_panel(self) -> None:
        panel = QWidget()
        col = QVBoxLayout(panel)
        self.banner = QLabel()
        self.banner.setWordWrap(True)
        self.banner.hide()
        col.addWidget(self.banner)

        self.board_label = QLabel("No board loaded. Open a Specctra DSN file to begin.")
        self.board_label.setWordWrap(True)
        col.addWidget(self.board_label)

        self.pass_label = QLabel("")
        self.phase_label = QLabel("")
        self.progress = QProgressBar()
        self.progress.setRange(0, 1000)
        self.time_label = QLabel("")
        self.time_label.setWordWrap(True)
        for w in (self.pass_label, self.progress, self.phase_label, self.time_label):
            col.addWidget(w)

        grid = QGridLayout()
        self.stats: dict[str, QLabel] = {}
        for row, (key, text) in enumerate([("routed", "Connections routed"), ("open", "Still open"), ("vias", "Vias"),
                                           ("rounds", "Rip-up rounds"), ("overflow", "Over-full gates"),
                                           ("length", "Trace length"), ("layers", "Wires per layer"),
                                           ("changed", "Just placed / rerouted"),
                                           ("showing", "Showing"), ("race", "Variants (open)")]):
            grid.addWidget(QLabel(text), row, 0)
            self.stats[key] = QLabel("–")
            self.stats[key].setWordWrap(True)
            grid.addWidget(self.stats[key], row, 1)
        col.addLayout(grid)

        self.layer_box = QHBoxLayout()
        col.addLayout(self.layer_box)

        show = QHBoxLayout()
        self.outline_box = QCheckBox("Outlines")
        self.outline_box.setToolTip("Mostre os contornos dos componentes sem alterar as rotas.")
        self.outline_box.setChecked(self.settings.show_outlines)
        self.outline_box.toggled.connect(self._toggle_outlines)
        self.name_box = QCheckBox("Names")
        self.name_box.setToolTip("Mostre os identificadores dos componentes para localizá-los na placa.")
        self.name_box.setChecked(self.settings.show_names)
        self.name_box.toggled.connect(self._toggle_names)
        show.addWidget(self.outline_box)
        show.addWidget(self.name_box)
        col.addLayout(show)
        self.view.show_outlines, self.view.show_names = self.settings.show_outlines, self.settings.show_names

        self.selection_label = QLabel("Click a trace, a pad or a part to see what it is.\nScroll to zoom, right-drag to pan.")
        self.selection_label.setWordWrap(True)
        self.selection_label.setTextInteractionFlags(Qt.TextSelectableByMouse)
        self.selection_label.setStyleSheet("background: #20242a; color: #e6e6e6; padding: 6px; border-radius: 4px;")
        col.addWidget(self.selection_label)
        self.view.selected.connect(self.show_selection)

        self.log = QPlainTextEdit()
        self.log.setReadOnly(True)
        self.log.setMaximumBlockCount(2000)
        col.addWidget(self.log, 1)

        dock = QDockWidget("Routing", self)
        self.routing_dock = dock
        dock.setWidget(panel)
        dock.setFeatures(QDockWidget.NoDockWidgetFeatures)
        dock.setMinimumWidth(340)
        self.addDockWidget(Qt.RightDockWidgetArea, dock)

    def say(self, text: str) -> None:
        self.log.appendPlainText(text)

    def _apply_gpu(self) -> None:
        """Turns graphics-card drawing on or off as the settings say, safely.
        A bad driver can take the whole program down the moment it draws, where
        nothing can be caught. So a marker file beside the settings says "being
        tried" until a few seconds of drawing have gone by; found at start, the
        last try did not survive, and the setting is switched off with a note."""
        settings, marker = self.settings, self.settings_path + ".gpu-being-tried"

        def mark(on: bool) -> None:
            try:
                if on:
                    open(marker, "w").close()
                elif os.path.exists(marker):
                    os.remove(marker)
            except OSError:
                pass

        if settings.gpu_drawing and os.path.exists(marker):
            settings.gpu_drawing = False
            try:
                settings.save(self.settings_path)
            except OSError:
                pass
            self.say("Drawing with the graphics card was switched off: the program did not survive the last attempt.")
        mark(False)
        if not settings.gpu_drawing:
            self.view.draw_on_gpu(False)
            return
        mark(True)
        why = self.view.draw_on_gpu(True)
        if why:
            mark(False)
            self.say(f"Drawing with the graphics card is not available here ({why}); using the ordinary drawing.")
        else:
            QTimer.singleShot(3000, lambda: mark(False))

    def _toggle_outlines(self, on: bool) -> None:
        self.view.set_outlines_visible(on)
        self._remember(show_outlines=on)

    def _toggle_names(self, on: bool) -> None:
        self.view.set_names_visible(on)
        self._remember(show_names=on)

    def _remember(self, **values) -> None:
        for name, value in values.items():
            setattr(self.settings, name, value)
            if hasattr(self, "configuration"):
                self.configuration.writers[name](value)
        try:
            self.settings.save(self.settings_path)
        except (OSError, ValueError):
            pass  # a view preference that cannot be saved is not worth interrupting for

    def show_selection(self, info) -> None:
        if not info:
            self.selection_label.setText("Nothing there. Click a trace, a pad or a part.")
            return
        order = {"trace": ["net", "layer", "length", "width", "from", "to", "net total"],
                 "pad": ["name", "net", "part", "layers", "size"], "via": ["name", "net", "layers", "size"],
                 "part": ["name", "value", "footprint", "side", "position", "rotation", "pads"]}[info["kind"]]
        rows = "".join(f"<tr><td style='color:#9aa'>{key}&nbsp;&nbsp;</td><td>{info[key]}</td></tr>" for key in order if info.get(key))
        self.selection_label.setText(f"<b>{info['kind'].capitalize()}</b><table>{rows}</table>")

    # -- compiled kernels -----------------------------------------------------
    def _check_accel(self) -> None:
        self.accel_status = accel.check()  # never raises

    def _show_accel(self) -> None:
        status = self.accel_status
        if status.compiled:
            self.banner.setText(status.message + (f" (compiled in {status.seconds:.0f} s)" if status.seconds > 3 else ""))
            self.banner.setStyleSheet("background: #1f3d2a; color: #b7e4c7; padding: 6px;")
        else:
            self.banner.setText(status.warning.replace("WARNING: ", "⚠ "))
            self.banner.setStyleSheet("background: #7a1f1f; color: white; padding: 8px; font-weight: bold;")
            self.say(status.warning)
        self.banner.show()
        self._accel_shown = True

    # -- board ------------------------------------------------------------------
    def open_dialog(self) -> None:
        path, _ = QFileDialog.getOpenFileName(self, "Abrir placa ou projeto", os.path.dirname(self.dsn_path or ""), "Placas e projetos (*.dsn *.eprj2 *.epro2);;Specctra DSN (*.dsn);;EasyEDA Pro (*.eprj2 *.epro2)")
        if path:
            self.statusBar().showMessage("Carregando placa…")
            self.statusBar().repaint()
            QApplication.setOverrideCursor(Qt.WaitCursor)
            try:
                self.open(path)
            finally:
                QApplication.restoreOverrideCursor()
                self.statusBar().clearMessage()

    def open(self, path: str) -> bool:
        if self.native_job is not None or (self.job is not None and self.job.running()):
            return False
        if str(path).lower().endswith((".eprj2", ".epro2")) and not getattr(path, "uid", None):
            from pathlib import Path
            import sqlite3
            from cryptography.exceptions import InvalidTag
            from weaveengine.io.easyeda_project import read_project
            from weaveengine.easyeda_view import ProjectViewer
            try:
                revision, boards = read_project(path)
                from weaveengine.io.easyeda_routing import ProjectBoard
                if len(boards) == 1:
                    return self.open(ProjectBoard.select(path,boards[0].uid,revision))
                viewer = ProjectViewer(Path(path), revision, boards, self)
                viewer.setWindowModality(Qt.WindowModal)
                def load_for_routing(index, redo):
                    source = ProjectBoard.select(path, boards[index].uid, revision)
                    if self.open(source):
                        viewer.close()
                        viewer.deleteLater()
                        self.project_viewer = None
                viewer.routing_requested.connect(load_for_routing)
            except (sqlite3.Error, InvalidTag, OSError, EOFError, KeyError, TypeError, ValueError, IndexError) as error:
                message = f"Falha ao ler projeto EasyEDA: {error or type(error).__name__}"
                self.say(message)
                if self.interactive:
                    QMessageBox.warning(self, "Inspeção EasyEDA", message)
                return False
            if getattr(self, "project_viewer", None) is not None:
                self.project_viewer.deleteLater()
            self.project_viewer = viewer
            viewer.show()
            return True
        try:
            if getattr(path, "uid", None):
                config = project_path(path)
                opening = Settings.load(config if os.path.exists(config) else self.global_settings_path)
                design = read_dsn(path, easyeda_planos=opening.easyeda_planos)
            else:
                design = read_dsn(path)
        except (OSError, ValueError) as error:
            if self.interactive:
                QMessageBox.critical(self, "Cannot open the file", str(error))
            self.say(f"Cannot open {path}: {error}")
            return False
        self.stop()
        self._ses_checkpoint = None
        self.dsn_path, self.design, self.result, self.routed_design = path, design, None, None
        self._showing_saved = False
        self.act_ses.setText("Salvar resultado EasyEDA…" if getattr(path,"uid",None) else "Export SES…")
        self.settings_path = project_path(path)
        self.settings = Settings.load(self.settings_path if os.path.exists(self.settings_path) else self.global_settings_path)
        if warning := getattr(self.settings, "load_warning", None):
            self.say(warning)
        if self.interactive and not os.path.exists(self.settings_path):
            from dataclasses import replace
            from weaveengine.fabrication import describe_change
            proposed = replace(self.settings, fabrication_profile="jlcpcb")
            preview = copy.deepcopy(design)
            try:
                proposed.apply_rules(preview, path)
                changes = preview.fabrication.get("changes", [])
            except ValueError:
                changes = []  # configuration validation explains incompatible parameters
            if changes:
                dialog = QMessageBox(self)
                dialog.setWindowTitle("Regras do arquivo e perfil JLCPCB")
                dialog.setText("O perfil JLCPCB recomendado difere das regras gerais importadas.")
                dialog.setInformativeText("\n".join(describe_change(c) for c in changes)
                                          + "\nAs regras específicas das redes serão preservadas. Ajuste cor, cobre e limites na aba DFM.")
                use_profile = dialog.addButton("Usar JLCPCB", QMessageBox.AcceptRole)
                dialog.addButton("Manter originais", QMessageBox.RejectRole)
                dialog.setDefaultButton(use_profile)
                dialog.exec()
                self.settings.fabrication_profile = "jlcpcb" if dialog.clickedButton() == use_profile else "original"
                try:
                    self.settings.save(self.settings_path)
                except OSError as error:
                    self.say(f"Não foi possível guardar a escolha de regras: {error}")
        self.configuration.set_context(self.settings, self.settings_path, *self._detected(), design=design)
        self.outline_box.setChecked(self.settings.show_outlines)
        self.name_box.setChecked(self.settings.show_names)
        board = design.board
        self.view.set_board(board)
        nets = board.nets()
        connections = sum(len(p) - 1 for p in nets.values())
        self.board_label.setText(f"<b>{os.path.basename(path)}</b><br>{len(board.layers)} layers, {len(board.pads)} pads, "
                                 f"{len(nets)} redes de trilha, {connections} ligações entre seus pads")
        self.say(f"Opened {path}")
        if getattr(path, "uid", None):
            self.board_label.setText(self.board_label.text() + " · " + design.name)
            self.say(design.dropped_wiring)
        if self.settings.fabrication_profile == "jlcpcb":
            self.say("Perfil JLCPCB selecionado. Compare as diferenças em Configuração do roteamento > DFM; "
                     "a opção Manter regras originais preserva as regras do arquivo.")
        for text in undetected(detected_rules(design, path), self.settings):
            self.say(f"  ⚠ {text}. Set it in Settings, Rules")
        if board.plane_nets:
            self.say(f"  {len(board.plane_nets)} nets have a copper plane and will not be routed: "
                     + ", ".join(sorted(design.net_names[n] for n in board.plane_nets)))
        while self.layer_box.count():
            old = self.layer_box.takeAt(0).widget()
            old.hide()
            old.deleteLater()
        for i, name in enumerate(board.layers):
            box = QCheckBox(name)
            box.setChecked(True)
            box.setStyleSheet(f"color: {LAYER_COLORS[i % len(LAYER_COLORS)]};")
            box.toggled.connect(lambda on, layer=i: self.view.set_layer_visible(layer, on))
            self.layer_box.addWidget(box)
        self.heat_select = QComboBox()
        self.heat_select.addItems(board.layers)
        self.heat_select.setToolTip("Camada do campo de repulsão")
        self.heat_select.currentIndexChanged.connect(self.view.show_heat)
        self.heat_select.hide()
        self.layer_box.addWidget(self.heat_select)
        centre = {p.pad_id: p.centre for p in board.pads}
        from weaveengine.plan.context import spanning_pairs
        air = [(centre[a], centre[b]) for pads in nets.values() for a, b, _ in spanning_pairs(pads, centre)]
        self.view.show_routing([], air)
        for key in self.stats:
            self.stats[key].setText("–")
        self.stats["open"].setText(str(connections))
        self.progress.setValue(0)
        self.pass_label.setText("")
        self.phase_label.setText("")
        self.time_label.setText("")
        self.main_tabs.setCurrentWidget(self.view)
        self.act_svg.setEnabled(False)
        self._pending_editor = False
        self._restore_saved(include_manual=True)
        self._idle()
        return True

    # -- routing ----------------------------------------------------------------
    def _restore_saved(self, *, include_manual=False):
        from weaveengine import saved_checkpoint
        from weaveengine.resume import compatible_settings
        try:
            stored = None
            if include_manual and getattr(self.dsn_path, "uid", None):
                from weaveengine.manual_session30 import load_manual
                try:
                    stored = load_manual(self.dsn_path)
                except Exception as exc:
                    self.say(f"Edição manual indisponível — {exc}")
            if stored is None:
                stored = saved_checkpoint.load(self.dsn_path)
        except Exception as error:
            self.say(f"Não foi possível retomar o checkpoint desta placa: {error}")
            return False
        if stored is None:
            return False
        design, result, settings, want = stored
        if compatible_settings(self.settings) != compatible_settings(settings):
            if not self.interactive or QMessageBox.question(
                    self, "Retomar roteamento salvo",
                    f"Há um checkpoint com {result.stats['routed']} ligações validadas. "
                    "Deseja usar as regras daquela execução para retomá-lo?",
                    QMessageBox.Yes | QMessageBox.No, QMessageBox.No) != QMessageBox.Yes:
                self.say("O checkpoint com as regras da execução anterior continua salvo no disco.")
                return False
            from dataclasses import replace
            self.settings = replace(self.settings, **compatible_settings(settings))
            self.configuration.set_context(self.settings, self.settings_path, *self._detected(), design=design)
        self._ses_checkpoint = stored
        self._showing_saved = True
        self.routed_design, self.result, self.routed_settings, self.want = stored
        self.view.use_rules(design.board.rules)
        if result.stats.get("manual30"):
            self.say(f"Edição manual reaberta · {result.stats['routed']}/{result.stats['connections']} ligações. "
                     "Use Controle manual ou prossiga com o cobre fixo em uma cópia.")
            return True
        self.say(f"Checkpoint recuperado do disco: {result.stats['routed']}/{result.stats['connections']} "
                 "ligações validadas. Clique em Retomar para continuar.")
        return True

    def restart(self) -> None:
        """Takes every trace out and routes the board from nothing."""
        if self.native_job is not None or (self.job is not None and self.job.running()):
            return
        if getattr(self.result, "stats", {}).get("manual30") and self.interactive:
            if QMessageBox.question(self, "Iniciar do zero",
                    "A nova busca partirá da placa de origem, sem as edições manuais. "
                    "Escolha Continuar automático para preservar essas trilhas na busca. Iniciar do zero?",
                    QMessageBox.Yes | QMessageBox.Cancel, QMessageBox.Cancel) != QMessageBox.Yes:
                return
        before, checkpoint, job = self.result, self._ses_checkpoint, self.job
        self.result = None
        self.route()
        if getattr(before, "stats", {}).get("manual30") and (not self.job or self.job is job):
            self.result, self._ses_checkpoint = before, checkpoint
            self._idle()

    def optimize_existing(self):
        if not self.result or self.result.kept is None or not self.result.board.native_easyeda:
            return
        self.route(geometry_only=True)

    def route(self, *, geometry_only=False) -> None:
        """Routes the board; if it is routed already, goes on from that routing and tries to better it."""
        if self.dsn_path is None or self.native_job is not None or (self.job is not None and self.job.running()):
            return
        if not self.configuration.validate_configuration():
            self.main_tabs.setCurrentWidget(self.configuration)
            return
        if self.configuration.settings() != self.settings:
            if not self.save_project_configuration(self.configuration.settings()):
                return
        if getattr(self.result, "stats", {}).get("manual30"):
            if not geometry_only:
                self._route_after_manual()
            return
        if geometry_only:
            if not self.result or self.result.kept is None:
                self.say("Reabra o checkpoint compatível para otimizar.")
                return
            if self.settings.native_plane_validation:
                self.say("O modo de otimização independente exige validação interna dos planos.")
                return
            if not (self.settings.execution_mode == "phased" and self.settings.acabamento
                    and self.settings.humanizacao and self.settings.optimization_time_limit > 0):
                self.say("Ative o modo por fases, acabamento e humanização e informe o tempo de otimização.")
                return
        status = self.accel_status
        if status is not None and not status.compiled and self.interactive:
            answer = QMessageBox.warning(self, "Compiled kernels unavailable", status.warning + "\n\nRoute anyway?",
                                         QMessageBox.Yes | QMessageBox.Cancel, QMessageBox.Cancel)
            if answer != QMessageBox.Yes:
                return
        improving = self.result is not None and self.result.kept is not None
        self.variants, self.shown_variant, self.previous = {}, None, {}
        self.snapshots_seen = 0
        # The time this board took with these settings before, if it is on record: the best estimate there is.
        self.timings = Timings(os.path.join(os.path.dirname(os.path.abspath(self.settings_path)), "timings.json"))
        try:  # (going on from a routing takes another time than routing: it is not on that record)
            self.run_key = None if improving else Timings.key(self.dsn_path, {k: v for k, v in asdict(self.settings).items()
                                                                              if k not in ("show_outlines", "show_names", "gpu_drawing")})
        except OSError:
            self.run_key = None
        self.started = time.time()
        self.execution = None
        self.resources = None
        self.statusBar().clearMessage()
        legacy_limit = self.settings.time_limit if self.settings.execution_mode == "legacy" else 0
        self.tracker = Estimator(self.started, self.timings.last(self.run_key) if self.run_key else None,
                                 self.started + 60.0 * legacy_limit if legacy_limit > 0 else None)
        self._stopping = False
        if not improving:
            self._ses_checkpoint = None
        self.view.heat.clear()
        if hasattr(self, "heat_select"):
            self.view.show_heat(self.heat_select.currentIndex())
            self.heat_select.hide()
        state = self.result.kept if improving else None
        if geometry_only:
            from weaveengine.session import organization_state
            state = organization_state(self.result)
        self.job = Job(self.dsn_path, self.settings, state)
        try:
            from weaveengine.saved_checkpoint import begin
            self._completion41 = None
            self._completion_ready_at = None
            if self.interactive and not geometry_only and self.settings.execution_mode == "phased":
                self.job.enable_questions()
            self.job.checkpoint_owner = begin(self.dsn_path)
            self.job.start()
            self._showing_saved = False
        except Exception as error:
            self.job = None
            self.phase_label.setText("Falha ao iniciar o roteamento")
            self.say(f"Falha ao iniciar o processo de roteamento: {error}")
            self._idle()
            return
        self.say("Organizando o cobre validado sem nova busca." if geometry_only else "Retomando o último checkpoint validado. A reconstrução das camadas e do diário pode levar alguns minutos."
                 if improving else "Roteamento iniciado.")
        self.act_route.setEnabled(False)
        self.act_recovery40.setEnabled(False)
        self.act_mcp.setEnabled(False)
        self.act_manual.setEnabled(bool(getattr(self.dsn_path, "uid", None)) and self.settings.execution_mode == "phased")
        self.act_manual.setText("Pausar e editar")
        self.act_manual.setToolTip("Pare a busca com segurança e edite o último checkpoint validado.")
        self.act_restart.setEnabled(False)
        self.act_organize.setEnabled(False)
        self.act_stop.setEnabled(True)
        self.act_open.setEnabled(False)
        self.act_settings.setEnabled(False)
        self.configuration.setEnabled(False)
        self.act_ses.setEnabled(False)
        self.act_native.setEnabled(False)
        self.act_svg.setEnabled(False)
        self.progress.setRange(0, 1000)
        self.progress.setValue(0)
        self.phase_label.setText("Reconstruindo a topologia do checkpoint…" if improving else "Iniciando o roteamento…")

    def recover40(self):
        if self.native_job is not None or (self.job and self.job.running()) or not self._ses_checkpoint:
            return
        from weaveengine.intensive_view40 import configure
        configure(self)

    def _dismiss_completion(self):
        box = getattr(self, "_question41", None)
        self._question41 = None
        if box is not None:
            box.close()
            box.deleteLater()

    def _completion_event(self, event):
        action = event["action"]
        text = event.get("text", "")
        self._completion_ready_at = event.get("ready_at") if action == "waiting" else None
        if action in ("ask", "dismiss", "declined", "switch", "started", "finished", "error"):
            self._dismiss_completion()
        if action == "ask":
            if self._stopping or not self.interactive or not self.job or not self.job.running():
                return
            job, token = self.job, event["token"]
            box = self._question41 = QMessageBox(self)
            box.setWindowTitle("Astra · Modo completude")
            box.setIcon(QMessageBox.Question)
            box.setTextFormat(Qt.PlainText)
            box.setText("Entrar no modo completude?")
            box.setInformativeText(text)
            yes = box.addButton("Iniciar recuperação", QMessageBox.AcceptRole)
            no = box.addButton("Não nesta execução", QMessageBox.RejectRole)
            box.setDefaultButton(no)
            box.setEscapeButton(no)
            def answered(_):
                if self._question41 is box:
                    self._question41 = None
                    if self.job is job and not self._stopping:
                        job.answer_completion(token, box.clickedButton() is yes)
                    box.deleteLater()
            box.finished.connect(answered)
            # Do not run a nested Qt event loop. The worker can improve the
            # checkpoint, invalidate this question or finish while it is open.
            box.setWindowModality(Qt.NonModal)
            box.show()
        elif action in ("switch", "started", "progress", "accepted"):
            self._completion41 = text or "Recuperando uma ligação por vez"
            state = self.execution
            if state is not None:
                state.update({k: event[k] for k in ("valid", "total") if k in event})
                if event.get("remaining_seconds") is not None:
                    state["until"] = time.monotonic() + max(0, event["remaining_seconds"])
        elif action in ("error", "finished"):
            self._completion41 = None
        if text and action != "progress":
            self.say(text)

    def stop(self) -> None:
        self._dismiss_completion()
        if self.native_job is not None:
            self.native_job["cancel"].set()
            self.act_stop.setEnabled(False)
            self.phase_label.setText("Cancelando exportação KiCad…")
            return
        if self.job is not None and self.job.running():
            self._stopping = True
            self.act_manual.setEnabled(False)
            self.act_ses.setEnabled(self._ses_checkpoint is not None)
            if self.settings.execution_mode == "phased":
                self.job.request_stop()
                self.act_stop.setEnabled(False)
                self.say("Parando a execução e validando o último resultado preservado.")
                self.phase_label.setText("Parando · preservando resultado")
            else:
                self.job.cancel()
                self.job = None
                self.say("Roteamento interrompido.")
                self._restore_saved()
                if self._ses_checkpoint is None:
                    self.say("Nenhum lote validado disponível para exportação.")
                self._idle()

    def _idle(self) -> None:
        """No run is going: the buttons, and the routing there is (if a run to better it was stopped or failed, it stands)."""
        routed = self.result is not None
        self.progress.setRange(0, 1000)
        resumable = routed and self.result.kept is not None
        self.act_route.setText("Retomar" if resumable else ("Rotear novamente" if routed else "Rotear"))
        self.act_route.setToolTip(("Retomar o último checkpoint validado da busca; otimizações geométricas posteriores serão refeitas" if resumable else
                                  "Executar as metas de busca e otimização configuradas") + "  (Ctrl+R)")
        self.act_route.setEnabled(self.dsn_path is not None)
        self.act_restart.setEnabled(routed)
        self.act_organize.setEnabled(resumable and getattr(getattr(self.result, "board", None), "native_easyeda", False))
        self.act_native.setEnabled(features.NATIVE_INTEGRATIONS_ENABLED and routed and self.routed_design is not None and
                                   (getattr(self.result, "native_proof", None) is not None or self._native_source() is not None))
        if routed:
            self._show(self.result)
            if self._showing_saved:
                valid = self.result.stats["routed"]
                total = self.result.stats["connections"]
                self.progress.setValue(round(1000 * valid / total) if total else 1000)
                self.stats["showing"].setText("Checkpoint validado")
                self.phase_label.setText(f"Checkpoint salvo · {valid}/{total} ligações válidas")
            self.act_svg.setEnabled(True)
        self.act_ses.setEnabled(self._ses_checkpoint is not None)
        self.act_stop.setEnabled(False)
        self.act_open.setEnabled(True)
        self.act_settings.setEnabled(True)
        self.configuration.setEnabled(True)
        self._manual_idle()
        stats = getattr(self.result, "stats", {})
        self.act_recovery40.setEnabled(bool(self._ses_checkpoint and routed and
            getattr(self.dsn_path,"uid",None) and stats.get("final_drc_ok") and
            stats.get("final_accepted") and stats.get("routed",0)<stats.get("connections",0)
            and not getattr(self.result,"native_proof",None)))
        self._sync_live_local()

    def pump(self) -> None:
        """Timer tick: show the kernel check once it is in, and handle job events."""
        if self.native_job is not None:
            self._pump_native()
            return
        if self.accel_status is not None and not getattr(self, "_accel_shown", False):
            self._show_accel()
        if self.job is None:
            return
        draw = None
        for event in self.job.poll():
            kind = event["type"]
            if kind == "status":
                if not event["compiled"]:
                    self.say(event["warning"])
            elif kind == "note":
                self.say("  " + event["text"])
            elif kind == "repulsion_heat":
                self.view.heat[event["layer"]] = event["bins"]
                self.heat_select.show()
                if event["layer"] == self.heat_select.currentIndex():
                    self.view.show_heat(event["layer"])
            elif kind == "effective_config":
                self.say(str(event))
            elif kind == "checkpoint_saved":
                self.statusBar().showMessage(f"Checkpoint salvo no disco · {event['valid']} ligações validadas")
            elif kind == "board":
                self.routed_design = event["design"]
                self.view.use_rules(self.routed_design.board.rules)
            elif kind == "checkpoint":
                candidate = event["result"]
                if self._ses_checkpoint is None or event["valid"] >= self._ses_checkpoint[1].stats.get("routed", 0):
                    self._ses_checkpoint = (self.routed_design, candidate, self.settings, event["want"])
                    if candidate.stats.get("manual30"):
                        draw = None
                        self.result = candidate
                        self._show(candidate)
                    if self.main_tabs.currentWidget() is self.live_tab:
                        self._sync_live_local()
                    if self._stopping:
                        self.act_ses.setEnabled(True)
            elif kind == "completion41":
                self._completion_event(event)
            elif kind == "progress":
                self.tracker.event(event)
            elif kind == "execution":
                self._execution_event(event)
            elif kind == "resources":
                self._resources_event(event)
            elif kind == "memory_sample":
                used = event.get("used_fraction")
                if used is not None:
                    self.statusBar().showMessage(
                        f"RAM do sistema {used:.1%} · {len(event['workers'])} trabalhador(es) em busca")
            elif kind == "variant_memory":
                messages = {"reduce": "Reduzindo variantes pela memória física",
                            "trimmed": "Caches recalculáveis liberados",
                            "spilled": "Área de busca transferida para o SSD",
                            "safety": "Limite de memória atingido. Preservando o checkpoint validado"}
                text = messages.get(event.get("action"))
                if text:
                    self.say(text)
            elif kind == "native_validation":
                # These checks consume the current phase budget. Keep its
                # deadline and validated counters visible instead of showing
                # a separate export phase or replacing the routing ETA.
                self.say("Verificação nativa: " + str(event.get("text") or event.get("stage", "em andamento")))
            elif kind == "snapshot":
                self.tracker.event(event)
                self.snapshots_seen += 1
                if event["variant"] >= 0:
                    self.variants = {v: s for v, s in self.variants.items() if s["pass"] == event["pass"]}
                    self.variants[event["variant"]] = event
                    best = min(self.variants, key=lambda v: (self.variants[v]["total"] - self.variants[v]["routed"],
                                                             self.variants[v]["overflow"], v))
                    if best == event["variant"] or best != self.shown_variant:
                        draw = self.variants[best]
                else:
                    draw = event
            elif kind == "pass":
                self.tracker.event(event)
                self.say(f"Pass {event['pass']} finished: {event['open']} of {event['connections']} connections open, {event['vias']} vias")
                self.variants = {}
            elif kind == "done":
                self._dismiss_completion()
                self._finished(event)
                if self.result.kept is None and self._stopping and not self.result.stats.get("manual30"):
                    self._restore_saved()
                    self._idle()
                draw = None
            elif kind == "error":
                self._dismiss_completion()
                self.say("ERROR: " + event["text"])
                if event.get("trace"):
                    self.say(event["trace"])
                self.phase_label.setText("failed: " + event["text"])
                self._restore_saved(include_manual=True)
                self._idle()
                draw = None
            if kind in ("done", "error") and self._pending_editor and not self._route_close_pending:
                self.act_manual.setEnabled(False)
                QTimer.singleShot(0, self._after_manual_stop)
            if kind in ("done", "error") and self._route_close_pending:
                QTimer.singleShot(0, self.close)
        if draw is not None:
            self._draw_snapshot(draw)
        if self.job.running():
            now = time.time()
            if self.execution is not None:
                self._execution_status(now)
                return
            self.progress.setValue(int(1000 * self.tracker.progress(now)))
            self.pass_label.setText("Routing")
            self.phase_label.setText(self.tracker.status())
            left = phrase(self.tracker.left(now), self.tracker.more(now))
            self.time_label.setText(f"elapsed {clock(now - self.started)}" + (f"   {left}" if left else "")
                                    + (", as it took last time" if self.tracker.as_before(now) else ""))

    def _execution_event(self, event):
        """Keep the actual phase separate from the legacy routing ETA."""
        if event.get("stage") not in ("search", "optimize", "validate", "complete"):
            return
        previous = self.execution or {}
        stage_changed = previous.get("stage") != event["stage"]
        # Carry the most recently validated count across transitions, but never
        # carry a phase's remaining time into a different phase.
        state = {key: previous[key] for key in ("valid", "total") if key in previous}
        if not stage_changed:
            state.update(previous)
        state.update(event)
        if "remaining_seconds" in event or stage_changed:
            remaining = event.get("remaining_seconds")
            state["until"] = (time.monotonic() + max(0, remaining)
                              if type(remaining) in (int, float) and math.isfinite(remaining) else None)
        self.execution = state
        if stage_changed:
            if event["stage"] != "search":
                self._dismiss_completion()
                self._completion41 = None
            title = {"search": "Busca por conexões e vias", "optimize": "Otimização das conexões existentes",
                     "validate": "Validação final", "complete": "Execução concluída"}[event["stage"]]
            reason = {"connection_target": "meta de conexões atingida", "search_time": "tempo de busca atingido",
                      "optimization_time": "tempo de otimização atingido", "optimization_disabled": "otimização desativada",
                      "no_improvement": "sem novas melhorias", "exhausted": "alternativas de busca concluídas",
                      "completion41": "modo completude encerrado",
                      "cancelled": "parada solicitada; resultado preservado",
                      "native_validation_failed": "verificação nativa interrompida; checkpoint anterior preservado",
                      "resource_limit": "falha de alocação",
                      "memory_safety": "limite físico ou comprometido de memória"}.get(event.get("reason"))
            self.say(title + (f" — {reason}" if reason else ""))
        self._execution_status(time.time())

    def _resources_event(self, event):
        self.resources = dict(event)
        detail = ", ".join(event.get("reasons", ()))
        self.statusBar().showMessage("Limite de recursos" + (f" · {detail}" if detail else ""))

    def _execution_status(self, now):
        state, phase = self.execution, self.execution["stage"]
        label = {"search": "Busca", "optimize": "Otimização", "validate": "Validação final", "complete": "Concluído"}[phase]
        self.pass_label.setText(label)
        detail = {"search": "Buscando novas conexões e vias", "optimize": "Preservando conexões; sem criar novas vias",
                  "validate": "Verificando o resultado final", "complete": "Execução concluída"}[phase]
        if phase == "search" and getattr(self, "_completion_ready_at", None) is not None:
            self.pass_label.setText("Espera")
            countdown = clock(max(0, self._completion_ready_at - time.monotonic()))
            detail = f"Estratégias esgotadas · faltam {countdown} para avaliar o modo completude"
        elif phase == "search" and getattr(self, "_completion41", None):
            self.pass_label.setText("Modo completude")
            detail = self._completion41
        if "valid" in state and "total" in state:
            detail += f" · conexões válidas: {state['valid']}/{state['total']}"
        if state.get("reason") == "resource_limit":
            detail += " · falha de alocação"
        elif state.get("reason") == "memory_safety":
            detail += " · limite de memória atingido"
        elif state.get("reason") == "native_validation_failed":
            detail += " · verificação nativa interrompida"
        self.phase_label.setText(detail)
        text = f"Decorrido: {clock(now - self.started)}"
        if phase == "validate":
            text += " · validação fora dos limites de busca e otimização"
        elif phase in ("search", "optimize"):
            if state.get("until") is not None:
                text += f" · limite restante da fase: {clock(state['until'] - time.monotonic())}"
            elif phase == "search":
                text += " · aguardando meta de conexões ou conclusão da busca"
        self.time_label.setText(text)
        # Search time limits and connection targets are stop conditions, not an
        # estimate of when validation will finish. Do not show the old ETA.
        self.progress.setRange(0, 1000 if phase == "complete" else 0)
        if phase == "complete":
            self.progress.setValue(1000)

    def _draw_snapshot(self, snap: dict) -> None:
        # Wires that are new or have moved since the last picture of this variant.
        key = lambda w: (w[0], w[1], tuple(w[2][0]), tuple(w[2][-1]), len(w[2]))
        before = self.previous.get(snap["variant"])
        now = {key(w) for w in snap["wires"]}
        changed = [w for w in snap["wires"] if key(w) not in before] if before is not None and not snap["final"] else []
        self.previous = {snap["variant"]: now}
        self.shown_variant = snap["variant"]
        self.view.wire_info = {}
        self.view.highlight(None)
        self.view.show_routing(snap["wires"], snap["open"], snap["vias"], rough=not snap["final"], changed=changed)
        self.stats["changed"].setText(str(len(changed)) if changed else "–")
        provisional = self.execution is not None and self.execution.get("stage") != "complete"
        suffix = " (prévia)" if provisional else ""
        self.stats["routed"].setText(f"{snap['routed']} / {snap['total']}" + suffix)
        self.stats["open"].setText(str(snap["total"] - snap["routed"]) + suffix)
        self.stats["vias"].setText(str(len(snap["vias"])))
        self.stats["rounds"].setText(str(snap["rounds"]))
        self.stats["overflow"].setText(str(snap["overflow"]))
        self.stats["length"].setText(f"{snap['length']:.0f} mm (estimate)")
        self.stats["layers"].setText(", ".join(f"{k}: {v}" for k, v in snap["per_layer"].items()))
        self.stats["showing"].setText("result of the pass" if snap["variant"] < 0 else
                                      f"variant {snap['variant'] + 1} (current best)" + ("" if snap["final"] else ", rough"))
        if provisional:
            self.stats["showing"].setText((f"Variante {snap['variant'] + 1}" if snap["variant"] >= 0 else "Prévia do roteamento")
                                           + " · ainda não validada")
        self.stats["race"].setText("  ".join(f"{v + 1}: {s['total'] - s['routed']}" for v, s in sorted(self.variants.items())) or "–")

    def _finished(self, event: dict) -> None:
        self.result = result = event["result"]
        self.finished_runs = getattr(self, "finished_runs", 0) + 1
        self.routed_design = event["design"]
        self.want = event["want"]
        self.routed_settings = copy.deepcopy(event.get("settings", self.settings))
        stats = result.stats
        if stats.get("final_accepted", True):
            self._ses_checkpoint = (self.routed_design, result, self.routed_settings, self.want)
        elif self._ses_checkpoint is None:
            self.say("Nenhum lote validado disponível para exportação SES.")
        native_verified = self._native_partitions(result) is not None
        self.progress.setRange(0, 1000)
        self.progress.setValue(1000)
        if stats.get("dfm"):
            self.configuration.show_dfm_report(stats["dfm"])
            self.say(f"DFM local (parcial): {stats['dfm']['label']}. "
                     + ("DFM informativo." if stats['dfm'].get("advisory") else
                        "Itens verificados aceitos." if stats['dfm']['accepted_checked_items'] else "Fora da exigência selecionada; revise a configuração ou a placa."))
        self.pass_label.setText("Finished")
        self.time_label.setText(f"took {clock(event['seconds'])}")
        if self.run_key:
            self.timings.record(self.run_key, time.time() - self.started)
        how = {None: "Finished", True: "Bettered", False: "No better, the routing is as it was"}[stats.get("improved")]
        self.say(f"{how}: {stats['routed']}/{stats['connections']} connections, {stats['vias']} vias, "
                 f"length ratio {stats['length_ratio']:.3f}, {event['seconds']:.1f} s")
        if stats.get("fanout"):
            self.say(f"{stats['fanout']} vias placed to join pads to their net's plane")
        if stats.get("plane_islands"):
            report = stats["plane_islands"]
            self.say(f"Repour estimado: {report['plane_valid']}/{report['plane_total']} ligações de plano.")
            for net, plane in report["nets"].items():
                if not plane["plane_net"]:
                    continue
                orphans = plane["orphan_pads"]
                self.say(f"  {net}: {plane['islands']} ilhas, {plane['dead_islands']} sem pad, "
                         f"{plane['connected_pads']} pads no plano, {len(orphans)} órfãos.")
                for pad in orphans[:12]:
                    self.say(f"    {pad['name']} ({pad['x']:.3f}, {pad['y']:.3f}) mm")
                if len(orphans) > 12:
                    self.say(f"    mais {len(orphans) - 12} pads no diagnóstico do resultado.")
        elif stats.get("plane_left") and not native_verified:
            self.say(plane_left_note(stats["plane_left"], result.board))
        if stats.get("narrowed"):
            self.say(narrowed_note(stats["narrowed"], self.routed_design.net_names))
        if stats.get("buried_pads") and not native_verified:
            self.say(unreachable_note(stats["buried_pads"], result.board))
        self._idle()
        if stats.get("execution"):
            summary = stats["execution"]
            title = "Parado" if summary.get("cancelled") else "Concluído"
            if not stats.get("final_accepted", True):
                title = "Validação reprovada"
            if summary.get("search_stop_reason") == "resource_limit":
                title = "Limite de recursos"
            native_failed = bool(stats.get("native_validation_failures")) or summary.get("search_stop_reason") == "native_validation_failed"
            if native_failed:
                title = "Checkpoint preservado" if stats.get("final_accepted", True) else "Validação nativa interrompida"
            self.pass_label.setText(title)
            if getattr(self.dsn_path, "uid", None):
                self.phase_label.setText(f"{title} · {stats['routed']}/{stats['connections']} conexões · verificação interna")
                self.say("O DRC interno não cobre separação entre componentes nem pareamento de comprimento. Confira essas regras no EasyEDA.")
            else:
                self.phase_label.setText(f"{title} · {stats['routed']}/{stats['connections']} conexões verificadas")
            if native_failed:
                self.phase_label.setText(self.phase_label.text() + " · busca/otimização interrompida pela verificação nativa")
            self.time_label.setText(f"Tempo total: {clock(event['seconds'])}")
            reason = {"connection_target": "meta de conexões atingida", "search_time": "tempo de busca atingido",
                      "exhausted": "alternativas de busca concluídas", "cancelled": "parada solicitada",
                      "completion41": "modo completude encerrado",
                      "native_validation_failed": "verificação nativa interrompida; checkpoint anterior preservado",
                      "resource_limit": "falha de alocação",
                      "memory_safety": "limite físico ou comprometido de memória"}.get(summary.get("search_stop_reason"))
            if reason:
                self.say(f"Busca encerrada: {reason}.")
            if (self.act_recovery40.isEnabled() and not summary.get("cancelled")
                    and not self._route_close_pending and not self._pending_editor):
                left = stats['connections'] - stats['routed']
                self.say(f"Restam {left} ligações. Para investigar uma por vez, escolha Recuperação intensiva.")
                self.phase_label.setText(self.phase_label.text()+f" · {left} pendentes · Recuperação intensiva disponível")
        if stats.get("improved") is False:
            self.phase_label.setText(self.phase_label.text() + "; no better found, the routing is as it was")

    @staticmethod
    def _native_partitions(result):
        if getattr(result, "native_proof", None) is None:
            return None
        from weaveengine.execution import verified_connectivity
        try:
            return verified_connectivity(result)
        except ValueError:
            return None

    @classmethod
    def _display_open_pairs(cls, result):
        centre = {pad.pad_id: pad.centre for pad in result.board.pads}
        centre.update((via.pad_id, via.centre) for via in getattr(result, "vias", ()))
        partitions = cls._native_partitions(result)
        if partitions is None:
            roots = result.stats.get("checkpoint_roots", {})
            pairs = []
            for wire, connection in result.connections.items():
                a, b = connection.src, connection.dst
                if a not in centre or b not in centre:
                    a, b = roots.get(getattr(connection, "parent", None), roots.get(wire, (a, b)))
                if a in centre and b in centre:
                    pairs.append((centre[a], centre[b]))
            return pairs
        pending = []
        for groups in partitions.values():
            representatives = sorted(min(group) for group in groups)
            if representatives:
                pending.extend((centre[representatives[0]], centre[other]) for other in representatives[1:])
        return pending

    def _show(self, result) -> None:
        """Draws a result and puts its figures in the panel."""
        self.view.use_rules(result.board.rules)
        stats = result.stats
        teardrops = [(result.wire_layer[w], poly[:5]) for w, drops in result.teardrops.items() for poly in drops]
        wires = [(result.wire_layer[w], result.wire_net[w], pts) for w, pts in result.polylines.items()]
        open_pairs = self._display_open_pairs(result)
        pad_name = {p.pad_id: (p.name or str(p.pad_id)) for p in result.board.pads}
        pad_name.update((via.pad_id, via.name or f"Via {via.pad_id}") for via in result.vias)
        self.view.wire_info = {}
        for i, wire in enumerate(result.polylines):
            if wire in result.wire_pads:
                a, b = result.wire_pads[wire]
                self.view.wire_info[i] = {"from": pad_name.get(a, f"Ponto de roteamento {a}"),
                                          "to": pad_name.get(b, f"Ponto de roteamento {b}")}
        self.view.widths = result.stats.get("narrowed", {})
        self.view.show_routing(wires, open_pairs, result.vias, teardrops, result.violations)
        self.stats["routed"].setText(f"{stats['routed']} / {stats['connections']}")
        self.stats["open"].setText(str(stats["connections"] - stats["routed"]))
        self.stats["vias"].setText(str(stats["vias"]))
        self.stats["rounds"].setText(str(stats["ripup_rounds"]))
        self.stats["overflow"].setText("0")
        ratio = stats["length_ratio"]
        self.stats["length"].setText(f"{stats['length']:.0f} mm" +
                                     (f", {ratio:.2f} × straight-line" if math.isfinite(ratio) else ""))
        self.stats["layers"].setText(", ".join(f"{k}: {v}" for k, v in stats["wires_per_layer"].items()))
        self.stats["showing"].setText("final result" + (f", {len(teardrops)} teardrops" if teardrops else ""))
        self.stats["race"].setText("–")
        self.phase_label.setText(f"{stats['routed']} of {stats['connections']} connections routed")

    # -- export -----------------------------------------------------------------
    def _native_source(self):
        design = self.routed_design or self.design
        if design is not None:
            linked = design.board.native_fill_status.get("source_path")
            if linked and os.path.isfile(linked):
                return os.path.abspath(linked)
        if not self.dsn_path:
            return None
        path = os.path.splitext(os.path.abspath(self.dsn_path))[0] + ".kicad_pcb"
        return path if os.path.isfile(path) else None

    def export_native_dialog(self) -> None:
        if not features.NATIVE_INTEGRATIONS_ENABLED:
            self.say(NATIVE_INTEGRATIONS_NOTE)
            return
        if self.result is None or self.native_job is not None:
            return
        if getattr(self.result, "native_proof", None) is None and self._native_source() is None:
            return
        parent = QFileDialog.getExistingDirectory(self, "Escolher pasta para uma NOVA cópia KiCad", os.path.dirname(self.dsn_path))
        if not parent:
            return
        name = os.path.splitext(os.path.basename(self.dsn_path))[0] + time.strftime("-weaveengine-%Y%m%d-%H%M%S")
        destination = os.path.join(parent, name)
        suffix = 1
        while os.path.exists(destination):
            destination = os.path.join(parent, f"{name}-{suffix}")
            suffix += 1
        self.export_native(destination)

    def export_native(self, destination: str) -> bool:
        """Publish a proven checkpoint or validate a new copy off the GUI thread."""
        if not features.NATIVE_INTEGRATIONS_ENABLED:
            self.say(NATIVE_INTEGRATIONS_NOTE)
            return False
        if self.native_job is not None or (self.job is not None and self.job.running()):
            return False
        try:
            if self.result is None or self.routed_design is None or self.routed_settings is None:
                raise ValueError("Execute o roteamento antes de exportar uma cópia KiCad.")
            proof = getattr(self.result, "native_proof", None)
            if proof is None and self.result.stats.get("native_validation_required"):
                raise ValueError("A execução não produziu checkpoint nativo validado; revise os limites/configuração e roteie novamente.")
            source = self._native_source()
            if proof is None and source is None:
                raise ValueError("Coloque o arquivo .kicad_pcb de mesmo nome junto ao DSN.")
            if proof is not None and not proof.admissible:
                raise ValueError("O checkpoint nativo tem pendências físicas. Execute novamente antes de publicar.")
            if os.path.exists(destination):
                raise ValueError("Escolha uma pasta nova; a pasta de destino já existe.")
            from weaveengine.native_regions import resolve_regions
            from weaveengine.layer_policy import apply_policies
            from weaveengine.io.native_kicad import export_native, NativeExportCancelled
            settings = copy.deepcopy(self.routed_settings)
            settings.validate()
            design = copy.deepcopy(self.routed_design)
            apply_policies(design.board, settings.layer_policies)
            regions = resolve_regions(design.board, settings.native_regions)
            summary = self.result.summary()
            summary.kept = None
            result = copy.deepcopy(summary)
            want = copy.deepcopy(self.want)
        except (OSError, ValueError) as error:
            self.say(f"Não foi possível exportar KiCad: {error}")
            if self.interactive:
                QMessageBox.critical(self, "Exportação KiCad", str(error))
            return False
        events, cancel = queue.Queue(), threading.Event()

        def worker():
            try:
                if proof is not None:
                    from weaveengine.native_proof import publish
                    if not proof.matches_result(result) or not proof.matches_settings(settings, regions=regions, want=want):
                        raise ValueError("A prova nativa não corresponde ao resultado ou à configuração daquela execução. Execute novamente antes de exportar.")
                    events.put(("progress", dict(stage="publish", text="Publicando o checkpoint KiCad já validado…")))
                    report = publish(proof, destination, cancel=cancel)
                else:
                    report = export_native(design, result, source, destination, settings, want,
                                           regions=regions, cancel=cancel,
                                           on_event=lambda event: events.put(("progress", event)))
                events.put(("done", report))
            except NativeExportCancelled as error:
                events.put(("cancelled", str(error)))
            except Exception as error:
                events.put(("error", str(error)))

        thread = threading.Thread(target=worker, name="weaveengine-native-export", daemon=True)
        self.native_job = dict(thread=thread, queue=events, cancel=cancel)
        self.native_report = None
        for action in (self.act_route, self.act_organize, self.act_restart, self.act_open, self.act_settings,
                       self.act_ses, self.act_native, self.act_svg, self.act_recovery40):
            action.setEnabled(False)
        self.configuration.setEnabled(False)
        self.act_stop.setEnabled(True)
        self.progress.setRange(0, 0)
        self.phase_label.setText("Publicando o checkpoint KiCad já validado…" if proof is not None else "Exportando e verificando cópia KiCad…")
        self.say(f"Exportação KiCad iniciada em {destination}. Usando a configuração da execução que gerou o resultado; ajustes posteriores valem para a próxima execução.")
        if proof is not None:
            self.say("Serão copiados os arquivos do checkpoint validado, sem novo preenchimento dos planos.")
        thread.start()
        return True

    def _pump_native(self):
        events = self.native_job["queue"]
        while True:
            try:
                kind, payload = events.get_nowait()
            except queue.Empty:
                return
            if kind == "progress":
                text = str(payload.get("text", payload.get("stage", "Exportando KiCad…")))
                self.phase_label.setText(text)
                continue
            self.native_job = None
            self._idle()
            if kind == "done":
                self.native_report = payload
                if payload.get("accepted") and payload.get("complete"):
                    text = "Cópia KiCad validada: conexões concluídas."
                elif payload.get("accepted") or payload.get("admissible"):
                    text = "Cópia KiCad validada; ainda há conexões abertas."
                else:
                    text = "Cópia KiCad exportada: revisão necessária."
                validation = payload.get("validation", {})
                def number(name):
                    value = validation.get(name, "?")
                    return len(value) if isinstance(value, (list, tuple)) else value
                self.say(text)
                if payload.get("exact_validated_bytes"):
                    self.say("Arquivos idênticos ao checkpoint aprovado durante o roteamento; nenhum preenchimento adicional foi executado.")
                self.say(f"DRC KiCad: {number('errors')} erros, {number('warnings')} avisos, "
                         f"{number('unconnected')} conexões abertas.")
                for key, title in (("board", "Placa"), ("drc_report", "DRC"), ("report", "Relatório")):
                    if payload.get(key):
                        self.say(f"{title}: {payload[key]}")
                self.say("A validação local não substitui a revisão dos Gerbers e do processo de fabricação.")
            elif kind == "cancelled":
                text = "Exportação KiCad cancelada."
                self.say(str(payload))
            else:
                text = "Falha na exportação KiCad."
                self.say(f"{text} {payload}")
                if self.interactive and not self._native_close_pending:
                    QMessageBox.critical(self, "Exportação KiCad", str(payload))
            self.phase_label.setText(text)
            if self._native_close_pending:
                self._native_close_pending = False
                self.close()
            return

    def export_ses_dialog(self) -> None:
        if self._ses_checkpoint is None:
            return
        stats = self._ses_checkpoint[1].stats
        partial = stats.get("routed", 0) < stats.get("connections", 0)
        stem = os.path.splitext(self.dsn_path)[0]
        if getattr(self.dsn_path, "uid", None):
            suggested = stem + (".parcial" if partial else ".roteada") + os.path.splitext(str(self.dsn_path))[1]
            path,_ = QFileDialog.getSaveFileName(self,"Salvar cópia do projeto EasyEDA",suggested,"EasyEDA Pro (*.eprj2 *.epro2)")
            if path:
                from weaveengine.io.easyeda_output import save_routing
                try:
                    saved = save_routing(self.dsn_path, path, self._ses_checkpoint)
                    self.say(f"Projeto salvo e relido: {path} · {stats.get('routed',0)}/{stats.get('connections',0)} conexões.")
                    if saved.repour:
                        self.say(f"Refaça o preenchimento dos planos no EasyEDA ({saved.repour}).")
                    self.say("Execute o DRC completo no EasyEDA, incluindo componentes e pares diferenciais. A contagem de objetos desconectados pode diferir da de ligações pendentes.")
                except Exception as error:
                    self.say(f"Falha ao salvar projeto: {error}")
                    if self.interactive:
                        QMessageBox.critical(self,"Salvar projeto",str(error))
            return
        suggested = stem + (".parcial.ses" if partial else ".ses")
        path, _ = QFileDialog.getSaveFileName(self, "Export the Specctra session", suggested, "Specctra session (*.ses)")
        if path:
            self.export_ses(path)

    def export_ses(self, path: str) -> bool:
        try:
            from weaveengine.fabrication import export_checked
            if self._ses_checkpoint is None:
                raise ValueError("Nenhum lote validado disponível para exportação SES.")
            design, result, settings, want = self._ses_checkpoint
            m, dfm = export_checked(design, result, path, settings, want)
        except (OSError, ValueError) as error:
            self.say(f"Could not write {path}: {error}")
            if self.interactive:
                QMessageBox.critical(self, "Export failed", str(error))
            return False
        self.say(f"Wrote {path}")
        if dfm:
            self.say(f"DFM local: {dfm['label']} (parcial). Relatório: {path}.dfm.json")
        self.say(f"  measured from the file: smallest gap trace-pad {m.track_to_pad:.4f}, trace-trace {m.track_to_track:.4f} "
                 f"(rule {m.required_clearance:g}), trace-edge {m.track_to_edge:.4f} (rule {m.required_edge:g})"
                 f"{'' if m.track_to_keepout == float('inf') else f', trace-keepout {m.track_to_keepout:.4f} (not inside)'} mm; "
                 f"{m.crossings} crossings -> {'OK' if m.ok else 'VIOLATIONS'}")
        for problem in m.additional_problems:
            self.say(f"  {problem}")
        return m.ok

    def export_svg_dialog(self) -> None:
        if self.result is None:
            return
        suggested = os.path.splitext(self.dsn_path)[0] + ".svg"
        path, _ = QFileDialog.getSaveFileName(self, "Export a picture", suggested, "SVG (*.svg)")
        if path:
            try:
                export_result(self.result, path)
                self.say(f"Wrote {path}")
            except OSError as error:
                QMessageBox.critical(self, "Export failed", str(error))

    # -- settings ---------------------------------------------------------------
    def about(self) -> None:
        box = QMessageBox(self)
        box.setWindowTitle("About WeaveEngine")
        box.setTextFormat(Qt.RichText)
        box.setText(f"<b>WeaveEngine {__version__}</b><br>A topological PCB autorouter.")
        box.setInformativeText(
            "Run your CAD tool's design rules check on what it gives you before you order a board.<br><br>"
            "Free software under the GNU General Public License, version 3 or later.<br>"
            f'<a href="{HOME}">{HOME}</a>')
        box.exec()

    def edit_settings(self) -> None:
        self.main_tabs.setCurrentWidget(self.configuration)

    def save_project_configuration(self, settings):
        if self.native_job is not None or (self.job is not None and self.job.running()):
            return False
        try:
            if self.design is not None:
                from weaveengine.layer_policy import apply_policies
                preview = copy.copy(self.design.board)
                apply_policies(preview, settings.layer_policies)
                if features.NATIVE_INTEGRATIONS_ENABLED:
                    from weaveengine.native_regions import resolve_regions
                    resolve_regions(preview, settings.native_regions)
            settings.save(self.settings_path)
        except (OSError, ValueError) as error:
            self.configuration.feedback.setText(str(error))
            self.say(f"Não foi possível salvar: {error}")
            return False
        from weaveengine.resume import compatible_settings
        changed = compatible_settings(settings) != compatible_settings(self.settings)
        self.settings = settings
        self.configuration.load(settings)
        self.outline_box.setChecked(settings.show_outlines)
        self.name_box.setChecked(settings.show_names)
        if changed and self.result is not None:
            # A previous result must never be resumed against changed rules.
            self.result.kept = None
        self._apply_gpu()
        self.configuration.feedback.setText("Configuração salva. Será aplicada à próxima execução.")
        self.say(f"Configuração salva em {self.settings_path}")
        return True

    def _detected(self) -> tuple[dict | None, str]:
        """What the open board gives for each rule, and its file name (for the settings editor)."""
        if self.design is None:
            return None, ""
        return detected_rules(self.design, self.dsn_path), os.path.basename(self.dsn_path)

    def closeEvent(self, event) -> None:
        if (self.interactive and self.main_tabs.currentWidget() is self.live_tab
                and (self.native_job is not None or (self.job is not None and self.job.running()))
                and QMessageBox.question(self, "Trabalho local em andamento",
                    "Fechar o Astra também solicitará a parada do trabalho na aba Placa e progresso. "
                    "A busca da IA continuará na sessão MCP. Fechar o programa?",
                    QMessageBox.Yes | QMessageBox.No, QMessageBox.No) != QMessageBox.Yes):
            event.ignore()
            return
        if self.native_job is not None:
            self._native_close_pending = True
            self.stop()
            event.ignore()
            return
        if self.job is not None and self.job.running():
            self._route_close_pending = True
            self.stop()
            if self.job is not None and self.settings.execution_mode == "phased":
                event.ignore()
                return
        super().closeEvent(event)


def picture(window: "MainWindow"):
    """The window as an image. A view drawn by the graphics card comes back
    empty from an ordinary grab, so its part is drawn again the ordinary way
    and put in place. (Asking the screen instead would need the user's
    permission to record it.)"""
    shot = window.grab()
    view = window.view
    if view.gpu:
        painter = QPainter(shot)
        painter.setRenderHint(QPainter.Antialiasing, True)
        corner = view.viewport().mapTo(window, view.viewport().rect().topLeft())
        view.render(painter, QRectF(corner.x(), corner.y(), view.viewport().width(), view.viewport().height()), view.viewport().rect())
        painter.end()
    return shot


def self_test(dsn: str, ses: str | None, screenshot: str | None, timeout: float = 900.0, gpu: bool = False,
              native: str | None = None) -> int:
    """Drives the window without a person: open, route, export, check. Used to
    test the application, including a packaged build:

        main.py --self-test board.dsn [--ses out.ses] [--native new-folder] [--screenshot out.png] [--gpu] [--improve [--restart]]

    ``--gpu``: with graphics-card drawing switched on for this run (the settings file is left alone).
    """
    QApplication.setAttribute(Qt.AA_ShareOpenGLContexts)
    app = QApplication.instance() or QApplication(sys.argv[:1])
    if sys.platform == "win32" and os.environ.get("QT_QPA_PLATFORM") == "offscreen":
        from PySide6.QtGui import QFont, QFontDatabase
        font = os.path.join(os.environ.get("WINDIR", "C:/Windows"), "Fonts", "segoeui.ttf")
        if os.path.isfile(font):
            QFontDatabase.addApplicationFont(font)
            app.setFont(QFont("Segoe UI", 10))
    window = MainWindow()
    if gpu:
        why = window.view.draw_on_gpu(True)
        print("self-test: graphics-card drawing", "on" if window.view.gpu else f"refused ({why})")
    window.interactive = False
    window.show()
    if not window.open(dsn):
        print("self-test: could not open", dsn)
        return 2
    deadline = time.time() + 120
    while window.accel_status is None and time.time() < deadline:
        app.processEvents()
        time.sleep(0.02)
    status = window.accel_status
    print("self-test: kernels:", status.message if status and status.compiled else (status.warning if status else "check timed out"))
    window.route()
    live_frames = 0
    live_shot = get("--live-shot") if (get := (lambda flag: sys.argv[sys.argv.index(flag) + 1] if flag in sys.argv else None)) else None
    live_after = float(get("--live-after") or 3.0)
    started = time.time()
    deadline = time.time() + timeout
    said: list[str] = []  # what the timer showed, every few seconds
    while window.job is not None and not window.job.finished and time.time() < deadline:
        before = window.shown_variant
        app.processEvents()
        live_frames += window.view.last is not None and window.shown_variant is not None and before is None
        if time.time() - started > len(said) * 3.0 + 2.0 and window.time_label.text():
            said.append(f"{window.phase_label.text()} | {window.time_label.text()}")
        if live_shot and window.shown_variant is not None and time.time() - started > live_after:
            picture(window).save(live_shot)
            print("self-test: live screenshot", live_shot, "at", round(time.time() - started, 1), "s")
            live_shot = None
        time.sleep(0.01)
    for _ in range(20):
        app.processEvents()
        time.sleep(0.01)
    for line in said:
        print("self-test: timer:", line)
    print("self-test: timer at the end:", window.time_label.text())
    if window.result is None:
        print("self-test: routing did not finish:", window.phase_label.text())
        print(window.log.toPlainText()[-2000:])
        window.close()
        return 3
    if not window.act_open.isEnabled() or window.act_stop.isEnabled() or not window.configuration.isEnabled():
        print("self-test: interface did not return to idle after routing")
        window.close()
        return 3
    stats = window.result.stats
    print(f"self-test: routed {stats['routed']}/{stats['connections']}, vias {stats['vias']}, "
          f"teardrops {sum(len(d) for d in window.result.teardrops.values())}, "
          f"live picture shown: {bool(live_frames or window.snapshots_seen)} ({window.snapshots_seen} snapshots)")
    ok = window.result.complete
    if "--improve" in sys.argv:
        # "Improve" goes on from the routing there is; "Restart" routes from nothing again.
        def run(press) -> bool:
            done = window.finished_runs
            press()
            until = time.time() + timeout
            while window.finished_runs == done and window.job is not None and not window.job.finished and time.time() < until:
                app.processEvents()
                time.sleep(0.01)
            for _ in range(20):
                app.processEvents()
                time.sleep(0.01)
            return (window.finished_runs > done and window.act_open.isEnabled()
                    and not window.act_stop.isEnabled() and window.configuration.isEnabled())
        before = (stats["connections"] - stats["routed"], len(window.result.violations))
        phased = window.settings.execution_mode == "phased"
        assert window.act_route.text() == "Retomar" and window.act_restart.isEnabled()
        if not run(window.route):
            print("self-test: improving did not finish:", window.phase_label.text())
            print(window.log.toPlainText()[-2000:])
            window.close()
            return 3
        stats = window.result.stats
        after = (stats["connections"] - stats["routed"], len(window.result.violations))
        print(f"self-test: repeat: routed {stats['routed']}/{stats['connections']}, vias {stats['vias']}, improved: {stats.get('improved')}, never worse: {after <= before}")
        ok = window.result.complete and (phased or (after <= before and stats.get("improved") is not None))
        if "--restart" in sys.argv:
            if not run(window.restart):
                print("self-test: restarting did not finish:", window.phase_label.text())
                window.close()
                return 3
            stats = window.result.stats
            print(f"self-test: restart: routed {stats['routed']}/{stats['connections']}, vias {stats['vias']}, from nothing: {stats.get('improved') is None}")
            ok = ok and stats.get("improved") is None
    if ses:
        ok = window.export_ses(ses) and ok
        print("self-test:", window.log.toPlainText().splitlines()[-1].strip())
    if native:
        if not window.export_native(native):
            print("self-test: native export did not start:", window.log.toPlainText()[-2000:])
            window.close()
            return 3
        deadline = time.monotonic() + timeout
        while window.native_job is not None and time.monotonic() < deadline:
            app.processEvents()
            time.sleep(.01)
        if window.native_job is not None:
            window.stop()
            deadline = time.monotonic() + 5
            while window.native_job is not None and time.monotonic() < deadline:
                app.processEvents()
                time.sleep(.01)
        native_report = window.native_report
        if (window.native_job is not None or not native_report or not window.act_open.isEnabled()
                or window.act_stop.isEnabled() or not window.configuration.isEnabled()):
            print("self-test: native export failed:", window.log.toPlainText()[-2000:])
            window.close()
            return 3
        ok = ok and native_report["accepted"] and native_report["complete"]
        print("self-test: native export", native_report["report"],
              "complete:", native_report["complete"], "accepted:", native_report["accepted"])
    view = window.view
    board = window.result.board
    # zoom about a point keeps that point still; many small steps do not run away
    probe = QPoint(view.viewport().width() // 3, view.viewport().height() // 3)
    anchor = view.mapToScene(probe)
    start = view.transform().m11()
    for _ in range(30):
        view.zoom_at(probe, math.exp(view.ZOOM_PER_PIXEL * 4))   # thirty small trackpad steps
    moved = view.mapToScene(probe)
    drift = math.hypot(moved.x() - anchor.x(), moved.y() - anchor.y()) * view.transform().m11()
    print(f"self-test: zoom x{view.transform().m11() / start:.2f} after 30 small steps, point under cursor drifted {drift:.2f} px")
    for _ in range(400):
        view.zoom_at(probe, 1.5)
    top = view.transform().m11()
    for _ in range(400):
        view.zoom_at(probe, 1 / 1.5)
    print(f"self-test: zoom limits {view.transform().m11() / start:.2f}x .. {top / start:.0f}x of fit")
    view.fit()
    before = view.mapToScene(probe)
    view.pan_by(40, -25)
    after = view.mapToScene(QPoint(probe.x() + 40, probe.y() - 25))
    print(f"self-test: pan error {math.hypot(after.x() - before.x(), after.y() - before.y()) * view.transform().m11():.2f} px")
    view.pan_by(-40, 25)
    # selection: a pad, a trace away from pads, a part's outline
    pad = next(p for p in board.pads if p.net_id >= 0)
    picked = [view.select_at(QPointF(pad.centre[0], -pad.centre[1]))]
    wid, line = max(window.result.polylines.items(), key=lambda kv: len(kv[1]))
    from shapely.geometry import LineString
    midpoint = LineString(line).interpolate(.5, normalized=True)
    mid = (midpoint.x, midpoint.y)
    picked.append(view.select_at(QPointF(mid[0], -mid[1])))
    part = next((c for c in board.components if c.bounds()), None)
    if part is not None:
        box = part.bounds()
        spot = next(((x, y) for x in (box[0] + 0.05, box[2] - 0.05) for y in (box[1] + 0.05, box[3] - 0.05)
                     if view.pick(x, y) and view.pick(x, y)["kind"] == "part"), None)
        picked.append(view.select_at(QPointF(spot[0], -spot[1])) if spot else None)
    for info in picked:
        print("self-test: selected", {k: v for k, v in (info or {}).items() if k not in ("outline", "trace", "pad", "layer index")})
    app.processEvents()
    if screenshot:
        picture(window).save(screenshot)
        print("self-test: screenshot", screenshot)
        view.zoom_at(view.mapFromScene(QPointF(mid[0], -mid[1])), 6.0)
        app.processEvents()
        picture(window).save(os.path.splitext(screenshot)[0] + "_zoom.png")
        dialog = SettingsDialog(window.settings, window.settings_path, window, *window._detected())
        dialog.show()
        tabs = dialog.findChild(QTabWidget)
        print("self-test: rules detected:", [label.text() for label in dialog.findChildren(QLabel) if label.text().startswith(("Detected", "\u26a0"))])
        for i in range(tabs.count()):
            tabs.setCurrentIndex(i)
            app.processEvents()
            dialog.grab().save(os.path.splitext(screenshot)[0] + f"_settings{i + 1}.png")
        assert dialog.settings() == window.settings
        # every state the file can hold comes back out of the editor unchanged
        for odd in (Settings(workers=3, trace_width=0.127, edge_clearance=0.5, teardrops=False),
                    Settings(workers=5, via_diameter=0.45, via_drill=0.2, ignore_keepouts=True)):
            dialog.load(odd)
            assert dialog.settings() == odd, (dialog.settings(), odd)
        dialog.close()
        print("self-test: settings file", window.settings_path)
    window.close()
    return 0 if ok else 1


def main(argv: list[str] | None = None) -> int:
    argv = list(sys.argv if argv is None else argv)
    safe_output()
    if "--self-test" in argv:
        i = argv.index("--self-test")
        get = lambda flag: argv[argv.index(flag) + 1] if flag in argv else None
        return self_test(argv[i + 1], get("--ses"), get("--screenshot"), gpu="--gpu" in argv, native=get("--native"))
    QApplication.setAttribute(Qt.AA_ShareOpenGLContexts)  # needed for a view to change to graphics-card drawing and back
    app = QApplication(argv[:1])
    app.setApplicationName("WeaveEngine")
    window = MainWindow()
    window.show()
    files = [a for a in argv[1:] if not a.startswith("-")]
    if "--live" in argv:
        if files:
            window.open(files[0])
        window.main_tabs.setCurrentWidget(window.live_tab)
    elif files:
        if window.open(files[0]) and "--manual" in argv:
            QTimer.singleShot(0, window.control_manual)
    return app.exec()

