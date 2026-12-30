"""The DSN operator can recover and export without opening the native editor."""
import os
import time
from copy import deepcopy
from pathlib import Path

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
pytest.importorskip("PySide6")
from PySide6.QtWidgets import QApplication, QCheckBox, QDialog, QMessageBox

from weaveengine import intensive_view40, saved_checkpoint
from weaveengine.app import MainWindow
from weaveengine.board import Board, Pad, Rules
from weaveengine.bounded import _counts
from weaveengine.io.dsn import write_dsn
from weaveengine.router import Result
from weaveengine.session import Job
from weaveengine.settings import Settings


@pytest.fixture
def window(tmp_path, monkeypatch):
    app = QApplication.instance() or QApplication([])
    monkeypatch.setattr(MainWindow, "_check_accel", lambda self: None)
    monkeypatch.setattr(saved_checkpoint, "directory", lambda source: tmp_path / "cache")
    source = tmp_path / "routing.DSN"
    settings = tmp_path / "settings.json"
    Settings(fabrication_profile="original", teardrops=False, workers=1).save(str(settings))
    board = Board.rectangle(24, 16, Rules(.2, .2))
    board.pads = [Pad.circle(i, x, y, .45, i // 2)
                  for i, (x, y) in enumerate([(3, 4), (20, 4), (3, 12), (20, 12)])]
    write_dsn(board, str(source))
    win = MainWindow(str(settings))
    win.interactive = False
    try:
        assert win.open(str(source))
        yield win
    finally:
        win._dismiss_completion()
        win.job = None
        win.close()
        app.processEvents()


def pending(window):
    design = deepcopy(window.design)
    settings = deepcopy(window.settings)
    want = settings.apply_rules(design, window.dsn_path)[:2]
    a, b = design.board.pads[:2]
    result = Result(deepcopy(design.board), [], {}, {5: [a.centre, b.centre]},
                    {5: a.net_id}, {5: 0}, [], [])
    assert _counts(result) == (1, 2)
    result.stats.update(final_accepted=True, final_drc_ok=True)
    window._ses_checkpoint = design, result, settings, want
    window.routed_design, window.result, window.routed_settings, window.want = window._ses_checkpoint
    window._idle()
    return result


def test_dsn_operator_choices_and_nonblocking_warning(window, monkeypatch):
    form = window.configuration
    assert not form.completion_note.isHidden()
    assert "does not create a plane" in form.completion_note.text()
    for key in ("auto", "ask"):
        form.writers["modo_completude"](key)
        assert form.controls["modo_completude"].isEnabled()
        assert form.settings().modo_completude == key
    for blocked in ("ignore_keepouts", "native_plane_validation"):
        form.writers[blocked](True)
        assert not form.completion_block.isEnabled()
        form.writers[blocked](False)
        assert form.completion_block.isEnabled()
    job = Job(window.dsn_path, window.settings)
    job.enable_questions()
    monkeypatch.setattr(job, "running", lambda: True)
    window.job = job
    window.interactive = True
    window._completion_event(dict(action="ask", text="Recuperar agora?", token=11))
    box = window._question41
    assert "does not create a plane" in box.informativeText()
    next(b for b in box.buttons() if box.buttonRole(b) == QMessageBox.AcceptRole).click()
    assert job._reply41.value == 11


def test_dsn_recovery_requires_approved_checkpoint(window, monkeypatch):
    assert not window.act_recovery40.isEnabled()
    result = pending(window)
    assert window.act_recovery40.isEnabled() and not window.act_manual.isEnabled()
    window.routed_settings.recuperacao_local = window.routed_settings.narrow_to_reach = True
    window.routed_settings.fabrication_profile = "jlcpcb"
    def inspect(dialog):
        neck = next(box for box in dialog.findChildren(QCheckBox) if "widths" in box.text())
        assert not neck.isEnabled() and not neck.isChecked()
        return QDialog.Rejected
    monkeypatch.setattr(QDialog, "exec", inspect)
    window.recover40()
    for field in ("final_drc_ok", "final_accepted"):
        result.stats[field] = False
        window._idle()
        assert not window.act_recovery40.isEnabled()
        result.stats[field] = True
    window.routed_settings.ignore_keepouts = True
    window._idle()
    assert not window.act_recovery40.isEnabled()


def test_recovery_cannot_attach_old_copper_to_replaced_dsn(window, tmp_path):
    pending(window)
    source = Path(window.dsn_path)
    source.write_bytes(source.read_bytes() + b"\n")
    with pytest.raises(ValueError, match="Reopen"):
        intensive_view40.start(window, 5, folder=tmp_path / "blocked")
    assert not (tmp_path / "blocked").exists()
    assert not window.export_ses(str(tmp_path / "stale.ses"))
    assert not (tmp_path / "stale.ses").exists()


def test_another_search_claiming_the_board_invalidates_standalone_save(window):
    source = window.dsn_path
    target = intensive_view40.manual_file(source)
    with saved_checkpoint._locked(target.parent) as db:
        version = intensive_view40._generation(db, target)
    saved_checkpoint.begin(source)
    with saved_checkpoint._locked(target.parent) as db:
        assert version != intensive_view40._generation(db, target)


def test_dsn_recovery_reopens_and_exports_without_replaying_old_topology(window, tmp_path, monkeypatch):
    source = Path(window.dsn_path)
    original = source.read_bytes()
    pending(window)
    dialog = intensive_view40.start(window, 10, parallel=1, folder=tmp_path / "run")
    until = time.monotonic() + 15
    while not dialog.finished40 and time.monotonic() < until:
        QApplication.processEvents()
        time.sleep(.01)
    assert dialog.finished40 and window.result.stats["routed"] == 2, window.log.toPlainText()
    assert window.open(str(source))
    assert window.result.stats["routed"] == 2 and window.result.kept is None
    assert window.act_ses.isEnabled() and window.act_restart.isEnabled()
    assert not any(action.isEnabled() for action in (window.act_manual, window.act_route, window.act_recovery40))
    assert "DSN recovery" in window.stats["showing"].text()
    monkeypatch.setattr(window, "_route_after_manual", lambda: pytest.fail("entered native manual workflow"))
    window.route()
    assert not window.export_ses(str(source))
    assert window.export_ses(str(tmp_path / "result.ses"))
    assert source.read_bytes() == original
