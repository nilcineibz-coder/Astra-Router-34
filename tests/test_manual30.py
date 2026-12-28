"""Integration of the Rust drag solver, local DRC, undo and the written copper."""
from copy import deepcopy

import pytest
from shapely.geometry import box, LineString

from tests.test_easyeda_physical import board_result, pad
from weaveengine.board import Obstacle, Pad, Rules
from weaveengine.fabrication import assess_result
from weaveengine.layer_policy import LayerConstraint
from weaveengine.manual30 import ManualEditor
from weaveengine.settings import Settings


def editor(design, result):
    return ManualEditor(design, result, Settings(fabrication_profile="original"), (.2, .3))


def lanes(n=6, pitch=.5, rules=None):
    pts = {k: [(2., 4. + k*pitch), (22., 4. + k*pitch)] for k in range(n)}
    pins = [pad(2*k + j, *p, .1, k) for k, path in pts.items() for j, p in enumerate(path)]
    design, result = board_result(pins, pts, {w: w for w in pts}, rules=rules)
    design.board.net_names.update({i: f"N{i}" for i in pts})
    design.net_ids = {name: i for i, name in design.board.net_names.items()}
    result.wire_pads = {k: (2*k, 2*k+1) for k in pts}
    return design, result


def test_one_clamped_push_moves_at_most_five_and_undo_is_atomic():
    d, r = lanes()
    old = deepcopy(r.polylines)
    e = editor(d, r)
    proposal = e.move(0, 0, (10., 9.), limit=99)
    assert proposal.ok and proposal.limited, proposal.reason
    assert set(proposal.paths) == set(range(5)), proposal.paths
    assert not e.dirty and e.result.polylines == old
    assert e.commit(proposal) and e.dirty and not e.commit(proposal)
    assert e.result.polylines[5] == old[5] and r.polylines == old
    for wire, path in e.result.polylines.items():
        assert [path[0], path[-1]] == old[wire]
    assert assess_result(d, e.result, e.settings, (.2, .3))[0].ok
    moved = deepcopy(e.result.polylines)
    assert e.undo() and e.result.polylines == old and not e.dirty and not e.can_undo
    assert e.redo() and e.result.polylines == moved and not e.can_redo


def test_no_push_until_clearance_is_spent_locked_trace_stays_put():
    d, r = lanes(3, .8)
    e = editor(d, r)
    assert set(e.move(0, 0, (10., 4.3)).paths) == {0}
    assert set(e.move(0, 0, (10., 4.5)).paths) == {0, 1}
    assert e.commit(e.lock(1)) and 1 in e.locks and not e.delete(1, 0).ok
    p = e.move(0, 0, (10., 7.))
    assert p.limited and p.ok and set(p.paths) == {0}
    assert max(y for _, y in p.paths[0]) == pytest.approx(4.4, abs=.0001)
    assert e.commit(p) and e.result.polylines[1] == r.polylines[1]
    assert e.undo() and e.undo() and 1 not in e.locks
    assert e.commit(e.move(0, 0, (10., 7.), limit=1)) and not e.can_redo


@pytest.mark.parametrize("block", ["pad", "via", "keepout", "fixed"])
def test_jump_over_obstacle_stops_at_last_legal_point(block):
    d, r = lanes(1)
    if block == "pad":
        r.board.pads.append(Pad.rect(10, 12., 5., .2, .2, 1))
    elif block == "via":
        r.vias.append(Pad.circle(50, 12., 5., .3, 1, is_via=True))
    else:
        r.board.obstacles.append(Obstacle(box(11.9, 4.9, 12.1, 5.1), -1 if block == "keepout" else 1))
    e = editor(d, r)
    p = e.move(0, 0, (11., 8.))
    assert p.ok and p.limited and e.commit(p)
    top = max(y for _, y in p.paths[0])
    assert top == pytest.approx({"via": 4.4, "keepout": 4.8}.get(block, 4.6), abs=.0001)
    assert assess_result(d, e.result, e.settings, (.2, .3))[0].ok


def test_fixed_fanout_and_regional_stubs_cannot_be_overridden():
    d, r = lanes(4)
    r.stats.update(priority_fanout=[{"stub": 1}], regional_wires=[2], fanout_wires=[3])
    e = editor(d, r)
    for w in (1, 2, 3):
        assert not e.lock(w).ok
        assert not e.delete(w, 0).ok
        assert not e.move(w, 0, (8., 6.)).ok
    p = e.move(0, 0, (8., 10.))
    assert p.limited and set(p.paths) == {0}


