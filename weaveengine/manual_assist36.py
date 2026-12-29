"""Navigation and local via suggestions for the isolated manual editor.

The index describes the current electrical pairs. It never grants permission
to start a trace and it never commits a new path on its own.
"""
from math import dist
from PySide6.QtCore import QEvent, QPointF, Qt, Signal
from PySide6.QtWidgets import (
    QCheckBox, QFrame, QHBoxLayout, QLineEdit, QListWidget,
    QListWidgetItem, QSizePolicy, QVBoxLayout,
)

from weaveengine import _core


class _Search(QLineEdit):
    leave = Signal()

    def event(self, e):
        # The editor owns Delete, Backspace, T, M, L, ... Editing text must
        # never silently edit copper or invoke an undo on the routing.
        if e.type() == QEvent.ShortcutOverride and e.key() != Qt.Key_F3:
            e.accept()
            return True
        return super().event(e)

    def keyPressEvent(self, e):
        if e.key() == Qt.Key_Escape:
            self.leave.emit()
            e.accept()
        else:
            super().keyPressEvent(e)


def frame(view, points, margin=2.5):
    """Keep the editor's original whole-board zoom limits."""
    xs, ys = zip(*points)
    dx, dy = max(xs) - min(xs), max(ys) - min(ys)
    margin = max(margin, max(dx, dy) * .09)
    w, h = view.viewport().width(), view.viewport().height()
    scale = min(w / (dx + 2 * margin), h / (dy + 2 * margin))
    view.resetTransform()
    view.scale(scale, scale)
    view.centerOn(QPointF((min(xs) + max(xs)) / 2, -(min(ys) + max(ys)) / 2))
    view._level_of_detail()
    view.viewport().update()


def focus_trace(dialog, wire, segment=None):
    result = dialog.editor.result
    path = result.polylines.get(wire, ())
    if len(path) < 2 or result.wire_layer[wire] not in range(len(dialog.board.layers)):
        return False
    specific = segment is not None
    if segment is None:
        segment = max(range(len(path) - 1), key=lambda k: dist(path[k], path[k + 1]))
    if type(segment) is not int or not 0 <= segment < len(path) - 1:
        return False
    dialog.set_mode("move")
    dialog.set_layer(result.wire_layer[wire])
    dialog._selected_set({(wire, segment)})
    frame(dialog.view, path[segment:segment + 2] if specific else path)
    dialog.view.setFocus()
    return True


