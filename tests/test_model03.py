import numpy as np
import pytest
from types import SimpleNamespace
from tests.test_repulsion636 import build
from tests.test_configuration_tab import app
from tests.test_layer_balance import board_with_throat
from weaveengine.settings import Settings
from weaveengine.router import _layers, _realize, _draft
from weaveengine.plan.context import Context, Options, decompose
from weaveengine.plan import repulsion, escape
from weaveengine.plan.candidates import generate_all
from weaveengine.plan.commit import commit_all
from weaveengine.plan.select import select
from weaveengine._core import model03_flow
from weaveengine.topo.search import route


def make(backend="rust", weight=1., model=True):
    b=build()
    rows=[]
    ctx=Context(b,_layers(b,1,backend),[(0,0,1)],workers=1,events=rows.append,
                options=Options(repulsao_peso=weight,repulsao_modelo03=model,repulsao_mostrar=True))
    repulsion.prepare(ctx)
    return ctx,rows


def test_project_and_image(tmp_path,app):
    from weaveengine.app import BoardView, SettingsDialog
    path=tmp_path/"project.json"
    editor=SettingsDialog(Settings(),str(path))
    assert editor.settings().repulsao_modelo03
    editor.writers["repulsao_modelo03"](False)
    editor.settings().save(path)
    assert not Settings.load(path).repulsao_modelo03
    ctx,events=make()
    v=BoardView()
    v.visible={0:True}
    v.heat[0]=events[1]["bins"]
    v.show_heat(0)
    assert len(v.heat_items)==1 and not v.heat_items[0].pixmap().isNull()
    v.close()


@pytest.mark.parametrize("backend",["rust","python"])
def test_model03_route_and_zero(backend):
    def trace(weight,model):
        ctx,ev=make(backend,weight,model)
        layer=ctx.layers[0]
        r=route(layer.pmap,layer.state,0,1)
        assert r is not None
        return r,layer.pmap.edge_mid[list(r.gates)]
    orig,_=trace(0,False)
    zero,_=trace(0,True)
    assert orig.steps==zero.steps and orig.cost==zero.cost
    alt,xy=trace(2,True)
    assert alt.length>zero.length
    assert not any((25<x<35 and 6<y<16) for x,y in xy)


def test_parallel_and_exemption():
    from weaveengine._core import gate_cost
    v=np.array([0.,0.,2.,1.,1.,1.])
    u=np.array([-1.,1.,0.,0.,-1.,1.])
    edges=np.array([[0,1],[2,3],[4,5]],np.int64)
    points=np.array([[0.,0.],[1.5,0.],[1.,0.]])
    kinds=np.zeros(3,np.int64)
    field=np.zeros(3,np.float32)
    def calc(paths):
        return model03_flow(field,v,u,edges,kinds,points,paths,[])
    flow=calc([[0,2]])
    assert flow[1]>flow[0]==flow[2]==0
    assert np.array_equal(flow,calc([[2,0]]))
    assert not calc([]).any()
    costs=gate_cost(np.ones(3,np.float32),np.ones(3,np.float32),points,kinds,1.,[(0.,0.)],1.,None)
    assert costs[0]==costs[2]==0 and 0<costs[1]<1


@pytest.mark.parametrize("n",[2,4,6])
@pytest.mark.parametrize("backend",["rust","python"])
def test_three_dimensional(n,backend):
    from weaveengine.io.dsn import Design
    from weaveengine.fabrication import assess_result
    from weaveengine.execution import verified_connectivity,connection_counts
    b=board_with_throat(n,True,True,"")
    opts=Options(core_backend=backend,repulsao_modelo03=True,repulsao_peso=1.,
                 balanceamento_camadas=True,vias=True,ordem_ligacoes="comp_star_v2",portfolio=1)
    layers=_layers(b,1,backend)
    ctx=Context(b,layers,decompose(b,layers)[0],options=opts,workers=1)
    repulsion.prepare(ctx)
    escape.prepare(ctx)
    c=generate_all(ctx)
    commit_all(ctx,c,select(ctx,c))
    repulsion.refresh(ctx)
    result=_draft(ctx,*_realize(ctx))
    design=Design("throat",b,net_ids={name:net for net,name in b.net_names.items()})
    measured,_=assess_result(design,result,Settings(fabrication_profile="original"),(.20,.20))
    assert measured.ok and not result.violations
    assert connection_counts(verified_connectivity(result))==(2,2)
    assert len(result.vias)==2
    if n>2:
        assert 1 not in result.wire_layer.values()




@pytest.mark.parametrize("backend", ["python","rust"])
def test_reopen_and_same_heat(backend):
    from tests.conftest import demo_board
    from weaveengine.router import route_board
    b=demo_board()
    b.native_easyeda=True
    cfg=Options(core_backend=backend,portfolio=1,repulsao_peso=1.,
                repulsao_modelo03=True,repulsao_mostrar=True,balanceamento_camadas=True)
    saved=None
    heats=[]
    for _ in range(2):
        events=[]
        result=route_board(b,options=cfg,events=events.append,workers=1,resume=saved)
        assert not result.violations
        saved=result.kept
        assert saved is not None
        heats.append([e["bins"] for e in events if e["type"]=="repulsion_heat"])
    assert heats[0] and heats[0]==heats[1]


def test_model03_fanout():
    from tests.test_easyeda_orphans import plane_board, route as run
    from shapely.geometry import box
    b=plane_board([(4,5,1),(5,6,1),(11,5,0)],[(1,box(2,2,8,9))])
    b.native_easyeda=True
    r=run(b,fanout_reach=4,repulsao_modelo03=True,repulsao_peso=1.)
    assert r.stats["fanout"]==1 and not r.stats["plane_left"] and not r.violations


def test_resume_identity(tmp_path):
    from weaveengine.resume import verify_resume,stamp_resume
    p=tmp_path/"board.dsn"
    p.write_bytes(b"same board")
    s=Settings()
    state=stamp_resume({},None,p,s)
    s.repulsao_mostrar=True
    verify_resume(p,s,state)
    s.repulsao_modelo03=False
    with pytest.raises(ValueError,match="have changed"):
        verify_resume(p,s,state)

