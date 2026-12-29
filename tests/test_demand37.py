"""The phase-zero forecast must debit and credit the same known layers."""
from types import SimpleNamespace

import pytest

from weaveengine import router
from weaveengine.board import Board, LayerConstraint, Pad, Rules
from weaveengine.plan import candidates, context, dynamic33, pressure
from weaveengine.plan.context import Connection, Context, Layer, Options
from weaveengine.plan.path import find
from weaveengine.topo.runs import GatePath


def make(monkeypatch, backend, known, *, native=True, enabled=True):
    board = Board.rectangle(24, 16, Rules(.2, .2), layers=["Top", "Ground", "Inner", "Bottom"])
    board.native_easyeda = native
    board.net_names = {1: "Signal", 2: "Plane"}
    board.layer_constraints[1] = LayerConstraint(allowed_nets=frozenset({2}))
    board.pads = [Pad.circle(0, 3, 4, .45, 1), Pad.circle(1, 19, 8, .45, 1)]
    layers = [Layer(i, name, router._build_task(board, (i, backend))) for i, name in enumerate(board.layers)]
    opts = Options(vias=False, demand=True, core_backend=backend, coordenacao37=enabled)
    route = context.route
    probed = []

    def probe(pmap, *args, **kwargs):
        li = next(l.index for l in layers if l.pmap is pmap)
        probed.append(li)
        return route(pmap, *args, **kwargs) if li in known else None

    with monkeypatch.context() as patch:
        patch.setattr(context, "route", probe)
        ctx = Context(board, layers, [(1, 0, 1)], options=opts, workers=1)
    assert probed == [0, 2, 3]
    assert ctx.conns[1].layers == (0, 2, 3)
    assert set(ctx.conns[1].airwire) == {0, 2, 3}
    return ctx


def check_map(ctx, expected):
    conn = ctx.conns[1]
    for layer in ctx.layers:
        active = {g: d for g, d in enumerate(layer.demand) if abs(d) > 1e-10}
        if layer.index not in expected:
            assert not active
            continue
        gates = conn.demand_gates[layer.index]
        assert gates
        assert active == pytest.approx(dict.fromkeys(gates, expected[layer.index]))
        assert pressure._own_demand(ctx, conn.net_id, layer.index, gates) == active


@pytest.mark.parametrize("backend", ["python", "rust"])
@pytest.mark.parametrize("known", [set(), {2}, {0, 3}, {0, 2, 3}])
def test_failed_layer_is_still_searchable_and_state_is_reversible(monkeypatch, backend, known):
    ctx = make(monkeypatch, backend, known)
    conn = ctx.conns[1]
    assert set(conn.demand_gates) == known
    expected = {li: conn.weight / len(known) for li in known}
    check_map(ctx, expected)
    waiting = ctx.snapshot(portable=True, compact=True)
    direct = find(ctx, conn, through=False, hard_cap=True)
    assert direct is not None and direct.routes[0].layer != 1
    ctx.record()
    assert ctx.commit(conn, direct)
    check_map(ctx, {})
    ctx.undo()
    check_map(ctx, expected)
    assert ctx.commit(conn, find(ctx, conn, through=False, hard_cap=True))
    installed = ctx.snapshot(portable=True, compact=True)
    lift = ctx.lift(conn)
    check_map(ctx, expected)
    ctx.put_back(conn, lift)
    check_map(ctx, {})
    ctx.rip(1)
    check_map(ctx, expected)
    ctx.restore(installed)
    check_map(ctx, {})
    ctx.restore(waiting)
    check_map(ctx, expected)


@pytest.mark.parametrize("enabled,native", [(False, True), (True, False)])
def test_legacy_shares_remain_unchanged(monkeypatch, enabled, native):
    ctx = make(monkeypatch, "python", {0}, enabled=enabled, native=native)
    assert set(ctx.conns[1].demand_gates) == {0, 2, 3}
    check_map(ctx, {0: ctx.conns[1].weight / 3})


def test_discount_only_while_pending_and_foreign_pressure_matches_forecast(monkeypatch):
    conn = Connection(1, 1, 0, 1, layers=(0, 1), demand_gates={0: frozenset({0})})
    rival = Connection(2, 2, 2, 3, layers=(0, 1), demand_gates={1: frozenset({0})})
    ctx = SimpleNamespace(options=SimpleNamespace(coordenacao37=True, campo_congestionamento=True,
                                                demand=True, lookahead=True),
                          board=SimpleNamespace(native_easyeda=True), unrouted={1, 2}, conns={1: conn, 2: rival})
    layer = SimpleNamespace(index=0, demand=[1.], air_index={0: {1, 2}},
                            state=SimpleNamespace(load=[0.], cap=[1.], hist=[0.], by_net={}),
                            pmap=SimpleNamespace(pitch=.4, num_edges=1, edge_kind_list=[0]))
    path = GatePath([0], [True])
    assert candidates.demand_overflow(ctx, layer, conn, path) == 0.
    assert not pressure.gate_pressure(ctx, conn, layer, [0])
    observed = []
    monkeypatch.setattr(pressure, "gate_pressures", lambda rows, *args: observed.extend(rows) or [])
    pressure.gate_pressure(ctx, rival, layer, [0])
    assert observed[0][3:5] == (1., 1.)
    # Without the phase-zero map the independent airwire estimate still works.
    ctx.options.demand = False
    pressure.gate_pressure(ctx, rival, layer, [0])
    assert observed[-1][3:5] == (0., .5)
    ctx.options.demand = True
    ctx.unrouted.remove(1)
    # Another branch now occupies the same forecast slot.
    assert candidates.demand_overflow(ctx, layer, conn, path) == 1.


def test_a_known_direct_path_with_no_intermediate_gates_keeps_its_share():
    ctx = SimpleNamespace(options=SimpleNamespace(coordenacao37=True), board=SimpleNamespace(native_easyeda=True))
    conn = Connection(1, 1, 0, 1, layers=(0, 1, 2), weight=1.5,
                      demand_gates={0: frozenset({7}), 1: frozenset()})
    assert pressure.demand_share(ctx, conn) == .75


def test_rebinding_and_restoring_a_large_net_rebuilds_the_sparse_index():
    wires = {i: Connection(i, 7, i, i + 1, layers=(0, 1),
                           demand_gates={0: frozenset({i})}) for i in range(1, 70)}
    ctx = SimpleNamespace(options=SimpleNamespace(coordenacao37=True, demand=True),
                          board=SimpleNamespace(native_easyeda=True), conns=wires, unrouted={1},
                          layers=[SimpleNamespace(index=0), SimpleNamespace(index=1)],
                          _initial33={1: dynamic33._binding(wires[1])}, _bridges33={})
    assert pressure._own_demand(ctx, 7, 0, {1}) == {1: 1.}
    assert not pressure._own_demand(ctx, 7, 1, {135})
    dynamic33.restore(ctx, {"bridges33": {1: (1, 3, 4., (0, 1), 1, (135,), (True,))}})
    assert pressure._own_demand(ctx, 7, 1, {135}) == {135: 1.}
    assert not pressure._own_demand(ctx, 7, 0, {1})
    dynamic33.restore(ctx, {})
    assert not pressure._own_demand(ctx, 7, 1, {135})
    assert pressure._own_demand(ctx, 7, 0, {1}) == {1: 1.}
