"""Interactive copper editor. Geometry and transactions belong to ManualEditor."""
import copy
import math
import re
from dataclasses import dataclass
from time import perf_counter

from PySide6.QtCore import QPointF, QRectF, Qt, QTimer
from PySide6.QtGui import QColor, QBrush, QIcon, QPainterPath, QPen, QPixmap, QPolygonF, QKeySequence, QShortcut
from PySide6.QtWidgets import (
    QCheckBox, QComboBox, QDialog, QFrame, QHBoxLayout, QLabel,
    QMenu, QMessageBox, QPushButton, QScrollArea, QSizePolicy, QVBoxLayout,
)

from weaveengine.app import BoardView, LAYER_COLORS
from weaveengine.board import drawn_width
from weaveengine import _core
from weaveengine.manual30 import Hit
from weaveengine.manual_assist36 import PendingNavigator, focus_trace, nearby_via


# Translate only the display text. The native solver's diagnostics and IDs
# remain untouched in the proposal, the undo history and the MCP response.
_NATIVE_HINTS = {
    "Geometria ou limite inválido": "Invalid geometry or limit",
    "Trilha ausente": "Trace missing",
    "Trilha selecionada está bloqueada": "Selected trace is locked",
    "Segmento ausente": "Segment missing",
    "Segmento sem extensão": "Zero-length segment",
    "Sem espaço para manter os extremos fixos": "No room to keep the endpoints fixed",
    "Segmento degenerado": "Degenerate segment",
    "A trilha dobraria sobre si mesma": "The trace would fold back on itself",
    "Resolução de saída inválida": "Invalid output resolution",
    "Centralizado entre duas trilhas paralelas": "Centered between two parallel traces",
    "Alinhado a uma trilha paralela": "Aligned with a parallel trace",
}
_NUMBERED_HINTS = (
    (r"Trilha (\d+) bloqueada", "Trace {} is locked"),
    (r"Outro trecho da trilha (\d+)", "Another segment of trace {}"),
    (r"Limite de (\d+) trilha\(s\) • obstáculo na trilha (\d+)", "Trace limit {} • blocked by trace {}"),
    (r"Extremos fixos da trilha (\d+)", "Fixed endpoints on trace {}"),
    (r"Passagem bloqueada pela trilha (\d+)", "Path blocked by trace {}"),
    (r"Folga insuficiente na trilha (\d+)", "Insufficient clearance on trace {}"),
)


def _native_hint(text):
    hint, sep, suffix = text.partition("   ·   ")
    translated = _NATIVE_HINTS.get(hint)
    if translated is None:
        for pattern, label in _NUMBERED_HINTS:
            if match := re.fullmatch(pattern, hint):
                translated = label.format(*match.groups())
                break
    return translated + sep + suffix if translated else text


_OK = "#64eab8"
_WARNING = "#ffca69"
_STOP = "#ff7981"
_INFO = "#90cbff"
_LIGHT = "#ecf4fa"
_STYLE = """
QDialog#manual30, QFrame#controls { background: #101d29; }
QFrame#controls { border-left: 1px solid #324857; }
QFrame#bar { background: #152838; border-bottom: 1px solid #324857; }
QFrame#foot { background: #152838; border-top: 1px solid #324857; }
QDialog#manual30 QLabel, QDialog#manual30 QCheckBox {
 color: #d5e1ea; font-size: 13px; background: transparent;
}
QDialog#manual30 QLabel#value { color: #f3f9ff; font-weight: 600; font-size: 16px; }
QDialog#manual30 QLabel#section { color: #91b1c5; font-weight: 600; font-size: 11px; }
QDialog#manual30 QLabel#tip { color: #acbfce; font-size: 12px; }
QDialog#manual30 QCheckBox::indicator:unchecked { width: 11px; height: 11px; border-radius: 2px; border: 1px solid #6a879b; }
QMessageBox, QProgressDialog { background: #152838; }
QDialog#manual30 QPushButton, QDialog#manual30 QComboBox {
 padding: 6px 10px; border: 1px solid #405466; border-radius: 5px;
 color: #edf7ff; font-size: 13px; background: #203647;
}
QDialog#manual30 QPushButton:hover, QDialog#manual30 QComboBox:hover {background: #2d485b;}
QDialog#manual30 QPushButton:checked { background: #174e54; border-color: #47cec3; color: #abfff5; }
QDialog#manual30 QPushButton:disabled, QDialog#manual30 QComboBox:disabled { color: #768898; border-color: #304454; background: #1a2c39; }
QDialog#manual30 QPushButton#commit:enabled { background: #56dfc4; color: #0b2b30; font-weight: 600; border-color: #66efd5; }
QDialog#manual30 QPushButton#commit:hover { background: #8cf1d9; }
QDialog#manual30 QComboBox QAbstractItemView, QMenu#layers {
 color: #e5f2f9; background: #142633; selection-background-color: #26535c;
}
QMenu#layers::item { padding: 7px 16px; }
QMenu#layers::item:selected { background: #255063; }
QMenu#layers::item:disabled { color: #8a9baa; }
"""


def _path(points):
    path = QPainterPath()
    if points:
        path.moveTo(points[0][0], -points[0][1])
        for x, y in points[1:]:
            path.lineTo(x, -y)
    return path


def _polygon(shape):
    path = QPainterPath()
    for part in getattr(shape, "geoms", (shape,)):
        if hasattr(part, "exterior"):
            for ring in (part.exterior, *part.interiors):
                path.addPolygon(QPolygonF([QPointF(x, -y) for x, y in ring.coords]))
    return path


def _pen(color, width):
    return QPen(QColor(color), width, Qt.SolidLine, Qt.RoundCap, Qt.RoundJoin)


def _mm(x):
    return f"{x:.3f}".replace(".", ",")


@dataclass
class _Drag:
    hit: object
    pressed: tuple
    pos: object
    checked: tuple | None = None
    proposal: object = None
    # Start with a brief pause before the first expensive operation. Adapt
    # within this drag, so another (easier) region can preview more often.
    cost_ms: float = 60.
    vertex: int | None = None


