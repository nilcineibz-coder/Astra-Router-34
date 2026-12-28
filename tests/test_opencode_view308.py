"""Regression checks for both desktop entry points, without an OpenCode install."""
import os
from pathlib import Path
from types import SimpleNamespace
import pytest
os.environ.setdefault("QT_QPA_PLATFORM","offscreen")
from PySide6.QtCore import QTimer
from PySide6.QtWidgets import QApplication
from tests.test_mcp_inspect30 import case
from tests.test_live_sync30 import wait
from weaveengine.app import MainWindow
from weaveengine import opencode_view308 as view


@pytest.fixture
def win(tmp_path, monkeypatch, case):
    app = QApplication.instance() or QApplication([])
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "profile"))
    monkeypatch.setattr(MainWindow, "_check_accel", lambda self: None)
    w = MainWindow(str(tmp_path / "settings.json"))
    w.interactive = False
    w.live_tab.root = tmp_path
    w.design, w._ses_checkpoint = case[0], case
    class Native(str):
        uid = "test"
    w.dsn_path = Native("Placa.epro2")
    w.show()
    w._sync_live_local()
    yield w
    w.close()
    w.deleteLater()
    app.processEvents()


def test_toolbar_and_live_open_the_same_dialog_without_cli(win, monkeypatch):
    opened = []
    def absent():
        raise view.LinkError("Sem serviço local")
    monkeypatch.setattr(view, "projects", absent)
    def check():
        dialog = win.openc_panel.dialog
        opened.append((dialog.status.text(), dialog.apply.isEnabled(), dialog.catalog.isEnabled()))
        dialog.cancel.click()
    for mode in range(2):
        if mode:
            win.main_tabs.setCurrentWidget(win.live_tab)
            wait(win.live_tab, lambda:win.live_tab._frame is not None)
        QTimer.singleShot(50, check)
        (win.openc_panel.manage_button.click if mode else win.act_mcp.trigger)()
    assert opened == [("Sem serviço local",False,True)]*2
    assert win.live_tab.sid == "local" and win.live_tab._frame["wires"]


def test_two_directories_pending_and_update(win, monkeypatch):
    folders = ["one", "two"]
    monkeypatch.setattr(view,"projects",lambda:folders)
    record = dict(id="011122223333")
    row = dict(id="live1", board="test", phase="proposal", busy="")
    calls = []
    class TestLink:
        def __init__(self, directory):
            self.directory = directory
        def inspect(self):
            return (record,"connected",row) if self.directory == "two" else (None,None,None)
        def disconnect(self):
            calls.append("disconnect")
    def share(link, src, checkpoint):
        calls.append((link.directory,src.uid,checkpoint is win._ses_checkpoint))
        return record, dict(row, id="live2")
    monkeypatch.setattr(view,"Link",TestLink)
    monkeypatch.setattr(view,"_publish",share)
    d = view.LinkDialog(win.openc_panel)
    d.show()
    d.reload()
    assert d.apply.isEnabled() and not d.stop.isEnabled()
    d.folders.setCurrentIndex(1)
    assert d.watch_button.isEnabled() and not d.apply.isEnabled() and not d.stop.isEnabled()
    assert "proposta" in d.status.text()
    row["phase"]="base"
    d.reload()
    assert d.apply.text()=="Atualizar placa" and d.apply.isEnabled() and d.stop.isEnabled()
    d.apply.click()
    assert d.result()==1 and not win._editing and win.openc_panel.sid=="live2"
    assert win.main_tabs.currentWidget() is win.live_tab
    assert calls == [("two","test",True)]
    win._ses_checkpoint=None
    d = view.LinkDialog(win.openc_panel)
    d.reload()
    assert d.folders.currentText()=="two" and d.stop.isEnabled() and not d.apply.isEnabled()
    d.stop.click()
    assert calls[-1]=="disconnect" and win.openc_panel.sid is None


def test_recheck_before_export(monkeypatch):
    from weaveengine.mcp_workspace30 import Workspace
    monkeypatch.setattr(Workspace,"offer",lambda *a:pytest.fail("stale export"))
    link = SimpleNamespace(inspect=lambda:({}, "connected", {"phase":"running"}), root=Path.cwd())
    with pytest.raises(view.LinkError):
        view._publish(link, None, None)
