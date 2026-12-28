"""Mouse and keyboard regression coverage for the manual editor."""
import os

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
import pytest
from PySide6.QtCore import QPointF, Qt, QTimer
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QDialog, QMessageBox, QMenu
from tests.test_easyeda_physical import board_result, pad

from weaveengine.layer_policy import LayerConstraint
from weaveengine.manual30 import ManualEditor
from weaveengine.manual_view30 import ManualDialog
from weaveengine.settings import Settings


@pytest.fixture
def dialog():
    app = QApplication.instance() or QApplication([])
    pads = [pad(0, 4, 4, .5, 0), pad(1, 18, 4, .5, 0),
            pad(2, 4, 12, .5, 1), pad(3, 18, 12, .5, 1)]
    d, r = board_result(pads, {2: [(4, 12), (18, 12)]}, {2: 1})
    editor = ManualEditor(d, r, Settings(fabrication_profile="original"), (.2, .3))
    win = ManualDialog(editor, validate=lambda e: (True, "OK"))
    win.resize(1280, 720)
    win.show()
    app.processEvents()
    yield win
    win.hide()
    win.deleteLater()
    app.processEvents()


def pos(dialog, x, y):
    return dialog.view.mapFromScene(QPointF(x, -y))


def click(dialog, x, y):
    QTest.mouseClick(dialog.view.viewport(), Qt.LeftButton, Qt.NoModifier, pos(dialog, x, y))


def test_default_click_selects_automatic_copper_delete_reopens_only_this_pair(dialog):
    e = dialog.editor
    assert dialog.mode == "draw" and dialog.guides.isChecked()
    assert set(dialog.endpoints) == {0, 1}
    click(dialog, 4, 12)
    assert dialog.start is None and not e.dirty
    click(dialog, 10, 12)
    assert dialog.start is None and dialog.selection.wire == 2
    assert dialog.delete_button.isEnabled()
    QTest.keyClick(dialog.view, Qt.Key_Delete)
    assert 2 not in e.result.polylines and set(dialog.endpoints) == {0, 1, 2, 3}
    click(dialog, 18, 12)
    assert dialog.start == dialog.terminals[3].centre and dialog.net == 1
    dialog.stop()
    dialog.undo()
    assert set(dialog.endpoints) == {0, 1}
    click(dialog, 18, 12)
    assert dialog.start is None
    dialog.redo()
    click(dialog, 4, 12)
    assert dialog.start == dialog.terminals[2].centre
    click(dialog, 18, 12)
    assert dialog.start is None and set(dialog.endpoints) == {0, 1}
    click(dialog, 4, 12)
    assert dialog.start is None


def test_default_drag_shifts_checked_trace_and_clears_selection_on_start(dialog):
    v, e = dialog.view.viewport(), dialog.editor
    original = list(e.result.polylines[2])
    QTest.mousePress(v, Qt.LeftButton, Qt.NoModifier, pos(dialog, 10, 12))
    assert dialog.drag and dialog.start is None
    QTest.mouseRelease(v, Qt.LeftButton, Qt.NoModifier, pos(dialog, 10, 13))
    assert max(y for _, y in e.result.polylines[2]) == pytest.approx(13, abs=.05)
    assert set(dialog.endpoints) == {0, 1}
    dialog.undo()
    assert e.result.polylines[2] == original
    click(dialog, 11, 12)
    click(dialog, 18, 4)
    assert dialog.net == 0 and dialog.selection is None
    QTest.keyClick(v, Qt.Key_Delete)
    QTest.keyClick(v, Qt.Key_L)
    assert e.result.polylines[2] == original and 2 not in e.locks


def test_no_branch_from_trace_or_via_but_can_finish_on_same_copper(dialog):
    click(dialog, 4, 4)
    click(dialog, 9, 4)
    dialog.hover(pos(dialog, 11, 4))
    dialog.change_layer(1)
    dialog.stop()
    dialog.set_layer(0)
    click(dialog, 11, 4)
    assert dialog.start is None and dialog.selection.kind == "via"
    click(dialog, 7, 4)
    assert dialog.start is None and dialog.selection.kind == "trace"
    click(dialog, 18, 4)
    assert dialog.start == dialog.terminals[1].centre
    click(dialog, 11, 4)
    assert dialog.start is None and not dialog.pending_pairs
    click(dialog, 18, 4)
    assert dialog.start is None
    dialog.undo()
    assert set(dialog.endpoints) == {0, 1}