class ManualView(BoardView):
    """BoardView's millimetre transform and navigation, with per-wire graphics.

    Fixed geometry is drawn once. A drag paints only the transient overlay.
    """

    def __init__(self, dialog):
        super().__init__()
        self.dialog = dialog
        self._wire_items = {}
        self._via_items = {}
        self._fixed = []
        self._ghosts = []
        self._focus = None
        self.viewport().setMouseTracking(True)
        self.viewport().setCursor(Qt.CrossCursor)
        self.setFocusPolicy(Qt.StrongFocus)
        board = copy.copy(dialog.board)
        board.pads = [p for p in board.pads if not p.is_via]
        board.obstacles = []
        self.set_board(board)
        for obstacle in dialog.board.obstacles:
            copper = obstacle.net_id >= 0 or obstacle.copper
            pen = QPen(QColor("#9faea7" if copper else "#ff7b76"), 0,
                       Qt.SolidLine if copper else Qt.DashLine)
            brush = QBrush(QColor("#69797d") if copper else QColor(164, 51, 49, 85))
            item = self.scene().addPath(_polygon(obstacle.shape), pen, brush)
            item.setZValue(4 if copper else -4)
            self._fixed.append((item, obstacle))
        self.setBackgroundBrush(QColor("#09141b"))

    def refresh(self):
        """Keep inactive tracks dim and render true per-wire widths, even after necking."""
        dlg = self.dialog
        result = dlg.editor.result
        active = dlg.layer_index
        others = dlg.others.isChecked()
        scene = self.scene()
        self._reset_ghosts()
        for item, obstacle in self._fixed:
            item.setVisible(obstacle.on(active) or others)
            item.setOpacity(1 if obstacle.on(active) else .2)
        for item, pad in self.pad_items:
            item.setVisible(pad.on(active) or others)
            item.setOpacity(1 if pad.on(active) else .18)
        for wire in self._wire_items.keys() - result.polylines.keys():
            for item in self._wire_items.pop(wire)[1]:
                scene.removeItem(item)
        self.trace_items = []
        self.detail_items = []
        locks = dlg.editor.locks
        for wire, points in result.polylines.items():
            layer, net = result.wire_layer[wire], result.wire_net[wire]
            drops = result.teardrops.get(wire, ())
            width = drawn_width(result.board, net, wire, result.stats)
            locked = wire in locks
            key = (points, layer, net, width, drops, locked)
            prev, items = self._wire_items.get(wire, (None, []))
            color = QColor(LAYER_COLORS[layer % len(LAYER_COLORS)])
            if prev != key:
                for item in items:
                    scene.removeItem(item)
                items = [scene.addPath(_path(points))]
                for outline in drops:
                    path = _path(outline[:5])
                    path.closeSubpath()
                    items.append(scene.addPath(path, QPen(Qt.NoPen), QBrush(color)))
                if locked:
                    pen = QPen(QColor("#f7db89"), 1, Qt.DashLine)
                    pen.setCosmetic(True)
                    items.append(scene.addPath(_path(points), pen))
                self._wire_items[wire] = (key, items)
            show = layer == active or others
            for i, item in enumerate(items):
                item.setVisible(show)
                item.setOpacity(1 if layer == active else .21)
                item.setZValue((21 if layer == active else 12) + (1 if i else 0))
            if show:
                self.trace_items.append((items[0], width, color))
                self.detail_items.extend(items[1:1+len(drops)])
        vias = {v.pad_id: v for v in result.vias}
        for ident in self._via_items.keys() - vias.keys():
            for item in self._via_items.pop(ident)[1]:
                scene.removeItem(item)
        for ident, via in vias.items():
            old, items = self._via_items.get(ident, (None, []))
            if old is not via:
                for item in items:
                    scene.removeItem(item)
                self._add_pad(via, live=True)
                self._via_items[ident] = (via, self.live_items[:])
                self.live_items.clear()
        self._level_of_detail(force=True)
        self.highlight(force=True)
        self.viewport().update()

    def highlight(self, force=False):
        dlg = self.dialog
        focus = dlg.highlight_nets()
        if not force and focus == self._focus:
            return
        self._focus = focus
        self._reset_ghosts()
        def opacity(net, active):
            return (1. if active else .45 if focus else .2) * (.15 if focus and net not in focus else 1.)
        for item, pad in self.pad_items:
            item.setOpacity(opacity(pad.net_id, pad.on(dlg.layer_index)))
        for item, obstacle in self._fixed:
            if obstacle.net_id >= 0:
                item.setOpacity(opacity(obstacle.net_id, obstacle.on(dlg.layer_index)))
        for key, items in self._wire_items.values():
            for item in items:
                item.setOpacity(opacity(key[2], key[1] == dlg.layer_index))
        for pad, items in self._via_items.values():
            for item in items:
                item.setOpacity(opacity(pad.net_id, pad.on(dlg.layer_index)))
        self.viewport().update()

    def _reset_ghosts(self):
        for item, opacity in self._ghosts:
            item.setOpacity(opacity)
        self._ghosts.clear()

    def preview(self, proposal=None):
        self.dialog.preview = proposal
        self._reset_ghosts()
        if proposal and proposal.ok and self.dialog.drag:
            for wire in proposal.paths:
                for item in self._wire_items.get(wire, (None, []))[1]:
                    self._ghosts.append((item, item.opacity()))
                    item.setOpacity(.16)
        self.viewport().update()

    def drawForeground(self, painter, rect):
        dlg = self.dialog
        painter.save()
        scale = self.transform().m11()

        def halo(point, color, pixels=6):
            painter.setPen(_pen(color, 1.8 / scale))
            painter.setBrush(Qt.NoBrush)
            painter.drawEllipse(QPointF(point[0], -point[1]), pixels / scale, pixels / scale)

        result = dlg.editor.result
        focus_pair = dlg.navigator.pair
        if focus_pair and dlg.start is not None and focus_pair[0] != dlg.net:
            focus_pair = None
        isolated = focus_pair and dlg.navigator.only.isChecked()
        if dlg.guides.isChecked():
            pen = QPen(QColor("#80dcff"), 2.3 if isolated else 1.2, Qt.DashLine)
            inferred = QPen(QColor(_WARNING), 2.3 if isolated else 1.6, Qt.DotLine)
            for style in (pen, inferred):
                style.setCosmetic(True)
            visible_pairs = (focus_pair,) if isolated else dlg.pending_pairs
            for net, start, end in visible_pairs:
                if (dlg.start is not None and net != dlg.net) or (self._focus and net not in self._focus):
                    continue
                if not dlg.others.isChecked() and not (start.on(dlg.layer_index) or end.on(dlg.layer_index)):
                    continue
                a, b = start.centre, end.centre
                proposed = (start.pad_id, end.pad_id) in dlg.inferred
                painter.setPen(inferred if proposed else pen)
                painter.drawLine(QPointF(a[0], -a[1]), QPointF(b[0], -b[1]))
                if focus_pair and start is focus_pair[1] and end is focus_pair[2]:
                    for letter, pad in zip("AB", (start, end)):
                        if not dlg.others.isChecked() and not pad.on(dlg.layer_index):
                            continue
                        color = _WARNING if proposed else "#80dcff"
                        halo(pad.centre, "#101d29", 11.5)
                        halo(pad.centre, color, 10)
                        painter.save()
                        pos = painter.worldTransform().map(QPointF(pad.centre[0], -pad.centre[1]))
                        painter.resetTransform()
                        painter.setPen(Qt.NoPen)
                        painter.setBrush(QColor("#101d29"))
                        painter.drawEllipse(pos+QPointF(14, -14), 9, 9)
                        painter.setPen(QColor(color))
                        painter.drawText(QRectF(pos.x()+5, pos.y()-23, 18, 18), Qt.AlignCenter, letter)
                        painter.restore()
        if dlg.mode == "draw" and dlg.guides.isChecked():
            for pad in (focus_pair[1:] if isolated else dlg.endpoints.values()):
                if (pad.on(dlg.layer_index) and (not self._focus or pad.net_id in self._focus)
                        and dlg.board.can_route(pad.net_id, dlg.layer_index)
                        and (dlg.start is None or pad.net_id == dlg.net)):
                    halo(pad.centre, "#102b36", 6.4)
                    halo(pad.centre, "#102b36", 3.6)
                    halo(pad.centre, "#63ffbc", 5)
        if dlg.start is not None:
            halo(dlg.start, _LIGHT)
        if dlg.selection and not (dlg.drag and dlg.preview):
            hit = dlg.selection
            if hit.kind == "trace":
                for w, k in dlg.multi:
                    width = drawn_width(result.board, result.wire_net[w], w, result.stats)
                    painter.setPen(_pen("#ffdf77", max(3.2 / scale, width)))
                    painter.drawPath(_path(result.polylines[w][k:k+2]))
                if len(dlg.multi) == 1:
                    states = dlg.editor.handle_states(hit.wire)
                    painter.setPen(_pen("#0c202d", 1.5 / scale))
                    for i, (x, y) in enumerate(result.polylines[hit.wire]):
                        color = ("#ffffff", "#ff6372", "#56b9ff")[states[i]]
                        if hit.wire in dlg.editor.locks:
                            color = "#9babb7"
                        painter.setBrush(QColor("#ffcf50" if dlg.node == i and not states[i] else color))
                        r = (5.7 if i == dlg.node else 4.4) / scale
                        painter.drawEllipse(QPointF(x, -y), r, r)
                    painter.setBrush(Qt.NoBrush)
            else:
                halo(hit.point, "#ffdf77")
        if dlg.snap and not dlg.drag:
            halo(dlg.snap.point, _INFO, 7)
        proposal = dlg.preview
        if proposal:
            color = _STOP if not proposal.ok else _WARNING if proposal.limited else _OK
            for wire, points in proposal.paths.items():
                if wire in result.wire_net:
                    width = drawn_width(result.board, result.wire_net[wire], wire, result.stats)
                else:
                    width = dlg.editor.width(dlg.net)
                pushed = (dlg.drag and proposal.ok and wire not in {w for w, _ in dlg.multi})
                painter.setPen(_pen("#4cc5ff" if pushed else color, max(2.4 / scale, width)))
                painter.drawPath(_path(points))
            if proposal.via is not None:
                halo(proposal.via.centre, color, max(5, proposal.via.radius * scale))
            if not proposal.ok or proposal.limited:
                halo(dlg.cursor_mm, _STOP if not proposal.ok else _WARNING)
                if (blocker := getattr(dlg.editor._check, "last_blocker", None)) is not None:
                    painter.setPen(_pen(_STOP, 2. / scale))
                    painter.setBrush(QColor(255, 67, 78, 74))
                    painter.drawPath(_polygon(blocker.shape))
        if dlg.box:
            a, b = dlg.box[0], dlg.cursor_mm
            painter.setPen(QPen(QColor("#82d8ff"), 1.3 / scale, Qt.DashLine))
            painter.setBrush(QColor(48, 179, 255, 44))
            painter.drawRect(QRectF(QPointF(a[0], -a[1]), QPointF(b[0], -b[1])).normalized())
        painter.restore()

    def mousePressEvent(self, event):
        self.setFocus(Qt.MouseFocusReason)
        pos = event.position().toPoint()
        if event.button() == Qt.MiddleButton:
            super().mousePressEvent(event)
            return
        if event.button() == Qt.LeftButton:
            self.dialog.press(pos, bool(event.modifiers() & Qt.ControlModifier))
        elif event.button() == Qt.RightButton and not self.dialog.drag and not self.dialog.box:
            self.dialog.hover(pos)
            self.dialog.layer_menu(self.viewport().mapToGlobal(pos))
        event.accept()

    def mouseDoubleClickEvent(self, event):
        if event.button() == Qt.LeftButton and self.dialog.start is None:
            self.dialog.insert_handle(event.position().toPoint())
            event.accept()
        else:
            super().mouseDoubleClickEvent(event)

    def mouseMoveEvent(self, event):
        if self._pan_from is not None:
            super().mouseMoveEvent(event)
            return
        self.dialog.queue_hover(event.position().toPoint())
        event.accept()

    def mouseReleaseEvent(self, event):
        if event.button() == Qt.MiddleButton:
            super().mouseReleaseEvent(event)
            self.viewport().setCursor(Qt.CrossCursor)
        elif event.button() == Qt.LeftButton:
            self.dialog.release(event.position().toPoint())
        event.accept()

    def wheelEvent(self, event):
        super().wheelEvent(event)
        self.dialog.queue_hover(event.position().toPoint())



