"""Short deterministic smoke runs, independent of any stored EasyEDA design."""
import pytest
from tests.conftest import grid_board
from weaveengine.plan.context import Options
from weaveengine.router import route_board

@pytest.mark.parametrize("backend",["python","rust"])
@pytest.mark.parametrize("mode",["referencia","icm","historico","dirigida","conjunto","vias"])
@pytest.mark.parametrize("dense",[False,True])
def test_grid18(mode,backend,dense):
    b=grid_board(n=4,pitch=4.5 if dense else 10.)
    b.layers=["top","bottom"]
    b.native_easyeda=True
    for p in b.pads:
        p.net_id = min(p.net_id,15-p.net_id) if dense else p.net_id % 8
    opts=Options(core_backend=backend,portfolio=1,refine=False,fanout=False,
                 icm_marginal=mode in ("icm","conjunto","vias"),
                 historico_pct=3 if mode in ("historico","conjunto","vias") else 0,
                 amortecimento_rodadas=2 if mode in ("historico","conjunto","vias") else 0,
                 controle_vias_pct=30 if mode=="vias" else 0,
                 pendencias_dirigidas=mode in ("dirigida","conjunto","vias"))
    result=route_board(b,options=opts,workers=1,cost_overrides={"max_rounds":6})
    s=result.stats
    print(backend,dense,mode,s["routed"],s["connections"],s["ripup_rounds"],len(result.violations))
    assert s["routed"]>0
    assert not result.violations
