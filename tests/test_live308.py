"""The IA ao vivo tab must also work before a client opens a channel."""
import os
import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
from PySide6.QtWidgets import QApplication

from tests.test_live_sync30 import install, setup, wait
from tests.test_mcp_inspect30 import case
from weaveengine.live_feed30 import channels
from weaveengine.live_tab30 import LiveTab


@pytest.fixture
def tab(tmp_path, monkeypatch):
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "profile"))
    app = QApplication.instance() or QApplication([])
    widget = LiveTab(root=tmp_path)
    widget.resize(1010, 690)
    yield widget
    widget.timer.stop()
    widget.close()
    widget.deleteLater()
    app.processEvents()


def test_no_client_local_picture_and_no_synthetic_score(tab, case):
    tab.show()
    QApplication.processEvents()
    assert tab.stack.currentWidget() == tab.blank
    assert tab.blank.grab().toImage().pixelColor(12, 12).value() < 80
    assert tab.help_text.isVisible()
    tab.hide()
    tab.set_local(case, r"C:\Projetos\Placa 1.eprj2")
    assert tab._future is None
    tab.show()
    wait(tab, lambda: tab.stack.currentWidget() == tab.canvas)
    assert tab.sid == "local" and "Placa 1.eprj2" in tab.sessions.currentText()
    assert "Projetos" not in tab.sessions.currentText()
    assert "1 / 2" in tab.score.text() and "50,00%" in tab.score.text()
    assert tab._frame["wires"] and tab._frame["open"]
    assert tab.canvas.board is not case[1].board
    tab.pending.click()
    assert len(tab.canvas.last[1]) == 1
    assert not channels(tab.root)
    tab.set_local((case[0], None, *case[2:]), "Placa 2")
    assert tab.stack.currentWidget() == tab.blank and tab._frame is None
    wait(tab, lambda: tab.stack.currentWidget() == tab.canvas)
    assert not tab._frame["wires"] and tab.score.text() == "—"
    assert "Placa 2" in tab.sessions.currentText()
    tab.set_local(None, "")
    assert tab.stack.currentWidget() == tab.blank and tab.sid is None
    assert not tab.sessions.count() and tab.help_text.isVisible()


def test_inflight_local_update_cannot_leak_or_show_unvalidated_edits(tab, case):
    tab.show()
    tab.set_local(case, "Anterior")
    case[1].stats = {**case[1].stats, "final_accepted": False}
    tab.set_local(case, "Entrada")
    wait(tab, lambda: tab._frame is not None)
    assert tab.score.text() == "—"
    assert not tab._frame["wires"] and tab.progress.text() == "Entrada"


def test_follow_mcp_highlight_keep_last_and_return_local(tab, case, tmp_path, monkeypatch):
    ws, _, rev, act = setup(tmp_path, monkeypatch)
    tab.set_local(case, "Local")
    tab.show()
    wait(tab, lambda: tab._frame is not None)
    feed = install(ws)
    wait(tab, lambda: tab._last is not None)
    assert tab.sid == feed._id and "MCP" in tab.sessions.currentText()
    assert tab.sessions.count() == 2 and tab._count == 1
    trial = ws.propose(rev, [act])
    feed.complete(ws, "propose", trial, ())
    wait(tab, lambda: bool(tab._frame["changed"]))
    assert any(item.pen().isCosmetic() and item.pen().width() == 2
               and item.pen().color().name() == "#fff2a1" for item in tab.canvas.live_items)
    frame = tab._frame
    ws.close()
    wait(tab, lambda: tab.state.text() == "Sessão encerrada")
    assert tab.stack.currentWidget() == tab.canvas and tab._frame is frame
    tab.sessions.setCurrentIndex(tab.sessions.findData("local"))
    wait(tab, lambda: tab._frame is not None)
    assert tab.sid == "local" and not tab._frame["changed"]
    assert tab._frame["wires"] and tab._count == 0


def test_new_project_does_not_autoselect_an_old_channel(tab, case, tmp_path, monkeypatch):
    ws, _, _, _ = setup(tmp_path, monkeypatch)
    feed = install(ws)
    tab.set_local(case, "Outra placa")
    tab.show()
    wait(tab, lambda: tab._frame is not None)
    assert tab.sid == "local"
    tab.follow_session(feed._id)
    wait(tab, lambda: tab._last is not None)
    assert tab.sid == feed._id
    tab.set_local(None, "")
    tab.refresh(force=True)
    assert tab.sid is None and tab._frame is None and tab.stack.currentWidget() == tab.blank
    ws.close()
