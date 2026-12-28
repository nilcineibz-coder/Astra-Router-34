import pytest
from weaveengine._core import harmonic_field
from weaveengine.execution import RunControl, RunLimits, verified_connectivity
from weaveengine.plan.harmonic import sweep
from weaveengine.plan.regional import improves
from weaveengine.io.dsn import Design
from weaveengine.settings import Settings
from weaveengine.fabrication import assess_result
from tests.test_signal_bridge import prepared


def row(index=0, start=(0,), end=(3,), sites=()):
    return (index,[(0.,0.),(1.,0.),(2.,0.),(3.,0.),(1.,1.),(0.,1.)],
            [(0,1,5),(1,2,5),(2,3,5),(1,4,5)], [2,0,0,2,0,1], start,end,sites,1.)


def field(rows):
    return harmonic_field(rows,.4,4.,lambda:None)


def test_branch_gradient():
    p,steps,links=field([row()])
    assert p[0][4]>p[0][1] and set(p[0])=={1,2,4}
    assert field([row()])==(p,steps,links)


def test_no_implicit_layer_change():
    assert not field([row(end=()),row(2,start=())])[0]
    p,_,n=field([row(end=(),sites=[1]),row(2,start=(),sites=[1])])
    assert set(p)=={0,2} and n==1
    assert not field([row(end=(),sites=[-1]),row(2,start=(),sites=[1])])[0]


@pytest.mark.parametrize("approve",[False,True])
def test_recover_only_after_audit(approve):
    ctx,b=prepared(2)
    before=verified_connectivity(b)
    design=Design("check",ctx.board,net_ids={"bus_x":7})
    def audit(item):
        assert assess_result(design,item,Settings(fabrication_profile="original"),(.2,.2))[0].ok
        return approve
    saved=[]
    q=sweep(b,ctx.options,{},RunControl(RunLimits(30,100,0)),audit,lambda _:None,saved.append)
    assert verified_connectivity(b)==before
    assert q.stats['harmonic']['guided']>0
    assert bool(saved)==approve
    assert improves(before,verified_connectivity(q))==approve
    if approve:
        from weaveengine import router
        router._adopt(ctx,q.kept)
        restored=router._draft(ctx,*router._realize(ctx))
        assert verified_connectivity(restored)==verified_connectivity(q)


@pytest.mark.parametrize("fail_first", [True, False])
def test_retry_only_on_failure(monkeypatch, fail_first):
    from weaveengine.plan import signal_bridge
    ctx,b=prepared(2)
    raw=signal_bridge._search
    def first(live,*args,**kwargs):
        mode=live.options._harmonic_run
        if fail_first and not mode[2]:
            mode[0]["maps"]+=1
            return None
        return raw(live,*args,**kwargs)
    monkeypatch.setattr(signal_bridge,'_search',first)
    q=sweep(b,ctx.options,{},RunControl(RunLimits(30,100,0)),lambda _:True,lambda _:None,retry=True)
    report=q.stats['harmonic']
    assert report['accepted'] and bool(report['guided'])==fail_first
    assert bool(report['proposals'])==fail_first