def test_only_the_end_of_an_open_pair_can_start_even_on_the_same_net(dialog):
    e = dialog.editor
    # Use a fresh native design so the third terminal is in the spatial index.
    d, r = board_result([pad(0, 4, 12, .5, 1), pad(1, 18, 12, .5, 1),
                         pad(8, 21, 12, .5, 1)], {2: [(4, 12), (18, 12)]}, {2: 1})
    w = ManualDialog(ManualEditor(d, r, e.settings, (.2, .3)))
    w.show()
    QApplication.processEvents()
    try:
        assert set(w.endpoints) == {1, 8}
        click(w, 4, 12)
        assert w.start is None
        click(w, 10, 12)
        assert w.start is None and w.selection.wire == 2
        click(w, 18, 12)
        assert w.start == w.terminals[1].centre
        click(w, 21, 12)
        assert not w.pending_pairs
    finally:
        w.hide()
        w.deleteLater()


def test_other_layer_requires_visibility_and_never_starts_a_trace(dialog):
    dialog.set_layer(1)
    dialog.others.setChecked(False)
    click(dialog, 10, 12)
    assert dialog.start is dialog.selection is None and dialog.layer_index == 1
    dialog.others.setChecked(True)
    click(dialog, 10, 12)
    assert dialog.layer_index == 0 and dialog.selection.wire == 2 and dialog.start is None
    dialog.set_mode("move")
    click(dialog, 4, 12)
    assert dialog.selection.wire == 2 and dialog.start is None


def test_locked_auto_trace_remains_protected_in_default_mode(dialog):
    click(dialog, 10, 12)
    dialog.toggle_lock()
    click(dialog, 10, 12)
    assert not dialog.delete_button.isEnabled() and dialog.start is None
    QTest.keyClick(dialog.view, Qt.Key_Delete)
    assert 2 in dialog.editor.result.polylines and 2 in dialog.editor.locks
    dialog.toggle_lock()
    dialog.delete_button.click()
    assert 2 not in dialog.editor.result.polylines
    assert set(dialog.endpoints) == {0, 1, 2, 3}


def test_hidden_guides_and_layer_rules_do_not_change_start_permissions(dialog):
    dialog.guides.setChecked(False)
    click(dialog, 10, 12)
    assert dialog.start is None and dialog.selection.wire == 2
    dialog.board.layer_constraints[0] = LayerConstraint(allowed_nets=frozenset({1}))
    click(dialog, 4, 4)
    assert dialog.start is None and not dialog.selection
    assert not dialog.delete_button.isEnabled() and "camada" in dialog.status.toolTip()
    del dialog.board.layer_constraints[0]
    click(dialog, 4, 4)
    assert dialog.start == dialog.terminals[0].centre


def test_protected_fanout_is_selectable_but_not_editable(dialog):
    e = dialog.editor
    e._fixed.add(2)
    click(dialog, 10, 12)
    assert dialog.selection.wire == 2 and not dialog.drag and not dialog.start
    assert not dialog.delete_button.isEnabled() and not dialog.lock_button.isEnabled()
    QTest.keyClick(dialog.view, Qt.Key_Delete)
    QTest.keyClick(dialog.view, Qt.Key_L)
    assert not e.dirty and 2 in e.result.polylines and 2 in e.fixed_wires


def test_closed_trace_can_be_a_destination_but_not_an_origin(dialog):
    e = dialog.editor
    click(dialog, 4, 4)
    click(dialog, 11, 4)
    dialog.stop()
    click(dialog, 9, 4)
    assert dialog.start is None and dialog.selection.kind == "trace"
    click(dialog, 18, 4)
    click(dialog, 14, 7)
    click(dialog, 10, 4)
    assert dialog.start is None and not dialog.endpoints
    assert e.dirty
    click(dialog, 4, 4)
    assert dialog.start is None


