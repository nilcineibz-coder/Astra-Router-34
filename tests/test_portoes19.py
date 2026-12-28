from types import SimpleNamespace as NS

import numpy as np
import pytest

from weaveengine.plan.ripup import evict_overflow
from weaveengine.topo.sites import _set_capacity
from weaveengine.topo.state import TopoState


@pytest.fixture(params=['python','rust'])
def ctx(request):
    m = NS(core_backend=request.param, num_edges=3, num_triangles=0,
           pitch=0.4, edge_width=np.array([0.1, 0., 0.]), edge_kind=np.array([0,0,2]),
           edge_kind_list=[0,0,2], edge_v_list=[(0,1),(2,3),(4,5)],
           _site_of_vertex={0:NS(net=7,active=True,keep=0.6)})
    s = TopoState(m)
    _set_capacity(m,s,0)
    assert s.cap[0] < 0
    return NS(layers=[NS(state=s)], conns={i:NS(parent=None,air_len=i,net_id=i)
              for i in (1,2,3)}, rip=s.remove, rebuild_barrier=lambda:None)


def test_empty_reserved_gate(ctx):
    s=ctx.layers[0].state
    cap=s.cap.copy()
    assert evict_overflow(ctx)==[]
    assert not s.overflowed_gates() and not s.overflow(0)
    assert np.array_equal(s.cap,cap) and not s.fits(0,1.)


def test_real_overflow_next_to_empty(ctx):
    s=ctx.layers[0].state
    for i in (1,2):
        s.insert(i,[(1,-1,-1,i-1)],net=i)
    s.insert(3,[(2,-1,-1,0)],weight=2.,net=3)
    assert evict_overflow(ctx)==[1]
    assert s.gate_order[1]==[2] and s.gate_order[2]==[3]
    assert not s.overflowed_gates()


def test_last_trace_removed(ctx):
    s=ctx.layers[0].state
    s.insert(1,[(0,-1,-1,0)],net=1)
    assert s.overflowed_gates()==[0]
    assert evict_overflow(ctx)==[1]
    assert not s.overflowed_gates()
    assert s.cap[0]<0 and s.load[0]==0


@pytest.mark.parametrize("backend", ["python", "rust"])
def test_rejected_checkpoint_is_restored_and_next_one_runs(backend, monkeypatch):
    import threading
    from tests.test_bounded_routing import board
    from weaveengine.bounded import SearchObserver
    from weaveengine.plan import ripup
    from weaveengine.plan.context import Options, Context, decompose
    from weaveengine.plan.path import find
    from weaveengine.router import _layers
    from weaveengine.topo.costs import CostParams

    b = board()
    layers = _layers(b, 1, backend)
    opts = Options(portfolio=1, core_backend=backend, saneamento_ponderado=True,
                   legalizar_antes_checkpoint=True, smooth=False, teardrops=False)
    context = Context(b, layers, decompose(b, layers)[0],
                      CostParams.for_map(layers[0].pmap), opts, workers=1)
    for conn in list(context.conns.values()):
        assert context.commit(conn, find(context, conn, hard_cap=True))
    events, published = [], []
    context.events = events.append
    observer = SearchObserver(None, threading.Event(), None, 0, 4)
    observer.publish = lambda result: published.append(result) or True
    before = context.snapshot(portable=True)
    def corrupt_candidate(ctx):
        state = ctx.layers[0].state
        gate = next(g for g in range(len(state.cap)) if not state.usage(g)
                    and state.map.edge_kind_list[g] == 0)
        # Use a real gate edit so the native undo journal sees the write.
        state.insert(10001, [(gate,-1,-1,0)], net=10001)
        state.remove(10001)
        state.cap[gate] = -1.
        state.load[gate] = 1.
        return evict_overflow(ctx)
    with monkeypatch.context() as patch:
        patch.setattr(ripup, "evict_overflow", corrupt_candidate)
        observer(context, "finished")
    assert not published
    assert any(e.get("decision") == "unresolved_overflow" and "edge=" in e["traceback"]
               for e in events)
    np.testing.assert_equal(context.snapshot(portable=True), before)
    observer(context, "finished")
    assert len(published) == 1
