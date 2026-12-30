"""Operator workflows on the same editable copy as the assisted review."""
import os

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
import pytest
from PySide6.QtCore import Qt
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QMessageBox

from tests.test_easyeda_physical import board_result, pad
from tests.test_manual_view30 import click, pos
from weaveengine.board import Component
from weaveengine.layer_policy import LayerConstraint
from weaveengine.manual30 import ManualEditor
from weaveengine.manual_view30 import ManualDialog
from weaveengine.settings import Settings


@pytest.fixture
def editor():
    app = QApplication.instance() or QApplication([])
    design, result = board_result(
        [pad(0, 4, 4, .5, 0), pad(1, 8, 4, .5, 0), pad(2, 4, 12, .5, 1),
         pad(3, 18, 12, .5, 1), pad(4, 20, 7, .5, 2), pad(5, 14, 7, .5, 2)],
        {2: [(4., 12.), (18., 12.)]}, {2: 1})
    design.board.net_names.update({0: "DATA0", 2: "RESET"})
    design.board.components = [Component("U71", pads=[0, 2]), Component("R4", pads=[4, 5])]
    d = ManualDialog(ManualEditor(design, result, Settings(fabrication_profile="original"), (.2, .3)))
    d.resize(1280, 720)
    d.show()
    app.processEvents()
    yield d
    d.hide()
    d.deleteLater()
    app.processEvents()


def test_filter_preserves_copper_and_keyboard_commands(editor):
    d, nav = editor, editor.navigator
    assert nav.isHidden() and nav.list.count() == 2
    click(d, 10, 12)
    assert d.selection.wire == 2
    QTest.keyClick(d.view, Qt.Key_F, Qt.ControlModifier)
    assert nav.search.hasFocus() and nav.isVisible()
    QTest.keyClicks(nav.search, "r4 reset p5")
    assert nav.list.count() == 1 and nav.search.text() == "r4 reset p5"
    QTest.keyClick(nav.search, Qt.Key_Backspace)
    QTest.keyClick(nav.search, Qt.Key_Delete)
    assert not d.editor.dirty and 2 in d.editor.result.polylines
    QTest.keyClick(nav.search, Qt.Key_Return)
    assert nav.target == (4, 5)
    assert d.selection is None and not d.editor.dirty
    assert not d.grab().isNull()
    nav.search.setText("u71 #0")
    assert nav.list.count() == 1 and nav.pair is None
    nav.advance(1)
    assert nav.target == (0, 1)
    nav.search.clear()
    nav.advance(-1)
    assert nav.target == (4, 5)
    nav.search.setText("missing")
    assert nav.list.count() == 0 and nav.pair is None and not nav.next.isEnabled()
    nav.search.setFocus()
    QTest.keyClick(nav.search, Qt.Key_Escape)
    assert d.isVisible() and d.view.hasFocus()


def test_jumps_and_rebuilds_navigation_after_delete_draw_and_undo(editor):
    d, nav = editor, editor.navigator
    d.request_focus36({"wire": 2, "segment": 0})
    assert d.selection.wire == 2 and d.multi == {(2, 0)} and d.mode == "move"
    d.remove()
    assert nav.list.count() == 3
    d.request_focus36({"pads": (3, 2)})
    assert nav.target == (2, 3) and d.mode == "draw" and d.start is None
    for point in [(4, 12), (18, 12)]:
        assert d.view.viewport().rect().contains(pos(d, *point))
    old = d.view.transform().m11()
    nav.zoom[0].click()
    assert d.view.transform().m11() > old
    nav.zoom[1].click()
    click(d, 4, 12)
    assert d.start and not nav.next.isEnabled()
    nav.advance(1)
    assert nav.target == (2, 3)
    d.cursor_mm = (0., 0.)
    nav.show_target(1)
    assert d.cursor_mm == tuple(nav.pair[2].centre) and not d.snap and d.preview is None
    nav.show_target()
    assert d.cursor_mm == d.start
    click(d, 18, 12)
    assert nav.pair is None and nav.list.count() == 2
    d.undo()
    assert nav.list.count() == 3
    d.undo()
    assert nav.list.count() == 2
    d.request_focus36({"pads": (3, 2)})
    assert "missing from" in d.status.text() and nav.pair is None
    d.request_focus36({"wire": 2, "segment": 88})
    assert "missing from" in d.status.text() and not d.selection


