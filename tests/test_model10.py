from types import SimpleNamespace
import pytest
from weaveengine import _core
from weaveengine.board import Board, Pad, Rules
from weaveengine.bounded import _empty
from weaveengine.execution import verified_connectivity,connection_counts
from weaveengine.settings import Settings
from weaveengine.plan.access import recover


def test_nominal_first_and_no_width_permission():
    assert _core.access_route((0.,0.),[(1.,0.)],.5,.2,2.,lambda _: True)[0][0]==.5
    assert not _core.access_route((0.,0.),[(1.,0.)],.5,.5,2.,lambda parts:parts[0][0]<.5)


def test_projection_interior_and_no_loop():
    result=[]
    _core.access_jobs([(1,1,1,(0.,1.)),(2,2,2,(50.,0.))],[(2,[(-10.,0.),(50.,0.)])],
                      .5,.2,2.,lambda _: True,lambda i,p:result.append((i,p)))
    assert len(result)==1 and result[0][1][0][1][-1]==(0.,0.)


@pytest.mark.parametrize("permit",[False,True])
def test_recovery_is_transactional(permit):
    b=Board.rectangle(20,20,Rules(.5,.2,protect_class_widths=True,escape_widths={1:.23}),layers=["A","B"])
    b.native_easyeda=True
    b.net_names={1:"test",2:"keep"}
    b.pads=[Pad.rect(i,x,y,.55,.25,net,layers=frozenset([0])) for i,(x,y,net) in
            enumerate([(5,6,1),(6.5,6,1),(5,6.5,2),(5,5.5,2)])]
    base=_empty(b)
    before=verified_connectivity(base)
    settings=Settings(fabrication_profile="jlcpcb",recuperacao_local=True)
    trial,g=recover(base,before,None,settings,SimpleNamespace(can_search=lambda:True),
                    lambda item:permit,lambda e:None)
    assert not base.polylines and not base.wire_net and not b.rules.net_drawn
    assert (trial is base)==(not permit)
    if permit:
        assert connection_counts(g)[0]>connection_counts(before)[0]
        assert all(.23<=n["width_mm"]<.5 for n in trial.stats["local_necks"].values())
