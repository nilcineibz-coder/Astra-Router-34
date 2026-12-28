import copy

import numpy as np
import pytest
from shapely.geometry import LineString

from weaveengine.board import Board, Pad, Rules, Obstacle
from weaveengine.layer_policy import LayerConstraint, apply_policies, validate_policies, policy_violations, policy_fingerprint
from weaveengine.plan.context import Context, Layer, Options, decompose
from weaveengine.router import route_board
from weaveengine.topo import planar_map, kernel
from weaveengine.topo.costs import CostParams
from weaveengine.topo.search import route
from weaveengine.topo.state import TopoState


def two_nets():
    board = Board.rectangle(20, 20, Rules(.2, .2), layers=["F.Cu", "B.Cu"])
    board.net_names = {0: "GND", 1: "SIGNAL"}
    board.pads = [Pad.circle(0, 3, 5, .5, 0), Pad.circle(1, 17, 5, .5, 0),
                  Pad.circle(2, 3, 15, .5, 1), Pad.circle(3, 17, 15, .5, 1)]
    return board


def options(**changes):
    return Options(portfolio=1, smooth=False, teardrops=False, **changes)


@pytest.mark.parametrize("row", [
    {"layer": "F.Cu", "mode": "exclusive", "nets": []},
    {"layer": "F.Cu", "mode": "blocked", "nets": ["GND"]},
    {"layer": "F.Cu", "mode": "preferred", "nets": ["GND", "GND"]},
    {"layer": "F.Cu", "mode": "typo", "nets": []},
    {"layer": "F.Cu", "mode": "free", "typo": 1},
    {"layer": "F.Cu", "mode": "preferred", "nets": ["GND"], "preference_factor": 0},
    {"layer": "F.Cu", "mode": "preferred", "nets": ["GND"], "preference_factor": True},
    {"layer": "F.Cu", "mode": "preferred", "nets": ["GND"], "preference_factor": float("nan")},
])
def test_malformed_policies_fail_closed(row):
    with pytest.raises(ValueError):
        validate_policies([row])


def test_name_resolution_is_transactional_and_keeps_exact_cad_names():
    board = two_nets()
    rows = [{"layer": "F.Cu", "mode": "exclusive", "nets": ["GND"]},
            {"layer": "B.Cu", "mode": "preferred", "nets": ["SIGNAL"], "preference_factor": .25}]
    apply_policies(board, rows)
    assert board.can_route(0, 0) and not board.can_route(1, 0)
    assert board.layer_factor(1, 1) == .25 and board.layer_factor(0, 1) == 1
    previous = dict(board.layer_constraints)
    for bad in ([{"layer": "missing", "mode": "blocked"}],
                [{"layer": "B.Cu", "mode": "exclusive", "nets": ["gnd"]}], rows + [rows[0]]):
        with pytest.raises(ValueError):
            apply_policies(board, bad)
        assert board.layer_constraints == previous
    canonical = validate_policies(rows)
    canonical[0]["nets"].append("changed")
    assert rows[0]["nets"] == ["GND"]


def test_exclusive_ground_layer_and_forbidden_signal_survive_whole_pipeline():
    board = two_nets()
    board.layer_constraints = {0: LayerConstraint(allowed_nets={0}), 1: LayerConstraint(forbidden_nets={0})}
    result = route_board(board, options=options(), workers=1)
    assert result.complete and not policy_violations(result)
    assert {result.wire_layer[w] for w in result.polylines if result.wire_net[w] == 0} == {0}
    assert {result.wire_layer[w] for w in result.polylines if result.wire_net[w] == 1} == {1}


def test_preference_applies_per_net_without_mutating_shared_layer_cost():
    board = two_nets()
    board.layer_constraints = {1: LayerConstraint(preferred_nets={0}, preference_factor=.1)}
    result = route_board(board, options=options(), workers=1)
    assert result.complete and not policy_violations(result)
    assert {result.wire_layer[w] for w in result.polylines if result.wire_net[w] == 0} == {1}
    assert {result.wire_layer[w] for w in result.polylines if result.wire_net[w] == 1} == {0}
    assert all(layer.pmap.length_cost == 1 for layer in result.layers)


