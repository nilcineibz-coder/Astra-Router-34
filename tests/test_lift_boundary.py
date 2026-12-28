import pytest
from tests.test_router import crossing_board
from weaveengine import router
from weaveengine.plan.context import Context, Layer, Options, decompose
from weaveengine.plan.path import find
from weaveengine.topo.costs import CostParams
from weaveengine.plan.ripup import _same


def make(backend, n):
    b = crossing_board(n)
    for pad in b.pads:
        pad.layers = (0,)
    layers = [Layer(i, name, router._build_task(b, (i, backend))) for i, name in enumerate(b.layers)]
    pairs, _ = decompose(b, layers)
    ctx = Context(b, layers, pairs, CostParams.for_map(layers[0].pmap),
                  Options(portfolio=1, slide=False, untangle=False, refine=False), 0, 1, None, None)
    router._route_once(ctx, 4, True)
    return ctx

@pytest.mark.parametrize("backend", ["python", "rust"])
def test_nested(backend):
    ctx = make(backend, 6)
    initial = dict(ctx.snapshot(), states=[l.state.export() for l in ctx.layers])
    c, other = ctx.conns[1], ctx.conns[3]
    assert len(c.sites) == 2 and len(c.pieces) == 3 and not other.sites
    before = list(map(tuple, ctx.layers[other.layer].state.path_array(3)))
    first = ctx.lift(c)
    assert before != list(map(tuple, ctx.layers[other.layer].state.path_array(3)))
    mid = dict(ctx.snapshot(), states=[l.state.export() for l in ctx.layers])
    second = ctx.lift(other)
    ctx.record()
    for wire in (c, other):
        path = find(ctx, wire, hard_cap=True, congestion=False)
        assert path and ctx.commit(wire, path)
    ctx.undo()
    ctx.put_back(other, second)
    _same(ctx, mid)
    ctx.put_back(c, first)
    _same(ctx, initial)
    for layer in ctx.layers:
        assert layer.state.check_invariants()

    assert not ctx.work_metrics.get("lift_recoveries")


@pytest.mark.parametrize("backend", ["python", "rust"])
def test_one_step_queue_recovered(backend, monkeypatch):
    ctx = make(backend, 2)
    c = ctx.conns[1]
    layer = ctx.layers[c.layer]
    st = layer.state
    gate = int(st.path_array(1)[0][0])
    ctx.rip(1)
    ctx._lay(c, layer.index, [(gate, -1, -1, 0)])
    ctx._laid(c)
    ctx._waiting(c, False)
    before = dict(ctx.snapshot(), states=[l.state.export() for l in ctx.layers])
    original = st.restore
    calls = []

    def lose_first_row(snapshot):
        original(snapshot)
        calls.append(True)
        if len(calls) == 1:
            st._set_gate(gate, [])

    monkeypatch.setattr(st, "restore", lose_first_row)
    ctx.put_back(c, ctx.lift(c))
    assert ctx.work_metrics["lift_recoveries"] == 1
    assert 1 in st.gate_order[gate]
    _same(ctx, before)
    ctx.wire_copper(layer, 1)


def test_worker_traceback(monkeypatch):
    import queue
    from weaveengine import bounded

    def fail_inside_worker():
        raise ValueError("missing gate")

    monkeypatch.setattr(bounded.parallel, "_orphaned", fail_inside_worker)
    messages = queue.Queue()
    bounded._worker(None, {}, messages, None, None, None, None, None, None)
    kind, payload = messages.get_nowait()
    assert kind == "error"
    assert "Traceback" in payload and "fail_inside_worker" in payload and "missing gate" in payload
