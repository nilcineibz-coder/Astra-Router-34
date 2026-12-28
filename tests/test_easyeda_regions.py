from shapely.geometry import Point
import pytest
from tests.test_easyeda_routing import named_plane_rows
from tests.test_easyeda_native_cases import make_design
from weaveengine.board import width_violation, Pad
from weaveengine.plan.fanout import copper_layers, FillGeometry, estimated_fills
from weaveengine.router import Result
from weaveengine.settings import Settings
from weaveengine.fabrication import assess_result


def region_board(tmp_path,bans,kind="PROHIBIT",rule=False):
    rows=named_plane_rows()
    rows.pop(("LINE","fixed"))
    rows["REGION","zone"]=dict(layerId=1,path=["R",60,65,25,30,0],
                               regionType=kind,prohibitType=bans)
    if rule:
        rows["RULE_SELECTOR",'["RULE_SELECTOR",["REGION","zone"]]']=dict(ruleKeyValue={"TRACK":"limit"})
        rows["RULE",'["RULE","TRACK","limit"]']=dict(ruleContext={"track":dict(isOpen=True,
            content=[dict(layerId=1,stroMin=12,stroDef=16,stroMax=18)])})
    return make_design(tmp_path,rows)


@pytest.mark.parametrize("bans,tracks,vias,pour",[
    (["TRACK"],True,False,True),(["VIA"],False,True,True),
    (["COPPER"],False,False,False),(["TRACK","VIA"],True,True,True),
    (["TRACK","COPPER"],True,False,False),(["FILL","COMPONENT"],False,False,True),
    (["unresolved"],True,True,False)])
def test_separate_regions(tmp_path,bans,tracks,vias,pour):
    design=region_board(tmp_path,bans)
    b=design.board
    p=Point(1.30,1.27)
    assert any(o.shape.covers(p) for o in b.obstacles_on(0))==tracks
    assert not any(o.shape.covers(p) for o in b.obstacles_on(1))
    assert any(g.covers(p) for g in b.no_via)==vias
    fill=FillGeometry(b,copper_layers(b,{},{},{}))
    assert estimated_fills(b,fill)[0][2].covers(p)==pour
    via=Pad.circle(200,p.x,p.y,b.rules.via_diameter/2,0,is_via=True)
    result=Result(b,[],{},{},{},{},[],[],[via])
    measure,_=assess_result(design,result,Settings(),(b.rules.clearance,b.rules.edge_clearance))
    assert bool(measure.vias_in_keepout)==vias


def test_width_region_is_not_a_keepout(tmp_path):
    design=region_board(tmp_path,[],"CONSTRAINT",True)
    b=design.board
    p=Point(1.30,1.27)
    assert not b.no_via and not b.obstacles
    assert not width_violation(b,0,p,.4)
    assert width_violation(b,0,p,.25) and width_violation(b,0,p,.51)
    assert not width_violation(b,1,p,.2)
    assert not width_violation(b,0,Point(.2,.2),.2)
    result=Result(b,[],{},{0:[(1.2,1.27),(1.4,1.27)]},{0:0},{0:0},[],[])
    measure,_=assess_result(design,result,Settings(),(b.rules.clearance,b.rules.edge_clearance))
    assert not measure.ok and any("zone" in err for err in measure.layer_policy_errors)
    from weaveengine.realize.drc import check
    assert any(v.kind=="region_width" for v in check(b,result.polylines,result.wire_net))


def test_missing_constraint_is_conservative(tmp_path):
    design=region_board(tmp_path,[],"CONSTRAINT")
    assert "zone" in design.dropped_wiring and design.board.no_via and design.board.obstacles


def test_native_scope_and_resume(tmp_path):
    from weaveengine.io.easyeda_project import read_project
    from weaveengine.io.easyeda_routing import ProjectBoard
    from weaveengine.resume import stamp_resume, verify_resume
    region_board(tmp_path,["TRACK"])
    name=tmp_path/"synthetic.epro2"
    rev,boards=read_project(name)
    source=ProjectBoard.select(str(name),boards[0].uid,rev)
    settings=Settings()
    saved=stamp_resume({},None,source,settings)
    verify_resume(source,settings,saved)
    saved.pop("region_semantics")
    with pytest.raises(ValueError,match="Iniciar do zero"):
        verify_resume(source,settings,saved)
