"""End-to-end gestures in the editable board view, with real copper checks."""
import os

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest
from PySide6.QtCore import Qt
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication

from tests.test_easyeda_physical import board_result, pad
from tests.test_manual_view30 import click, pos
from weaveengine.manual30 import ManualEditor
from weaveengine.manual_view30 import ManualDialog
from weaveengine.settings import Settings


@pytest.fixture
def panel():
    app = QApplication.instance() or QApplication([])
    terminals = [pad(0, 4, 5, .5, 0), pad(1, 18, 5, .5, 0),
                 pad(2, 4, 11, .5, 1), pad(3, 18, 11, .5, 1)]
    lines = {7: [(4, 5), (8, 5), (14, 5), (18, 5)],
             8: [(4, 11), (5, 11), (6, 12), (16, 12), (17, 11), (18, 11)]}
    design, result = board_result(terminals, lines, {7: 0, 8: 1})
    result.stats["checkpoint_roots"] = {7: (0, 1), 8: (2, 3)}
    editor = ManualEditor(design, result, Settings(fabrication_profile="original"), (.2, .3))
    win = ManualDialog(editor, validate=lambda e: (True, "OK"))
    win.resize(1280, 790)
    win.show()
    app.processEvents()
    win.set_mode("move")
    win.shape.setCurrentIndex(1)
    try:
        yield win
    finally:
        win.hide()
        win.deleteLater()
        app.processEvents()


def drag(panel, start, end):
    v = panel.view.viewport()
    QTest.mousePress(v, Qt.LeftButton, Qt.NoModifier, pos(panel, *start))
    QTest.mouseMove(v, pos(panel, *end))
    QTest.mouseRelease(v, Qt.LeftButton, Qt.NoModifier, pos(panel, *end))


def snapshot(panel):
    return {w: list(p) for w, p in panel.editor.result.polylines.items()}


def test_reverse_window_uses_complete_strokes_and_escape_cancels(panel):
    before = snapshot(panel)
    # All four neighbouring stubs overlap the box. Only the two centre
    # spans are fully enclosed, including the round ends of the copper.
    drag(panel, (16.5, 13), (5.5, 4))
    assert panel.multi == {(7, 1), (8, 2)}
    assert not panel.editor.dirty
    QTest.keyClick(panel.view, Qt.Key_Escape)
    assert not panel.multi
    v = panel.view.viewport()
    QTest.mousePress(v, Qt.LeftButton, Qt.NoModifier, pos(panel, 3, 3))
    QTest.mouseMove(v, pos(panel, 19, 13))
    QTest.keyClick(v, Qt.Key_Escape)
    QTest.mouseRelease(v, Qt.LeftButton, Qt.NoModifier, pos(panel, 19, 13))
    assert not panel.multi and snapshot(panel) == before


def test_two_traces_drag_both_axes_in_one_transaction(panel):
    before = snapshot(panel)
    drag(panel, (5.5, 4), (16.5, 13))
    assert panel.multi == {(7, 1), (8, 2)}
    drag(panel, (11, 5), (11.5, 5.75))
    moved = snapshot(panel)
    for wire, index in [(7, 1), (8, 2)]:
        assert moved[wire][0] == before[wire][0]
        assert moved[wire][-1] == before[wire][-1]
        for k in (index, index + 1):
            x, y = before[wire][k]
            assert moved[wire][k] == pytest.approx((x+.5, y+.75), abs=.06)
    assert not panel.endpoints
    QTest.keyClick(panel.view, Qt.Key_Z, Qt.ControlModifier)
    assert snapshot(panel) == before and not panel.editor.dirty
    panel.redo()
    assert snapshot(panel) == moved


def test_delete_window_restores_both_original_airwires_and_undo(panel):
    before = snapshot(panel)
    drag(panel, (5.5, 4), (16.5, 13))
    assert panel.multi == {(7, 1), (8, 2)}
    QTest.keyClick(panel.view, Qt.Key_Delete)
    assert set(panel.endpoints) == {0, 1, 2, 3}
    assert set(panel.editor.origins.pairs()) == {(0, 0, 1), (1, 2, 3)}
    assert len(snapshot(panel)) == 4
    panel.undo()
    assert snapshot(panel) == before and not panel.endpoints
    panel.redo()
    assert set(panel.endpoints) == {0, 1, 2, 3}