@pytest.mark.parametrize("compiled", [False, True])
def test_scaled_search_keeps_bounds_valid_and_tables_unchanged(monkeypatch, compiled):
    if compiled and not kernel.AVAILABLE:
        pytest.skip("Compiled kernel unavailable")
    monkeypatch.setattr(kernel, "AVAILABLE", compiled)
    board = two_nets()
    pmap = planar_map.build(board, 0)
    pmap.price_lengths(2.0)
    state = TopoState(pmap)
    params = CostParams(h_weight=1)
    normal = route(pmap, state, 0, 1, params, congestion=False, net=0)
    original = pmap._kernel_tables.length.copy()
    preferred = route(pmap, state, 0, 1, params, congestion=False, net=0,
                      length_factor=.1, bound=normal.cost * .5)
    again = route(pmap, state, 0, 1, params, congestion=False, net=0)
    assert preferred is not None and preferred.cost == pytest.approx(normal.cost * .1)
    assert again.cost == pytest.approx(normal.cost) and pmap.length_cost == 2
    np.testing.assert_array_equal(original, pmap._kernel_tables.length)


@pytest.mark.parametrize("compiled", [False, True])
def test_preferences_preserve_prior_hop_cost_and_do_not_discount_history(monkeypatch, compiled):
    from weaveengine.plan.path import locate
    if compiled and not kernel.AVAILABLE:
        pytest.skip("Compiled kernel unavailable")
    monkeypatch.setattr(kernel, "AVAILABLE", compiled)
    pmap = planar_map.build(two_nets(), 0)
    state = TopoState(pmap)
    params = CostParams(h_weight=1)
    point = np.array([[9.7, 6.1]])
    triangle = locate(pmap, point)
    assert triangle[0] >= 0
    seeds = (triangle.astype(np.int64), np.array([7.0]), point[:, 0], point[:, 1])
    normal = route(pmap, state, None, 1, params, seeds=seeds, congestion=False, net=0)
    preferred = route(pmap, state, None, 1, params, seeds=seeds, congestion=False, net=0, length_factor=.1)
    assert normal is not None and preferred is not None
    assert preferred.cost == pytest.approx(7.0 + .1 * (normal.cost - 7.0))
    state.hist[:] = 3.0
    normal = route(pmap, state, 0, 1, params, net=0)
    preferred = route(pmap, state, 0, 1, params, net=0, length_factor=.1)
    assert preferred.cost > .1 * normal.cost
    assert np.all(state.hist == 3.0) and params.pres_fac == .5 and params.cross_penalty == 10


def test_preferred_excluded_plane_fails_clearly_without_mutating_policy():
    board = two_nets()
    board.unrouted = ["In1.Cu"]
    with pytest.raises(ValueError, match="camada não habilitada para trilhas"):
        apply_policies(board, [{"layer": "In1.Cu", "mode": "preferred", "nets": ["GND"]}])
    assert board.layer_constraints == {}
    apply_policies(board, [{"layer": "In1.Cu", "mode": "exclusive", "nets": ["GND"]}])
    assert board.layer_constraints[2].permits(0) and not board.layer_constraints[2].permits(1)


def test_through_via_can_cross_exclusive_middle_layer_without_trace_on_it():
    board = Board.rectangle(20, 20, Rules(.2, .2), layers=["F.Cu", "In1.Cu", "B.Cu"])
    board.pads = [Pad.circle(0, 3, 10, .5, 1, layers=frozenset({0})),
                  Pad.circle(1, 17, 10, .5, 1, layers=frozenset({2}))]
    board.layer_constraints = {1: LayerConstraint(allowed_nets={0})}
    result = route_board(board, options=options(global_selection=False), workers=1)
    assert result.complete and result.vias and not policy_violations(result)
    assert set(result.wire_layer.values()) <= {0, 2}
    assert all(via.on(1) for via in result.vias)


def test_forbidden_source_layer_cannot_escape_using_fallback_or_via_search():
    board = two_nets()
    for pad in board.pads:
        pad.layers = frozenset({0})
    board.layer_constraints = {0: LayerConstraint(allowed_nets={0})}
    result = route_board(board, options=options(), workers=1)
    assert not result.complete and not policy_violations(result)
    assert all(net == 0 for net in result.wire_net.values())
    assert not result.vias


