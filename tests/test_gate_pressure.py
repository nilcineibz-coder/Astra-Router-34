from types import SimpleNamespace

import pytest

from weaveengine.plan import pressure
from weaveengine.plan.context import Connection


@pytest.fixture
def passage():
    pytest.importorskip("weaveengine._core")
    conn = Connection(1, 10, 0, 1, layers=(0,), demand_gates={0: frozenset({0})})
    sibling = Connection(2, 10, 1, 2, layers=(0,), demand_gates={0: frozenset({0})})
    rival = Connection(3, 20, 3, 4, layers=(0,), demand_gates={0: frozenset({0})})
    ctx = SimpleNamespace(options=SimpleNamespace(campo_congestionamento=True, demand=True, lookahead=True),
                          board=SimpleNamespace(native_easyeda=True), unrouted={1, 2, 3},
                          conns={1: conn, 2: sibling, 3: rival})
    state = SimpleNamespace(load=[0.0, 0.0], cap=[1.5, 1.5], hist=[10.0, 0.0],
                            by_net={}, gate_order=[[], []], net={})
    pmap = SimpleNamespace(pitch=0.4, num_edges=2, edge_kind_list=[0, 0], edge_mid_list=[(0, 1), (9, 9)])
    layer = SimpleNamespace(index=0, pmap=pmap, state=state, demand=[3.0, 0.0], air_index={0: {1, 2, 3}})
    return ctx, conn, layer


def test_foreign_demand_respects_toggles_and_pending_work(passage):
    ctx, conn, layer = passage
    direct = pressure.gate_pressure(ctx, conn, layer, [0, 0, 1])
    assert set(direct) == {0} and direct[0] > 0.0
    ctx.options.lookahead = False
    assert pressure.gate_pressure(ctx, conn, layer, [0]) == direct
    ctx.options.demand = False
    assert not pressure.gate_pressure(ctx, conn, layer, [0])
    ctx.options.lookahead = True
    assert pressure.gate_pressure(ctx, conn, layer, [0]) == direct
    # The state changes without invalidating the static net-to-roots index.
    ctx.options.demand = True
    ctx.unrouted.remove(3)
    layer.demand[0] -= 1
    layer.air_index[0].remove(3)
    assert not pressure.gate_pressure(ctx, conn, layer, [0])


def test_isolated_exit_is_local_live_and_foreign(passage):
    ctx, conn, layer = passage
    ctx.options.demand = ctx.options.lookahead = False
    ctx._escape_gates = {(0, 0): [(20, {3}, (0, 1), 1.0)]}
    assert pressure.gate_pressure(ctx, conn, layer, [0])[0] > 0
    assert not pressure.gate_pressure(ctx, conn, layer, [1])
    ctx.unrouted.remove(3)
    assert not pressure.gate_pressure(ctx, conn, layer, [0])
    ctx.unrouted.add(3)
    layer.pmap.edge_mid_list[0] = (0, 2)
    assert not pressure.gate_pressure(ctx, conn, layer, [0])
    ctx._escape_gates[(0, 0)] = [(10, {2}, (0, 2), 1.0)]
    assert not pressure.gate_pressure(ctx, conn, layer, [0])


def test_existing_own_copper_and_other_formats(passage):
    ctx, conn, layer = passage
    state = layer.state
    state.load[0] = 1.0
    state.net[99] = conn.net_id
    state.by_net[conn.net_id] = {99}
    state.gate_order[0] = [99]
    assert not pressure.gate_pressure(ctx, conn, layer, [0])
    ctx.board.native_easyeda = False
    assert not pressure.enabled(ctx)
    ctx.board.native_easyeda = True
    ctx.options.campo_congestionamento = False
    assert not pressure.enabled(ctx)


def test_large_net_index_matches_live_branches_across_gate_blocks():
    wires = {i: Connection(i, 7, i, i+1, layers=(0, 1),
                           demand_gates={0: frozenset(range(i, i + 64))})
             for i in range(1, 180)}
    ctx = SimpleNamespace(conns=wires, unrouted=set(wires))
    gates = {53, 62, 65, 150}
    for waiting in (set(wires), {1, 25, 98, 179}):
        ctx.unrouted = waiting
        expected = {g: sum(0.5 for w in waiting if g in wires[w].demand_gates[0]) for g in gates}
        assert pressure._own_demand(ctx, 7, 0, gates) == {g: n for g, n in expected.items() if n}
        assert not pressure._own_demand(ctx, 7, 1, gates)