def test_zoom_cannot_bypass_restricted_layer(editor):
    d = editor
    d.board.layer_constraints[0] = LayerConstraint(allowed_nets=frozenset({1}))
    d.request_focus36({"pads": (0, 1)})
    assert "allowed" in d.status.text()
    click(d, 4, 4)
    assert not d.start and not d.editor.dirty


def test_via_proposal_is_optional_checked_and_reversible(editor, monkeypatch):
    d = editor
    click(d, 4, 4)
    d.hover(pos(d, 4, 4))
    assert d.start == (4, 4)
    d.board.layer_constraints[1] = LayerConstraint(allowed_nets=frozenset({1}))
    d.suggest_via(1)
    assert "None of the tested via positions" in d.status.text() and not d.editor.dirty
    del d.board.layer_constraints[1]
    proposals = []
    answers = [QMessageBox.No, QMessageBox.Yes]

    def question(*_args):
        assert d.preview.ok and not d.editor.dirty
        proposals.append(d.preview.via.centre)
        return answers.pop(0)

    monkeypatch.setattr(QMessageBox, "question", question)
    d.suggest_via(1)
    assert not d.editor.dirty and not d.editor.result.vias and d.start == (4, 4)
    d.suggest_via(1)
    assert len(proposals) == 2 and proposals[0] == proposals[1] != (4, 4)
    assert d.editor.result.vias[0].centre == d.start == proposals[1] and d.layer_index == 1
    d.back()
    assert d.layer_index == 0 and not d.editor.dirty and not d.editor.result.vias


def test_stale_planes_do_not_expose_clickable_old_pads(editor):
    d = editor
    d.board.plane_nets.add(0)
    d.board.estimated_planes = True
    d.editor.prepare_origins({0: [{0}, {1}], 2: [{4}, {5}]})
    d._sync_guides()
    d.request_focus36({"pads": (0, 1)})
    assert d.navigator.target == (0, 1)
    d.editor.origins.invalidate([], [2])
    d._sync_guides()
    assert d.navigator.target is None and d.navigator.stale.isVisible()
    assert 0 not in d.endpoints and not d.editor.origins.can_start("pad", 0, 0)


def test_focus_from_review_before_first_show(editor):
    dialog = ManualDialog(editor.editor)
    try:
        dialog.request_focus36({"pads": (1, 0)})
        dialog.resize(1280, 720)
        dialog.show()
        QApplication.processEvents()
        assert dialog.navigator.target == (0, 1)
        assert dialog.navigator.isVisible() and dialog.guides.isChecked()
        QTest.keyClick(dialog.view, Qt.Key_F3)
        assert dialog.navigator.target == (4, 5)
        QTest.keyClick(dialog.view, Qt.Key_F3, Qt.ShiftModifier)
        assert dialog.navigator.target == (0, 1)
        dialog.nav_button.click()
        assert dialog.navigator.pair is None
        QTest.keyClick(dialog.view, Qt.Key_F3)
        assert dialog.navigator.isVisible() and dialog.navigator.target == (4, 5)
        assert not dialog.editor.dirty
    finally:
        dialog.hide()
        dialog.deleteLater()


def test_zoom_same_trace_does_not_unlock_protected_geometry(editor):
    editor.editor._fixed.add(2)
    editor.request_focus36({"wire": 2})
    assert editor.selection.wire == 2 and not editor.rebuild_button.isEnabled()
    assert not editor.lock_button.isEnabled() and not editor.delete_button.isEnabled()
    QTest.keyClick(editor.view, Qt.Key_Delete)
    assert 2 in editor.editor.result.polylines and not editor.editor.dirty
