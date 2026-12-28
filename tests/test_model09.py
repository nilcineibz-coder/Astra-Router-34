import numpy as np
import pytest
from weaveengine import _core

def run(weight=1.5, refuse=False, locked=False, layer=0, pair=False):
    events, edits = [], {}
    original = [(0.,0.),(3.,3.),(21.,3.),(24.,6.)]
    traces = [(1,0,1,.2,locked,False,original,(None,None),None)]
    if pair:
        traces.append((2,0,2,.2,locked,False,[(x,y+.6) for x,y in original],(None,None),None))
    def apply(phase,lines,vias,widths):
        if refuse: return False
        edits.update(lines)
        return True
    _core.humanize(traces,[],[([layer],[4.,1.,20.,2.]),([layer],[4.,9.,20.,10.])],
        [np.empty((0,2,2))],(False,False,True,False,False,False),False,.2,1.,.0001,
        lambda:True, lambda *args:True, apply, lambda *args:events.append(args),
        True,True,100.,(12.,2.,weight,.8))
    return [e for e in events if e[0]=='road'],edits,original

def test_medial_ridge_keeps_terminals_and_moves_pair():
    moves,edits,p=run(pair=True)
    assert moves and len(moves[0][2])==2
    assert edits[1][0]==p[0] and edits[1][-1]==p[-1]
    assert edits[1][1][1]>4.
    assert edits[2][1][1]-edits[1][1][1]==pytest.approx(.6)

@pytest.mark.parametrize('kw',[dict(weight=0.),dict(refuse=True),dict(locked=True),dict(layer=1)])
def test_no_illegal_moves(kw):
    moves,edits,_=run(**kw)
    assert not moves and not edits
