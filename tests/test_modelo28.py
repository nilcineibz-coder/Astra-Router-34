"""Integration between the global selector, live incremental checks and bus audit."""
from types import SimpleNamespace as NS
import numpy as np
import pytest
from weaveengine.plan import select, buses28, incremental


def setup_case(monkeypatch):
    monkeypatch.setattr(select, "cross_count", lambda *args: 0)
    state = NS(load=np.zeros(12), cap=np.full(12, 2.), gate_order=[[] for _ in range(12)])
    layer = NS(index=0, pmap=NS(num_edges=12, edge_mid_list=[(3. * (i % 4), 0.) for i in range(12)],
                               edge_kind_list=[0]*12), state=state, paths={})
    ctx = NS(layers=[layer], seed=0, variant=1, work_metrics={}, events=None,
             options=NS(global_selection=True),
             params=NS(restarts=0, lambda_conf=5.),
             board=NS(native_easyeda=True, rules=NS(pitch=0.4)),
             pad_centre=[(0., -1.), (9., -1.), (9., 1.), (0., 1.)].__getitem__,
             conns={7: NS(net_id=1, weight=1., src=0, dst=1), 8: NS(net_id=2,weight=1.,src=2,dst=3)})
    def candidate(gates, score=0.):
        return NS(layer=0, score=score, path=NS(gates=tuple(gates)))
    return ctx, {7:[candidate(range(4,8)),candidate(range(4),0.4)],
                 8:[candidate(range(8,12)),candidate(reversed(range(4)),0.4)]}


def test_joint_selection_and_audit(monkeypatch):
    ctx, rows = setup_case(monkeypatch)
    events = []
    ctx.events = events.append
    picks = select.select(ctx, rows)
    assert picks == {7:1, 8:1}
    assert ctx.work_metrics['reranked28'] == 2
    for w, i in picks.items():
        c = incremental.choose(ctx,w,rows[w],rows[w][i])
        assert c is rows[w][1]
        ctx.layers[0].paths[w] = c.path
    buses28.finish(ctx)
    assert ctx.work_metrics['members_kept28'] == 2 and ctx.work_metrics['full_buses28'] == 1
    assert [event['type'] for event in events] == ['corridors28','corridors_commit28']
    assert not hasattr(ctx,'_bus_by_wire28') and not hasattr(ctx,'_buses28')


@pytest.mark.parametrize("change",["capacity","non_native","terminal","layer","disabled"])
def test_distinct_layers_and_insufficient_capacity(monkeypatch,change):
    from copy import deepcopy
    ctx, rows = setup_case(monkeypatch)
    if change == "capacity":
        ctx.layers[0].state.load[1] = 1.
    if change == "non_native":
        ctx.board.native_easyeda=False
    if change == "terminal":
        ctx.layers[0].pmap.edge_kind_list[2] = 2
    if change == "layer":
        ctx.layers.append(deepcopy(ctx.layers[0]))
        ctx.layers[-1].index=1
        rows[8][1].layer=1
    if change == "disabled":
        ctx.options.global_selection=False
    assert select.select(ctx,rows) == {7:0, 8:0}
    assert not ctx.work_metrics.get("buses28")


def test_audit_rejects_unplaced_and_recycled_edges(monkeypatch):
    ctx,rows=setup_case(monkeypatch)
    assert select.select(ctx,rows) == {7:1,8:1}
    ctx.layers[0].paths[7]=rows[7][1].path
    ctx.layers[0].pmap.edge_mid_list[1]=(7.,5.)
    buses28.finish(ctx)
    assert ctx.work_metrics['members_kept28']==0
    assert ctx.work_metrics['full_buses28']==0



def test_residual_reconsideration_and_relay(monkeypatch):
    import pickle
    from queue import Queue
    from weaveengine.bounded import _Relay
    ctx,rows=setup_case(monkeypatch)
    ctx.events=_Relay(Queue())
    ctx.options.fluxo_residual=True
    assert select.select(ctx,rows)=={7:1,8:1}
    assert buses28.guidance(ctx,7,rows[7][0],0) is None
    ctx.layers[0].paths[7]=rows[7][0].path
    ctx.layers[0].paths[8]=rows[8][1].path
    buses28.finish(ctx)
    assert ctx.work_metrics['members_kept28']==1
    assert ctx.work_metrics['shared_buses28']==0
    events=[pickle.loads(ctx.events.messages.get_nowait()[1]) for _ in range(2)]
    assert events[0]['buses28']==1 and events[1]['full_buses28']==0
