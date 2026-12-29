"""Desktop controls for one explicitly chosen OpenCode workspace at a time."""
from contextlib import closing
from pathlib import Path

from PySide6.QtCore import Qt, QTimer
from PySide6.QtWidgets import (QComboBox, QDialog, QFrame, QHBoxLayout, QLabel,
    QPushButton, QSizePolicy, QVBoxLayout)

from weaveengine.manual_host30 import wait_for
from weaveengine.opencode308 import Link, LinkError, projects, _guard, _name


def _label(text=""):
    widget = QLabel()
    widget.setTextFormat(Qt.PlainText)
    widget.setTextInteractionFlags(Qt.TextSelectableByMouse)
    widget.setWordWrap(True)
    widget.setText(text)
    return widget


def _snapshot(host):
    if (host._editing or host._route_close_pending or host.native_job is not None
            or (host.job is not None and host.job.running())
            or not getattr(host.dsn_path, "uid", None) or not host._ses_checkpoint):
        return None
    return host.dsn_path, host._ses_checkpoint


def _publish(link, source, checkpoint):
    from weaveengine.mcp_workspace30 import Workspace
    _, status, row = link.inspect()
    _guard(row)
    if status in ("pending", "connected") and not row:
        raise LinkError("O servidor está abrindo a cópia. Aguarde e confira o estado.")
    with closing(Workspace(link.root)) as workspace:
        offered = workspace.offer(source, checkpoint)
    return link.connect(offered["board"], source.uid)


class OpenCodePanel(QFrame):
    def __init__(self, host):
        super().__init__(host.live_tab)
        self.setObjectName("strip")
        self.host = host
        self.directory = self.sid = self.shared = None
        self.dialog = None
        line = QHBoxLayout(self)
        line.setContentsMargins(17, 3, 15, 4)
        self.note = _label()
        self.note.setProperty("role", "small")
        self.note.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
        self.manage_button = QPushButton("Conectar ao OpenCode")
        self.manage_button.clicked.connect(self.manage)
        line.addWidget(self.note, 1)
        line.addWidget(self.manage_button)
        self.timer = QTimer(self)
        self.timer.timeout.connect(self.update_state)
        self.timer.start(1500)
        self.update_state()

    def local_changed(self):
        self.update_state()

    def update_state(self):
        rows = self.host.live_tab.rows
        other = sum(r["client"].startswith("OpenCode 33 ") for r in rows.values())
        if self.sid and self.sid in rows:
            message = "OpenCode conectado   ·   " + self.directory
            if self.shared != (getattr(self.host, "_live_identity", None), rows[self.sid]["board"]):
                message += "   ·   Cópia independente. Use Atualizar placa para compartilhar a versão local."
            action = "Gerenciar OpenCode"
        elif other:
            message = "Há sessões do OpenCode disponíveis no seletor de placas."
            action = "Gerenciar OpenCode"
        elif self.sid:
            message = "Canal do OpenCode indisponível. Confira a conexão ou reconecte."
            action = "Reconectar ao OpenCode"
        else:
            message = "A placa local pode ser vista antes de conectar. O OpenCode recebe uma cópia validada."
            action = "Conectar ao OpenCode"
        self.note.setText(message)
        self.note.setToolTip(message)
        self.manage_button.setText(action)

    def manage(self):
        if self.dialog or self.host._editing:
            return
        self.dialog = LinkDialog(self)
        try:
            QTimer.singleShot(0, self.dialog.reload)
            self.dialog.exec()
        finally:
            self.dialog.deleteLater()
            self.dialog = None
            self.update_state()

    def follow(self, folder, row, *, shared):
        self.directory, self.sid = folder, row["id"]
        if shared:
            self.shared = (self.host._live_identity, row["board"])
        h = self.host
        h.main_tabs.setCurrentWidget(h.live_tab)
        h.live_tab.follow_session(self.sid)
        h.say(f"OpenCode conectado em {folder} · {row['board']}")
        self.update_state()


