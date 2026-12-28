"""Inspection window for component and terminal data in native EasyEDA projects."""
from PySide6.QtCore import Qt, QRectF, Signal
from PySide6.QtGui import QColor, QPainter, QPainterPath, QPen, QTransform
from PySide6.QtWidgets import (QCheckBox, QComboBox, QDialog, QGraphicsScene, QGraphicsView,
                               QHBoxLayout, QLabel, QPushButton, QVBoxLayout, QWidget)

from weaveengine.io.easyeda_project import MIL


def linear_path(tokens):
    path = QPainterPath()
    coords = [v for v in tokens if v != "L"]
    if not coords or len(coords) % 2 or any(not isinstance(v, (float, int)) for v in coords):
        return path
    path.moveTo(coords[0]*MIL, -coords[1]*MIL)
    for x,y in zip(coords[2::2], coords[3::2]):
        path.lineTo(x*MIL, -y*MIL)
    return path


def pad_path(p):
    shape = p.shape
    kind = shape["padType"]
    path = QPainterPath()
    w, h = shape.get("width", 0)*MIL, shape.get("height", 0)*MIL
    rect = QRectF(-w/2, -h/2, w, h)
    if kind == "POLYGON":
        path = linear_path(shape["path"])
        path.closeSubpath()
    elif kind == "ELLIPSE":
        path.addEllipse(rect)
    elif kind in ("RECT", "OVAL"):
        radius = min(w,h)/2 * (1 if kind == "OVAL" else min(100,shape.get("radius",0))/100)
        path.addRoundedRect(rect, radius, radius)
    return path


class PadView(QGraphicsView):
    picked = Signal(int)

    def wheelEvent(self, event):
        factor = 1.25 if event.angleDelta().y() > 0 else .8
        self.scale(factor, factor)

    def mousePressEvent(self, event):
        item = self.itemAt(event.position().toPoint())
        if item is not None and item.data(0) is not None:
            self.picked.emit(item.data(0))
        super().mousePressEvent(event)


class ProjectViewer(QDialog):
    routing_requested = Signal(int, bool)

    def __init__(self, path, revision, boards, parent=None):
        super().__init__(parent)
        self.setWindowTitle(f"Inspeção EasyEDA Pro — {path.name}")
        self.resize(1100, 750)
        self.path = path
        self.boards = boards
        outer = QVBoxLayout(self)
        layout = outer
        bar = QHBoxLayout()
        self.board_box = QComboBox()
        self.board_box.addItems([b.title for b in boards])
        self.part_box = QComboBox()
        fit = QPushButton("Enquadrar placa")
        for label, control in (("Placa",self.board_box), ("Componente",self.part_box)):
            bar.addWidget(QLabel(label))
            bar.addWidget(control)
        bar.addStretch()
        bar.addWidget(fit)
        layout.addLayout(bar)
        controls = QHBoxLayout()
        load = QPushButton("Usar placa no roteador")
        load.clicked.connect(lambda: self.routing_requested.emit(self.board_box.currentIndex(), False))
        controls.addWidget(QLabel("Trilhas e vias importadas serão preservadas."))
        controls.addStretch()
        controls.addWidget(load)
        layout.addLayout(controls)
        self.summary = QLabel()
        layout.addWidget(self.summary)
        self.scene = QGraphicsScene(self)
        self.view = PadView(self.scene)
        self.view.setBackgroundBrush(QColor("#172521"))
        self.view.setRenderHint(QPainter.Antialiasing)
        self.view.setDragMode(QGraphicsView.ScrollHandDrag)
        self.view.setTransformationAnchor(QGraphicsView.AnchorUnderMouse)
        layout.addWidget(self.view)
        self.detail = QLabel()
        self.detail.setTextFormat(Qt.PlainText)
        self.detail.setTextInteractionFlags(Qt.TextSelectableByMouse)
        layout.addWidget(self.detail)
        self.revision = revision
        self.board_box.currentIndexChanged.connect(self.load_board)
        self.part_box.currentIndexChanged.connect(self.select_part)
        self.view.picked.connect(self.select_pad)
        fit.clicked.connect(self.fit)
        self.load_board(0)
    def fit(self):
        self.view.fitInView(self.scene.sceneRect(), Qt.KeepAspectRatio)

    def showEvent(self,event):
        super().showEvent(event)
        self.fit()

    def load_board(self, index):
        b = self.boards[index]
        self.scene.clear()
        self.items_by_pad = []
        self.part_box.blockSignals(True)
        self.part_box.clear()
        self.part_box.addItem("Todos", None)
        for owner, (ref,side,angle) in sorted(b.parts.items(), key=lambda item: item[1][0]):
            self.part_box.addItem(ref, owner)
        self.part_box.blockSignals(False)
        skipped = 0
        for outline in b.outlines:
            path = linear_path(outline)
            if path.isEmpty():
                skipped += 1
            else:
                self.scene.addPath(path, QPen(QColor("#8eb2a6"), .12))
        for i,p in enumerate(b.pads):
            path = pad_path(p)
            if path.isEmpty():
                skipped += 1
                path.addEllipse(QRectF(-.12,-.12,.24,.24))
            item = self.scene.addPath(path, QPen(Qt.NoPen))
            item.setPos(p.x,-p.y)
            item.setTransform(QTransform().rotate(-p.angle).scale(1, -1 if p.mirrored else 1))
            item.setData(0,i)
            self.items_by_pad.append(item)
        self.scene.setSceneRect(self.scene.itemsBoundingRect().adjusted(-1,-1,1,1))
        issues = [*b.issues]
        if skipped:
            issues.append(f"{skipped} formas simplificadas ou contornos omitidos")
        self.summary.setText(f"{len(b.parts)} componentes · {len(b.pads)} pads · "
                             f"{sum(bool(p.net) for p in b.pads)} pads com rede · revisão {self.revision[:8]}"
                             + (" · " + " / ".join(issues) if issues else ""))
        self.select_part()
        self.fit()

    def select_part(self, *args):
        b = self.boards[self.board_box.currentIndex()]
        owner = self.part_box.currentData()
        for p,item in zip(b.pads,self.items_by_pad):
            color = "#ffe263" if owner and p.owner == owner else ("#528078" if owner else "#eba586")
            item.setBrush(QColor(color))
        if owner:
            ref,side,angle = b.parts[owner]
            self.detail.setText(f"{ref} · {'Frente' if side == 1 else 'Verso'} · rotação {angle:g}°")
        else:
            self.detail.setText("Clique em um pad para conferir componente, pino, rede e posição em mm.")

    def select_pad(self,index):
        b = self.boards[self.board_box.currentIndex()]
        p = b.pads[index]
        self.part_box.setCurrentIndex(max(0,self.part_box.findData(p.owner)))
        self.select_part()
        self.items_by_pad[index].setBrush(QColor("#ffffff"))
        ref = b.parts[p.owner][0] if p.owner else "Pad avulso"
        self.detail.setText(f"{ref} · pino {p.number or 'sem número'} · rede {p.net or 'sem rede'} · "
                            f"{p.layer} · X {p.x:.4f} mm · Y {p.y:.4f} mm")