def test_strict_edge_and_keepout_and_trace_floor():
    d, r = lanes(1)
    r.board.rules.electrical_edge = .5
    r.board.obstacles.append(Obstacle(box(7., 6., 10., 8.)))
    e = editor(d, r)
    assert not e.draw(0, 0, (2., 4.), (2., .5999)).ok
    assert e.draw(0, 0, (2., 4.), (2., .6)).ok
    assert not e.draw(0, 0, (9., 4.), (9., 5.9001)).ok
    assert e.draw(0, 0, (9., 4.), (9., 5.9)).ok
    assert not e.draw(0, 0, (11., 9.), (13., 9.)).ok


def test_selection_commit_then_delete_only_middle_and_restore_width():
    d, r = lanes(1)
    r.polylines[0] = [(2., 4.), (6., 4.), (12., 4.), (22., 4.)]
    r.stats["humanization_widths"] = {0: .35}
    e = editor(d, r)
    src = e.pick(0, (2.01, 4.01), .2)
    assert src.kind == "pad" and src.net == 0 and src.point == pytest.approx((2., 4.), abs=1e-12)
    hit = e.pick(0, (9., 4.15), .2)
    assert (hit.wire, hit.segment, hit.point) == (0, 1, (9., 4.))
    assert e.pick(1, (9., 4.), .2) is None
    assert e.commit(e.delete(hit.wire, hit.segment)) and e.deleted_nets == {0}
    assert list(e.result.polylines.values()) == [r.polylines[0][:2], r.polylines[0][2:]]
    assert e.result.stats["humanization_widths"] == {0: .35, 1: .35}
    assert e.undo() and e.deleted_nets == set() and e.result.wire_pads == r.wire_pads
    assert e.result.stats["humanization_widths"] == r.stats["humanization_widths"] == {0: .35}


def test_via_inserts_path_and_via_atomically_and_uses_active_layer():
    d, r = board_result([pad(0, 3., 5., .4, 0)], {}, {})
    e = editor(d, r)
    src = e.pick(0, (3., 5.), .1)
    p = e.via(src.net, 0, 1, (10., 5.), start=src.point)
    assert p.ok and p.via and e.commit(p)
    assert len(e.result.polylines) == len(e.result.vias) == 1
    assert not r.vias and not r.polylines and len(d.board.pads) == 1
    assert e.pick(1, (10., 5.), .1).kind == "via"
    assert e.commit(e.draw(0, 1, (10., 5.), (14., 9.)))
    assert assess_result(d, e.result, e.settings, (.2, .3))[0].ok
    assert not e.delete_via(p.via.pad_id).ok
    assert e.undo() and e.undo() and not e.result.polylines and not e.result.vias
    assert e.pick(1, (10., 5.), .1) is None
    assert e.redo() and e.redo() and len(e.result.polylines) == 2


@pytest.mark.parametrize("reason", ["hole", "foreign", "policy", "pad", "fixed_hole", "same_drill", "diameter"])
def test_no_partial_change_at_invalid_via(reason):
    d, r = lanes(1)
    if reason == "hole":
        r.board.no_via.append(box(10., 3.9, 11., 4.1))
    if reason == "foreign":
        r.board.pads.append(Pad.circle(8, 10., 4., .2, 1, layers=frozenset({1})))
    if reason == "policy":
        r.board.layer_constraints = {1: LayerConstraint(allowed_nets={1})}
    if reason == "pad":
        r.board.pads.append(pad(4, 10., 4., .2, 0))
    if reason == "fixed_hole":
        r.board.obstacles.append(Obstacle(box(10., 4., 10.2, 4.2), net_id=0, via=True))
    if reason == "same_drill":
        r.board.rules.via_hole_spacing = .35
        r.vias.append(Pad.circle(8, 10.64, 4., .3, 0, is_via=True))
    if reason == "diameter":
        r.board.rules.electrical_via_diameter = .7
    e = editor(d, r)
    p = e.via(0, 0, 1, (10., 4.), start=(2., 4.))
    assert not p.ok and not e.commit(p)
    assert not e.dirty and e.result.polylines == r.polylines and e.result.vias == r.vias


