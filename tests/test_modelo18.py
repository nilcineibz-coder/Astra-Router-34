import json
from pathlib import Path
import numpy as np
import pytest
from tests.test_bounded_routing import board
from tests.test_regional_recovery import corridor
from weaveengine import _core, router
from weaveengine.settings import Settings
from weaveengine.plan.context import Options, Context, decompose
from weaveengine.plan.ripup import _rebound
from weaveengine.plan.cascade import recover, CascadeAdapter
from weaveengine.plan.path import find

def test_price_memory():
    p = _core.Negotiation18(4, 80., .03, .95, 2, .2)
    values = np.zeros(4)
    p.history(0, values, [(0,2)], p.step(100.,1.))
    p.history(0, values, [(0,1)], 3.)
    assert values[0] == pytest.approx(6*.95+3*1.25)
    p.history(0,values,[],3.)
    assert values[0] == pytest.approx((6*.95+3*1.25)*.95)
    _core.carry_history(values, [(1,(0.,1.,2.,3.),(2.,3.,0.,1.),12.),
                                 (2,(0.,1.,2.,3.),(0.,1.,2.,4.),12.)])
    assert list(values[1:]) == [12.,0.,0.]
    assert _core.marginal_excess(7.,1.,5.) == 1.
    assert p.price(5)>80
    assert p.price(2)==80

def test_config18(tmp_path):
    config = next(Path("R201").glob("*.json"), None)
    if config is None:
        pytest.skip("Private study configuration not distributed")
    from campaign15 import config_for,propose
    import optuna
    cfg=Settings.load(str(config))
    assert cfg.require_good_dfm and not cfg.relaxamento_congestionado
    cfg.validate()
    assert cfg.options().icm_marginal and cfg.options().pendencias_dirigidas
    path=str(tmp_path/'cfg.json')
    trial=optuna.create_study().ask()
    conf=config_for(cfg,propose(trial))
    conf.save(path)
    assert Settings.load(path).options().historico_pct==conf.historico_pct
    assert conf.require_good_dfm
    conf.decaimento_pct=101
    with pytest.raises(ValueError):
        conf.validate()

@pytest.mark.parametrize("backend", ["python","rust"])
@pytest.mark.parametrize("reject", [False,True])
def test_directed_and_rebound(backend,reject,monkeypatch):
    b=board()
    b.native_easyeda=True
    layers=router._layers(b,1,backend)
    ctx=Context(b,layers,decompose(b,layers)[0],options=Options(core_backend=backend,pendencias_dirigidas=True),workers=1)
    first,*others=ctx.conns.values()
    for c in others:
        assert ctx.commit(c,find(ctx,c,hard_cap=True))
    before=ctx.snapshot(portable=True,compact=True)
    for _ in range(2):
        ctx.rip(others[0].wire_id)
        ctx.layers[0].state.hist[0]=10.
        _rebound(ctx,before)
        assert ctx.layers[0].state.hist[0]==10.
        assert ctx.unrouted=={first.wire_id}
    if reject:
        monkeypatch.setattr(CascadeAdapter,"validate",lambda self,w:False)
    recover(ctx,set())
    assert len(ctx.unrouted)==int(reject)
    assert not CascadeAdapter(ctx).geometry().violations

@pytest.mark.parametrize("backend",["python","rust"])
@pytest.mark.parametrize("mode",["old","icm","history","directed","all"])
def test_rounds18(backend,mode):
    b,_,_=corridor(2)
    opts=Options(core_backend=backend,refine=False,vias=False,narrow=False,smooth=False,fanout=False,portfolio=1,
                 icm_marginal=mode in ("icm","all"),historico_pct=3 if mode in ("history","all") else 0,
                 amortecimento_rodadas=2 if mode in ("history","all") else 0,controle_vias_pct=20 if mode=="all" else 0,
                 pendencias_dirigidas=mode in ("directed","all"))
    result=router.route_board(b,options=opts, workers=1,cost_overrides={"max_rounds":5})
    assert not result.violations
    print(backend,mode,result.stats["routed"],result.stats["connections"],result.stats["ripup_rounds"])


def test_marginal_choice():
    from types import SimpleNamespace as Obj
    from weaveengine.plan.select import select
    ctx=Obj(board=Obj(native_easyeda=True), options=Options(icm_marginal=False),
            params=Obj(restarts=0,lambda_conf=1.),seed=0,conns={1:Obj(weight=1.)},
            layers=[Obj(pmap=Obj(num_edges=2),state=Obj(load=np.array([7.,0.]),cap=np.array([5.,5.])))])
    choices={1:[Obj(layer=0,path=Obj(gates=[g]),score=score) for g,score in enumerate([0.,2.])]}
    assert select(ctx,choices)=={1:1}
    ctx.options.icm_marginal=True
    assert select(ctx,choices)=={1:0}
    ctx.board.native_easyeda=False
    assert select(ctx,choices)=={1:1}

@pytest.mark.parametrize("backend",["python","rust"])
def test_periodic_restore_real_context(backend,monkeypatch):
    from weaveengine.plan import ripup
    b=board()
    b.native_easyeda=True
    layers=router._layers(b,1,backend)
    ctx=Context(b,layers,decompose(b,layers)[0],options=Options(core_backend=backend,vias=False,
                amortecimento_rodadas=2,historico_pct=4,controle_vias_pct=20),workers=1)
    for c in list(ctx.conns.values())[1:]:
        assert ctx.commit(c,find(ctx,c,hard_cap=True))
    assert len(ctx.unrouted)==1
    price=ctx.params.via_cost
    seen=[]
    def disturb(ctx,phase,n):
        if phase=="end" and ctx.rounds in (1,2):
            for c in list(ctx.conns.values()):
                if c.routed:
                    ctx.rip(c.wire_id)
            ctx.rebuild_barrier()
            assert len(ctx.unrouted)==4
        if phase=="start":
            seen.append(len(ctx.unrouted))
    token=ripup.round_probe.set(disturb)
    try:
        ripup.negotiate(ctx,5)
    finally:
        ripup.round_probe.reset(token)
    assert seen[:3]==[1,4,1]
    assert ctx.work_metrics["restarts18"]==1
    assert ctx.params.via_cost==price
    assert not ctx.unrouted
    assert not CascadeAdapter(ctx).geometry().violations
