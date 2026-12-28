import numpy as np
import pytest
from weaveengine import _core
from weaveengine.execution import RunControl, RunLimits
from weaveengine.realize.humanize import humanize_result
from weaveengine.settings import Settings
from tests.test_easyeda_physical import board_result


def test_parallel_transaction_sees_only_the_new_group(monkeypatch):
    lines = {1: [(2.,5.),(3.,6.),(18.,6.),(19.,5.)],
             2: [(2.,6.),(3.,7.),(18.,7.),(19.,6.)]}
    d,r = board_result([], lines, {1:0,2:1})
    r.stats["_finish_gates"]=(np.empty((0,2,2)),)
    def simulate(*args,master,**kwargs):
        first = (1,[(2.,5.),(4.,7.),(17.,7.),(19.,5.)],.2)
        second = (2,[(2.,6.),(4.,8.),(17.,8.),(19.,6.)],.2)
        assert not master([first],[])
        assert master([first,second],[])
        master()
        assert not master([first],[])
        master()
        return (),(),[],[]
    monkeypatch.setattr(_core,"humanize",simulate)
    control = RunControl(RunLimits(10,100,10))
    control.stop_search()
    out=humanize_result(r,d,Settings(),(.2,.3),control,lambda _:False,
                        lambda _:pytest.fail(),lambda _:None,reconstruct=True)
    assert out.polylines==lines


@pytest.mark.parametrize("approved", [True,False])
def test_master17_compensation_and_rollback(approved):
    ts=[(i,0,i,.2,False,False,[(0.,y),(24.,y)],(None,None),None)
        for i,y in enumerate([0.,3.])]
    for i in range(16):
        x=50.+i*10
        ts.append((i+2,0,99,.2,True,False,[(x,0.),(x+1,1.),(x+1,6.),(x+2,7.)],(None,None),None))
    calls=[]
    def commit(phase, edits, holes, widths):
        assert phase==8
        for i,p in edits:
            assert i in (0,1)
            assert (p[0],p[-1])==(ts[i][6][0],ts[i][6][-1])
        calls.append(phase)
        return approved
    before,after,phases,_=_core.humanize(ts,[],[],[np.empty((0,2,2))],
        [False,False,True,False,False,False],False,.2,.1,1e-6,
        lambda:True,lambda *args:False,commit,organize=True,reconstruct=True,
        collective=True,collective_only=True,master=lambda *args:True)
    assert calls
    if approved:
        assert after[11]>before[11] and after[1]>before[1]
    else:
        assert before==after
