"""Stable intent across cuts, copper remeasurement and private checkpoint reloads."""
import pytest

from tests.test_easyeda_physical import board_result, pad
from tests.test_manual_session30 import setup_case
from weaveengine import _core
from weaveengine.manual30 import ManualEditor
from weaveengine.manual_session30 import (_partitions, _pending_pairs, ensure_references,
                                          load_manual, preferred_pairs, store_manual, validate)
from weaveengine.plan.context import Connection


def three_pads(tmp_path, monkeypatch, *, alternate=False):
    source, (_, _, settings, want) = setup_case(tmp_path, monkeypatch)
    # Pad 2 is closer to 0, but the intended wire ran from 0 to 1.
    pads = [pad(0, 4, 4, .5, 0), pad(1, 18, 4, .5, 0), pad(2, 5, 8, .5, 0)]
    lines = {7: [(4., 4.), (18., 4.)], 8: [(18., 4.), (5., 8.)]}
    if alternate:
        lines[9] = [(4., 4.), (5., 8.)]
    design, result = board_result(pads, lines, {w: 0 for w in lines})
    result.stats["checkpoint_roots"] = {7: (0, 1), 8: (1, 2)}
    return source, (design, result, settings, want)


@pytest.mark.parametrize("prepare", [True, False])
def test_intent_survives_validation_deletion_and_reload(tmp_path, monkeypatch, prepare):
    source, case = three_pads(tmp_path, monkeypatch)
    editor = ManualEditor(*case)
    if prepare:
        editor.prepare_origins()
    assert editor.commit(editor.delete(7, 0))
    cut = _partitions(editor.result)
    centres = {p.pad_id: p.centre for p in editor.result.board.pads}
    # These centres come from polygon centroids, not integral points.
    from math import dist
    length = dist(centres[0], centres[1])
    assert abs(length - 14.) < 1e-12
    assert _pending_pairs(cut[0], centres)[0][:2] == (0, 2)
    if prepare:
        editor.refresh_signals()
        assert editor.origins.pairs() == [(0, 0, 1)]
        assert editor.origins.can_start("pad", 0, 0)
        assert not editor.origins.can_start("pad", 0, 2)
        assert preferred_pairs(editor.result, 0, cut[0], centres) == [(0, 1, length)]
    checked = validate(case, editor.result, editor.deleted_nets)
    assert "manual_references" not in case[1].stats and 7 in case[1].polylines
    assert "checkpoint_roots" not in checked[1].stats
    store_manual(source, checked)
    reopened = load_manual(source)
    again = ManualEditor(*reopened)
    again.prepare_origins()
    assert again.result.stats["manual_references"][0][0] == (0, 1, length, "original")
    assert preferred_pairs(again.result, 0, cut[0], centres) == [(0, 1, length)]
    saved = validate(reopened, again.result)[1]
    assert [(c.src, c.dst) for c in saved.connections.values()] == [(0, 1)]
    assert not saved.violations and saved.stats["routed"] == 1
    assert editor.undo()
    if prepare:
        editor.refresh_signals()
        assert not editor.origins.pairs()
    assert not validate(case, editor.result)[1].unrouted
    assert editor.redo()
    if prepare:
        editor.refresh_signals()
        assert editor.origins.pairs() == [(0, 0, 1)]
    assert len(validate(case, editor.result, editor.deleted_nets)[1].unrouted) == 1


def test_cut_with_actual_alternative_copper_has_no_false_pending(tmp_path, monkeypatch):
    _, case = three_pads(tmp_path, monkeypatch, alternate=True)
    editor = ManualEditor(*case)
    editor.prepare_origins()
    assert editor.commit(editor.delete(7, 0))
    saved = validate(case, editor.result, editor.deleted_nets)[1]
    assert not saved.unrouted and saved.stats["routed"] == 2


def test_fixation_preserves_groups_and_survives_reopen(tmp_path, monkeypatch):
    source, case = three_pads(tmp_path, monkeypatch)
    case[1].polylines[7].insert(1, (12., 4.))
    editor = ManualEditor(*case)
    editor.prepare_origins()
    assert editor.commit(editor.pin(7, 1))
    assert not editor.origins.stale() and not editor.origins.dirty_signals()
    checked = validate(case, editor.result)
    store_manual(source, checked)
    reopened = ManualEditor(*load_manual(source))
    assert list(reopened.handle_states(7)) == [2, 1, 2]
    assert not reopened.vertex(7, 1, "free").ok
    assert reopened.commit(reopened.pin(7, 1))
    assert reopened.commit(reopened.vertex(7, 1, "free"))
    assert not validate(checked, reopened.result)[1].unrouted


def test_legacy_reconstruction_is_labelled_and_never_relabelled(tmp_path, monkeypatch):
    _, case = three_pads(tmp_path, monkeypatch)
    result = case[1]
    del result.stats["checkpoint_roots"]
    result.stats["manual30"] = True
    result.connections = {77: Connection(77, 0, 0, 1)}
    ensure_references(result, {0: [[0], [1, 2]]})
    refs = result.stats["manual_references"]
    assert {(a, b, tag) for a, b, _, tag in refs[0]} == {
        (0, 1, "legacy_pending"), (1, 2, "reconstructed")}
    ensure_references(result, {0: [[0, 1, 2]]})
    assert result.stats["manual_references"] == refs


def test_wire_fragments_and_cross_net_or_vanished_ids():
    refs = _core.manual_references(
        {0: [[0, 1, 2]], 1: [[3]]}, {p: (float(p), 1.) for p in range(4)},
        [(8, 0), (9, 0)], [(0, 99), (0, 3)], [], False,
        [(0, 0, 8), (0, 8, 9), (0, 9, 2), (0, 2, 1)], [(0, 0, 1)])
    assert refs == {0: [(2, 1, 1., "wire"), (0, 2, 2., "via_chain")]}
    assert _core.manual_pending([[0], [2]], refs[0], []) == [(0, 2, 2.)]
