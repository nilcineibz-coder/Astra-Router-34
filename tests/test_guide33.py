"""Smoke checks of the 30.8 policy and the opt-in 33 native route."""
import pytest

from weaveengine import router
from weaveengine.board import Board, Pad, Rules
from weaveengine.bounded import _counts, _quality_key
from weaveengine.execution import connection_counts, verified_connectivity
from weaveengine.plan.context import Options
from weaveengine.settings import Settings


def test_config33_keeps_legacy_defaults(tmp_path):
    old = tmp_path / "old.json"
    old.write_text("{}", encoding="utf-8")
    assert not Settings.load(str(old)).options().reconexao_dinamica33
    settings = Settings.new_project()
    settings.save(str(old))
    assert Settings.load(str(old)).options().reconexao_dinamica33


@pytest.mark.parametrize("backend", ["python", "rust"])
@pytest.mark.parametrize("active", [True, False])
def test_native_search33_and_quality_key(backend, active):
    board = Board.rectangle(30, 17, Rules(.2, .2), layers=["Top", "Bottom"])
    board.native_easyeda = True
    board.net_names = {0:"bus-A", 1:"bus-B"}
    board.pads = [Pad.circle(i,x,y,.5,net) for i,(x,y,net) in enumerate(
        [(3,4,0),(14,4,0),(23,5,0),(3,13,1),(25,13,1)])]
    opts = Options(core_backend=backend, reconexao_dinamica33=active, ordem_ligacoes="comp_star_v2")
    result = router.route_board(board, options=opts, workers=1)
    assert not result.violations
    assert connection_counts(verified_connectivity(result)) == (3,3)
    _counts(result)
    key = _quality_key(result,3,opts)
    assert key < _quality_key(result,2,opts)
    assert ("quality33" in result.stats) == active
    if active:
        assert result.stats["quality33"]["copper_mm"] > 0.
        assert result.stats["quality33"]["off5_pct"] <= 100.
    else:
        assert key == _quality_key(result,3)
    assert not hasattr(board, "_dynamic33")
