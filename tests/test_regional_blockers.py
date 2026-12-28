from types import SimpleNamespace

import pytest
from shapely.geometry import Point, box

from weaveengine.board import Board, Pad, Rules
from weaveengine.execution import connection_counts, verified_connectivity
from weaveengine.fabrication import assess_result
from weaveengine.io.dsn import Design
from weaveengine.plan import regional
from weaveengine.plan.context import Connection, Options
from weaveengine.router import Result
from weaveengine.settings import Settings
from weaveengine.topo.costs import CostParams


@pytest.mark.parametrize("order", [(2, 4, 7, 9), (9, 7, 4, 2)])
def test_local_trial_moves_actual_gate_owner_before_incidental_crossings(monkeypatch, order):
    board = Board.rectangle(24, 22, Rules(.2, .2), layers=["front", "inner"])
    coords = {2: (6, 1), 4: (8, 0), 7: (10, 0), 9: (12, 0)}
    conns = {1: Connection(1, 0, 0, 1)}
    board.pads = [Pad.circle(0, 4., 10., .2, 0), Pad.circle(1, 18., 10., .2, 0)]
    polylines, layers, nets = {}, {}, {}
    for w in order:
        x, li = coords[w]
        ends = 2*w, 2*w+1
        for pid, y in zip(ends, (2., 18.)):
            board.pads.append(Pad.circle(pid, x, y, .2, w, layers=frozenset({li})))
        conns[w] = Connection(w, w, *ends, layer=li)
        polylines[w], layers[w], nets[w] = [(x, 2.), (x, 18.)], li, w
    base = Result(board, [], {}, polylines, nets, layers, [], [1], [])
    hint = regional.Blockage(0, (12., 10.), ((4., 10.), (18., 10.)), (9,), 0., 0)
    layer = SimpleNamespace(pmap=SimpleNamespace(num_edges=1, edge_mid_list=[hint.point], sites={}),
                            state=SimpleNamespace(gate_order=[[9]]))
    ctx = SimpleNamespace(conns=conns, layers=[layer], options=Options(), next_pad=30,
                          _regional_hints={1: hint})
    trials = []

    def record(ctx, base, roots, removed, *args):
        trials.append((list(roots), set(removed)))

    monkeypatch.setattr(regional, "_solve", record)
    list(regional.proposals(ctx, base, (1, (3, 5, 19, 15), []), lambda: None))
    assert trials[:2] == [([1], set()), ([1, 9], {9})]
    assert all(2 not in removed for _, removed in trials)
    assert all(len(removed) <= 2 for _, removed in trials)


def test_rerouted_owner_retains_its_connection_and_opens_a_valid_trace():
    board = Board.rectangle(20, 12, Rules(.2, .2), layers=["outer", "inner"])
    board.native_easyeda = board.allow_empty_layers = True
    board.net_names = {0: "open", 1: "occupant", 2: "other-layer"}
    coords = [((3, 5), (17, 5)), ((9, 8), (12, 8)), ((7, 2), (7, 9))]
    conns, polylines, layers, nets, endpoints = {}, {}, {}, {}, {}
    for net, ends in enumerate(coords):
        li, wire = int(net == 2), net+1
        pins = net*2, net*2+1
        for pid, pt in zip(pins, ends):
            board.pads.append(Pad.circle(pid, *pt, .24, net, layers=frozenset({li})))
        conns[wire] = Connection(wire, net, *pins, layer=li if net else None)
        if net:
            layers[wire], nets[wire], endpoints[wire] = li, net, pins
            polylines[wire] = ([ends[0], (9, 5), (12, 5), ends[1]] if net == 1 else list(ends))
    base = Result(board, [], conns, polylines, nets, layers, [], [1], wire_pads=endpoints)
    hint = regional.Blockage(0, (10., 5.), coords[0], (2,), 0., 0)
    layer = SimpleNamespace(pmap=SimpleNamespace(num_edges=1, edge_mid_list=[hint.point], sites={}),
                            state=SimpleNamespace(gate_order=[[2]]))
    ctx = SimpleNamespace(conns=conns, layers=[layer], options=Options(vias=False, demand=False),
                          next_pad=6, next_wire=4, params=CostParams(max_vias=0), _regional_hints={1: hint})
    candidates = regional.proposals(ctx, base, (1, (1., 1., 19., 10.), []), lambda: None)
    patch, result = next((p, r) for p, r in candidates if p.details.get("rerouted_gate_owners"))
    assert patch.details["rerouted_gate_owners"] == [2]
    assert patch.roots == {1, 2} and result.polylines[3] == base.polylines[3]
    before, after = verified_connectivity(base), verified_connectivity(result)
    assert regional.improves(before, after) and connection_counts(after) == (3, 3)
    design = Design("native", board, net_ids={name: net for net, name in board.net_names.items()})
    assert assess_result(design, result, Settings(fabrication_profile="original"), (.2, .2))[0].ok


@pytest.mark.parametrize("points", [
    [(0.8, 8.), (9., 8.), (9., 5.), (12., 5.), (12., 8.)],
    [(9., 8.), (9., 5.), (10., 5.), (10., .8), (12., .8), (12., 8.)],
])
def test_partial_owner_recovery_preserves_other_visits_pads_and_connectivity(points):
    board = Board.rectangle(20, 12, Rules(.2, .2), layers=["top", "bottom"])
    board.native_easyeda = board.allow_empty_layers = True
    board.net_names = {0: "open", 1: "occupant"}
    ends = [(3., 5.), (17., 5.), points[0], points[-1]]
    board.pads = [Pad.circle(i, *pt, .24, i//2, layers=frozenset({0})) for i, pt in enumerate(ends)]
    conns = {1: Connection(1, 0, 0, 1), 2: Connection(2, 1, 2, 3, layer=0)}
    base = Result(board, [], conns, {2: points}, {2: 1}, {2: 0}, [], [1], wire_pads={2: (2, 3)})
    hint = regional.Blockage(0, (9., 5.), tuple(ends[:2]), (2,), 0., 0)
    layer = SimpleNamespace(pmap=SimpleNamespace(num_edges=1, edge_mid_list=[hint.point], sites={}),
                            state=SimpleNamespace(gate_order=[[2]]))
    ctx = SimpleNamespace(conns=conns, layers=[layer], options=Options(vias=False, demand=False),
                          next_pad=4, next_wire=3, params=CostParams(max_vias=0), _regional_hints={1: hint})
    bounds = (2., 2., 19., 10.)
    cut = regional.boundary_cut(points, conns[2], box(*bounds), .2, .4, 4, Point(hint.point))
    assert len(cut.pins) == 1 and len(cut.outside) == 1
    assert len(set(cut.ends) & {2, 3}) == 1
    trials = regional.proposals(ctx, base, (1, bounds, []), lambda: None)
    patch, result = next((p, r) for p, r in trials if p.details.get("rerouted_gate_owners"))
    assert any(t[1:] == cut.outside[0] for t in patch.tracks)
    assert regional.improves(verified_connectivity(base), verified_connectivity(result))
    assert connection_counts(verified_connectivity(result)) == (2, 2)
    design = Design("native", board, net_ids={"open": 0, "occupant": 1})
    assert assess_result(design, result, Settings(fabrication_profile="original"), (.2, .2))[0].ok