def test_validated_guides_change_only_after_audit(dialog):
    from weaveengine.manual_session30 import validate
    e = dialog.editor
    case = e.design, e.result, e.settings, (.2, .3)
    approved = validate(case, e.result)
    dialog.set_guides(approved[1])
    dialog.guides.setChecked(True)
    assert len(dialog.open_pairs) == 1 and dialog.guides.isEnabled()
    assert not dialog.grab().isNull()
    click(dialog, 4, 4)
    click(dialog, 18, 4)
    assert e.dirty and len(dialog.open_pairs) == 1
    dialog.set_guides(validate(approved, e.result)[1])
    assert not dialog.open_pairs and not dialog.guides.isEnabled()


def test_click_esc_select_lock_delete_undo(dialog):
    e = dialog.editor
    click(dialog, 4, 4)
    assert dialog.start == pytest.approx((4, 4))
    dialog.hover(pos(dialog, 12, 12))
    assert not dialog.preview.ok and not e.dirty
    click(dialog, 10, 4)
    assert e.dirty and len(e.result.polylines) == 2
    QTest.keyClick(dialog.view, Qt.Key_Escape)
    assert dialog.start is None and dialog.isVisible()
    wire, = set(e.result.polylines) - {2}
    assert len(e.result.polylines[wire]) == 2  # no sub-pixel dogleg
    QTest.keyClick(dialog.view, Qt.Key_M)
    click(dialog, 7, 4)
    assert dialog.selection.wire == wire
    QTest.keyClick(dialog.view, Qt.Key_L)
    QTest.keyClick(dialog.view, Qt.Key_Delete)
    assert wire in e.locks and wire in e.result.polylines
    QTest.keyClick(dialog.view, Qt.Key_L)
    QTest.keyClick(dialog.view, Qt.Key_Delete)
    assert wire not in e.result.polylines
    QTest.keyClick(dialog.view, Qt.Key_Z, Qt.ControlModifier)
    assert wire in e.result.polylines
    QTest.keyClick(dialog.view, Qt.Key_Y, Qt.ControlModifier)
    assert wire not in e.result.polylines


def test_switch_layer_checks_policy_and_backspace_undoes_trace_and_via(dialog):
    e = dialog.editor
    click(dialog, 4, 4)
    dialog.hover(pos(dialog, 11, 4))
    e.board.layer_constraints[1] = LayerConstraint(allowed_nets=frozenset({1}))
    assert not list(dialog._layer_options())[1][2]
    dialog.change_layer(1)
    assert dialog.layer_index == 0 and not e.dirty
    del e.board.layer_constraints[1]
    dialog.change_layer(1)
    assert len(e.result.vias) == 1 and len(e.result.polylines) == 2
    assert dialog.layer_index == 1
    QTest.keyClick(dialog.view, Qt.Key_Backspace)
    assert not e.result.vias and len(e.result.polylines) == 1
    assert dialog.layer_index == 0 and dialog.start == pytest.approx((4, 4))


def test_right_click_selects_target_at_mouse_not_at_old_anchor(dialog):
    def choose_bottom():
        menu = QApplication.activePopupWidget()
        if isinstance(menu, QMenu):
            action = next((a for a in menu.actions() if a.isEnabled() and a.data() == 1), None)
            if action:
                QTest.mouseClick(menu, Qt.LeftButton, Qt.NoModifier, menu.actionGeometry(action).center())
            else:
                menu.close()

    click(dialog, 4, 4)
    QTimer.singleShot(40, dialog, choose_bottom)
    QTimer.singleShot(2000, dialog, lambda: [m.close() for m in dialog.findChildren(QMenu)])
    QTest.mouseClick(dialog.view.viewport(), Qt.RightButton, Qt.NoModifier, pos(dialog, 12, 4))
    assert dialog.layer_index == 1
    assert dialog.start == pytest.approx((12., 4.), abs=.04)
    assert dialog.editor.result.vias[0].centre == dialog.start
    dialog.undo()
    assert not dialog.editor.dirty and not dialog.editor.result.vias


