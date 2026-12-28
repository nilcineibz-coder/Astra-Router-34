from types import SimpleNamespace

import numpy as np
import pytest

from weaveengine.board import Board, Pad, Rules
from weaveengine.execution import connection_counts, verified_connectivity
from weaveengine.fabrication import assess_result
from weaveengine.io.dsn import Design
from weaveengine.plan import path, regional
from weaveengine.plan.context import Connection, Context, Options
from weaveengine.router import Result, _draft, _layers
from weaveengine.settings import Settings
from weaveengine.topo.costs import CostParams
from weaveengine.topo.search import Route


def gate(point, occupants):
    return SimpleNamespace(pmap=SimpleNamespace(num_edges=1, edge_mid_list=[point], sites={}),
                           state=SimpleNamespace(gate_order=[occupants]))


def test_repair_only_the_gate_leg_keeps_other_layer_and_joint_via():
    board = Board.rectangle(21, 12, Rules(.2, .2), layers=["outer", "inner"])
    board.native_easyeda = board.allow_empty_layers = True
    board.net_names = {0: "open", 1: "occupant"}
    coords = [(3., 5.), (17., 5.), (9., 8.), (18., 9.)]
    board.pads = [Pad.circle(i, *point, .24, i//2, layers=frozenset({int(i == 3)}))
                  for i, point in enumerate(coords)]
    via = Pad.circle(4, 12., 8., .3, 1, is_via=True)
    board.pads.append(via)
    conns = {1: Connection(1, 0, 0, 1), 2: Connection(2, 1, 2, 3, pieces=(7, 8), sites=(4,)),
             7: Connection(7, 1, 2, 4, parent=2, layer=0), 8: Connection(8, 1, 4, 3, parent=2, layer=1)}
    original = {7: (coords[2], (9., 5.), (12., 5.), via.centre), 8: (via.centre, (13., 9.), coords[3])}
    base = Result(board, [], conns, original, {7: 1, 8: 1}, {7: 0, 8: 1}, [], [1], [via],
                  wire_pads={7: (2, 4), 8: (4, 3)})
    hint = regional.Blockage(0, (10., 5.), tuple(coords[:2]), (2,), 0., 0)
    ctx = SimpleNamespace(conns=conns, layers=[gate(hint.point, [7])], options=Options(vias=False),
                          next_pad=5, next_wire=9, params=CostParams(max_vias=0), _regional_hints={1: hint})
    candidates = regional.proposals(ctx, base, (1, (2., 2., 19., 10.), []), lambda: None)
    patch, result = next((p, r) for p, r in candidates if "rerouted_gate_legs" in p.details)
    assert patch.roots == {1, 2} and patch.details["rerouted_gate_legs"] == [7]
    assert result.polylines[8] == original[8] and result.wire_pads[8] == (4, 3)
    assert result.vias == [via] and patch.vias == (via,)
    assert all(layer == 0 for w, _, layer, _, _ in patch.tracks if w != 8)
    assert connection_counts(verified_connectivity(result)) == (2, 2)
    design = Design("native", board, net_ids={"open": 0, "occupant": 1})
    assert assess_result(design, result, Settings(fabrication_profile="original"), (.2, .2))[0].ok

    live = Context(board, _layers(board, 1, "rust"), [(0, 0, 1), (1, 2, 3)],
                   options=Options(vias=False, demand=False))
    first = path.find(live, conns[7], only_layer=0, through=False, max_vias=0)
    last = path.find(live, conns[8], only_layer=1, through=False, max_vias=0)
    assert live.commit(live.conns[2], path.Path(first.routes + last.routes, [4]))
    saved = live.snapshot(portable=True)
    regional.install(live, patch)
    accepted = live.snapshot(portable=True)
    live.restore(saved)
    assert live.conns[2].routed and live.unrouted == {1}
    live.restore(accepted)
    restored = _draft(live, {}, [], {})
    assert restored.polylines == result.polylines and restored.vias == [via]
    assert connection_counts(verified_connectivity(restored)) == (2, 2)


@pytest.mark.parametrize("occupants,expected", [([2, 3, 4], 3), ([2, 3], 2)])
def test_third_blocker_only_after_two_with_live_evidence_at_the_same_gate(monkeypatch, occupants, expected):
    board = Board.rectangle(24, 22, Rules(.2, .2), layers=["front"])
    board.native_easyeda = True
    coords = [(4., 10.), (18., 10.)]
    board.pads = [Pad.circle(i, *p, .2, 0) for i, p in enumerate(coords)]
    conns = {1: Connection(1, 0, 0, 1)}
    lines = {}
    for wire in (2, 3, 4, 5):
        pins = 2 * wire, 2 * wire + 1
        lines[wire] = [(wire + 5., 4.), (wire + 5., 16.)]
        for pid, p in zip(pins, lines[wire]):
            board.pads.append(Pad.circle(pid, *p, .2, wire))
        conns[wire] = Connection(wire, wire, *pins, layer=0)
    base = Result(board, [], conns, lines, {w: w for w in lines}, {w: 0 for w in lines}, [], [1])
    hint = regional.Blockage(0, (10., 10.), tuple(coords), (2, 3, 4, 5), 0., 0)
    ctx = SimpleNamespace(conns=conns, layers=[gate(hint.point, occupants)], options=Options(), next_pad=12,
                          _regional_hints={1: hint})
    batches = []
    monkeypatch.setattr(regional, "_solve", lambda ctx, base, roots, removed, *args: batches.append(set(removed)))
    list(regional.proposals(ctx, base, (1, (2., 2., 20., 18.), [2, 3, 4, 5]), lambda: None))
    assert set() in batches and {2, 3} in batches and max(map(len, batches)) == expected
    if expected == 3:
        assert batches.index({2, 3}) < batches.index({2, 3, 4})


@pytest.mark.parametrize("pruned", [False, True])
@pytest.mark.parametrize("native,enabled,expired,expected",
                         [(True, True, False, True), (True, True, True, False),
                          (True, False, False, True), (False, True, False, False)])
def test_multilayer_arrival_uses_already_found_second_path_and_respects_deadline(
        monkeypatch, native, enabled, expired, expected, pruned):
    board = Board.rectangle(12, 10, Rules(.2, .2), layers=["top", "inner", "bottom"])
    board.native_easyeda = native
    layers = [SimpleNamespace(index=i, state=None,
                              pmap=SimpleNamespace(index=i, length_cost=1., pad_edges={0: []} if i == 0 else {}))
              for i in range(3)]
    ctx = SimpleNamespace(board=board, layers=layers, vias=True, pairs={0}, search_observer=None,
                          params=CostParams(max_vias=2 if pruned else 1), options=Options(regional_recovery=enabled),
                          pad_centre=lambda _: (10., 5.), native_search_expired=lambda: expired)
    conn = Connection(1, 0, 0, 1)
    calls = []
    # The cheapest inner-layer arrival starts from an invalid backtrack.
    # Either the second arrival is already known, or the cheap invalid
    # backtrack suppresses the second hop until the bound is removed.
    valid = Route([(0, 0, 0)], 2., 2.)
    reach = SimpleNamespace(pads={}, route_to=lambda triangle: valid if triangle == 20 else None)

    def search(pmap, *args, **kwargs):
        calls.append(pmap.index)
        if pmap.index == 0:
            return None, reach
        if pmap.index == 2:
            assert kwargs["bound"] > 150.
            return Route([(1, 0, 0)], 150., 1., seed=0), None
        inner = SimpleNamespace(pads={}, route_to=lambda _: Route([(2, 0, 0)], 5., 1., seed=1))
        return Route([(1, 0, 0)], 3., 1., seed=0), inner if pruned else None

    def seeds(ctx, sources, layer, goal, bound, onward):
        if layer.index == 1 and 0 in sources:
            return (np.array([0, 1]), np.array([2., 3.]), np.array([[3., 3.], [3., 4.]]),
                    np.array([[0, 10], [0, 20]]))
        elif layer.index == 2 and bound > 150. and (1 if pruned else 0) in sources:
            source, triangle, x = (1, 30, 7.) if pruned else (0, 20, 3.)
        else:
            return None
        return np.array([0]), np.array([2.]), np.array([[x, 4.]]), np.array([[source, triangle]])

    monkeypatch.setattr(path, "route", search)
    monkeypatch.setattr(path, "_taken", lambda *args: None)
    monkeypatch.setattr(path, "_via_points", lambda *args: True)
    monkeypatch.setattr(path, "_seeds", seeds)
    result = path.find(ctx, conn)
    assert calls == (([0, 1, 1, 2] if expected else [0, 1]) if pruned else [0, 1, 2])
    assert (result is not None) == expected
    if expected:
        assert result.cost == 150.
        assert [leg.layer for leg in result.routes] == ([0, 1, 2] if pruned else [0, 2])
        assert result.vias == ([(3., 4.), (7., 4.)] if pruned else [(3., 4.)])