def test_free_vertex_keeps_neighbours_and_obeys_ctrl_pin(panel):
    before = snapshot(panel)
    v = panel.view.viewport()
    click(panel, 11, 5)
    QTest.mouseClick(v, Qt.LeftButton, Qt.ControlModifier, pos(panel, 8, 5))
    assert (8, 5) in panel.editor.result.stats["manual_pins"][7]
    click(panel, 11, 5)
    drag(panel, (8, 5), (9, 6))
    assert snapshot(panel) == before
    click(panel, 11, 5)
    QTest.mouseClick(v, Qt.LeftButton, Qt.ControlModifier, pos(panel, 8, 5))
    assert not panel.editor.result.stats["manual_pins"].get(7)
    click(panel, 11, 5)
    drag(panel, (8, 5), (9, 6.5))
    moved = snapshot(panel)
    assert moved[7][1] == pytest.approx((9, 6.5), abs=.06)
    assert moved[7][0] == before[7][0] and moved[7][2:] == before[7][2:]
    assert moved[8] == before[8] and not panel.endpoints
    panel.undo()
    assert snapshot(panel) == before


def test_double_click_inserts_handle_delete_removes_only_handle(panel):
    before = snapshot(panel)
    v = panel.view.viewport()
    click(panel, 11, 5)
    QTest.mouseDClick(v, Qt.LeftButton, Qt.NoModifier, pos(panel, 11, 5))
    QTest.mouseRelease(v, Qt.LeftButton, Qt.NoModifier, pos(panel, 11, 5))
    split = snapshot(panel)
    assert len(split[7]) == len(before[7])+1
    assert split[7][2] == pytest.approx((11., 5.), abs=.05)
    click(panel, 9, 5)
    click(panel, *split[7][2])
    assert panel.node == 2
    QTest.keyClick(panel.view, Qt.Key_Delete)
    assert snapshot(panel) == before and not panel.endpoints
    panel.undo()
    assert snapshot(panel) == split and not panel.endpoints
    panel.undo()
    assert snapshot(panel) == before and not panel.editor.dirty


def test_emphasis_changes_the_drawing_only(panel):
    before = snapshot(panel)
    click(panel, 11, 5)
    assert panel.selection.net == 0
    panel.emphasis.setChecked(False)
    QApplication.processEvents()
    image = panel.view.viewport().grab().toImage()
    panel.emphasis.setChecked(True)
    QApplication.processEvents()
    highlighted = panel.view.viewport().grab().toImage()
    assert not image.isNull() and highlighted != image
    assert panel.selection.net == 0 and not panel.editor.dirty
    assert snapshot(panel) == before


def test_smart_rebuild_removes_unnecessary_detour_and_undo_restores_it(panel):
    before = snapshot(panel)
    panel.shape.setCurrentIndex(2)
    click(panel, 11, 12)
    assert panel.selection.wire == 8
    panel.rebuild()
    after = snapshot(panel)
    assert after[7] == before[7] and not panel.endpoints
    assert after[8] == [(4, 11), (18, 11)]
    panel.undo()
    assert snapshot(panel) == before and not panel.editor.dirty


def test_ctrl_adjusts_window_and_lock_prevents_partial_deletion(panel):
    original = snapshot(panel)
    click(panel, 11, 5)
    panel.toggle_lock()
    drag(panel, (5.5, 4), (16.5, 13))
    assert panel.multi == {(7, 1), (8, 2)}
    assert not panel.delete_button.isEnabled()
    panel.remove()
    assert snapshot(panel) == original
    QTest.mouseClick(panel.view.viewport(), Qt.LeftButton, Qt.ControlModifier, pos(panel, 11, 5))
    assert panel.multi == {(8, 2)}
    panel.remove()
    assert snapshot(panel)[7] == original[7] and set(panel.endpoints) == {2, 3}
    panel.undo()
    assert snapshot(panel) == original


def test_drag_neither_jumps_over_copper_nor_leaves_half_a_move(panel):
    original = snapshot(panel)
    click(panel, 11, 5)
    drag(panel, (11, 5), (11, 14))
    assert snapshot(panel) == original and not panel.editor.dirty
    assert panel.editor._check.last_blocker is not None
    drag(panel, (5.5, 4), (16.5, 13))
    drag(panel, (11, 5), (11, 14))
    assert snapshot(panel) == original and not panel.editor.dirty


def test_pins_survive_group_cut_and_history(panel):
    editor = panel.editor
    assert editor.commit(editor.pin(7, 1))
    assert editor.handle_states(7)[1] == 1
    assert editor.commit(editor.delete_many([(7, 0), (8, 2)]))
    assert editor.result.stats['manual_pins'][7] == ((8, 5),)
    assert editor.undo() and editor.handle_states(7)[1] == 1
    assert editor.undo() and editor.handle_states(7)[1] == 0
    assert editor.redo() and editor.handle_states(7)[1] == 1


def test_insert_and_drag_intelligent_preserve_contact(panel):
    panel.shape.setCurrentIndex(2)
    panel.insert_handle(pos(panel, 11, 5))
    assert panel.node == 2
    drag(panel, (11, 5), (10.5, 6))
    line = snapshot(panel)[7]
    assert line[0] == (4, 5) and line[-1] == (18, 5)
    assert max(p[1] for p in line) == pytest.approx(6., abs=.06)
    assert not panel.pending_pairs