class LinkDialog(QDialog):
    def __init__(self, panel):
        super().__init__(panel.host)
        self.panel, self.host = panel, panel.host
        self.interactive = self.host.interactive
        self.setWindowTitle("Astra 41  ·  OpenCode")
        self.setMinimumWidth(590)
        self.resize(650, 340)
        body = QVBoxLayout(self)
        body.setContentsMargins(22, 18, 22, 18)
        body.setSpacing(12)
        heading = _label("Conectar ao OpenCode já aberto")
        heading.setStyleSheet("font-size:17px;font-weight:600")
        body.addWidget(heading)
        cp = _snapshot(self.host)
        if cp:
            src, result = cp[0], cp[1][1]
            stats = result.stats
            board = f"{Path(src).name}  ·  {stats.get('routed', 0)}/{stats.get('connections', 0)} ligações"
        else:
            board = "Para compartilhar, abra uma placa EasyEDA com checkpoint validado e aguarde o fim do trabalho local."
        body.addWidget(_label(board))
        body.addWidget(_label("Escolha a pasta usada no PowerShell ao abrir o OpenCode."))
        line = QHBoxLayout()
        self.folders = QComboBox()
        self.folders.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Fixed)
        self.folders.setPlaceholderText("Nenhuma pasta aberta")
        self.folders.currentIndexChanged.connect(self.inspect)
        line.addWidget(self.folders, 1)
        self.refresh = QPushButton("Atualizar lista")
        self.refresh.clicked.connect(self.reload)
        line.addWidget(self.refresh)
        body.addLayout(line)
        self.status = _label("Procurando o serviço local…")
        self.status.setStyleSheet("padding:10px;background:#e5f2f6;color:#123b4c;border-radius:4px")
        body.addWidget(self.status)
        body.addWidget(_label("As conversas dessa pasta poderão usar o catálogo MCP do Astra e a cópia da placa. "
                "A conexão é local. Ao pedir uma análise, dados consultados podem seguir para o modelo escolhido. "
                "A placa original permanece intacta."))
        body.addStretch()
        bottom = QHBoxLayout()
        body.addLayout(bottom)
        for key, text, fn in (("catalog", "Só criar cópia", self.catalog_only),
                              ("stop", "Desconectar", self.unlink),
                              ("watch_button", "Ver sessão", self.watch),
                              ("apply", "Conectar", self.connect_board),
                              ("cancel", "Fechar", self.reject)):
            if key == "stop":
                bottom.addStretch()
            button = QPushButton(text)
            button.setAutoDefault(False)
            button.clicked.connect(fn)
            bottom.addWidget(button)
            setattr(self, key, button)
        self.catalog.setEnabled(bool(cp))
        self.catalog.setToolTip("Salva uma cópia no catálogo local sem conectar uma pasta.")
        self.reset()

    def reset(self):
        self.link = self.row = None
        self.apply.setText("Conectar")
        for b in (self.stop, self.watch_button, self.apply):
            b.setEnabled(False)

    def reload(self):
        last = self.folders.currentText() or self.panel.directory or str(Path.home())
        self.reset()
        self.folders.clear()
        try:
            folders = wait_for(self, "Consultando as pastas do OpenCode…", projects)
        except Exception as exc:
            self.status.setText(str(exc))
            return
        if not folders:
            self.status.setText("Abra o OpenCode pelo PowerShell na pasta desejada e clique em Atualizar lista.")
            return
        self.folders.blockSignals(True)
        self.folders.addItems(folders)
        self.folders.setCurrentIndex(folders.index(last) if last in folders else 0)
        self.folders.blockSignals(False)
        self.inspect()

    def inspect(self, *_):
        self.reset()
        folder = self.folders.currentText()
        if not folder:
            return
        self.folders.setToolTip(folder)
        link = Link(folder)
        try:
            record, state, row = wait_for(self, "Conferindo a conexão desta pasta…", link.inspect)
            self.link, self.row = link, row
            if row and state == "connected":
                self.watch_button.setEnabled(True)
                self.apply.setText("Atualizar placa")
                self.status.setText(f"Conectado  ·  {_name(record)}\n{row['board']}\n"
                                    "Atualizar substitui a sessão por uma nova cópia local.")
            elif state in ("pending", "connected"):
                self.status.setText("Aguardando a placa do servidor. Clique em Atualizar lista para conferir.")
                return
            elif record:
                self.status.setText("Sem conexão ativa. Reconectar disponibiliza uma nova cópia da placa local.")
                self.apply.setText("Reconectar")
            else:
                self.status.setText("OpenCode disponível. Clique em Conectar para validar e compartilhar uma cópia.")
            _guard(row)
            self.stop.setEnabled(state is not None)
            self.apply.setEnabled(bool(_snapshot(self.host)))
        except Exception as exc:
            self.status.setText(str(exc))

    def watch(self):
        if self.row:
            self.panel.follow(self.link.directory, self.row, shared=False)
            self.accept()

    def connect_board(self):
        cp = _snapshot(self.host)
        if not cp or not self.link:
            return
        self.host._editing = True
        link = self.link
        try:
            record, row = wait_for(self, "Validando a cópia e aguardando a placa no OpenCode…",
                                   lambda: _publish(link, *cp))
            self.panel.follow(link.directory, row, shared=True)
            self.accept()
        except Exception as exc:
            self.reset()
            self.status.setText(f"{exc}\nConfira o estado com Atualizar lista.")
        finally:
            self.host._editing = False

    def unlink(self):
        if not self.link:
            return
        try:
            wait_for(self, "Encerrando a conexão desta pasta…", self.link.disconnect)
        except Exception as exc:
            self.reset()
            self.status.setText(f"{exc}\nConfira o estado com Atualizar lista.")
            return
        if self.panel.directory == self.link.directory:
            self.panel.sid = self.panel.shared = None
        self.host.say("OpenCode desconectado desta pasta. As cópias salvas foram preservadas.")
        self.host.live_tab.refresh(force=True)
        self.accept()

    def catalog_only(self):
        self.accept()
        self.host.offer_mcp()
