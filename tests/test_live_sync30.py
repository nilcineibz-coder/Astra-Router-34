"""A view-only UI must never become a second editor or a checkpoint source."""
import os
import json
from types import SimpleNamespace

import pytest
os.environ.setdefault("QT_QPA_PLATFORM","offscreen")
from PySide6.QtWidgets import QApplication
from PySide6.QtTest import QTest
from tests.test_mcp_workspace30 import setup
from tests.test_live_job30 import snapshot
from weaveengine.live_feed30 import LiveFeed, channels, picture, watching
from weaveengine.mcp_jobs30 import _preview
from weaveengine.app import MainWindow


def install(ws):
    feed = ws.live = LiveFeed(ws.root,"HTTP","Codex de teste")
    feed.complete(ws,"open",ws.state(),())
    return feed


def one(ws):
    rows = channels(ws.root)
    assert len(rows)==1
    return next(iter(rows.values()))


def wait(tab, predicate):
    for _ in range(130):
        tab.refresh(force=True)
        QApplication.processEvents()
        if predicate():
            return
        QTest.qWait(20)
    raise AssertionError((tab.state.text(),tab.activity.text(),tab.score.text()))


def test_mirror_does_not_leak_revision_and_publishes_discard_and_save(tmp_path,monkeypatch):
    ws, source, rev, act=setup(tmp_path,monkeypatch)
    from pathlib import Path
    original=Path(source).read_bytes()
    feed=install(ws)
    base=one(ws)
    assert rev not in json.dumps(base)
    assert base["phase"]=="base" and base["metrics"]["valid"]==1
    for action in ("discard","save"):
        p=ws.propose(rev,[act])
        feed.complete(ws,"propose",p,())
        row=one(ws)
        assert row["phase"]=="proposal" and row["changes"]["wires"]==1
        assert row["frame"]!=row["original"] and picture(feed.folder,row["frame"])["changed"]
        assert not picture(feed.folder,row["original"])["changed"]
        result=getattr(ws,action)(rev,p["proposal"]["id"])
        feed.complete(ws,action,result,())
        curr=one(ws)
        assert curr["phase"] in ("saved","discarded")
        assert curr["original"]==curr["frame"]
        assert not (feed.folder/row["frame"]).exists()
    assert one(ws)["phase"]=="saved"
    assert Path(source).read_bytes()==original
    ws.close()
    assert not channels(ws.root) and not feed.folder.exists()


def test_job_preview_and_late_notifications(tmp_path,monkeypatch):
    ws,_,_,_=setup(tmp_path,monkeypatch)
    feed=install(ws)
    job=SimpleNamespace(checkpoint=None)
    feed.attach(job,ws.active["checkpoint"])
    assert not job.want_live()
    watching(feed.folder)
    assert job.want_live()
    frame=_preview(snapshot(variant=0))
    job.on_live(dict(status="running",valid=1,total=2),frame)
    row=one(ws)
    assert row["preview"]["routed"]==22 and row["metrics"]["valid"]==1
    assert picture(feed.folder,row["frame"])["rough"]
    job.checkpoint=ws.active["checkpoint"]
    job.on_live(dict(status="completed",valid=1,total=2),None)
    done=one(ws)
    assert done["phase"]=="ready" and not done["preview"]
    job.on_live(dict(status="running"),frame)
    assert one(ws)==done
    ws.close()
    job.on_live(dict(status="running"),frame)
    assert not channels(ws.root)


def test_two_clients_and_main_window_actions(tmp_path,monkeypatch):
    app=QApplication.instance() or QApplication([])
    ws,_,rev,act=setup(tmp_path,monkeypatch)
    feed=install(ws)
    monkeypatch.setattr(MainWindow,"_check_accel",lambda self:None)
    win=MainWindow(str(tmp_path/"settings.json"))
    win.interactive=False
    tab=win.live_tab
    tab.root=ws.root
    win.show()
    win.main_tabs.setCurrentWidget(tab)
    app.processEvents()
    wait(tab,lambda:tab._last is not None)
    assert win.view is not tab.canvas and win.view.board is None and win.result is None
    assert not win.routing_dock.isVisible() and not win.main_toolbar.isVisible()
    win.act_settings.trigger()
    assert win.main_tabs.currentWidget() is tab
    assert tab.sid==feed._id and not tab.before.isEnabled()
    trial=ws.propose(rev,[act])
    feed.complete(ws,"propose",trial,())
    wait(tab,lambda:tab._last["phase"]=="proposal")
    assert tab.locate.isEnabled()
    tab.locate.click()
    tab.before.click()
    wait(tab,lambda:tab._pair[1]==tab._last["original"])
    assert not tab._frame["changed"]
    tab.before.click()
    wait(tab,lambda:tab._frame["changed"])
    other=LiveFeed(ws.root,"stdio","OpenCode")
    other.complete(ws,"open",ws.state(),())
    wait(tab,lambda:tab.sessions.count()==2)
    assert tab.sid==feed._id
    tab.sessions.setCurrentIndex(tab.sessions.findData(other._id))
    wait(tab,lambda:tab._last and tab._last["id"]==other._id)
    assert not tab._frame["changed"]
    feed.failed(ws,"propose")
    assert tab.sid!=feed._id and tab._last["error"]==""
    ws.close()
    other.close()
    wait(tab,lambda:tab.state.text()=="Sessão encerrada")
    win.main_tabs.setCurrentWidget(win.view)
    assert win.routing_dock.isVisible() and win.main_toolbar.isVisible()
    assert win.result is None and win.view.board is None
    win.close()
    win.deleteLater()
    app.processEvents()


def test_channel_refuses_non_picture_path(tmp_path):
    with pytest.raises(ValueError):
        picture(tmp_path,"../project.json")


def test_view_failure_is_not_an_edit(tmp_path,monkeypatch):
    ws,_,r,action=setup(tmp_path,monkeypatch)
    f=install(ws)
    monkeypatch.setattr(f,"_write",lambda *_: (_ for _ in ()).throw(OSError("full")))
    proposal=ws.propose(r,[action])
    f.complete(ws,"propose",proposal,())
    assert ws.state()["proposal"]["id"]==proposal["proposal"]["id"]
    assert one(ws)["phase"]=="base"
    ws.close()
