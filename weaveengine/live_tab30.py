"""Read-only AI activity in the main Astra window. No project import or edit path."""
from concurrent.futures import ThreadPoolExecutor
from copy import copy
from datetime import datetime
from pathlib import PureWindowsPath
import time

from PySide6.QtCore import Qt, QTimer, Signal, QPointF
from PySide6.QtWidgets import (QCheckBox, QComboBox, QFrame, QGridLayout, QHBoxLayout,
    QLabel, QPushButton, QScrollArea, QSizePolicy, QStackedWidget, QVBoxLayout, QWidget)

from weaveengine.live_canvas30 import create_canvas, pack_base, pack_frame, set_base, show_frame
from weaveengine.live_feed30 import ROOT, channels, location, picture, watching, _counts

_LOCAL = "local"  # outside the MCP channel namespace, never a directory name

_PHASE = {"base":"Placa aberta","proposal":"Proposta • não salva","ready":"Aguardando revalidação",
          "running":"Busca em andamento","stopping":"Parada solicitada","saved":"Cópia salva",
          "discarded":"Proposta descartada","failed":"Busca sem proposta"}
_BUSY = {"start36":"Analisando a cópia · finalize a revisão no OpenCode…","open":"Abrindo outra placa…","propose":"Simulando edição…","finish":"Revalidando resultado…",
         "route_one":"Traçando e validando a ligação…","space":"Medindo espaço livre…","diagnose":"Examinando bloqueios…",
         "start":"Preparando busca…","save":"Salvando em cópia…"}
_QUERY = dict(review36="Revisão estética",picture36="Imagem da placa",nets="Redes",pads="Pads",components="Componentes",traces="Trilhas",vias="Vias",
              space="Espaço livre",diagnose="Bloqueios",configure="Parâmetros da sessão",
              pending="Pendências",rules="Regras",obstacles="Obstáculos",json="JSON exportado")
_STYLE = """
QWidget#monitor, QWidget#monitor QStackedWidget, QWidget#monitor QFrame#emptyBoard {background:#111e2d;}
QWidget#monitor QLabel {background:transparent;color:#e9f0f8;font:10pt 'Segoe UI';}
QWidget#monitor QLabel[role="small"] {color:#b3c8dc;font:9pt 'Segoe UI';}
QWidget#monitor QLabel[role="key"] {color:#85d8e5;font:600 9pt 'Segoe UI';}
QWidget#monitor QLabel[role="big"] {font:600 18pt 'Segoe UI';color:#f6fbff;}
QWidget#monitor QLabel[role="title"] {font:600 12pt 'Segoe UI';}
QWidget#monitor QFrame#strip, QWidget#monitor QWidget#aside {background:#1a2c40;}
QWidget#monitor QFrame#border {background:#31475b;max-height:1px;min-height:1px;}
QWidget#monitor QCheckBox {color:#e1ebf4;spacing:7px;font:10pt 'Segoe UI';}
QWidget#monitor QComboBox, QWidget#monitor QPushButton {
  background:#293e55; border:1px solid #44647e; color:#f0f6ff; padding:5px 9px;
  border-radius:5px;font:600 10pt 'Segoe UI';}
QWidget#monitor QComboBox QAbstractItemView {color:#112235; background:white;selection-background-color:#184963;selection-color:white;}
QWidget#monitor QPushButton:hover {background:#345775;}
QWidget#monitor QPushButton:checked {background:#126579; border-color:#5cc7cf;}
QWidget#monitor QPushButton:disabled {color:#92a6b9; border-color:#31475b; background:#243648;}
"""


def label(text="", role="", wrap=False):
    w = QLabel()
    w.setTextFormat(Qt.PlainText)
    w.setProperty("role", role)
    w.setText(text)
    w.setWordWrap(wrap)
    w.setMinimumWidth(0)
    return w


def pct(v,t):
    return f"{100*v/t if t else 100:.2f}%".replace(".",",")


def _load(folder, pair, previous):
    return tuple(picture(folder, key) if key != old else None for key, old in zip(pair, previous))