def test_drag_then_undo_and_abort_drag(dialog):
    dialog.set_mode("move")
    v, e = dialog.view.viewport(), dialog.editor
    old = list(e.result.polylines[2])
    for cancel in (True, False):
        QTest.mousePress(v, Qt.LeftButton, Qt.NoModifier, pos(dialog, 10, 12))
        assert dialog.drag
        dialog.hover(pos(dialog, 10, 13))
        assert dialog.preview.ok and e.result.polylines[2] == old
        if cancel:
            QTest.keyClick(v, Qt.Key_Escape)
        QTest.mouseRelease(v, Qt.LeftButton, Qt.NoModifier, pos(dialog, 10, 13))
        assert (e.result.polylines[2] == old) == cancel
    dialog.undo()
    assert e.result.polylines[2] == old
    assert not e.dirty


@pytest.fixture
def drag_calls(dialog, monkeypatch):
    calls = []
    original = dialog.editor.move

    def count(wire, segment, target, limit):
        calls.append((target, limit))
        return original(wire, segment, target, limit)

    monkeypatch.setattr(dialog.editor, "move", count)
    dialog.set_mode("move")
    dialog.press(pos(dialog, 10, 12))
    return calls


def test_drag_coalesces_and_reuses_exact_release(dialog, drag_calls):
    for i in range(100):
        dialog.queue_hover(pos(dialog, 10, 12.2 + i*.01))
    last = pos(dialog, 10, 13.5)
    dialog.queue_hover(last)
    assert not drag_calls and dialog._hover_timer.isActive()
    assert dialog.cursor_mm == dialog._mm_point(last)
    QTest.qWait(145)
    assert len(drag_calls) == 1 and dialog.preview.ok
    dialog.release(last)
    assert len(drag_calls) == 1 and dialog.editor.dirty


def test_drag_release_before_timer_does_not_commit_a_stale_preview(dialog, drag_calls):
    dialog.hover(pos(dialog, 10, 13))
    dialog.queue_hover(pos(dialog, 10, 14))
    assert not dialog.preview and dialog._hover_timer.isActive()
    dialog.release(pos(dialog, 10, 15))
    assert len(drag_calls) == 2 and not dialog._hover_timer.isActive()
    assert max(y for _, y in dialog.editor.result.polylines[2]) == pytest.approx(15., abs=.05)


def test_drag_cancel_drops_deferred_preview(dialog, drag_calls):
    dialog.queue_hover(pos(dialog, 10, 13))
    QTest.keyClick(dialog.view, Qt.Key_Escape)
    assert not dialog._hover_timer.isActive()
    dialog.release(pos(dialog, 10, 13))
    assert not drag_calls and not dialog.editor.dirty


def test_check_button_runs_drc_without_applying(dialog, monkeypatch):
    click(dialog, 4, 4)
    click(dialog, 18, 4)
    messages = []
    monkeypatch.setattr(QMessageBox, "information",
                        lambda parent, title, text: messages.append(text))
    dialog.check_button.click()
    assert messages == ["OK"]
    assert dialog.isVisible() and dialog.editor.dirty
    assert "EasyEDA" in dialog.check_button.toolTip()
    assert "EasyEDA" in dialog.apply_button.toolTip()


def test_apply_requires_approval_from_global_validation(dialog, monkeypatch):
    click(dialog, 4, 4)
    click(dialog, 18, 4)
    assert dialog.start is None and dialog.editor.dirty
    assert dialog.apply_button.isEnabled()
    monkeypatch.setattr(QMessageBox, "warning", lambda *args: None)
    dialog.validate = lambda editor: (False, "Folga")
    dialog.apply_button.click()
    assert dialog.isVisible() and dialog.status.toolTip() == "Folga"
    dialog.validate = lambda editor: (True, "OK")
    dialog.apply_button.click()
    assert dialog.result() == QDialog.Accepted

