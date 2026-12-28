import numpy as np
import pytest
from weaveengine._core import ResidualFlow
from weaveengine.plan.context import Options, Context
from weaveengine.plan import residual
from weaveengine.settings import Settings
from weaveengine.router import route_board, _layers
from tests.conftest import demo_board


def test_critical_cut_and_undo():
    f=ResidualFlow(.4)
    f.register(1,1.,[(1.,[(0,[0,1])]),(1.,[(0,[0,2])])])
    f.register(2,1.,[(1.,[(0,[0])]),(1.,[(0,[3])])])
    cap=np.ones(5)
    load=np.zeros(5)
    arr=cap,load,np.zeros((5,2)),np.zeros(5,dtype=np.int64)
    f.reset([1,2])
    assert f.refresh([arr])==(2,4,4,1,1)
    def prices(w):
        p=np.zeros(5)
        f.add(0,w,1.,arr,p)
        return p
    cost=prices(2)
    assert cost[0]>cost[1]==cost[2]>cost[3]==0
    assert prices(1)[1]==0 and prices(1)[0]<cost[0]
    assert cost[0]==f.charge(2,0,[0],cap,load)
    f.waiting(1,False)
    assert not prices(2).any()
    f.waiting(1,True)
    assert np.array_equal(prices(2),cost)
    load[0]=1
    assert prices(2)[0]>cost[0]
    arr[2][0,0]=5
    assert prices(2)[0]==0
    assert cap.tolist()==[1.]*5


@pytest.mark.parametrize("backend",["python","rust"])
def test_detour(backend):
    from tests.test_repulsion636 import build
    from weaveengine.plan.candidates import plain_route
    b=build()
    ctx=Context(b,_layers(b,1,backend),[(0,0,1)],options=Options(core_backend=backend),workers=1)
    conn=ctx.conns[1]
    orig=plain_route(ctx,conn)
    l=ctx.layers[orig.layer]
    target=max((g for g in orig.gates if l.pmap.edge_kind[g]==0),key=lambda g:-abs(l.pmap.edge_mid[g,0]-30))
    f=ctx._flow=ResidualFlow(.4)
    f.register(2,l.state.cap[target]*4,[(1.,[(orig.layer,[target])])])
    f.reset([1,2])
    f.refresh([residual.arrays(t.pmap,t.state) for t in ctx.layers])
    assert target not in plain_route(ctx,conn).gates
    f.waiting(2,False)
    assert orig.gates==plain_route(ctx,conn).gates


@pytest.mark.parametrize("backend",["python","rust"])
def test_route_and_resume(backend):
    b=demo_board()
    b.native_easyeda=True
    opts=Options(core_backend=backend,portfolio=1,fluxo_residual=True,repulsao_peso=1.)
    q=route_board(b,options=opts,workers=1)
    assert not q.violations
    assert q.stats['algorithm_work']['flow_paths']>0
    q2=route_board(b,options=opts,workers=1,resume=q.kept)
    assert not q2.violations


def test_disabled_and_non_native():
    for native in (False, True):
        def run(on):
            b=demo_board()
            b.native_easyeda=native
            return route_board(b,options=Options(portfolio=1,fluxo_residual=on),workers=1)
        a=run(False)
        assert 'flow_paths' not in a.stats.get('algorithm_work', {})
        if not native:
            assert a.polylines==run(True).polylines


def test_configuration(tmp_path):
    for on in (True,False):
        p=str(tmp_path/'board.weaveengine.json')
        Settings(fluxo_residual=on).save(p)
        assert Settings.load(p).options().fluxo_residual is on


def test_rotating_budget_and_layer_change():
    f=ResidualFlow(.4)
    f.reset(list(range(1,13)))
    assert not f.probes(4)
    assert f.probes(5)==list(range(1,9))
    assert f.probes(10)==[9,10,11,12,1,2,3,4]
    f.register(1,1.,[(1.,[(0,[0]),(1,[1])])])
    arr=np.ones(3),np.zeros(3),np.zeros((3,2)),np.array([0,0,2],dtype=np.int64)
    f.refresh([arr,arr])
    for layer in (0,1):
        pen=np.ones(3)
        f.add(layer,2,1.,arr,pen)
        assert pen[layer]>1 and pen[1-layer]==1 and pen[2]==1


def test_resume_settings(tmp_path):
    from weaveengine.resume import stamp_resume, verify_resume
    path=tmp_path/'pcb.dsn'
    path.write_text('board')
    s=Settings(fluxo_residual=False)
    state=stamp_resume({},None,path,s)
    state['resume_settings'].pop('fluxo_residual')
    verify_resume(path,s,state)
    s.fluxo_residual=True
    with pytest.raises(ValueError):
        verify_resume(path,s,state)


def test_update_only_when_new_pressure_pays_for_the_detour():
    f=ResidualFlow(.4)
    assert f.reconsider(0,[(10.,1.,1.),(10.,0.,0.)])==0
    assert f.reconsider(0,[(10.,1.,4.),(11.,0.,0.)])==1
    assert f.reconsider(0,[(10.,1.,4.),(15.,0.,0.)])==0