def test_invalid_preview_cannot_be_replayed_after_board_revision():
    d, r = lanes(1)
    e = editor(d, r)
    stale = e.draw(0, 0, (3., 4.), (3., 9.))
    assert stale.ok
    assert e.commit(e.lock(0))
    assert not e.commit(stale)
    assert e.undo() and not e.commit(stale)


def test_move_does_not_pull_wire_off_midpoint_t_branch():
    d, r = lanes(1)
    r.polylines[8] = [(12., 4.), (12., 2.)]
    r.wire_net[8] = r.wire_layer[8] = 0
    e = editor(d, r)
    p = e.move(0, 0, (12., 6.))
    assert not p.ok or (p.limited and LineString(p.paths[0]).distance(LineString(r.polylines[8])) <= .2)


def test_manual_trace_is_disjoint_from_other_layers_and_joins_same_net_pads():
    from weaveengine.execution import verified_connectivity, connection_counts
    d, r = board_result([pad(0, 3., 5., .4, 0), pad(1, 14., 8., .4, 0)],
                        {7: [(8., 2.), (8., 9.)]}, {7: 1})
    r.wire_layer[7] = 1
    e = editor(d, r)
    p = e.draw(0, 0, (3., 5.), (14., 8.))
    assert p.ok and e.commit(p)
    assert connection_counts(verified_connectivity(e.result)) == (1, 1)
    assert e.undo() and connection_counts(verified_connectivity(e.result)) == (0, 1)
    assert e.commit(e.draw(0, 0, (3., 5.), (6., 7.), free=True))
    assert not e.can_redo
    assert e.commit(e.draw(0, 0, (6., 7.), (14., 8.), alternate=True))
    assert connection_counts(verified_connectivity(e.result)) == (1, 1)


@pytest.mark.parametrize("resolution", [10_000, 100_000, 1_000_000])
def test_shove_all_five_uses_written_grid(resolution):
    d, r = lanes(5)
    d.resolution = resolution
    e = editor(d, r)
    p = e.move(0, 0, (11., 4.49))
    assert p.ok and not p.limited and len(p.paths) == 5, p.reason
    assert e.commit(p) and assess_result(d, e.result, e.settings, (.2, .3))[0].ok


def test_draw_respects_net_width_and_class_floor_and_actual_track_clearance():
    d, r = lanes(2, .8)
    r.board.rules.net_drawn[0] = .4
    r.board.rules.protect_class_widths = True
    r.board.rules.electrical_clearance = .25
    e = editor(d, r)
    assert e.width(0) == .4
    assert not e.draw(0, 0, (6., 4.), (6., 4.2501)).ok
    assert e.draw(0, 0, (6., 4.), (6., 4.25)).ok


def test_other_side_fixed_hole_safety_and_manual_via_deletion():
    d, r = lanes(1)
    r.board.rules.via_hole_spacing = .25
    r.board.obstacles.append(Obstacle(box(10.34, 3.7, 10.7, 4.3), 0, via=True))
    e = editor(d, r)
    assert not e.via(0, 0, 1, (10., 4.)).ok
    p = e.via(0, 0, 1, (8., 4.))
    assert p.ok and e.commit(p)
    wire, = r.polylines
    assert not e.delete_via(p.via.pad_id).ok
    assert e.commit(e.delete(wire, 0))
    assert e.commit(e.delete_via(p.via.pad_id)) and not e.result.vias
    assert e.undo() and e.undo() and not e.deleted_nets
    assert e.result.polylines == r.polylines and len(e.result.vias) == 1
    assert not r.vias


def test_reserved_plane_remains_closed_to_foreign_tracks_and_via_target():
    d, r = lanes(1)
    r.board.layer_constraints[1] = LayerConstraint(allowed_nets={1})
    e = editor(d, r)
    assert not e.via(0, 0, 1, (8., 4.)).ok
    assert not e.draw(0, 1, (8., 4.), (10., 4.)).ok and not e.dirty


def test_disallowed_track_width_region_blocks_a_new_segment():
    d, r = lanes(1)
    r.board.width_regions = [(0, box(5., 5., 8., 7.), .3, .4, "limite")]
    e = editor(d, r)
    p = e.draw(0, 0, (6., 4.), (6., 8.))
    assert not p.ok and not e.commit(p)
