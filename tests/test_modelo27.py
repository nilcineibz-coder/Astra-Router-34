import numpy as np
import pytest
from weaveengine import _core

@pytest.mark.parametrize("approve",[False,True])
def test_pareto27_copper_transaction(approve):
    events=[]
    accepted=[]
    def audit(phase,edits,holes,widths):
        if not any(x[0]=="schedule25" and x[-1]=="regional26" for x in events):
            return False
        assert phase==8 and not holes and not widths
        for w,p in edits:
            assert w==10 and p[0]==(0.,0.) and p[-1]==(6.,0.)
        accepted.append(edits)
        return approve
    ts=[(10,0,2,.2,False,False,[(0.,0.),(2.,2.),(4.,2.),(6.,0.)],(None,None),None)]
    before,after,_,_=_core.humanize(ts,[],[],[np.array([[[3.,1.],[3.,3.]]])],
        [False,True,False,False,False,False],False,.2,.1,1e-6,lambda:True,
        lambda *args: True,audit,progress=lambda *args:events.append(args),
        organize=True,reconstruct=True,collective=True,collective_only=True,
        master=lambda *args:True,model25=27)
    assert accepted
    if approve:
        assert after[1]==0 and after[8]==6
        assert any(r[0]=='crossings' and r[1] for r in events)
    else:
        assert before==after
        assert not any(r[0]=='crossings' and r[1] for r in events)


    assert any(r[0]=="report27" and r[1]==27 for r in events)

