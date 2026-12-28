import numpy as np
import pytest
from weaveengine import _core
from weaveengine.settings import Settings


def test_setting(tmp_path):
    path=str(tmp_path/"board.weaveengine.json")
    for on in (False,True):
        Settings(humanizacao_restricoes=on).save(path)
        assert Settings.load(path).humanizacao_restricoes is on


@pytest.mark.parametrize("enable,approve,locked,wall", [
    (False,True,False,False),(True,False,False,False),(True,True,False,False),
    (True,True,True,False),(True,True,False,True)])
def test_spacing(enable,approve,locked,wall):
    traces=[(i,0,i,.2,locked,False,[(0.,y-.6),(0.,y),(10.,y),(10.,y+.6)],(None,None),None)
            for i,y in enumerate([0.,.45,1.6])]
    gates=np.array([[[5.,.44],[5.,.46]]]) if wall else np.empty((0,2,2))
    edits=[]
    def commit(phase,lines,vias,widths):
        assert phase==6 and not vias and not widths
        edits.extend(lines)
        return approve
    before,after,phases,_=_core.humanize(traces,[],[],[gates],[False]*6,False,.2,0.,1e-5,
        lambda:True,lambda *args:True,commit,constrained=enable)
    assert bool(edits)==(enable and not locked and not wall)
    if edits and approve:
        assert after[10]<before[10] and after[8]==pytest.approx(before[8])
        assert edits[0][0]==1 and edits[0][1][1][1]>.45
    else:
        assert after==before


@pytest.mark.parametrize("arc", [False, True])
def test_shorter_without_new_bends(arc):
    path=[(0.,0.),(1.,1.),(4.,1.),(5.,0.)]
    traces=[(3,0,3,.2,False,False,path,(None,None),None)]
    before,after,_,_=_core.humanize(traces,[],[],[np.empty((0,2,2))],[False]*6,arc,.2,0.,1e-5,
        lambda:True,lambda *args:True,lambda *args:True,constrained=True)
    assert (after[8]<before[8])== (not arc)
    assert after[1]==before[1]