def test_stale_candidate_cannot_bypass_commit_or_replay_guard():
    from weaveengine.plan.candidates import plain_route, replay
    from weaveengine.plan.path import Path, find
    board = two_nets()
    layers = [Layer(i, name, planar_map.build(board, i)) for i, name in enumerate(board.layers)]
    pairs, _ = decompose(board, layers)
    ctx = Context(board, layers, pairs, options=options(), workers=1)
    conn = ctx.conns[1]
    found = Path.on_one_layer(plain_route(ctx, conn))
    board.layer_constraints = {i: LayerConstraint(allowed_nets=frozenset()) for i in range(2)}
    assert not ctx.commit(conn, found)
    assert replay(ctx, conn, found) is None and find(ctx, conn) is None
    assert all(not layer.state.wire_path for layer in layers)


def test_fanout_cannot_add_trace_on_a_blocked_source_layer():
    from weaveengine.plan.fanout import fanout
    board = two_nets()
    board.pads = board.pads[:2]
    for pad in board.pads:
        pad.layers = frozenset({0})
    board.plane_nets = {0}
    board.pours = [(0, 1, board.outline)]
    board.layer_constraints = {0: LayerConstraint(allowed_nets=frozenset())}
    vias, traces, left = fanout(board, {}, {}, {})
    assert not vias and not traces and len(left) == 2


def test_fixed_copper_conflict_rejects_configuration_but_pads_and_vias_are_exempt():
    from weaveengine.router import Result
    board = two_nets()
    fixed = Obstacle(LineString([(3, 15), (17, 15)]).buffer(.1), 1, frozenset({0}))
    board.obstacles = [fixed]
    with pytest.raises(ValueError, match="trilha fixa"):
        apply_policies(board, [{"layer": "F.Cu", "mode": "exclusive", "nets": ["GND"]}])
    assert board.layer_constraints == {}
    board.layer_constraints = {0: LayerConstraint(allowed_nets={0})}
    result = Result(board, [], {}, {}, {}, {}, [], [])
    assert policy_violations(result)[0]["reason"] == "existing_fixed_copper"
    fixed.via = True
    assert not policy_violations(result)
    fixed.via, fixed.copper = False, True
    assert not policy_violations(result)


def test_resume_rejects_changed_layer_preference():
    board = two_nets()
    board.layer_constraints = {1: LayerConstraint(preferred_nets={0}, preference_factor=.5)}
    result = route_board(board, options=options(), workers=1)
    previous = policy_fingerprint(board)
    board.layer_constraints = {1: LayerConstraint(preferred_nets={0}, preference_factor=.25)}
    assert policy_fingerprint(board) != previous
    with pytest.raises(ValueError, match="changed"):
        route_board(board, options=options(), workers=1, resume=result.kept)

def test_plane_policy_blocks_traces_but_allows_a_foreign_via_through():
    from shapely.geometry import box
    from weaveengine.board import Board, Pad
    from weaveengine.layer_policy import apply_policies
    from weaveengine.plan.context import Context, Layer
    from weaveengine.plan.fanout import fanout
    from weaveengine.topo.planar_map import build

    board = Board.rectangle(20, 20, layers=["Top", "Inner1", "Bottom"])
    board.net_names = {0: "GND", 1: "POWER"}
    board.pads = [Pad.circle(0, 8, 8, 0.4, 1, layers=frozenset({0}))]
    board.plane_nets = {1}
    plane = box(1, 1, 19, 19)
    board.pours = [(0, 1, plane), (1, 2, plane)]
    apply_policies(board, [dict(layer="Inner1", mode="exclusive", nets=["GND"])])
    assert board.can_route(0, 1) and not board.can_route(1, 1)
    ctx = Context(board, [Layer(i, name, build(board, i)) for i, name in enumerate(board.layers)], [])
    assert ctx.legal.exactly(8, 9) and plane.contains(board.pads[0].shape)
    vias, traces, left = fanout(board, {}, {}, {})
    assert not left and len(vias) == 1
    assert vias[0].net_id == 1 and vias[0].on(1) and plane.covers(vias[0].shape)
    assert [(net, layer) for net, layer, _ in traces] == [(1, 0)]