def _local_picture(checkpoint):
    """Read a committed snapshot in memory. A design alone has no DRC score."""
    design, result = checkpoint[:2]
    metrics = None
    if (result is not None and result.stats.get("final_drc_ok")
            and result.stats.get("final_accepted", True) and not result.violations):
        metrics = _counts(checkpoint)
    else:
        from weaveengine.router import Result
        checkpoint = (design, Result(design.board, [], {}, {}, {}, {}, [], []))
    # Local frames are always complete. Only a streamed search needs prior copper.
    return pack_base(checkpoint, include_prior=False), pack_frame(checkpoint), metrics


class LiveTab(QWidget):
    sessionCount = Signal(int)

    def __init__(self, parent=None, *, root=ROOT):
        super().__init__(parent)
        self.setObjectName("monitor")
        self.root = root
        self.rows = {}
        self.sid = None
        self._pair = (None,None)
        self._frame = self._base = self._last = self._future = None
        self._connected = False
        self._local = None
        self._local_label = ""
        self._follow = None
        self._seen = {}
        self._after = 0
        self._auto = True
        self._count = 0
        self._watch_at = self._scan_at = 0
        self._pool = ThreadPoolExecutor(1, thread_name_prefix="astra-display")
        self.destroyed.connect(lambda *args, pool=self._pool: pool.shutdown(wait=False, cancel_futures=True))
        self._layout()
        self.timer = QTimer(self)
        self.timer.timeout.connect(self.refresh)
        self.timer.start(800)

    def _layout(self):
        root = QVBoxLayout(self)
        root.setContentsMargins(0,0,0,0)
        root.setSpacing(1)
        strip = QFrame()
        strip.setObjectName("strip")
        head = QHBoxLayout(strip)
        head.setContentsMargins(17,10,15,10)
        head.setSpacing(12)
        head.addWidget(label("ASTRA    /    IA AO VIVO","key"))
        self.sessions = QComboBox()
        self.sessions.setMinimumWidth(170)
        self.sessions.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Fixed)
        self.sessions.setSizeAdjustPolicy(QComboBox.AdjustToMinimumContentsLengthWithIcon)
        self.sessions.setPlaceholderText("Escolha uma placa")
        self.sessions.setToolTip("Alterne entre a placa local e as sessões de IA desta instalação.")
        self.sessions.currentIndexChanged.connect(self.choose)
        head.addWidget(self.sessions,1)
        self.state = label("Sem sessão","title")
        head.addWidget(self.state)
        self.before = QPushButton("Ver base")
        self.before.setCheckable(True)
        self.before.setEnabled(False)
        self.before.toggled.connect(self._compare)
        head.addWidget(self.before)
        fit = QPushButton("Enquadrar")
        fit.clicked.connect(lambda: self.canvas.fit() if self.canvas.board is not None else None)
        head.addWidget(fit)
        root.addWidget(strip)
        mid = QHBoxLayout()
        root.addLayout(mid,1)
        mid.setSpacing(1)
        self.stack = QStackedWidget()
        self.blank = QFrame()
        self.blank.setObjectName("emptyBoard")
        self.blank.setAttribute(Qt.WA_StyledBackground, True)
        v = QVBoxLayout(self.blank)
        v.setAlignment(Qt.AlignCenter)
        self.placeholder = label("Abra uma placa no Astra","big",True)
        self.placeholder.setAlignment(Qt.AlignCenter)
        v.addWidget(self.placeholder)
        self.help_text = label("Use Abrir placa na aba Placa e progresso. Para acompanhar a IA, "
                               "conecte o cliente e abra uma placa pelo MCP.","small",True)
        self.help_text.setAlignment(Qt.AlignCenter)
        self.help_text.setMaximumWidth(430)
        v.addWidget(self.help_text)
        self.stack.addWidget(self.blank)
        self.canvas = create_canvas()
        self.canvas.selected.connect(self._selection)
        self.stack.addWidget(self.canvas)
        mid.addWidget(self.stack,1)
        scroll = QScrollArea()
        scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        scroll.setFrameShape(QFrame.NoFrame)
        scroll.setWidgetResizable(True)
        scroll.setFixedWidth(306)
        side = QWidget()
        side.setObjectName("aside")
        col = QVBoxLayout(side)
        col.setContentsMargins(17,16,17,18)
        col.setSpacing(8)
        self.title = label("LIGAÇÕES VALIDADAS","key")
        col.addWidget(self.title)
        self.score = label("—","big")
        col.addWidget(self.score)
        self.totals = label("—","", True)
        col.addWidget(self.totals)
        self.detail = label("","small",True)
        col.addWidget(self.detail)
        def line():
            w = QFrame()
            w.setObjectName("border")
            col.addWidget(w)
        line()
        col.addWidget(label("ATIVIDADE","key"))
        self.activity = label("Aguardando o cliente MCP","",True)
        col.addWidget(self.activity)
        self.progress = label("","small",True)
        col.addWidget(self.progress)
        self.stamp = label("","small",True)
        col.addWidget(self.stamp)
        line()
        col.addWidget(label("CAMADAS","key"))
        self.layers = QGridLayout()
        self.layers.setSpacing(8)
        col.addLayout(self.layers)
        line()
        self.pending = QCheckBox("Mostrar pendências")
        self.changes = QCheckBox("Destacar alterações")
        self.changes.setChecked(True)
        self.names = QCheckBox("Nomes dos componentes")
        self.names.setChecked(True)
        self.names.toggled.connect(self.canvas.set_names_visible)
        for box in (self.pending, self.changes, self.names):
            col.addWidget(box)
        self.pending.toggled.connect(self._draw)
        self.changes.toggled.connect(self._draw)
        col.addWidget(label("Amarelo indica o novo traçado. Rosa tracejado indica o anterior.","small",True))
        self.locate = QPushButton("Localizar alteração")
        self.locate.setEnabled(False)
        self.locate.clicked.connect(self.focus_change)
        col.addWidget(self.locate)
        line()
        self.pick = label("Clique em uma trilha ou pad para inspecionar.","small",True)
        self.pick.setTextInteractionFlags(Qt.TextSelectableByMouse)
        col.addWidget(self.pick)
        col.addStretch(1)
        col.addWidget(label("Somente leitura. A IA trabalha em uma cópia da placa.","small",True))
        scroll.setWidget(side)
        mid.addWidget(scroll)
        self.status = label("  Roda para ampliar   ·   Botão direito para deslocar   ·   Confira o preenchimento e o DRC final no EasyEDA.","small")
        self.status.setObjectName("statusLine")
        self.setStyleSheet(_STYLE + "QWidget#monitor QLabel#statusLine { background:#112136; color:#b3c8dc; }")
        self.status.setMinimumHeight(27)
        self.status.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Fixed)
        root.addWidget(self.status)

    def _selection(self, info):
        if not info:
            self.pick.setText("Clique em uma trilha ou pad para inspecionar.")
            return
        parts = [str(info[k])[:55] for k in ("part","name","net","layer","length","width") if info.get(k) is not None]
        self.pick.setText("  ·  ".join(parts)[:170])

    def focus_change(self):
        """Focus only changed edges, not the entire wire containing a moved segment."""
        d = self._frame
        if not d:
            return
        def edges(kind):
            return {(layer,net,tuple(a),tuple(b)) for layer,net,line in d.get(kind, ())
                    for a,b in zip(line,line[1:])}
        delta = edges("changed") ^ edges("removed")
        points = [pt for _,_,a,b in delta for pt in (a,b)]
        points.extend(d.get("changed_vias",()))
        points.extend(d.get("removed_vias",()))
        if not points:
            return
        view = self.canvas
        for layer in {edge[0] for edge in delta}:
            item = self.layers.itemAtPosition(layer // 2,layer % 2)
            if item:
                item.widget().setChecked(True)
        self.changes.setChecked(True)
        x,y = zip(*points)
        rect = view.viewport().rect()
        factor = min(rect.width() / (max(x)-min(x)+4),rect.height() / (max(y)-min(y)+4))
        view.zoom_at(rect.center(), factor / view.transform().m11())
        view.centerOn(QPointF((max(x)+min(x))/2,-(max(y)+min(y))/2))

    def _layer_boxes(self, names):
        from weaveengine.app import LAYER_COLORS
        while self.layers.count():
            w = self.layers.takeAt(0).widget()
            w.hide()
            w.deleteLater()
        for i, name in enumerate(names):
            w = QCheckBox(name[:16].replace("&", "&&"))
            w.setToolTip("Camada " + str(i + 1) + " · " + str(name).replace("<","‹"))
            w.setChecked(self.canvas.visible.get(i, True))
            color = LAYER_COLORS[i % len(LAYER_COLORS)]
            w.setStyleSheet(f"QCheckBox {{color:{color};font-weight:600;}}")
            w.toggled.connect(lambda on, n=i:self.canvas.set_layer_visible(n,on))
            self.layers.addWidget(w,i//2,i%2)

    def _compare(self, on):
        self.before.setText("Ver atual" if on else "Ver base")
        self.refresh(force=True)

    def set_local(self, checkpoint, label=""):
        """Keep only committed copper. Pack it lazily when the tab is shown."""
        self._local = None
        if checkpoint is not None:
            design, result = checkpoint[:2]
            if result is not None:
                # A local preview should not pin a solver map or a disk journal.
                result = copy(result)
                result.kept, result.layers, result.native_proof = None, [], None
            self._local = (design, result)
        self._local_label = PureWindowsPath(str(label or "")).name[:120]
        self._auto, self._follow = True, None
        self._after = time.time()
        self._seen = {sid: row["base"] for sid, row in self.rows.items()}
        self._select_source(_LOCAL if self._local else None)
        self._scan_at = 0
        if self.isVisible():
            self.refresh(force=True)

    def follow_session(self, sid=None):
        """Follow a requested MCP session, or the next one opening a board."""
        self._auto, self._follow = True, sid
        self._scan_at = 0
        if self.isVisible():
            self.refresh(force=True)

    def choose(self, _=None):
        sid = self.sessions.currentData()
        if not sid or sid == self.sid:
            return
        self._auto, self._follow = False, None
        self._select_source(sid)
        self.refresh(force=True)

    def _select_source(self, sid):
        if self._future is not None:
            self._future.cancel()
            self._future = None
        self.sid = sid
        self._pair = (None,None)
        self._frame = self._base = self._last = None
        self._local_failed = False
        self._connected = sid not in (None, _LOCAL)
        self.before.blockSignals(True)
        self.before.setChecked(False)
        self.before.setText("Ver base")
        self.before.blockSignals(False)
        self.before.setEnabled(False)
        self.locate.setEnabled(False)
        self._layer_boxes([])
        self.stack.setCurrentWidget(self.blank)
        self.placeholder.setText("Carregando placa…" if sid else "Abra uma placa no Astra")
        self.help_text.setVisible(not sid)
        self._watch_at = 0
        self.score.setText("—")
        self.title.setText("LIGAÇÕES VALIDADAS")
        for w in (self.totals,self.detail,self.progress,self.stamp,self.pick):
            w.clear()
        self.activity.setText("Lendo a placa…" if sid else "Aguardando o cliente MCP")
        self.state.setText("Carregando…" if sid else "Sem sessão")

    def _scan(self):
        try:
            rows = channels(self.root)
        except OSError:
            # Unavailable mirror folder must not block access to a local design.
            rows = {}
        if len(rows) != self._count:
            self._count = len(rows)
            self.sessionCount.emit(self._count)
        self.rows = rows
        if not self.isVisible():
            return
        fresh = [key for key, row in rows.items()
                 if self._seen.get(key) != row["base"] and row["updated"] >= self._after]
        self._seen = {key: row["base"] for key, row in rows.items()}
        if self._follow in rows:
            self._select_source(self._follow)
            self._follow = None
        elif self._auto and self._follow is None and self.sid not in rows and fresh:
            self._select_source(max(fresh, key=lambda key: rows[key]["updated"]))
        elif self.sid in rows and self._last and self._last["board"] != rows[self.sid]["board"]:
            # The same client can open several projects in sequence.
            self._select_source(self.sid)
        if self.sid not in rows and self._connected:
            self._connected = False
            self.state.setText("Sessão encerrada")
            self.before.setEnabled(False)
            self.activity.setText("Última imagem recebida. A sessão já foi encerrada.")
            self.progress.clear()
            if self._frame is None:
                self._select_source(_LOCAL if self._local else None)
        options = {}
        if self._local is not None:
            options[_LOCAL] = f"Placa local   ·   {self._local_label or 'Astra'}"
        for key in sorted(rows, key=lambda x:-rows[x]["updated"]):
            item = rows[key]
            name = PureWindowsPath(item["board"]).name
            options[key] = f"MCP   ·   {item['client']}   /   {name}   ·   {key[:6]}"
        if self.sid not in rows and self._last:
            options[self.sid] = "Última imagem   ·   " + PureWindowsPath(self._last["board"]).name
        existing = {self.sessions.itemData(i):self.sessions.itemText(i) for i in range(self.sessions.count())}
        if options != existing or self.sessions.currentData() != self.sid:
            self.sessions.blockSignals(True)
            self.sessions.clear()
            for key, text in options.items():
                self.sessions.addItem(text, key)
            self.sessions.setCurrentIndex(self.sessions.findData(self.sid) if self.sid else -1)
            self.sessions.blockSignals(False)
        self.sessions.setPlaceholderText("Escolha uma sessão" if rows else "Aguardando uma placa…")

    def _pair_for(self, row):
        if self.before.isChecked() and self._can_compare(row):
            return (row["base"],row["original"])
        return (row["surface"],row["frame"])

    @staticmethod
    def _can_compare(row):
        return row["frame"] != row["original"]

    def _draw(self, *_):
        if self._frame is not None:
            show_frame(self.canvas, self._frame, self.pending.isChecked(), self.changes.isChecked())
            self.locate.setEnabled(any(self._frame.get(k) for k in
                                       ("changed","removed","changed_vias","removed_vias")))

    def _display(self, base, frame):
        first = self._frame is None
        if base is not None:
            set_base(self.canvas, base, keep_view=not first)
            self._layer_boxes(base["layers"])
            self._base = base
        if frame is not None:
            self._frame = frame
        self._draw()
        self.stack.setCurrentWidget(self.canvas)
        if first:
            self.canvas.fit()
        self._selection(None)

    def _refresh_local(self):
        if self._frame is not None or self._local_failed:
            return
        if self._future is None:
            self._future = self._pool.submit(_local_picture, self._local)
            QTimer.singleShot(55,self.refresh)
        elif self._future.done():
            f, self._future = self._future, None
            base, frame, metrics = f.result()
            self._display(base, frame)
            self.state.setText("Placa local")
            self.progress.setText(self._local_label)
            if metrics and metrics["total"]:
                v,t = metrics["valid"], metrics["total"]
                self.score.setText(f"{v} / {t}    {pct(v,t)}")
                self.totals.setText(f"{t-v} pendentes  ·  {metrics['vias']} vias")
                self.detail.setText("DRC interno aprovado")
                self.activity.setText("Último checkpoint validado no Astra.")
            else:
                self.title.setText("PLACA DE ENTRADA")
                self.activity.setText("Desenho original. Ainda sem resultado validado.")
            self.stamp.setText("Use Conectar ao OpenCode para acompanhar a IA.")

    def _describe(self, row):
        comparing = self.before.isChecked() and self._can_compare(row)
        self.before.setEnabled(self._can_compare(row))
        if not self._can_compare(row):
            self.before.blockSignals(True)
            self.before.setChecked(False)
            self.before.setText("Ver base")
            self.before.blockSignals(False)
        phase = row["phase"]
        preview = row["preview"]
        prog = row["progress"]
        m = row["initial"] if comparing else row["metrics"]
        v,t = m["valid"],m["total"]
        valid = prog.get("valid",0)
        score = "LIGAÇÕES NA BASE" if comparing else "LIGAÇÕES VALIDADAS"
        if not comparing and phase in ("running","stopping") and prog.get("total") == t and valid > v:
            v = valid
            score = "CHECKPOINT DA BUSCA"
        if not comparing and phase in ("proposal","ready"):
            score = "LIGAÇÕES NA PROPOSTA" if phase == "proposal" else "RESULTADO DA BUSCA"
        self.title.setText(score)
        self.score.setText(f"{v} / {t}    {pct(v,t)}")
        self.totals.setText(f"{t-v} pendentes  ·  {m['vias']} vias" + (" na base" if phase in ("running","stopping") else ""))
        delta = v - row["initial"]["valid"]
        drc = ("DRC interno aprovado" if m["drc"] else "Verifique o DRC interno")
        if phase in ("running","stopping"):
            drc = "Desenho provisório" if preview and not comparing else "Exibindo a base"
        self.detail.setText((f"{delta:+} ligações   ·   " if delta else "") + drc)
        self.state.setText(_BUSY.get(row["busy"]) or _PHASE.get(phase, "Sessão MCP"))
        self.stamp.setText("Atualização   " + datetime.fromtimestamp(row["updated"]).strftime("%H:%M:%S"))
        recent = _QUERY.get(row["note"])
        act = {"base":"Cobre da placa aberta pela IA.", "saved":"Nova cópia salva. A origem foi preservada.",
               "ready":"Busca concluída. A IA ainda precisa revalidar o resultado.",
               "proposal":"Proposta em análise. A edição ainda não foi salva.",
               "discarded":"A IA descartou a proposta. O desenho da base foi restaurado.",
               "running":"Roteamento automático", "stopping":"Aguardando uma parada segura.",
               "failed":"Busca encerrada sem proposta. Exibindo a base."}.get(phase,"")
        if row["busy"]:
            act = _BUSY.get(row["busy"],"Verificando…")
        elif row["error"]:
            act = "Operação recusada. O desenho anterior foi preservado."
        if comparing:
            act = "Comparação • exibindo a base original."
        self.activity.setText(act)
        notes = []
        if recent:
            notes.append("Última consulta · " + recent)
        if row["changes"]:
            c = row["changes"]
            traces, vias = c["wires"],c["vias"]
            if not traces and not vias:
                notes.append("Sem deslocamento de cobre")
            else:
                notes.append("Alterações   ·   " + "   ·   ".join(
                    f"{n} {unit}" + ("s" if n > 1 else "")
                    for n,unit in ((traces,"trilha"),(vias,"via")) if n))
        if prog.get("round") is not None:
            notes.append(f"Negociação   ·   rodada {prog['round']}")
        if preview and not comparing:
            if preview.get("variant",-1) >= 0:
                notes.append(f"Variante {preview['variant']+1}")
            notes.append(f"Prévia topológica   {preview['routed']}/{preview['total']}")
            notes.append(f"Portões acima da capacidade   {preview['overflow']}")
        self.progress.setText("\n".join(notes))
        self._last = row

    def refresh(self, force=False):
        try:
            self._refresh(force)
        except Exception:
            # A missed frame or closed session must never close the main editor.
            self.state.setText("Atualização indisponível")
            self.activity.setText("Não foi possível ler a prévia. Tentando novamente…")
            self._pair = (None,None)

    def _refresh(self, force):
        now = time.monotonic()
        active = self.isVisible()
        if force or now >= self._scan_at:
            self._scan_at = now + (.35 if active else 1.5)
            self._scan()
        if not active:
            return
        if self.sid == _LOCAL:
            try:
                self._refresh_local()
            except Exception:
                # Local copies are immutable. Retry on the next source change.
                self._local_failed = True
                self.stack.setCurrentWidget(self.blank)
                self.placeholder.setText("Não foi possível desenhar a placa local")
                self.state.setText("Prévia indisponível")
                self.activity.setText("Reabra a placa ou escolha uma sessão MCP.")
            return
        if self.sid not in self.rows:
            return
        folder = location(self.root) / self.sid
        if now - self._watch_at > 1.5:
            self._watch_at = now
            watching(folder)
        row = self.rows[self.sid]
        pair = self._pair_for(row)
        if self._future is not None:
            if not self._future.done():
                return
            f, self._future = self._future, None
            if self._wanted == (self.sid, pair):
                try:
                    base, frame = f.result()
                except FileNotFoundError:
                    self._scan_at = 0
                    return
                self._display(base, frame)
                self._pair = pair
                self._describe(row)
        if pair != self._pair:
            self._wanted = (self.sid, pair)
            self._future = self._pool.submit(_load,folder,pair,self._pair)
            QTimer.singleShot(55,self.refresh)
        elif not self._last or self._last["seq"] != row["seq"] or force:
            self._describe(row)

    def showEvent(self,event):
        super().showEvent(event)
        self.timer.start(150)
        self._scan_at = 0
        QTimer.singleShot(0,self.refresh)

    def hideEvent(self,event):
        self.timer.start(900)
        super().hideEvent(event)
