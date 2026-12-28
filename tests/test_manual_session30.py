"""Integration tests for the manual/automatic boundary in the desktop application."""
import os
from pathlib import Path
from types import SimpleNamespace

import pytest

from tests.test_easyeda_copper_roundtrip import project, checkpoint as portable_checkpoint
from tests.test_easyeda_physical import board_result, pad
from weaveengine import saved_checkpoint
from weaveengine.io.easyeda_routing import ProjectBoard
from weaveengine.manual30 import ManualEditor
from weaveengine.manual_session30 import (input_checkpoint, validate, store_manual, load_manual,
                                          new_source, manual_file)
from weaveengine.settings import Settings, project_path


def setup_case(tmp_path, monkeypatch, connected=False):
    source = ProjectBoard.select(str(tmp_path / "case.epro2"), "board", "rev")
    Path(source).write_bytes(b"board")
    monkeypatch.setattr(saved_checkpoint, "directory", lambda _: tmp_path / "cache")
    pads = [pad(0, 4, 4, .5, 0), pad(1, 20, 4, .5, 0)]
    design, result = board_result(pads, {7: [(4., 4.), (20., 4.)]} if connected else {},
                                  {7: 0} if connected else {})
    result.kept = {"old": "map"}
    settings = Settings(core_backend="rust", fabrication_profile="original", teardrops=False)
    return source, input_checkpoint(source, settings, (design, result, settings, (.2, .3)))


def test_checkpoint_is_separate_atomic_and_bound_to_board(tmp_path, monkeypatch):
    source, case = setup_case(tmp_path, monkeypatch)
    editor = ManualEditor(*case)
    assert editor.commit(editor.draw(0, 0, (4., 4.), (20., 4.)))
    accepted = validate(case, editor.result)
    assert accepted[1].stats["routed"] == 1 and not accepted[1].unrouted
    assert accepted[1].kept is None and case[1].kept == {"old": "map"} and not case[1].polylines
    path = store_manual(source, accepted)
    assert path == manual_file(source) and load_manual(source)[1].polylines == accepted[1].polylines
    old = path.read_bytes()
    with monkeypatch.context() as ctx:
        ctx.setattr(os, "replace", lambda *_: (_ for _ in ()).throw(OSError("storage full")))
        with pytest.raises(OSError, match="storage full"):
            store_manual(source, accepted)
    assert old == path.read_bytes() and not list(path.parent.glob(".manual30-*"))
    auto = path.parent / "saved-new" / "routing.pkl"
    auto.parent.mkdir()
    auto.write_bytes(b"other validated job")
    os.utime(auto, (path.stat().st_mtime + 2,) * 2)
    assert load_manual(source) is None and load_manual(source, newest=False)
    Path(source).write_bytes(b"new board")
    with pytest.raises(ValueError, match="mudou"):
        load_manual(source, newest=False)


def test_complete_gate_rejects_contact_loss_unless_operator_deleted(tmp_path, monkeypatch):
    source, case = setup_case(tmp_path, monkeypatch, True)
    editor = ManualEditor(*case)
    assert editor.commit(editor.delete(7, 0))
    with pytest.raises(ValueError, match="interrompe"):
        validate(case, editor.result)
    saved = validate(case, editor.result, editor.deleted_nets)
    assert saved[1].stats["routed"] == 0 and len(saved[1].unrouted) == 1
    assert editor.undo() and not editor.deleted_nets
    assert validate(case, editor.result)[1].stats["routed"] == 1


def test_final_session_gate_still_checks_bad_geometry(tmp_path, monkeypatch):
    source, case = setup_case(tmp_path, monkeypatch, True)
    editor = ManualEditor(*case)
    editor.result.polylines[7] = [(4., 4.), (.01, 4.), (20., 4.)]
    with pytest.raises(ValueError, match="DRC"):
        validate(case, editor.result)
    assert not manual_file(source).exists()


def test_disallow_disabled_rules_native_proof_and_unvalidated(tmp_path, monkeypatch):
    source, case = setup_case(tmp_path, monkeypatch, True)
    design, result, settings, want = case
    settings.ignore_keepouts = True
    with pytest.raises(ValueError, match="proibidas"):
        input_checkpoint(source, settings, case)
    settings.ignore_keepouts = False
    result.stats["final_accepted"] = False
    with pytest.raises(ValueError, match="validado"):
        input_checkpoint(source, settings, case)
    result.stats["final_accepted"] = True
    result.stats["native_validation_required"] = True
    with pytest.raises(ValueError, match="externa"):
        input_checkpoint(source, settings, case)


@pytest.mark.parametrize("portable", [False, True])
def test_automatic_continuation_works_on_fixed_native_copy(tmp_path, portable):
    source = project(tmp_path, portable)
    before = Path(source).read_bytes()
    case = portable_checkpoint(source)
    approved = validate(case, case[1])
    saved = new_source(source, approved, case[2])
    assert saved != source and saved.uid == source.uid
    assert Path(source).read_bytes() == before
    assert Path(project_path(saved)).is_file()
    design, result, _, _ = input_checkpoint(saved, case[2])
    assert not result.polylines
    assert any(o.via for o in design.board.obstacles)


