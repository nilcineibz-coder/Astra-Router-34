from types import SimpleNamespace as NS
import numpy as np
from weaveengine import _core
from weaveengine.plan import select as selector

def test_reservation_in_selection(monkeypatch):
    monkeypatch.setattr(selector,"cross_count",lambda *a:0)
    state=NS(load=np.zeros(2),cap=np.ones(2))
    ctx=NS(board=NS(native_easyeda=True), params=NS(lambda_conf=5.,restarts=1),
           options=NS(fluxo_residual=True),seed=1,work_metrics={},
           layers=[NS(pmap=NS(num_edges=2),state=state)],conns={1:NS(weight=1.),2:NS(weight=1.)})
    def path(g,score):
        return NS(layer=0,path=NS(gates=[g]),score=score)
    cands={1:[path(0,1.),path(1,1.2)],2:[path(0,1.)]}
    assert selector.select(ctx,cands)=={1:1,2:0}
    assert ctx.work_metrics['escape_reservations21']>0
    ctx.board.native_easyeda=False
    ctx.work_metrics.clear()
    selector.select(ctx,cands)
    assert not ctx.work_metrics

def test_middle_bottleneck():
    a=list(range(13))
    b=[*range(13,19),6,*range(19,25)]
    costs,exits,gates=_core.reserve21([[a],[b]],[[1.],[1.]],[1.,1.],[1.]*25,[0.]*25,5.)
    assert exits==0 and gates==1 and costs[0][0]>0

def test_reverse_preserves_witnesses():
    job=(4,7,(20,30),(20,30),'contact')
    groups=[(7,[[20,23],[30]])]
    assert _core.rescue21(job,groups,(0,0),(1,0),10)==(4,7,(20,30),(30,20),'contact')
    assert _core.rescue21((*job[:-1],'plane'),groups,(0,0),(1,0),10) is None

