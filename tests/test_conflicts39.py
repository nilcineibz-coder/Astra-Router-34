"""Negotiation can remember local pressure without freezing an entire net."""
import numpy as np
import pytest
from types import SimpleNamespace

from tests.test_replan38 import _board, _clean
from weaveengine import _core
from weaveengine.plan import feedback34, conflicts39, replan38
from weaveengine.plan.regional_policy import Stalls
from weaveengine.topo.effort import SearchDeferred

def test_recurrence_is_local_advisory_and_reversible():
    layer = SimpleNamespace(index=0, pmap=SimpleNamespace(
        num_edges=1, edge_v_list=[(0,1)], edge_kind_list=[0],
        vxy=[(3.,0.), (3.,4.)], edge_mid_list=[(3.,2.)]), state=SimpleNamespace(cap=[2.]))
    hint = SimpleNamespace(point=(3.,2.),gate=0,layer=0,blockers=(11,),signature=(0,3,2))
    ctx = SimpleNamespace(layers=[layer], conns={5:SimpleNamespace(net_id=6)},
                          unrouted={5},_regional_hints={5:hint}, events=None,
                          options=SimpleNamespace(gestao39=True,regional_same_rounds=5,regional_changed_rounds=10),
                          board=SimpleNamespace(rules=SimpleNamespace(pitch=0.3)))
    history = _core.ConflictHistory39()
    stalls = Stalls()
    for turn in range(1, 5):
        ctx.rounds = turn
        assert conflicts39.observe(ctx,history,[5],[]) == (turn>=3)
        stalls.step(ctx,set())
        assert stalls.due(ctx.options)==({5} if turn==4 else set())
    assert ctx._joint_groups39==[[5,11]]
    sentinel=np.zeros(1)
    def price(net):
        return feedback34.add_cost(layer.pmap,layer.state,net,sentinel,sentinel)[0]
    assert price(6)>0 and price(99)==0 and sentinel[0]==0.
    layer.pmap.vxy[0]=(4.,0.)
    assert price(6)==0.
    conflicts39.clear(ctx)
    assert not hasattr(layer.state, "_tolls39")

def test_group_by_common_blocker_can_cross_component_boundaries():
    ctx = _board()
    ctx.options.gestao39 = True
    ctx.board.components = []
    ctx._joint_groups39 = [[1, 2, 9999]]
    assert list(replan38._groups(ctx, [2, 1]))==[[2,1]]
    ctx.options.gestao39 = False
    assert list(replan38._groups(ctx, [2, 1]))==[]

@pytest.mark.parametrize("backend",["python","rust"])
def test_partial_group_retains_success_and_defers_other_wire(backend,monkeypatch):
    from copy import copy
    ctx = _board(backend)
    ctx.options.gestao39 = True
    other = copy(ctx.conns[2])
    other.wire_id = 3
    ctx.conns[3] = other
    ctx.unrouted.add(3)
    original=replan38._choices
    def probe(local,conn,width):
        if conn.wire_id==3:
            raise SearchDeferred()
        return original(local,conn,width)
    monkeypatch.setattr(replan38, "_choices", probe)
    assert replan38.replan38(ctx,[3,2,1])==[3]
    assert ctx.work_metrics["replan_partial39"]==1
    assert ctx.work_metrics["replan_deferred_wires39"]==1
    ctx.unrouted.remove(3)
    del ctx.conns[3]
    _clean(ctx)

@pytest.mark.parametrize("backend",["python","rust"])
def test_39_real_negotiation_and_cleanup(backend):
    from weaveengine.plan import ripup
    ctx=_board(backend)
    ctx.options.gestao39 = True
    ctx._recurring38 = True
    ripup.negotiate(ctx)
    assert all(not getattr(l.state, "_tolls39",None) for l in ctx.layers)
    _clean(ctx)
