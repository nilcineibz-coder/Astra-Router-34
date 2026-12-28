"""DRC feedback is advisory, net-local, and independent of negotiated capacity."""
from types import SimpleNamespace as Obj

import numpy as np
import pytest

from weaveengine import router
from weaveengine.board import Board, Pad, Rules
from weaveengine.plan import feedback34
from weaveengine.plan.context import Context, Layer, Options
from weaveengine.realize.drc import Violation
from weaveengine.topo.search import route


def _layer(i):
    m = Obj(num_edges=2, vxy=[(0., 0.), (0., 10.), (1., 10.)],
            edge_v_list=[(0, 1), (1, 2)], edge_kind_list=[0, 2])
    return Obj(index=i, pmap=m, state=Obj(), paths={4: Obj(gates=(1, 0))})


def _mock():
    log = []
    ctx = Obj(board=Obj(native_easyeda=True, rules=Rules(.2, .2)), layers=[_layer(0), _layer(1)],
              conns={4: Obj(net_id=5)}, events=log.append, rounds=0, variant=2)
    return ctx, log, Violation("clearance", (4,), .22, .25, (0., 5.), 1)


def test_witnesses_are_deduplicated_local_and_fade():
    ctx, log, v = _mock()
    layer = ctx.layers[1]
    for step in (0, 0, 3):
        ctx.rounds = step
        feedback34.observe(ctx, [v, v])
        feedback34.apply(ctx)
        assert log[-1]["observed"] == 1
        assert log[-1]["recurrent"] == int(step == 3)
        assert log[-1]["priced"] == int(step == 3)
        assert ctx.layers[0].state._feedback34 is None
    no_pen = np.zeros(1)
    assert feedback34.add_cost(layer.pmap, layer.state, 6, no_pen, no_pen) is no_pen
    value = feedback34.add_cost(layer.pmap, layer.state, 5, no_pen, no_pen)
    assert value[0] == log[-1]["peak_mm"] > 0
    assert value[1] == no_pen[0] == 0
    old = np.array([4., 7.])
    assert np.allclose(feedback34.add_cost(layer.pmap, layer.state, 5, old, no_pen),
                       [4. + value[0], 7.])
    for ctx.rounds in (4, 5, 6):
        feedback34.observe(ctx, [])
        feedback34.apply(ctx)
        if ctx.rounds == 4:
            assert log[-1]["peak_mm"] == pytest.approx(0.5 * value[0])
    assert not layer.state._feedback34
    assert log[-1]["memory"] == 0


def test_do_not_learn_from_failed_or_rewound_candidates():
    ctx, log, v = _mock()
    with pytest.raises(RuntimeError, match="cancel"):
        try:
            feedback34.observe(ctx, [v])
            raise RuntimeError("cancel")
        finally:
            feedback34.apply(ctx)
    feedback34.apply(ctx)
    assert not log and not hasattr(ctx, "_drc_memory34")
    feedback34.observe(ctx, [v])
    ctx.layers[1].pmap.vxy[1] = (0., 8.)
    feedback34.apply(ctx)
    assert log[-1]["stale"] == 1 and not log[-1]["memory"]


@pytest.mark.parametrize("backend", ["python", "rust"])
def test_existing_astar_charges_only_a_soft_toll_after_restore(backend):
    board = Board.rectangle(24, 16, Rules(.2, .2), layers=["Top"])
    board.native_easyeda = True
    board.net_names = {0: "A", 1: "B"}
    board.pads = [Pad.circle(i, x, y, .5, net) for i, (x, y, net) in enumerate(
        ((3, 8, 0), (21, 8, 0), (12, 8, 1), (12, 12, 1)))]
    layer = Layer(0, "Top", router._build_task(board, (0, backend)))
    ctx = Context(board, [layer], [(0, 0, 1)], options=Options(vias=False, core_backend=backend),
                  workers=1)
    events = []
    ctx.events = events.append
    pmap, state = layer.pmap, layer.state
    cap, hist = state.cap.copy(), state.hist.copy()
    baseline = route(pmap, state, 0, 1, ctx.params, hard_cap=True, net=0)
    assert baseline is not None
    corridor = set(baseline.gates)
    gate = next(g for g in baseline.gates if pmap.edge_kind_list[g] == 0)
    v = Violation("spacing", (1,), .25, .4, pmap.edge_mid_list[gate], 0)
    for ctx.rounds in (0, 1):
        snap = ctx.snapshot()
        assert ctx.commit(ctx.conns[1], baseline)
        feedback34.observe(ctx, [v])
        ctx.restore(snap)
        feedback34.apply(ctx)
    price = events[-1]["peak_mm"]
    assert price > 0.
    # Even the only possible corridor remains available and differs only in cost.
    guided = route(pmap, state, 0, 1, ctx.params, mode="corridor", corridor=corridor,
                   net=0, hard_cap=True)
    assert guided is not None and guided.gates == baseline.gates
    assert guided.cost == pytest.approx(baseline.cost + price)
    assert np.array_equal(cap, state.cap) and np.array_equal(hist, state.hist)
    assert state.check_invariants()
