import numpy as np
import pytest
from weaveengine import _core
from weaveengine.settings import Settings
from weaveengine.plan.context import Options
from weaveengine.plan import checkpoint_fill
from types import SimpleNamespace as NS


def test_independent_alignment():
    x=np.array([0.,0.,2.,1.,1.,1.])
    y=np.array([-1.,1.,0.,0.,-1.,1.])
    edges=np.array([[0,1],[2,3],[4,5]],np.int64)
    mid=np.array([[0.,0.],[1.5,0.],[1.,0.]])
    base=np.full(3,0.4,np.float32)
    def delta(weight, parallel):
        field=_core.model03_flow(base,x,y,edges,np.zeros(3,np.int64),mid,[[0,2]],[],weight,parallel)
        return (field-base)*weight
    assert delta(1.,.8)[1]>delta(1.,.35)[1]>0
    assert np.allclose(delta(.5,.8),delta(2.,.8))
    assert not delta(1.,0.).any() and not delta(0.,.8).any()
    assert delta(1.,.8)[0]==0


def test_project(tmp_path):
    path=tmp_path/'test.json'
    settings=Settings(repulsao_paralelismo=1.3)
    settings.save(path)
    assert Settings.load(path).repulsao_paralelismo==1.3
    settings.repulsao_paralelismo=2.1
    with pytest.raises(ValueError):
        settings.validate()


def test_late_review_before_stagnation(monkeypatch):
    opts=Options(managed_recovery=True, regional_recovery=True,post_commit_review=True)
    live=NS(options=opts,variant=0,rounds=1)
    parent=NS(runtime=NS(commands={'fill_best':(4,'source')},workers={0:(1,1)}))
    def capture(ctx, parent, best):
        assert best==(4,'source')
        ids,causes=parent.manager.jobs({1:[[1,2],[3],[4]],2:[[5],[6]]},{1},[(3,'clearance_or_keepout'),(5,'')],3)
        assert ids==[3] and causes['post_commit']==1
        parent.seen=True
        return True
    monkeypatch.setattr(checkpoint_fill,'managed_trial',capture)
    checkpoint_fill.try_fill(live,parent)
    assert parent.seen


def test_one_end_would_bridge_an_isolated_same_net_pad():
    from tests.test_easyeda_physical import board_result, pad
    from weaveengine.execution import verified_connectivity
    from weaveengine.fabrication import assess_result
    from weaveengine.realize.safe_teardrops import decorate
    pads = [pad(0,4,5,.8,0), pad(1,18,5,.8,0), pad(2,4.8,5.45,.1,0)]
    design, result = board_result(pads, {10:[(4,5),(18,5)]}, {10:0})
    result.wire_pads[10] = (0,1)
    settings = Settings(fabrication_profile="original")
    def assess(item):
        return assess_result(design,item,settings,(.2,.3))
    finished = decorate(result,settings,(.2,.3),assess)
    report = finished.stats["teardrop_report"]
    assert report["full"] == report["omitted"] == 1
    assert report["omitted_at"][0]["reason"] == "connectivity_change"
    assert verified_connectivity(finished) == verified_connectivity(result)
    assert not result.teardrops and assess(finished)[0].ok