class ManualDialog(QDialog):
    """Isolated editing session. Only a successful full check can accept it."""

    def __init__(self, editor, parent=None, validate=None):
        super().__init__(parent)
        self.setWindowTitle("Astra 41  ·  Manual control")
        self.setWindowFlag(Qt.WindowMaximizeButtonHint)
        self.setObjectName("manual30")
        self.setStyleSheet(_STYLE)
        space = self.screen().availableGeometry()
        self.resize(round(space.width() * .95), round(space.height() * .92))
        self.editor = editor
        self.validate = validate
        self.board = editor.result.board
        self.terminals = {p.pad_id: p for p in self.board.pads if not p.is_via}
        if editor.origins is None:
            editor.prepare_origins()
        self.pad_names = {p.pad_id: p.name for p in self.board.pads}
        self.mode = "draw"
        self.layer_index = 0
        self.start = self.net = self.snap = self.selection = self.preview = self.drag = None
        self.steps = []
        self.multi = set()
        self.box = self.node = None
        self.cursor_mm = (0., 0.)
        self._hover_timer = QTimer(self)
        self._hover_timer.setSingleShot(True)
        self._hover_timer.timeout.connect(lambda: self.hover(self._hover_pos))
        self._validating = False
        self._first_show = True
        self._focus36 = None
        self._build()
        self._sync_guides()
        self.open_pairs = self.pending_pairs
        self._shortcuts()
        self._refresh()
        self._guide()

    @staticmethod
    def _label(text="", variant="", wrap=False):
        label = QLabel(text)
        label.setTextFormat(Qt.PlainText)
        label.setObjectName(variant)
        label.setWordWrap(wrap)
        return label

    @staticmethod
    def _button(title, func, tip, *, toggle=False):
        button = QPushButton(title)
        button.setToolTip(tip)
        button.setCheckable(toggle)
        button.setAutoDefault(False)
        button.clicked.connect(lambda: func())
        return button

    def _build(self):
        root = QVBoxLayout(self)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(0)
        bar = QFrame()
        bar.setObjectName("bar")
        tools = QHBoxLayout(bar)
        tools.setContentsMargins(12, 9, 12, 9)
        tools.setSpacing(5)
        root.addWidget(bar)
        self.draw_button = self._button("Route", lambda: self.set_mode("draw"), "T  ·  Start at an unconnected pad or select an existing segment", toggle=True)
        self.move_button = self._button("Move", lambda: self.set_mode("move"), "M  ·  Select or drag a segment", toggle=True)
        self.via_button = self._button("Via", self.layer_menu, "V  ·  Change layers or suggest a via near the cursor")
        self.lock_button = self._button("Lock trace", self.toggle_lock, "L  ·  Lock or unlock the entire selected trace")
        self.delete_button = self._button("Delete", self.remove, "Delete  ·  Remove the segment or manually placed via")
        self.rebuild_button = self._button("Rebuild", self.rebuild, "R  ·  Simplify between the nearest fixed points")
        self.undo_button = self._button("Undo", self.undo, "Ctrl+Z  ·  Undo the last operation")
        self.redo_button = self._button("Redo", self.redo, "Ctrl+Y  ·  Redo")
        for button in (self.draw_button, self.move_button, self.via_button, self.lock_button,
                       self.rebuild_button, self.delete_button, self.undo_button, self.redo_button):
            tools.addWidget(button)
        tools.addStretch()
        self.nav_button = self._button("Open connections", self._toggle_navigator,
                                       "Ctrl+F  ·  Find a net, component or pad", toggle=True)
        tools.addWidget(self.nav_button)
        tools.addWidget(self._button("Fit board", self.fit, "F  ·  Show the entire board"))
        body = QHBoxLayout()
        body.setSpacing(0)
        root.addLayout(body, 1)
        self.view = ManualView(self)
        self.navigator = PendingNavigator(self)
        self.nav_button.toggled.connect(self._display_navigator)
        body.addWidget(self.navigator)
        body.addWidget(self.view, 1)
        panel = QFrame()
        panel.setObjectName("controls")
        scroll = QScrollArea()
        scroll.setFrameShape(QFrame.NoFrame)
        scroll.setWidgetResizable(True)
        scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        scroll.setFixedWidth(274)
        scroll.setWidget(panel)
        body.addWidget(scroll)
        col = QVBoxLayout(panel)
        col.setContentsMargins(15, 14, 15, 12)
        col.setSpacing(5)
        col.addWidget(self._label("ACTIVE LAYER", "section"))
        self.layers = QComboBox()
        self.layers.setSizeAdjustPolicy(QComboBox.AdjustToMinimumContentsLengthWithIcon)
        for i in range(len(self.board.layers)):
            color = QPixmap(12, 12)
            color.fill(QColor(LAYER_COLORS[i % len(LAYER_COLORS)]))
            self.layers.addItem(QIcon(color), self.layer_name(i))
        self.layers.activated.connect(self.set_layer)
        col.addWidget(self.layers)
        self.others = QCheckBox("Show other layers")
        self.others.setChecked(True)
        self.others.toggled.connect(self.view.refresh)
        col.addWidget(self.others)
        self.refs = QCheckBox("Component references")
        self.refs.setChecked(True)
        self.refs.toggled.connect(self.view.set_names_visible)
        col.addWidget(self.refs)
        self.guides = QCheckBox()
        self.guides.toggled.connect(self.view.viewport().update)
        self.guides.setChecked(True)
        self.guides.setToolTip("Blue lines show known pairs. Dotted amber lines show reconstructed pairs. Green circles mark valid starts on the active layer. Run DRC also recalculates planes.")
        col.addWidget(self.guides)
        self.emphasis = QCheckBox("Highlight selected net")
        self.emphasis.toggled.connect(lambda: self.view.highlight())
        col.addWidget(self.emphasis)
        col.addSpacing(7)
        route = QHBoxLayout()
        route.addWidget(self._label("ROUTING", "section"))
        self.shape = QComboBox()
        self.shape.addItems(["45° / 90°", "Free", "Smart"])
        self.shape.setToolTip("Free moves corners in any direction. Smart compares bends and alignments as you drag.")
        self.shape.activated.connect(self._rerender)
        route.addWidget(self.shape, 1)
        col.addLayout(route)
        push = QHBoxLayout()
        push.addWidget(self._label("SHOVE", "section"))
        self.limit = QComboBox()
        self.limit.addItems(["1 trace only", "Up to 2", "Up to 3", "Up to 4", "Up to 5"])
        self.limit.setCurrentIndex(4)
        self.limit.setToolTip("Includes the selected trace")
        push.addWidget(self.limit, 1)
        col.addLayout(push)
        self.alternate = QCheckBox("Flip bend   (B)")
        self.alternate.toggled.connect(self._rerender)
        col.addWidget(self.alternate)
        self.magnet = QCheckBox("Snap traces and vias")
        self.magnet.setToolTip("Smart mode looks for even spacing between parallel traces and aligns new vias with existing ones.")
        self.magnet.setChecked(True)
        col.addWidget(self.magnet)
        col.addSpacing(7)
        col.addWidget(self._label("SELECTION", "section"))
        self.net_value = self._label("—", "value")
        self.net_value.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
        self.net_detail = self._label("—", "tip", True)
        col.addWidget(self.net_value)
        col.addWidget(self.net_detail)
        self.coords = self._label("", "tip")
        col.addWidget(self.coords)
        self.summary = self._label("", "tip", True)
        col.addWidget(self.summary)
        col.addStretch()
        col.addWidget(self._label("SHORTCUTS", "section"))
        tips = self._label("Drag empty space to select\nCtrl + click  Toggle selection\nDouble-click  Add point\nCtrl + point  Lock or unlock\nDel  Delete   ·   Ctrl+Z  Undo\nV  Change layer   ·   Esc  Exit", "tip")
        tips.setMinimumHeight(tips.fontMetrics().lineSpacing() * 6 + 6)
        col.addWidget(tips)
        col.addWidget(self._label("Gray indicates fixed copper. Run DRC in EasyEDA as well.", "tip", True))
        foot = QFrame()
        foot.setObjectName("foot")
        line = QHBoxLayout(foot)
        line.setContentsMargins(12, 8, 12, 8)
        self.status = self._label()
        self.status.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
        line.addWidget(self.status, 1)
        self.check_button = self._button("Run DRC", self.check,
            "Check the draft in Astra. After export, refill planes and run final DRC in EasyEDA.")
        self.cancel_button = self._button("Cancel", self.reject, "Exit without applying the draft")
        self.apply_button = self._button("Apply", lambda: self.check(True),
            "Apply changes after internal validation. Check the final design in EasyEDA.")
        self.apply_button.setObjectName("commit")
        for button in (self.check_button, self.cancel_button, self.apply_button):
            line.addWidget(button)
        root.addWidget(foot)

    def set_guides(self, result):
        # Keep the audited reference distinct from the current draft.
        self.editor.prepare_origins(result.stats.get("checkpoint_pad_groups"))
        self._sync_guides()
        self.open_pairs = self.pending_pairs

    def _sync_guides(self):
        self.editor.refresh_signals()
        origins = self.editor.origins
        self.pending_pairs = [(n, self.terminals[a], self.terminals[b]) for n, a, b in origins.pairs()]
        known = {tuple(sorted((a, b))) for rows in self.editor.result.stats.get("manual_references", {}).values()
                 for a, b, _, tag in rows if tag != "reconstructed"}
        self.inferred = {(a.pad_id, b.pad_id) for _, a, b in self.pending_pairs
                         if tuple(sorted((a.pad_id, b.pad_id))) not in known}
        self.endpoints = {p.pad_id: p for _, a, b in self.pending_pairs for p in (a, b)}
        label = f'Open connections ({len(self.pending_pairs)})'
        if self.inferred and not origins.stale():
            label += f' · {len(self.inferred)} inferred'
        self.guides.setText(label + (" · check planes" if origins.stale() else ""))
        self.guides.setEnabled(bool(self.pending_pairs))
        self.navigator.sync()
        self.view.viewport().update()

    def _display_navigator(self, visible):
        self.navigator.setVisible(visible)
        self._describe(self.selection or self.snap)
        self.layout().activate()
        self.view.highlight()
        self.view.viewport().update()
        if not visible:
            self.view.setFocus()

    def _toggle_navigator(self):
        if self.nav_button.isChecked() and self.navigator.search.isEnabled():
            self.navigator.search.setFocus()

    def _find_pending(self):
        self.nav_button.setChecked(True)
        self._toggle_navigator()
        self.navigator.search.selectAll()

    def request_focus36(self, focus):
        if self._first_show:
            self._focus36 = focus
            return
        if "pads" in focus:
            self.nav_button.setChecked(True)
            found = self.navigator.focus_pair(focus["pads"])
        elif "wire" in focus:
            found = focus_trace(self, focus["wire"], focus.get("segment"))
        else:
            found = False
        if not found:
            self._message("This item is missing from the current draft. Check the board revision.", _WARNING)

    def _shortcuts(self):
        for key, action in (("Ctrl+F", self._find_pending), ("F3", lambda: self.navigator.advance(1)),
                            ("Shift+F3", lambda: self.navigator.advance(-1)),
                            ("T", lambda: self.set_mode("draw")), ("M", lambda: self.set_mode("move")),
                            ("B", self.alternate.toggle), ("F", self.fit), ("V", self.layer_menu),
                            ("Ctrl+0", self.fit), ("Ctrl+Z", self.undo), ("Ctrl+Y", self.redo),
                            ("Ctrl+Shift+Z", self.redo), ("Backspace", self.back), ("Esc", self.stop),
                            ("Delete", self.remove), ("L", self.toggle_lock), ("R", self.rebuild)):
            QShortcut(QKeySequence(key), self, action)

    def showEvent(self, event):
        super().showEvent(event)
        if self._first_show:
            self._first_show = False
            QTimer.singleShot(0, self, self._initial_fit)

    def _initial_fit(self):
        self.fit()
        self._guide()
        if self._focus36 is not None:
            focus, self._focus36 = self._focus36, None
            self.request_focus36(focus)

    def fit(self):
        self.view.fit()
        self.view.setFocus()
        self._locate()

    def _locate(self):
        pos = self.view.viewport().mapFromGlobal(self.cursor().pos())
        if self.view.viewport().rect().contains(pos):
            self.queue_hover(pos)

    def layer_name(self, i):
        name = (self.board.layers + self.board.unrouted)[i]
        rule = self.board.layer_constraints.get(i)
        if rule and rule.allowed_nets is not None:
            names = [self._name(n) for n in sorted(rule.allowed_nets)]
            name += "  ·  " + (", ".join(names) or "reservada")
        if i >= len(self.board.layers):
            name += "  ·  no traces"
        return f"{i+1}   {name}"

    def _name(self, net):
        return self.board.net_names.get(net, str(net) if net >= 0 else "No net")

    def _message(self, text, color=_INFO):
        text = _native_hint(text)
        self.status.setToolTip(text)
        self.status.setStyleSheet(f"QLabel {{color: {color}}}")
        self.status.setText(text)

    def _guide(self):
        self._message("Start at a pad with a green circle. Click a trace to select or drag to move." if self.mode == "draw" and self.guides.isChecked()
                      else "Start at an unconnected pad. Click a trace to select or drag to move." if self.mode == "draw"
                      else "Click a segment to select or drag to move.")

    def _refresh(self):
        self.view.preview()
        self.snap = None
        self._sync_guides()
        self.view.refresh()
        self._controls()
        self.view.setFocus()

    def highlight_nets(self):
        if not self.emphasis.isChecked():
            return frozenset()
        if self.start is not None:
            return frozenset([self.net])
        if self.multi:
            return frozenset(self.editor.result.wire_net[w] for w, _ in self.multi)
        if self.selection:
            return frozenset([self.selection.net])
        return frozenset([self.navigator.pair[0]]) if self.navigator.pair else frozenset()

    def _clear_selection(self):
        self.selection = self.node = self.box = None
        self.multi.clear()

    def _controls(self):
        active = self.start is not None
        self.navigator.controls()
        self.layers.setCurrentIndex(self.layer_index)
        self.layers.setEnabled(not active)
        self.layers.setToolTip("While routing, press V or right-click." if active else "Choose the working layer")
        self.draw_button.setChecked(self.mode == "draw")
        self.move_button.setChecked(self.mode == "move")
        self.via_button.setEnabled(active)
        self.undo_button.setEnabled(self.editor.can_undo)
        self.redo_button.setEnabled(self.editor.can_redo)
        wire = self.selection.wire if self.selection and self.selection.kind == "trace" else None
        locked = wire in self.editor.locks
        fixed = wire in self.editor.fixed_wires
        self.lock_button.setEnabled(wire is not None and not fixed and len(self.multi) == 1)
        self.rebuild_button.setEnabled(wire is not None and not locked and len(self.multi) == 1)
        self.lock_button.setText("Protected" if fixed else "Unlock" if locked else "Lock trace")
        handmade = (self.selection and self.selection.kind == "via"
                    and self.selection.wire in self.editor.result.stats.get("manual_vias", ()))
        protected = bool(self.multi and any(w in self.editor.locks for w, _ in self.multi))
        if self.node is not None and wire is not None:
            protected |= bool(self.editor.handle_states(wire)[self.node])
        self.delete_button.setEnabled(not active and bool(handmade or (wire is not None and not protected)))
        self.delete_button.setText("Remove point" if self.node is not None else "Delete")
        self.apply_button.setEnabled(self.editor.dirty and self.validate is not None)
        self.check_button.setEnabled(self.validate is not None)
        self.summary.setText(f'{len(self.editor.locks)} locked   ·   {len(self.editor.result.vias)} vias\n' +
                             ("Draft modified" if self.editor.dirty else "No changes"))
        self._describe(self.selection or self.snap)
        self.view.highlight()

    def _describe(self, hit):
        if len(self.multi) > 1:
            self.net_value.setText(f'{len(self.multi)} segments')
            self.net_value.setToolTip("")
            wires = {w for w, _ in self.multi}
            self.net_detail.setText(f'{len(wires)} trace(s) · {len(wires & self.editor.locks)} protected')
            return
        net = self.net if self.start is not None else hit.net if hit else None
        if net is None and self.navigator.pair:
            net, a, b = self.navigator.pair
            name = self._name(net)
            self.net_value.setToolTip(name)
            self.net_value.setText(self.net_value.fontMetrics().elidedText(name, Qt.ElideMiddle, 218))
            self.net_detail.setText(f'Guide A → B   ·   {_mm(self.editor.width(net))} mm')
            return
        if net is None:
            self.net_value.setText("—")
            self.net_value.setToolTip("")
            self.net_detail.setText("Select a net on the board.")
            return
        label = self._name(net)
        self.net_value.setToolTip(label)
        self.net_value.setText(self.net_value.fontMetrics().elidedText(label, Qt.ElideMiddle, 218))
        if not hit:
            detail = "Routing"
        elif hit.kind == "pad":
            detail = self.pad_names.get(hit.wire) or f"Pad {hit.wire}"
            if any(hit.wire in pair for pair in self.inferred):
                detail += " · reconstructed pair"
        elif hit.kind == "via":
            detail = f"Via {hit.wire}"
        elif hit.kind == "fixed":
            detail = "Fixed copper"
        else:
            detail = ("Protected trace" if hit.wire in self.editor.fixed_wires else
                      "Locked trace" if hit.wire in self.editor.locks else f'Trace {hit.wire} · segment {hit.segment + 1}')
        if net >= 0:
            width = self.editor.width(net)
            if self.start is None and hit.kind == "trace":
                width = drawn_width(self.board, net, hit.wire, self.editor.result.stats)
            detail += f"   ·   {_mm(width)} mm"
        if self.node is not None:
            detail = f'Point {self.node + 1} · ' + ("movable", "locked", "terminal")[self.editor.handle_states(hit.wire)[self.node]]
        self.net_detail.setText(detail)

    def set_mode(self, mode):
        if self.drag:
            return
        self.mode = mode
        self.stop()

    def set_layer(self, layer):
        if self.drag or self.start is not None or not 0 <= layer < len(self.board.layers):
            self.layers.setCurrentIndex(self.layer_index)
            return
        self.layer_index = layer
        self.stop()
        self.view.refresh()

    def stop(self):
        self._hover_timer.stop()
        self._clear_selection()
        self.drag = self.start = self.net = self.snap = self.selection = None
        self.steps.clear()
        self.view.preview()
        self._controls()
        self._guide()
        self.view.setFocus()

    def queue_hover(self, pos):
        if self.box:
            self._coordinates(self._mm_point(pos))
            self.view.viewport().update()
            return
        # Keep one timer and one point, never a queue of stale DRC jobs.
        if self.drag:
            point = self._mm_point(pos)
            pending = self._hover_timer.isActive()
            if pending and self._hover_pos == pos and self.cursor_mm == point:
                return
            self._hover_pos = pos
            self._coordinates(point)
            if self.drag.checked == self._drag_key() and self.preview:
                self._hover_timer.stop()
                return
            if self.preview:
                self.view.preview()  # Never display a valid ghost at the old location.
            if (pos - self.drag.pos).manhattanLength() < 3:
                self._hover_timer.stop()
                self._guide()
                return
            if not pending:
                self._message("Adjusting shove. Release to check the position or press Esc to cancel.")
            # Cheap regions sample continuously. For slow regions let the
            # pointer settle first, leaving Qt free to handle clicks and Esc.
            if self.drag.cost_ms > 40:
                self._hover_timer.start(min(150, max(55, round(self.drag.cost_ms / 4))))
            elif not pending:
                self._hover_timer.start(33)
            return
        self._hover_pos = pos
        if not self._hover_timer.isActive():
            self._hover_timer.start(16)

    def _mm_point(self, pos):
        q = self.view.mapToScene(pos)
        return q.x(), -q.y()

    def _hit(self, pos, net=None, traces_only=False):
        return self.editor.pick(self.layer_index, self._mm_point(pos),
                                min(.45, 5.5 / self.view.transform().m11()), net,
                                traces_only=traces_only)

    def _rerender(self):
        self.view.setFocus()
        if self.start is not None:
            self._preview_draw()

    def _angles(self):
        return dict(alternate=self.alternate.isChecked(), free=self.shape.currentIndex() == 1)

    def _movement(self):
        return ("45", "free", "smart")[self.shape.currentIndex()]

    def _magnet_mm(self):
        return min(.6, 8. / self.view.transform().m11()) if self.magnet.isChecked() else 0.

    def _drag_key(self):
        return self.cursor_mm, self.limit.currentIndex()+1, self._movement(), self._magnet_mm()

    def _movement_preview(self, d, target, limit):
        editor = self.editor
        editor._check.last_blocker = None
        single = len(self.multi) == 1 and d.vertex is None
        if single and self._movement() == "45":
            return editor.move(d.hit.wire, d.hit.segment, target, limit)
        selected = ([(d.hit.wire, d.vertex, True)] if d.vertex is not None
                    else [(w, i, False) for w, i in sorted(self.multi)])
        delta = tuple(v-u for u, v in zip(d.pressed, self.cursor_mm))
        proposal = editor.adjust(self.layer_index, selected, delta, self._movement(), self._magnet_mm())
        if single and not proposal.ok and limit > 1 and self._movement() == "smart":
            pushed = editor.move(d.hit.wire, d.hit.segment, target, limit)
            if pushed.ok:
                return pushed
        return proposal

    def _preview_draw(self):
        self.editor._check.last_blocker = None
        point = self.snap.point if self.snap else self.cursor_mm
        if math.dist(point, self.start) < 1e-6:
            self.view.preview()
            self._message("Move the crosshair and click to place the next segment.")
            return
        proposal = self.editor.draw(self.net, self.layer_index, self.start, point, **self._angles())
        self.view.preview(proposal)
        if proposal.ok:
            length = sum(math.dist(a, b) for pts in proposal.paths.values() for a, b in zip(pts, pts[1:]))
            verb = "connect to the net" if self.snap else "place the segment"
            self._message(f'{_mm(length)} mm   ·   Click to {verb}.', _OK)
        else:
            self._message(proposal.reason, _STOP)

    def _coordinates(self, point):
        self.cursor_mm = point
        x, y = self.cursor_mm
        self.coords.setText(f"X {_mm(x)}   Y {_mm(y)} mm")

    def hover(self, pos):
        self._hover_timer.stop()
        self._coordinates(self._mm_point(pos))
        if self.drag:
            d = self.drag
            if (pos - d.pos).manhattanLength() < 3:
                self.view.preview()
                return
            limit = self.limit.currentIndex()+1
            # The drag fixes the wire, segment and grab offset. Include the
            # mapped point, not just the pixel, because zoom/pan may change it.
            key = self._drag_key()
            if d.checked != key:
                x, y = self.cursor_mm
                target = (x + d.hit.point[0] - d.pressed[0], y + d.hit.point[1] - d.pressed[1])
                started = perf_counter()
                d.proposal = self._movement_preview(d, target, limit)
                d.cost_ms = (perf_counter() - started) * 1000
                d.checked = key
            proposal = d.proposal
            self.view.preview(proposal)
            count = f'{len(proposal.paths)} of {limit} traces'
            if len(self.multi) > 1 or d.vertex is not None:
                count = f'{len(proposal.paths)} trace(s)'
            if not proposal.ok:
                self._message(proposal.reason, _STOP)
            elif proposal.limited:
                self._message(f"{proposal.reason}   ·   {count}", _WARNING)
            elif proposal.reason:
                self._message(f'{proposal.reason}   ·   Release to apply.', _OK)
            else:
                self._message(f'{count}   ·   Release to move or press Esc to cancel.', _OK)
            return
        self.snap = self._hit(pos, self.net)
        if self.start is not None and self.snap is None and self.shape.currentIndex() == 0:
            # Absorb cursor pixel rounding before asking the router for its
            # 45° corner. Never alter the exact anchor of an actual object.
            pixels = 2 / self.view.transform().m11()
            self.cursor_mm = tuple(a if abs(a-b) <= pixels else b
                                   for a, b in zip(self.start, self.cursor_mm))
        self._describe(self.selection or self.snap)
        if self.start is not None:
            self._preview_draw()
        else:
            self.view.viewport().update()

    def _pick_node(self, pos, ctrl):
        if len(self.multi) != 1 or self.start is not None or not self.selection:
            return False
        wire = self.selection.wire
        points = self.editor.result.polylines[wire]
        cursor = self._mm_point(pos)
        distance, i = min((math.dist(p, cursor), i) for i, p in enumerate(points))
        if distance * self.view.transform().m11() > 6.5:
            return False
        if self.mode == "draw" and not ctrl:
            pad = self._hit(pos)
            if pad and self.editor.origins.can_start(pad.kind, pad.net, pad.wire):
                return False
        self._hover_timer.stop()
        self.snap = None
        self._coordinates(cursor)
        self.node = i
        state = self.editor.handle_states(wire)[i]
        self.view.preview()
        self._controls()
        if state == 2 or wire in self.editor.locks:
            self._message("Electrical contact or protected trace.", _INFO)
        elif ctrl:
            self._edit(self.editor.pin(wire, i), "Point unlocked." if state else "Point locked.",
                       preserve_selection=True)
        elif state:
            self._message("Point locked. Ctrl + click to unlock.", _WARNING)
        else:
            self.drag = _Drag(self.selection, cursor, pos, vertex=i)
            self._message("Drag the point or press Delete to simplify without breaking the trace.")
        return True

    def insert_handle(self, pos):
        self._hover_timer.stop()
        self.drag = self.box = None
        self.view.preview()
        if self.start is not None:
            return
        hit = self._hit(pos, traces_only=True)
        if not hit:
            return
        edit = self.editor.vertex(hit.wire, hit.segment, self._movement(), hit.point)
        if not edit.ok or not self.editor.commit(edit):
            self._message(edit.reason, _WARNING)
            return
        self.multi = {(hit.wire, hit.segment)}
        self.selection, self.node = hit, hit.segment+1
        self._refresh()
        self._message("Point added. Drag the handle or Ctrl + click to lock it.", _OK)

    def _selected_set(self, items):
        self._clear_selection()
        self.multi = set(items)
        self.snap = None
        if self.multi:
            w, k = min(self.multi)
            path = self.editor.result.polylines[w]
            mid = tuple((a+b)/2 for a, b in zip(path[k], path[k+1]))
            self.selection = Hit("trace", w, k, mid, self.editor.result.wire_net[w])
        self._controls()
        self.view.preview()
        if self.multi:
            if not self.delete_button.isEnabled():
                self._message("Selection includes protected copper. Ctrl + click to deselect it.", _WARNING)
            else:
                self._message(f'{len(self.multi)} segment(s) · Drag the group or press Delete. Ctrl + click changes the selection.')
        else:
            self._guide()

    def press(self, pos, ctrl=False):
        if self._pick_node(pos, ctrl):
            return
        self.hover(pos)
        hit = self.snap
        if self.start is not None:
            if self.preview and self.preview.ok:
                end = next(iter(self.preview.paths.values()))[-1]
                self._place(self.preview, end, self.layer_index, bool(hit))
            return
        self.snap = self.node = None
        if not ctrl and self.mode == "draw" and hit and self.editor.origins.can_start(hit.kind, hit.net, hit.wire):
            self._clear_selection()
            if not self.board.can_route(hit.net, self.layer_index):
                self._controls()
                self.view.preview()
                self._message("Layer rules prevent routing this net here.", _STOP)
                return
            self.start, self.net = hit.point, hit.net
            self._controls()
            self._message("Click to place. Right-click to change layers. Esc to finish.")
            self.view.viewport().update()
            return
        self._select_segment(pos, hit, ctrl)

    def _select_segment(self, pos, hit, ctrl=False):
        # M permits picking the trace underneath a terminal. In T a click
        # on a terminal must never silently delete or drag copper below it.
        if self.mode == "move" and (not hit or hit.kind != "via"):
            hit = self._hit(pos, traces_only=True) or hit
        if not hit and self.others.isChecked():
            # Only select visible, unambiguous copper on another layer.
            other = [h for layer in range(len(self.board.layers)) if layer != self.layer_index
                     if (h := self.editor.pick(layer, self.cursor_mm,
                             min(.45, 5.5 / self.view.transform().m11()), traces_only=True))]
            if len(other) == 1:
                hit = other[0]
                self._clear_selection()
                self.layer_index = self.editor.result.wire_layer[hit.wire]
                self.view.refresh()
            elif other:
                self._clear_selection()
                self._controls()
                self.view.preview()
                self._message("Overlapping traces. Select the active layer to edit.", _WARNING)
                return
        if not hit:
            previous = set(self.multi) if ctrl else set()
            self._clear_selection()
            self.box = (self.cursor_mm, pos, previous)
        elif hit.kind == "trace":
            key = hit.wire, hit.segment
            if ctrl:
                self._selected_set(self.multi ^ {key})
                return
            if key not in self.multi:
                self.multi = {key}
        else:
            self._clear_selection()
        self.selection = hit
        self._controls()
        self.view.preview()
        if not hit:
            self._message("Drag the box around complete segments on the active layer.")
        elif hit.kind == "trace" and len(self.multi) > 1 and not self.delete_button.isEnabled():
            self._message("The group contains protected copper.", _WARNING)
        elif hit.kind == "trace" and hit.wire not in self.editor.locks:
            self.drag = _Drag(hit, self.cursor_mm, pos)
            self._message("Drag the group. Delete removes yellow segments. Ctrl+Z undoes changes." if len(self.multi)>1
                          else "White points can move, red points are locked and blue points are protected. Ctrl + click to toggle the lock.")
        elif hit.kind == "via":
            self._message("Delete removes a manually placed via with no attached segments." if self.delete_button.isEnabled()
                          else "A via cannot be a starting point. Start at a pad with an open connection.")
        elif hit.kind == "trace" and hit.wire in self.editor.fixed_wires:
            self._message("Segment protected by the router. Select an unlocked trace.", _WARNING)
        elif hit.kind == "trace":
            self._message("Trace locked. Press L to unlock.", _WARNING)
        elif hit.kind == "pad" and self.mode == "move":
            self._message("Fixed pad. Press T to route or select a segment on the active layer.", _WARNING)
        elif hit.kind == "pad":
            self._message("Run DRC to update open plane connections."
                          if self.editor.origins.needs_check(hit.net) else
                          "This pad has no open connections. Press M to select the trace beneath it.", _WARNING)
        else:
            self._message("Fixed board copper. Open the editable Astra checkpoint to adjust traces.", _WARNING)

    def _place(self, proposal, end, layer, finish=False):
        if not proposal.ok or not self.editor.commit(proposal):
            self._message(proposal.reason or "Could not place the proposed trace.", _STOP)
            return
        self.steps.append((self.start, self.layer_index))
        self.start = end
        self.layer_index = layer
        if finish:
            self.start = self.net = None
            self.steps.clear()
        self._refresh()
        self._message("Segment connected to the net. Run DRC to check connectivity." if finish
                      else "Segment placed. Continue routing or press Esc to finish.", _OK)

    def release(self, pos):
        if self.box:
            start, pressed, previous = self.box
            self._coordinates(self._mm_point(pos))
            box = self.editor.in_box(self.layer_index, start, self.cursor_mm) if (
                (pos - pressed).manhattanLength() >= 3) else set()
            self._selected_set(previous ^ box)
            return
        if not self.drag:
            return
        # Cancels any queued preview. Reuse only the exact last checked
        # position, otherwise recompute synchronously before committing.
        self.hover(pos)
        self.drag = None
        proposal = self.preview
        self.view.preview()
        if proposal and proposal.ok:
            if not self.editor.commit(proposal):
                self._message("Preview changed. Repeat the move.", _STOP)
                return
            self._clear_selection()
            self._refresh()
            self._message((proposal.reason or "Movement limit reached.") if proposal.limited
                          else f'Move confirmed for {len(proposal.paths)} trace(s).',
                          _WARNING if proposal.limited else _OK)

    def _layer_options(self):
        for i in range(len(self.board.layers) + len(self.board.unrouted)):
            allowed = (i != self.layer_index and i < len(self.board.layers)
                       and (self.start is None or self.board.can_route(self.net, i)))
            yield i, self.layer_name(i), allowed

    def layer_menu(self, pos=None):
        if self.drag:
            return
        self._hover_timer.stop()
        menu = QMenu(self)
        menu.setObjectName("layers")
        if self.start is not None:
            menu.addSection("Insert via and change layer")
            dimensions = menu.addAction(f'Ø {_mm(self.editor.diameter)} mm   ·   Drill {_mm(self.board.rules.via_drill)} mm')
            dimensions.setEnabled(False)
            menu.addSeparator()
        else:
            menu.addSection("Working layer")
        for i, title, allowed in self._layer_options():
            action = menu.addAction(title)
            action.setData(i)
            action.setEnabled(allowed)
        probe_actions = {}
        if self.start is not None:
            menu.addSeparator()
            nearby = menu.addMenu("Suggest nearby via")
            nearby.setObjectName("layers")
            for i, title, allowed in self._layer_options():
                if allowed:
                    probe_actions[nearby.addAction(title)] = i
            nearby.setEnabled(bool(probe_actions))
        if pos is None:
            pos = self.view.viewport().mapToGlobal(
                self.view.mapFromScene(QPointF(self.cursor_mm[0], -self.cursor_mm[1])))
        chosen = menu.exec(pos)
        menu.deleteLater()
        if chosen in probe_actions:
            self.suggest_via(probe_actions[chosen])
        elif chosen is not None and chosen.data() is not None:
            self.change_layer(chosen.data())

    def suggest_via(self, layer):
        if self.drag or self.start is None or self.box:
            return
        self._hover_timer.stop()
        point = self.snap.point if self.snap else self.cursor_mm
        proposal = nearby_via(self.editor, self.net, self.layer_index, layer,
                              self.start, point, **self._angles())
        if not proposal:
            self.view.preview()
            self._message("None of the tested via positions are valid. Try another point or layer.", _WARNING)
            return
        x, y = proposal.via.centre
        delta = math.dist(point, proposal.via.centre)
        self.view.preview(proposal)
        self.view.viewport().repaint()
        text = (f'Destination layer · {self.layer_name(layer)}\nVia center · X {_mm(x)}   Y {_mm(y)} mm\nOffset from cursor · {_mm(delta)} mm\n\nThe local check approved the via and the route to it. The path to the next terminal still needs routing. Insert the via?')
        accepted = QMessageBox.question(self, "Nearby via · preview", text,
                                        QMessageBox.Yes | QMessageBox.No, QMessageBox.No)
        # Only the exact preview can be committed. Moving the pointer or
        # changing the design invalidates that transaction.
        self.view.preview()
        if accepted == QMessageBox.Yes:
            self._place(proposal, proposal.via.centre, layer)
        else:
            self._message("Suggestion discarded. Continue routing.")

    def change_layer(self, layer):
        if self.start is None:
            self.set_layer(layer)
            return
        if layer == self.layer_index or not self.board.can_route(self.net, layer):
            self._message("Layer unavailable for this net.", _STOP)
            return
        point = self.snap.point if self.snap else self.cursor_mm
        self.editor._check.last_blocker = None
        aligned, snapped = _core.edit307_snap(point, [v.centre for v in self.editor.result.vias],
                                               self._magnet_mm() if not self.snap else 0.)
        proposal = self.editor.via(self.net, self.layer_index, layer, aligned, start=self.start, **self._angles())
        if snapped and not proposal.ok:
            self.editor._check.last_blocker = None
            proposal = self.editor.via(self.net, self.layer_index, layer, point, start=self.start, **self._angles())
        if proposal.ok:
            self._place(proposal, proposal.via.centre, layer)
        else:
            self.view.preview(proposal)
            self._message(proposal.reason, _STOP)

    def _edit(self, proposal, label, *, preserve_selection=False):
        if proposal.ok and self.editor.commit(proposal):
            if not preserve_selection:
                self._clear_selection()
            self._refresh()
            self._message(label, _OK)
        else:
            self._message(proposal.reason, _STOP)

    def toggle_lock(self):
        hit = self.selection
        if self.start is not None or self.drag or len(self.multi) != 1 or not hit or hit.kind != "trace":
            return
        label = "Trace unlocked." if hit.wire in self.editor.locks else "Trace locked."
        self._edit(self.editor.lock(hit.wire), label, preserve_selection=True)

    def rebuild(self):
        if self.drag or self.box or not self.rebuild_button.isEnabled():
            return
        hit = self.selection
        self._edit(self.editor.rebuild(hit.wire, hit.segment), "Segment rebuilt between fixed points. Ctrl+Z undoes changes.")

    def remove(self):
        hit = self.selection
        if self.start is not None or self.drag or not hit:
            return
        if hit.kind == "trace":
            if self.node is not None:
                self._edit(self.editor.vertex(hit.wire, self.node, self._movement()), "Point removed. Trace preserved.")
            else:
                self._edit(self.editor.delete_many(self.multi),
                           f'{len(self.multi)} segment(s) deleted. Check open connections and run DRC.')
        elif hit.kind == "via":
            self._edit(self.editor.delete_via(hit.wire), "Via deleted. Check connectivity.")

    def back(self):
        if self.drag:
            return
        if self.start is None:
            self.undo()
        elif not self.steps:
            self.stop()
        elif self.editor.undo():
            self.start, self.layer_index = self.steps.pop()
            self._refresh()
            self._message("Last step removed.", _INFO)

    def undo(self):
        self.stop()
        if self.editor.undo():
            self._refresh()
            self._message("Operation undone.")

    def redo(self):
        self.stop()
        if self.editor.redo():
            self._refresh()
            self._message("Operation redone.")

    def check(self, apply=False):
        if self._validating or self.validate is None:
            return
        self.stop()
        self._validating = True
        try:
            ok, text = self.validate(self.editor)
        except Exception as exc:
            ok, text = False, str(exc)
        finally:
            self._validating = False
        self._message(text, _OK if ok else _STOP)
        self._refresh()
        if ok and apply:
            self.accept()
        elif not ok:
            QMessageBox.warning(self, "Review draft", text)
        elif text:
            QMessageBox.information(self, "Internal DRC", text)

    def reject(self):
        if self._validating:
            return
        if self.editor.dirty:
            discard = QMessageBox.question(self, "Discard changes?",
                "Edited segments will be discarded. Exit the editor?",
                QMessageBox.Yes | QMessageBox.No, QMessageBox.No)
            if discard != QMessageBox.Yes:
                return
        super().reject()

