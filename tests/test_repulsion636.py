"""Native repulsion, legacy defaults and operator-facing controls."""
import pytest
from tests.test_configuration_tab import app
from weaveengine.settings import Settings
from weaveengine.board import Board, Pad, Component
from weaveengine.plan.context import Context, Options
from weaveengine.plan.repulsion import prepare
from weaveengine.router import _layers
from weaveengine.topo.search import route

def build(y=13):
    b = Board.rectangle(60., 40.)
    b.native_easyeda = True
    def pin(x,y):
        i=len(b.pads)
        b.pads.append(Pad.circle(i,x,y,0.11,0 if i<2 else i))
    pin(2,y)
    pin(58,y)
    for i in range(10):
        for x,z in [(25.5+i,16),(25.5+i,6),(25,6.5+i),(35,6.5+i)]:
            pin(x,z)
    pin(30,36)
    pin(30,39)
    b.components=[Component("A",x=30,y=11,pads=list(range(2,42))),Component("B",x=30,y=37.5,pads=[42,43])]
    for x in range(5,60,5):
        for yy in (9,13,21,26,31):
            if x in (25,35) and yy<16:continue
            b.add_keepout([(x-.1,yy-.1),(x+.1,yy-.1),(x+.1,yy+.1),(x-.1,yy+.1)])
    return b

def trial(b,backend,weight):
    ctx=Context(b,_layers(b,1,backend),[(0,0,1)],options=Options(repulsao_peso=weight,repulsao_alcance_mm=16.),workers=1)
    prepare(ctx)
    layer=ctx.layers[0]
    r=route(layer.pmap,layer.state,0,1)
    return r,layer.pmap.edge_mid[list(r.gates)]

@pytest.mark.parametrize('backend',['rust','python'])
def test_field_takes_the_open_lane(backend):
    b=build()
    a,plain=trial(b,backend,0.)
    c,avoid=trial(b,backend,2.)
    def crossing(points):
        return points[(points[:,0]>25)&(points[:,0]<35),1]
    assert len(crossing(plain)) and all(6<y<16 for y in crossing(plain))
    assert len(crossing(avoid)) and all(26<y<36 for y in crossing(avoid))
    assert c.length>a.length


@pytest.mark.parametrize('backend',['rust','python'])
def test_field_restore_and_zero(backend):
    from weaveengine.plan.repulsion import inactive, search_cost
    b=build()
    layers=_layers(b,1,backend)
    events=[]
    ctx=Context(b,layers,[],options=Options(repulsao_mostrar=True),events=events.append)
    pm=layers[0].pmap
    def search():
        return route(pm,layers[0].state,0,1)
    baseline=search()
    prepare(ctx)
    assert baseline.steps==search().steps and baseline.cost==search().cost
    assert [e["type"] for e in events]==["repulsion_field","repulsion_heat"]
    assert any(events[1]["bins"])
    ctx.options.repulsao_peso=2.
    first=pm._repulsion[0].tobytes()
    prepare(ctx)
    assert first==pm._repulsion[0].tobytes()
    assert pm._repulsion[0].max()<=1
    with inactive():
        assert baseline.cost==search().cost
    assert baseline.cost!=search().cost
    field=search_cost(pm,None,2,6,None,None)
    assert not field[list(route(pm,layers[0].state,2,6).gates)].any()
    assert search_cost(pm,{0:3.},2,6,None,None)[0]==field[0]+3.


def test_profiles_and_legacy(app,tmp_path):
    from weaveengine.app import SettingsDialog,QTabWidget
    from weaveengine.resume import verify_resume, stamp_resume
    path=tmp_path/'settings.json'
    path.write_text('{}')
    old=Settings.load(path)
    assert old.repulsao_peso==0.
    editor=SettingsDialog(old,str(path))
    tabs=editor.findChild(QTabWidget)
    assert sum(tabs.isTabVisible(i) for i in range(tabs.count()))==7
    editor.advanced.setChecked(True)
    assert all(tabs.isTabVisible(i) for i in range(tabs.count()))
    from PySide6.QtWidgets import QPushButton
    for name in ("fanout_to_planes", "repulsao_peso", "recuperacao_local", "acabamento"):
        editor.findChild(QPushButton, "apply_"+name).click()
    integrated = editor.settings()
    assert integrated.fanout_plano_orfaos and integrated.saidas_alternativas
    assert integrated.acabamento and integrated.humanizacao and integrated.recuperacao_local
    assert integrated.repulsao_peso == 1 and integrated.balanceamento_camadas
    editor.writers["routing_mode"]("short")
    assert editor.settings().repulsao_peso == 0
    editor.writers["routing_mode"]("complete")
    editor.writers["repulsao_mostrar"](True)
    editor.writers["proteger_planos"](True)
    editor.writers["fanout_reach"](3.)
    assert 'up to 6 mm' in editor.radius_note.text()
    assert 'Protecting' in editor.option_warnings['repulsao_peso'].text()
    cfg=editor.settings()
    cfg.save(path)
    assert cfg==Settings.load(path)
    assert cfg.repulsao_peso==1 and cfg.campo_congestionamento and cfg.balanceamento_camadas
    assert not cfg.relaxamento_congestionado
    state=stamp_resume({},None,path,cfg)
    cfg.repulsao_mostrar=False
    verify_resume(path,cfg,state)
    cfg.repulsao_peso=0
    with pytest.raises(ValueError,match='have changed'):
        verify_resume(path,cfg,state)
    editor.deleteLater()


def test_fanout_unchanged():
    from tests.test_easyeda_orphans import plane_board,route as run
    from shapely.geometry import box
    for weight in (0.,1.):
        b=plane_board([(4,5,1),(5,6,1),(11,5,0)],[(1,box(2,2,8,9))])
        b.native_easyeda=True
        result=run(b,fanout_reach=4,repulsao_peso=weight)
        assert result.stats["fanout"]==1 and not result.stats["plane_left"]
        assert not result.violations


@pytest.mark.parametrize("count", [2, 4, 6])
def test_smd_is_layer_local_and_through_pad_reaches_all(count):
    board = Board.rectangle(20., 20.)
    board.native_easyeda = True
    board.layers = [f"L{i}" for i in range(count)]
    board.pads = [Pad.circle(0, 5, 5, 0.5, layers=frozenset({0}))]
    for through in (False, True):
        if through:
            board.pads.append(Pad.circle(1, 12, 12, 0.5))
        rows = []
        ctx = Context(board, _layers(board, 1, "rust"), [], events=rows.append)
        prepare(ctx)
        assert len(rows) == count
        assert rows[0]["s95"] > 0
        assert all((row["s95"] > 0) == through for row in rows[1:])


@pytest.mark.parametrize("backend", ["python", "rust"])
def test_resumed_route_rebuilds_the_field(backend):
    from tests.conftest import demo_board
    from weaveengine.router import route_board
    board = demo_board()
    board.native_easyeda = True
    opts = Options(core_backend=backend, portfolio=1, repulsao_peso=1., repulsao_mostrar=True)
    snapshots = []
    resume = None
    for _ in range(2):
        seen = []
        result = route_board(board, options=opts, events=seen.append, workers=1, resume=resume)
        assert not result.violations
        resume = result.kept
        assert resume is not None
        snapshots.append([e["bins"] for e in seen if e["type"] == "repulsion_heat"])
    assert snapshots[0] and snapshots[0] == snapshots[1]
