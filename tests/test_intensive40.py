import pytest
from collections import Counter
from shapely.geometry import box
from tests.test_easyeda_physical import board_result,pad
from weaveengine.settings import Settings
from weaveengine.board import Obstacle,Rules
from weaveengine.intensive40 import run,workers,apply
from weaveengine.resources import MemoryInfo
from weaveengine.manual30 import ManualEditor
from weaveengine.execution import verified_connectivity, connection_counts
from weaveengine.layer_policy import LayerConstraint

def case(extra=(),wall=False):
    pads=[pad(0,3,8,.38,0),pad(1,19,8,.38,0),*extra]
    d,r=board_result(pads,{},{},rules=Rules(.2,.2,via_diameter=.65,via_drill=.3))
    if wall:
        r.board.obstacles.append(Obstacle(box(9,5,12,11),-1,layers=frozenset({0})))
    r.stats.update(routed=0,connections=len(pads)-1,final_drc_ok=True,final_accepted=True)
    return d,r,Settings(recuperacao_local=True),(.2,.3)

@pytest.mark.parametrize("wall",[False, True])
def test_accepted_only_after_witness_and_fab_audit(wall):
    cp=case(wall=wall)
    logs=[];saved=[]
    result=run(cp,15,saved.append,logs.append,lambda:False,parallel=2,push=False)
    assert logs[-1]["valid"]==1 and len(saved)==1,logs
    assert result[1].stats['final_drc_ok'] and not cp[1].polylines
    assert connection_counts(verified_connectivity(result[1]))==(1,1)

def test_resolve_in_sequence():
    cp=case([pad(2,11,14,.38,0)])
    logs=[];saved=[]
    run(cp,15,saved.append,logs.append,lambda:False,parallel=1)
    assert [r[1].stats['routed'] for r in saved]==[1,2]
    assert len(saved[0][1].polylines)==1
    assert [k['stage'] for k in logs if k['stage'] in ('accepted','target')]==['target','accepted']*2

def test_no_write_if_stopped_or_invalid():
    cp=case()
    logs=[];saved=[]
    assert run(cp,5,saved.append,logs.append,lambda:True) is cp
    assert not saved and logs[-1]['reason']=='parada'
    cp[1].stats['final_drc_ok']=False
    with pytest.raises(ValueError):
        run(cp,5,saved.append,logs.append,lambda:False)
    assert not saved

def test_bounded_resources():
    assert workers(3,MemoryInfo(16*1024**3,1*1024**3,'test'))==1
    assert workers(3,MemoryInfo(16*1024**3,3*1024**3,'test'))==2
    assert workers(3,MemoryInfo(16*1024**3,10*1024**3,'test'))==3
    assert workers(3,MemoryInfo())==1

def test_reserved_layer_and_wrong_neck_are_rejected():
    editor=ManualEditor(*case())
    with pytest.raises(ValueError):
        apply(editor,0,dict(lines=[(2,.2,[(3,8),(19,8)])],vias=[],moves={}))
    with pytest.raises(ValueError):
        apply(editor,0,dict(lines=[(0,.1,[(3,8),(19,8)])],vias=[],moves={}))
    assert not editor.result.polylines