def test_pause_waits_for_the_last_accepted_checkpoint():
    from weaveengine.manual_host30 import ManualHost
    calls = []
    host = ManualHost()
    host.dsn_path = SimpleNamespace(uid="test")
    host.job = SimpleNamespace(running=lambda: True)
    host.act_manual = SimpleNamespace(setEnabled=lambda on: calls.append(on))
    host.native_job = None
    host._editing = host._route_close_pending = host._pending_editor = False
    host.stop = lambda: calls.append("stop")
    host.control_manual()
    host.control_manual()
    assert calls == [False, "stop"] and host._pending_editor
    host._ses_checkpoint = (1, 2, 3, 4)
    host.result = "provisional"
    host._idle = lambda: calls.append("idle")
    host.control_manual = lambda: calls.append(host.result)
    host.job = None
    host._after_manual_stop()
    assert calls[-2:] == ["idle", 2] and not host._pending_editor

def test_editor_applies_once_and_reuses_only_unchanged_audit(tmp_path, monkeypatch):
    from PySide6.QtWidgets import QDialog, QApplication
    from weaveengine import manual_view30, manual_session30
    from weaveengine.manual_host30 import ManualHost
    from weaveengine.manual_session30 import load_manual
    app = QApplication.instance() or QApplication([])
    source, case = setup_case(tmp_path, monkeypatch)
    calls = []
    def inspect(*args):
        calls.append(1)
        return validate(*args)
    monkeypatch.setattr(manual_session30, "validate", inspect)
    class TestDialog:
        interactive = False
        def __init__(self, editor, parent, verify):
            self.editor, self.verify = editor, verify
        def set_guides(self, result):
            self.reference = len(result.unrouted)
        def exec(self):
            e = self.editor
            assert e.commit(e.draw(0, 0, (4., 4.), (20., 4.)))
            assert self.verify(e)[0] and self.verify(e)[0] and len(calls) == 1
            assert e.undo() and self.verify(e)[0] and len(calls) == 2 and self.reference == 1
            assert e.redo() and self.verify(e)[0] and len(calls) == 3 and self.reference == 0
            return QDialog.Accepted
        def deleteLater(self):
            pass
    monkeypatch.setattr(manual_view30, "ManualDialog", TestDialog)
    host = ManualHost()
    host._editing = host._route_close_pending = host.interactive = False
    host.native_job = host.job = host.view = None
    host.dsn_path, host._ses_checkpoint, host.result, host.settings = source, case, case[1], case[2]
    host.main_tabs = SimpleNamespace(setCurrentWidget=lambda *_: None)
    host._idle = lambda: None
    lines = []
    host.say = lines.append
    host.control_manual()
    assert not host._editing and host.result.stats.get("routed") == 1, lines
    assert load_manual(source)[1].stats["routed"] == 1
    assert not case[1].polylines


def test_manual_index_never_hides_new_barrier(tmp_path, monkeypatch):
    pads = [pad(0, 6, 6, .35, 0), pad(1, 16, 16, .35, 0),
            pad(2, 3, 4, .35, 1), pad(3, 18, 19, .35, 1)]
    d, r = board_result(pads, {1: [(6., 6.), (16., 16.)]}, {1: 0})
    e = ManualEditor(d, r, Settings(fabrication_profile="original"), (.2, .3))
    before = e.move(1, 0, (11., 12.))
    assert before.ok and not before.limited
    other = e.draw(1, 0, (3., 4.), (18., 19.))
    assert e.commit(other)
    wire = next(iter(other.paths))
    assert e.commit(e.lock(wire))
    after = e.move(1, 0, (11., 12.))
    assert after.limited or not after.ok
    assert e.undo() and e.undo()
    assert e.move(1, 0, (11., 12.)).paths == before.paths

def test_route_remaining_net_after_manual_step(tmp_path):
    from weaveengine.session import route_design
    from weaveengine.io.dsn import read_dsn
    from weaveengine.io.easyeda_output import save_routing
    from tests.test_easyeda_output import partial_project
    from weaveengine.execution import copper_connectivity, connection_counts
    def counts(design):
        fixed = SimpleNamespace(board=design.board, vias=[], polylines={})
        return connection_counts(copper_connectivity(fixed))
    source = partial_project(tmp_path / "demo.eprj2")
    original = Path(source).read_bytes()
    settings = Settings(workers=1, global_selection=False, fabrication_profile="original",
                        smooth_corners=False, teardrops=False, connection_target=100,
                        search_time_limit=1, optimization_time_limit=0)
    case = input_checkpoint(source, settings)
    assert counts(case[0]) == (1, 2)
    editor = ManualEditor(*case)
    p = max(editor.board.pads, key=lambda pad: pad.centre[0])
    x, y = p.centre
    action = editor.draw(p.net_id, 0, (x, y), (x-3., y))
    assert action.ok and editor.commit(action), action.reason
    checked = validate(case, editor.result)
    assert checked[1].stats["routed"] == 1
    working = new_source(source, checked, settings)
    result, design, want = route_design(working, settings)
    assert result.stats["final_accepted"] and not result.violations
    saved = save_routing(working, tmp_path / "finished.eprj2", (design, result, settings, want))
    assert counts(read_dsn(saved)) == (2, 2)
    assert Path(source).read_bytes() == original

