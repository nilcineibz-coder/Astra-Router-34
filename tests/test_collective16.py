import numpy as np
import pytest
from weaveengine import _core


def trace(i, y):
    return (i, 0, i, .2, False, False, [(0., y), (1., y+1.), (6., y+1.), (7., y)], (None, None), None)


@pytest.mark.parametrize("approve", [False, True])
def test_collective16_accepts_only_after_group_audit(approve):
    ts = [trace(i,y) for i,y in enumerate([0., .7, 2.])]
    groups = []
    def audit(phase, edits, holes, widths):
        assert phase == 7 and edits and not holes and not widths
        for i,p in edits:
            assert (p[0],p[-1]) == (ts[i][6][0],ts[i][6][-1])
        groups.append(edits)
        return approve
    before,after,phases,_ = _core.humanize(
        ts, [], [], [np.empty((0,2,2))], [False,False,True,False,False,False],
        False,.2,.1,1e-6,lambda: True,lambda *args:True,audit,
        organize=True,reconstruct=True,collective=True,collective_only=True)
    assert groups
    assert phases[0][2] == int(approve)
    if approve:
        assert after[10] < before[10]
    else:
        assert before == after


def test_collective16_no_cross_layer_bus():
    ts = [list(trace(i,y)) for i,y in enumerate([0.,.7,2.])]
    ts[1][1]=1
    before,after,phases,_ = _core.humanize(
        list(map(tuple, ts)), [], [], [np.empty((0,2,2))]*2, [False,False,True,False,False,False],
        False,.2,.1,1e-6,lambda:True,lambda *args:True,lambda *args:pytest.fail(),
        organize=True,reconstruct=True,collective=True,collective_only=True)
    assert before == after and phases[0][1] == 0


@pytest.mark.parametrize("blocked", [True, False])
def test_collective16_via_anchor_and_drill_veto(blocked):
    # The upper via is fixed. A small vertical shift straightens the lower lead.
    t=(0,0,1,.2,False,False,[(0.,.08),(2.,0.)],(None,None),None)
    holes=[(1,1,(0.,.08),.3,False),(2,2,(-2.,0.),.3,True)]
    saved=[]
    def preview(*args):
        return not (blocked and len(args)==6)
    def commit(phase,edits,moves,widths):
        assert moves==[(1,(0.,0.))]
        assert edits[0][1][0]==moves[0][1]
        saved.extend(moves)
        return True
    _core.humanize([t],holes,[],[np.empty((0,2,2))],
        [False,False,False,False,True,False],False,.2,.1,1e-6,
        lambda:True,preview,commit,organize=True,reconstruct=True,
        collective=True,collective_only=True)
    assert bool(saved) != blocked
