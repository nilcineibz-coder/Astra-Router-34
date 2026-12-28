import numpy as np
from weaveengine import _core
from tests.test_collective16 import trace

def test_schedule_and_rejection_25():
    records=[]
    attempts=[]
    def reject(phase,edits,holes,widths):
        attempts.append(phase)
        return False
    ts=[trace(i,y) for i,y in enumerate([0.,.7,2.])]
    before,after,_,_=_core.humanize(
        ts,[],[],[np.empty((0,2,2))],[False,False,True,False,False,False],
        False,.2,.1,1e-6,lambda:True,lambda *args: True,reject,
        progress=lambda *args:records.append(args),organize=True,reconstruct=True,
        collective=True,collective_only=True,master=lambda *args: True,model25=5)
    assert before==after
    assert [r[1] for r in records if r[0]=='schedule25']==[0,1,2,3,4,5,7]
    assert any(r[0]=='master' and r[2]=='projecao' and r[3]>0 and not r[4] for r in records)
    assert 8 in attempts

def test_stage_clock_25():
    assert not _core.budget25(0,900,600,12)
    assert _core.budget25(1,900,600,12)
    assert not _core.budget25(7,900,95,96)

