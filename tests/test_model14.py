"""Incremental decisions on live topology, independent of the production board."""
import pytest
import numpy as np
from tests.conftest import demo_board
from tests.test_repulsion636 import build
from weaveengine._core import Drawing, incremental_choice
from weaveengine.router import route_board, _layers
from weaveengine.plan import incremental
from weaveengine.plan.context import Context, Options
from weaveengine.plan.candidates import plain_route
from weaveengine.settings import Settings


def test_prefer_smooth_without_overriding_a_costly_detour():
    def path(y):
        return [((0.,0.),3.,0.,[]),((1.,y),3.,0.,[]),((2.,0.),3.,0.,[])]
    assert incremental_choice(0, [(1.,path(1)),(1.,path(0))],1.,.4)==1
    assert incremental_choice(0, [(1.,path(1)),(2.,path(0))],1.,.4)==0
    assert incremental_choice(1, [(1.,path(0)),(1.,path(0))],1.,.4)==1


def test_no_transfer_of_faults():
    def score(w,n):
        return Drawing(n,[],0,.4,[(0,'clearance',[w],.05)])
    assert not score(2,0).improves(score(1,2))
    assert score(1,0).improves(score(1,2))


@pytest.fixture(params=['python','rust'])
def ctx(request):
    board=build()
    backend=request.param
    c=Context(board,_layers(board,1,backend),[(0,0,1)],options=Options(
        core_backend=backend,geometria_incremental=True), workers=1)
    direct=plain_route(c,c.conns[1])
    assert c.commit(c.conns[1],direct)
    layer=c.layers[direct.layer]
    gate=min((g for g in direct.gates if layer.pmap.edge_kind[g]==0),
             key=lambda g:abs(layer.pmap.edge_mid[g,0]-30))
    # Simulate a contested passage in the test map only.
    layer.state.cap[gate]=0.
    c.rounds=4
    return c


def test_open_passage(ctx):
    before=ctx.violations()
    assert before>0
    assert incremental.run(ctx)
    assert not ctx.unrouted and ctx.violations()<before
    from weaveengine.router import _realize
    assert not _realize(ctx)[1]


def test_restore_on_failure(ctx,monkeypatch):
    from weaveengine.plan import path
    state=ctx.layers[0].state
    steps=state.path_array(1).copy()
    load=state.load.copy()
    queues={g:list(state.gate_order[g]) for g in state.path_gates(1)}
    monkeypatch.setattr(path,'find',lambda *args,**kw:None)
    assert not incremental.run(ctx)
    assert not ctx.unrouted
    state=ctx.layers[0].state
    assert np.array_equal(steps,state.path_array(1))
    assert (load==state.load).all()
    assert queues=={g:list(state.gate_order[g]) for g in state.path_gates(1)}


@pytest.mark.parametrize('backend',['python','rust'])
def test_model14_resume_and_bypass(backend):
    def run(native,on,resume=None):
        b=demo_board()
        b.native_easyeda=native
        return route_board(b,options=Options(core_backend=backend,portfolio=1,
            geometria_incremental=on,fluxo_residual=True),workers=1,resume=resume)
    result=run(True,True)
    assert result.complete and not result.violations
    assert not run(True,True,result.kept).violations
    assert run(False,True).polylines==run(False,False).polylines


def test_settings(tmp_path):
    p=str(tmp_path/'options.json')
    for mode in (False,True):
        Settings(geometria_incremental=mode).save(p)
        assert Settings.load(p).geometria_incremental==mode
