"""Operate the actual review tab against a synthetic project, in a temporary profile."""
import os
os.environ.setdefault("QT_QPA_PLATFORM","offscreen")
import pytest
pytest.importorskip("PySide6")
from PySide6.QtWidgets import QApplication
from weaveengine.app import MainWindow
from tests.test_mcp_workspace30 import setup as workspace_setup


@pytest.fixture
def panel(tmp_path,monkeypatch,request):
    app=QApplication.instance() or QApplication([])
    ws,src,_,action=workspace_setup(tmp_path,monkeypatch)
    monkeypatch.setattr(MainWindow,"_check_accel",lambda self:None)
    win=MainWindow(str(tmp_path/"ui.json"))
    win.interactive=False
    cp=ws.active["checkpoint"]
    if getattr(request,"param",False):
        x,y=action["start"]
        cp[1].polylines[73]=[(x,y),(x-2,y),(x-3,y+1),(x-4,y+1),(x-5,y),(x-6,y)]
        cp[1].wire_net[73],cp[1].wire_layer[73]=action["net"],0
    win.dsn_path=src
    win.design,win.result,win.settings=cp[:3]
    win._ses_checkpoint=cp
    p=win.assistance36
    p.root=tmp_path
    win.show()
    win.main_tabs.setCurrentWidget(p)
    app.processEvents()
    p.load()
    try:
        assert p.ws,p.status.text()
        yield p
    finally:
        win.close()
        app.processEvents()


def test_preview_then_discard_without_selection(panel):
    p=panel
    assert p.list.count()==1
    p.list.setCurrentRow(-1)
    assert not p.go.isEnabled()
    p.scope.setCurrentIndex(1)
    assert p.go.isEnabled() and p.limit.isEnabled()
    p.run()
    assert p.preview and p.ws.pending,p.status.text()
    assert p.ws.active["checkpoint"][1].stats["routed"]==1
    assert p.ws.pending["checkpoint"][1].stats["routed"]==2
    assert not p.go.isEnabled() and not p.auto.isChecked()
    p.compare.click()
    p.drop()
    assert not p.ws.pending and p.go.isEnabled() and not p.ws.out.exists()
    p.clear()
    p.canvas._level_of_detail(force=True)
    p.canvas.highlight(None)
    assert p.canvas.board is None
    p.load()
    assert p.ws and p.list.count()==1


def test_whole_and_visible_scope_without_wire_selection(panel):
    p=panel
    p.mode.setCurrentIndex(1)
    p.scope.setCurrentIndex(2)
    assert p.go.isEnabled() and p.choices()==("quality",dict(seconds=60,limit=5))
    p.scope.setCurrentIndex(3)
    p.layers.setCurrentIndex(1)
    opts=p.choices()[1]
    x,y,r,t=opts["box"]
    assert opts["layer"]==0 and x<r and y<t
    p.run()
    assert "Não foi possível" not in p.status.text(),p.status.text()
    p.mode.setCurrentIndex(0)
    assert p.scope.count()==2 and p.scope.currentIndex()==0
    p.host._ses_checkpoint=None
    p.run()
    assert not p.ws.pending and "resultado validado" in p.status.text()


@pytest.mark.parametrize("panel",[True],indirect=True)
def test_review_and_apply_draft_only_on_existing_wire(panel):
    p=panel
    p.mode.setCurrentIndex(1)
    p.search.setText("#73")
    assert p.list.count()==1
    p.list.setCurrentRow(0)
    assert p.current()["editable"] and p.current()["bends"]==4
    p.run()
    assert p.ws.pending and p.preview,p.status.text()
    p.drop()
    assert p.ws.active["checkpoint"][1].polylines[73][2] != p.ws.active["checkpoint"][1].polylines[73][-1]
    assert len(p.ws.active["checkpoint"][1].polylines[73])==6