class PendingNavigator(QFrame):
    """The two pad ids, not the row index, identify the current guide."""

    def __init__(self, dialog):
        super().__init__(dialog)
        self.dlg = dialog
        self.setObjectName("navigator36")
        self.setFixedWidth(256)
        self.setStyleSheet("""
            QFrame#navigator36 {background:#101d29; border-right:1px solid #324857;}
            QFrame#navigator36 QLineEdit, QFrame#navigator36 QListWidget {
                background:#0b1721; color:#e2eff3; border:1px solid #405466;
                border-radius:5px; font-size:13px; padding:4px;}
            QFrame#navigator36 QLineEdit {padding:7px;}
            QFrame#navigator36 QLineEdit:focus { border-color:#47cec3; }
            QFrame#navigator36 QListWidget::item {padding:6px 3px; border-bottom:1px solid #203647;}
            QFrame#navigator36 QListWidget::item:selected {background:#154446; color:#abfff5;}
        """)
        self.refs = {pid: part.reference for part in dialog.board.components for pid in part.pads}
        self._rows = {}
        self._keys = []
        self.target = None
        self._resume = 0
        self._signature = None
        layout = QVBoxLayout(self)
        layout.setContentsMargins(12, 14, 12, 12)
        layout.setSpacing(7)
        header = QHBoxLayout()
        header.addWidget(dialog._label("PENDÊNCIAS", "section"))
        header.addStretch()
        self.count = dialog._label("", "tip")
        header.addWidget(self.count)
        layout.addLayout(header)
        self.search = _Search()
        self.search.setPlaceholderText("Rede, componente ou pad")
        self.search.setClearButtonEnabled(True)
        self.search.setToolTip("Combine termos com espaços. Use # seguido do identificador do pad.")
        self.search.textChanged.connect(lambda: self._filter(search=True))
        self.search.returnPressed.connect(lambda: self.advance(1))
        self.search.leave.connect(dialog.view.setFocus)
        layout.addWidget(self.search)
        self.stale = dialog._label("Planos desatualizados. Use Verificar DRC para renovar seus pares.", "tip", True)
        self.stale.setStyleSheet("color:#ffca69")
        layout.addWidget(self.stale)
        self.list = QListWidget()
        self.list.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.list.setTextElideMode(Qt.ElideRight)
        self.list.itemClicked.connect(lambda item: self._open(self.list.row(item)))
        self.list.itemActivated.connect(lambda item: self._open(self.list.row(item)))
        self.list.setFocusPolicy(Qt.NoFocus)
        layout.addWidget(self.list, 1)
        nav = QHBoxLayout()
        self.prev = dialog._button("Anterior", lambda: self.advance(-1), "Shift+F3 · Pendência anterior")
        self.next = dialog._button("Próxima", lambda: self.advance(1), "F3 · Próxima pendência")
        nav.addWidget(self.prev)
        nav.addWidget(self.next)
        layout.addLayout(nav)
        self.status = dialog._label("", "tip", True)
        self.status.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
        layout.addWidget(self.status)
        zoom = QHBoxLayout()
        self.zoom = []
        for label, tip, end in (("A", "Ver primeiro pad", 0), ("Ver par", "Ver os dois pads", None),
                                ("B", "Ver segundo pad", 1)):
            button = dialog._button(label, lambda i=end: self.show_target(i), tip)
            self.zoom.append(button)
            zoom.addWidget(button)
        layout.addLayout(zoom)
        self.only = QCheckBox("Só a guia selecionada")
        self.only.setChecked(True)
        self.only.toggled.connect(dialog.view.viewport().update)
        layout.addWidget(self.only)
        self.hide()

    def _caption(self, pad):
        ref = self.refs.get(pad.pad_id, "")
        name = pad.name or f"#{pad.pad_id}"
        if ref and name.casefold().startswith(ref.casefold() + "-"):
            return name
        return " ".join(x for x in (ref, name) if x)

    def sync(self):
        dlg = self.dlg
        stale = dlg.editor.origins.stale()
        sig = (tuple((n, a.pad_id, b.pad_id) for n, a, b in dlg.pending_pairs), frozenset(dlg.inferred), stale)
        if sig == self._signature:
            return
        self._signature = sig
        self.stale.setVisible(stale)
        self._rows = {}
        for n, a, b in dlg.pending_pairs:
            key = tuple(sorted((a.pad_id, b.pad_id)))
            net = dlg._name(n)
            pins = f"{self._caption(a)}  →  {self._caption(b)}"
            kind = "Inferida" if (a.pad_id, b.pad_id) in dlg.inferred else "Original"
            length = f"{dist(a.centre, b.centre):.2f}".replace(".", ",")
            info = f"{kind} · {length} mm em linha reta"
            search = f"{net} {pins} #{key[0]} #{key[1]} {kind}".casefold()
            self._rows[key] = ((n, a, b), net, pins, info, search)
        self._filter()

    @property
    def pair(self):
        if self.isHidden() or self.target is None:
            return None
        return self._rows[self.target][0]

    def _filter(self, *, search=False):
        words = self.search.text().casefold().split()
        self._keys = [key for key, data in self._rows.items() if all(w in data[4] for w in words)]
        self._keys.sort(key=lambda key: (self._rows[key][1].casefold(), key))
        old = self.list.currentRow()
        self.list.clear()
        for key in self._keys:
            (_, a, b), net, pins, info, _ = self._rows[key]
            item = QListWidgetItem(f"{net}   ·   {info.split(' · ')[0]}\n{pins}")
            item.setToolTip(f"{pins}\n#{a.pad_id}  →  #{b.pad_id}\n{net}\n{info}")
            self.list.addItem(item)
        if self.target in self._keys:
            self.list.setCurrentRow(self._keys.index(self.target))
        else:
            self._resume = 0 if search else max(old, 0)
            self.target = None
        self.count.setText(f"{len(self._keys)} de {len(self._rows)}")
        self.controls()
        self.dlg.view.viewport().update()
        self.dlg.view.highlight()
        self.dlg._describe(self.dlg.selection or self.dlg.snap)

    def controls(self):
        idle = self.dlg.start is None and not self.dlg.drag and not self.dlg.box
        self.search.setEnabled(idle)
        self.list.setEnabled(idle)
        for button in (self.prev, self.next):
            button.setEnabled(bool(self._keys) and idle)
        for button in self.zoom:
            button.setEnabled(bool(self.target) and not self.dlg.drag and not self.dlg.box)
        self.only.setEnabled(bool(self.target))
        if self.target:
            _, _, pins, info, _ = self._rows[self.target]
            self.status.setText(f"{pins}\n{info}")
        else:
            self.status.setText("Selecione uma ligação ou use F3." if self._keys else
                                "Nenhum par no filtro." if self._rows else "Nenhum par disponível.")

    def _open(self, row):
        if self.dlg.start is not None or self.dlg.drag or self.dlg.box or not 0 <= row < len(self._keys):
            return
        self.list.setCurrentRow(row)
        self.target = self._keys[row]
        self.show_target()

    def focus_pair(self, pads):
        key = tuple(sorted(pads))
        if key not in self._rows:
            return False
        self.search.clear()
        self._open(self._keys.index(key))
        return True

    def advance(self, step):
        if not self._keys or self.dlg.start is not None or self.dlg.drag or self.dlg.box:
            return
        self.dlg.nav_button.setChecked(True)
        pos = self.list.currentRow()
        i = pos + step if pos >= 0 else self._resume - int(step < 0)
        self._open(i % len(self._keys))

    def show_target(self, end=None):
        dlg = self.dlg
        if self.pair is None or dlg.drag or dlg.box:
            return
        net, a, b = self.pair
        pads = (a, b) if end is None else ((a, b)[end],)
        available = [i for i in range(len(dlg.board.layers)) if dlg.board.can_route(net, i)
                     and any(p.on(i) for p in pads)]
        if dlg.start is None:
            dlg.set_mode("draw")
            if available and dlg.layer_index not in available:
                dlg.set_layer(available[0])
        dlg.guides.setChecked(True)
        dlg._hover_timer.stop()
        # A via shortcut immediately after a jump must not use a stale hover point.
        dlg.snap = None
        dlg.view.preview()
        if dlg.start is not None:
            dlg.cursor_mm = tuple(pads[0].centre) if end is not None else dlg.start
        dlg._controls()
        frame(dlg.view, [p.centre for p in pads])
        dlg.view.setFocus()
        if not available:
            dlg._message("Nenhuma camada de sinal permitida neste terminal. Confira as regras e os planos.")
        elif dlg.start is None:
            dlg._message("Clique no pad com círculo verde para iniciar. F3 avança até a próxima pendência.")


def nearby_via(editor, net, layer, target_layer, start, point, alternate=False, free=False):
    """Probe nearby sites in the same order as the native space inspector.

    A proposal stays temporary. The caller must accept this exact preview
    with the editor's transaction API and still run the full-board audit.
    """
    if not editor.board.can_route(net, target_layer) or layer == target_layer:
        return None
    x, y = point
    sites = _core.space30_sites(point, start, (x, y, x, y),
                                editor.diameter / 2, editor.rules.pitch)
    for site in [point, *sites]:
        for bend in ((alternate,) if free else (alternate, not alternate)):
            trial = editor.via(net, layer, target_layer, site, start=start, alternate=bend, free=free)
            if trial.ok:
                return trial
    return None
