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

_PHASE = {"base":"Board open","proposal":"Proposal • unsaved","ready":"Awaiting revalidation",
          "running":"Search in progress","stopping":"Stop requested","saved":"Copy saved",
          "discarded":"Proposal discarded","failed":"Search found no proposal"}
_BUSY = {"start36":"Reviewing the copy · finish the review in OpenCode…","open":"Opening another board…","propose":"Simulating the edit…","finish":"Revalidating the result…",
         "route_one":"Routing and validating the connection…","space":"Measuring free space…","diagnose":"Examining blockages…",
         "start":"Preparing the search…","save":"Saving a copy…"}
_QUERY = dict(review36="Layout review",picture36="Board image",nets="Nets",pads="Pads",components="Components",traces="Traces",vias="Vias",
              space="Free space",diagnose="Blockages",configure="Session settings",
              pending="Open connections",rules="Rules",obstacles="Obstacles",json="JSON exported")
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
        head.addWidget(label("ASTRA    /    LIVE AI","key"))
        self.sessions = QComboBox()
        self.sessions.setMinimumWidth(170)
        self.sessions.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Fixed)
        self.sessions.setSizeAdjustPolicy(QComboBox.AdjustToMinimumContentsLengthWithIcon)
        self.sessions.setPlaceholderText("Choose a board")
        self.sessions.setToolTip("Switch between the local board and AI sessions on this installation.")
        self.sessions.currentIndexChanged.connect(self.choose)
        head.addWidget(self.sessions,1)
        self.state = label("No session","title")
        head.addWidget(self.state)
        self.before = QPushButton("Show baseline")
        self.before.setCheckable(True)
        self.before.setEnabled(False)
        self.before.toggled.connect(self._compare)
        head.addWidget(self.before)
        fit = QPushButton("Fit board")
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
        self.placeholder = label("Open a board in Astra","big",True)
        self.placeholder.setAlignment(Qt.AlignCenter)
        v.addWidget(self.placeholder)
        self.help_text = label("Click Open board in the Board and progress tab. To follow the AI, connect the client and open a board via MCP.","small",True)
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
        self.title = label("VALIDATED CONNECTIONS","key")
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
        col.addWidget(label("ACTIVITY","key"))
        self.activity = label("Waiting for the MCP client","",True)
        col.addWidget(self.activity)
        self.progress = label("","small",True)
        col.addWidget(self.progress)
        self.stamp = label("","small",True)
        col.addWidget(self.stamp)
        line()
        col.addWidget(label("LAYERS","key"))
        self.layers = QGridLayout()
        self.layers.setSpacing(8)
        col.addLayout(self.layers)
        line()
        self.pending = QCheckBox("Show open connections")
        self.changes = QCheckBox("Highlight changes")
        self.changes.setChecked(True)
        self.names = QCheckBox("Component names")
        self.names.setChecked(True)
        self.names.toggled.connect(self.canvas.set_names_visible)
        for box in (self.pending, self.changes, self.names):
            col.addWidget(box)
        self.pending.toggled.connect(self._draw)
        self.changes.toggled.connect(self._draw)
        col.addWidget(label("Yellow shows the new routing. Dashed pink lines show the previous routing.","small",True))
        self.locate = QPushButton("Locate change")
        self.locate.setEnabled(False)
        self.locate.clicked.connect(self.focus_change)
        col.addWidget(self.locate)
        line()
        self.pick = label("Click a trace or pad to inspect it.","small",True)
        self.pick.setTextInteractionFlags(Qt.TextSelectableByMouse)
        col.addWidget(self.pick)
        col.addStretch(1)
        col.addWidget(label("Read-only. The AI works on a copy of the board.","small",True))
        scroll.setWidget(side)
        mid.addWidget(scroll)
        self.status = label("  Scroll to zoom   ·   Right-drag to pan   ·   Check the copper fill and run the final DRC in EasyEDA.","small")
        self.status.setObjectName("statusLine")
        self.setStyleSheet(_STYLE + "QWidget#monitor QLabel#statusLine { background:#112136; color:#b3c8dc; }")
        self.status.setMinimumHeight(27)
        self.status.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Fixed)
        root.addWidget(self.status)

    def _selection(self, info):
        if not info:
            self.pick.setText("Click a trace or pad to inspect it.")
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
            w.setToolTip("Layer " + str(i + 1) + " · " + str(name).replace("<","‹"))
            w.setChecked(self.canvas.visible.get(i, True))
            color = LAYER_COLORS[i % len(LAYER_COLORS)]
            w.setStyleSheet(f"QCheckBox {{color:{color};font-weight:600;}}")
            w.toggled.connect(lambda on, n=i:self.canvas.set_layer_visible(n,on))
            self.layers.addWidget(w,i//2,i%2)

    def _compare(self, on):
        self.before.setText("Show current" if on else "Show baseline")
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
        self.before.setText("Show baseline")
        self.before.blockSignals(False)
        self.before.setEnabled(False)
        self.locate.setEnabled(False)
        self._layer_boxes([])
        self.stack.setCurrentWidget(self.blank)
        self.placeholder.setText("Loading board…" if sid else "Open a board in Astra")
        self.help_text.setVisible(not sid)
        self._watch_at = 0
        self.score.setText("—")
        self.title.setText("VALIDATED CONNECTIONS")
        for w in (self.totals,self.detail,self.progress,self.stamp,self.pick):
            w.clear()
        self.activity.setText("Reading the board…" if sid else "Waiting for the MCP client")
        self.state.setText("Loading…" if sid else "No session")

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
            self.state.setText("Session ended")
            self.before.setEnabled(False)
            self.activity.setText("Showing the last image received before the session ended.")
            self.progress.clear()
            if self._frame is None:
                self._select_source(_LOCAL if self._local else None)
        options = {}
        if self._local is not None:
            options[_LOCAL] = f"Local board   ·   {self._local_label or 'Astra'}"
        for key in sorted(rows, key=lambda x:-rows[x]["updated"]):
            item = rows[key]
            name = PureWindowsPath(item["board"]).name
            options[key] = f"MCP   ·   {item['client']}   /   {name}   ·   {key[:6]}"
        if self.sid not in rows and self._last:
            options[self.sid] = "Last image   ·   " + PureWindowsPath(self._last["board"]).name
        existing = {self.sessions.itemData(i):self.sessions.itemText(i) for i in range(self.sessions.count())}
        if options != existing or self.sessions.currentData() != self.sid:
            self.sessions.blockSignals(True)
            self.sessions.clear()
            for key, text in options.items():
                self.sessions.addItem(text, key)
            self.sessions.setCurrentIndex(self.sessions.findData(self.sid) if self.sid else -1)
            self.sessions.blockSignals(False)
        self.sessions.setPlaceholderText("Choose a session" if rows else "Waiting for a board…")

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
            self.state.setText("Local board")
            self.progress.setText(self._local_label)
            if metrics and metrics["total"]:
                v,t = metrics["valid"], metrics["total"]
                self.score.setText(f"{v} / {t}    {pct(v,t)}")
                self.totals.setText(f"{t - v} open  ·  {metrics['vias']} vias")
                self.detail.setText("Internal DRC passed")
                self.activity.setText("Last checkpoint validated in Astra.")
            else:
                self.title.setText("INPUT BOARD")
                self.activity.setText("Original layout. No validated result yet.")
            self.stamp.setText("Click Connect to OpenCode to follow the AI.")

    def _describe(self, row):
        comparing = self.before.isChecked() and self._can_compare(row)
        self.before.setEnabled(self._can_compare(row))
        if not self._can_compare(row):
            self.before.blockSignals(True)
            self.before.setChecked(False)
            self.before.setText("Show baseline")
            self.before.blockSignals(False)
        phase = row["phase"]
        preview = row["preview"]
        prog = row["progress"]
        m = row["initial"] if comparing else row["metrics"]
        v,t = m["valid"],m["total"]
        valid = prog.get("valid",0)
        score = "BASELINE CONNECTIONS" if comparing else "VALIDATED CONNECTIONS"
        if not comparing and phase in ("running","stopping") and prog.get("total") == t and valid > v:
            v = valid
            score = "SEARCH CHECKPOINT"
        if not comparing and phase in ("proposal","ready"):
            score = "PROPOSED CONNECTIONS" if phase == "proposal" else "SEARCH RESULT"
        self.title.setText(score)
        self.score.setText(f"{v} / {t}    {pct(v,t)}")
        self.totals.setText(f"{t - v} open  ·  {m['vias']} vias" + (" in baseline" if phase in ("running","stopping") else ""))
        delta = v - row["initial"]["valid"]
        drc = ("Internal DRC passed" if m["drc"] else "Check the internal DRC")
        if phase in ("running","stopping"):
            drc = "Preview" if preview and not comparing else "Showing baseline"
        self.detail.setText((f'{delta:+} connections   ·   ' if delta else "") + drc)
        self.state.setText(_BUSY.get(row["busy"]) or _PHASE.get(phase, "MCP session"))
        self.stamp.setText("Updated   " + datetime.fromtimestamp(row["updated"]).strftime("%H:%M:%S"))
        recent = _QUERY.get(row["note"])
        act = {"base":"Copper on the board opened by the AI.", "saved":"New copy saved. The original is unchanged.",
               "ready":"Search complete. The AI still needs to revalidate the result.",
               "proposal":"Proposal under review. Changes have not been saved yet.",
               "discarded":"The AI discarded the proposal and restored the baseline layout.",
               "running":"Autorouting", "stopping":"Waiting for a safe stop.",
               "failed":"Search ended without a proposal. Showing the baseline."}.get(phase,"")
        if row["busy"]:
            act = _BUSY.get(row["busy"],"Checking…")
        elif row["error"]:
            act = "Operation declined. The previous layout is unchanged."
        if comparing:
            act = "Comparison • showing the original baseline."
        self.activity.setText(act)
        notes = []
        if recent:
            notes.append("Last query · " + recent)
        if row["changes"]:
            c = row["changes"]
            traces, vias = c["wires"],c["vias"]
            if not traces and not vias:
                notes.append("No copper moved")
            else:
                notes.append("Changes   ·   " + "   ·   ".join(
                    f"{n} {unit}" + ("s" if n > 1 else "")
                    for n,unit in ((traces,"trace"),(vias,"via")) if n))
        if prog.get("round") is not None:
            notes.append(f"Negotiation   ·   round {prog['round']}")
        if preview and not comparing:
            if preview.get("variant",-1) >= 0:
                notes.append(f"Variant {preview['variant'] + 1}")
            notes.append(f"Topological preview   {preview['routed']}/{preview['total']}")
            notes.append(f"Gates over capacity   {preview['overflow']}")
        self.progress.setText("\n".join(notes))
        self._last = row

    def refresh(self, force=False):
        try:
            self._refresh(force)
        except Exception:
            # A missed frame or closed session must never close the main editor.
            self.state.setText("Update unavailable")
            self.activity.setText("Could not read the preview. Retrying…")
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
                self.placeholder.setText("Could not draw the local board")
                self.state.setText("Preview unavailable")
                self.activity.setText("Reopen the board or choose an MCP session.")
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
