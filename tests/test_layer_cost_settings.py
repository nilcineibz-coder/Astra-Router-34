"""Operator controls for via limits and the price of routing on each layer."""
from types import SimpleNamespace

import pytest

from tests.test_router import two_layer_wall_board
from weaveengine.plan.context import Options
from weaveengine.resume import stamp_resume, verify_resume
from weaveengine.router import route_board
from weaveengine.settings import Settings
from weaveengine.topo.costs import CostParams
from weaveengine.topo.planar_map import PlanarMap


def test_via_cost_uses_the_effective_congestion_cap():
    pmap = SimpleNamespace(pad_centre={0: (0.0, 0.0), 1: (2.5, 0.0)})
    former = 1.7 * (10.0 * (10 * 2.5))
    defaults = CostParams.for_map(pmap, **Settings().cost_overrides(["F.Cu", "B.Cu"]))
    half = CostParams.for_map(pmap, **Settings(via_cost_factor=0.5).cost_overrides(["F.Cu", "B.Cu"]))
    assert defaults.via_cost == former
    assert half.via_cost == former / 2
    assert CostParams.for_map(pmap, cross_penalty=6.5, via_cost_factor=0.5).via_cost == 1.7 * 65.0 * 0.5
    assert CostParams.for_map(pmap, via_cost=12.25, via_cost_factor=0.5).via_cost == 12.25


def test_no_vias_when_the_limit_is_zero():
    board = two_layer_wall_board()
    settings = Settings(max_vias=0, workers=1)
    result = route_board(board, options=settings.options(), cost_overrides=settings.cost_overrides(board.layers), workers=1)
    assert result.stats["routed"] == 0 and not result.vias


def test_named_prices_reach_the_correct_planar_map(monkeypatch):
    board = two_layer_wall_board()
    calls = []
    original = PlanarMap.price_lengths

    def record(pmap, factor):
        calls.append(factor)
        return original(pmap, factor)

    monkeypatch.setattr(PlanarMap, "price_lengths", record)
    settings = Settings(layer_cost={"B.Cu": 1.5, "Removed": 2.0})
    with pytest.warns(UserWarning, match="Removed"):
        overrides = settings.cost_overrides(board.layers)
    assert overrides["layer_cost"] == {1: 1.5}
    route_board(board, options=Options(portfolio=1), cost_overrides=overrides, workers=1)
    assert calls == [1.0, 1.5]


@pytest.mark.parametrize("changes", [
    {"via_cost_factor": 0.04}, {"via_cost_factor": float("nan")},
    {"via_cost_factor": 5.1}, {"max_vias": -1}, {"max_vias": 13},
    {"max_vias": 3.0}, {"layer_cost": {"Top": 0.99}}, {"layer_cost": {"Top": 10.1}},
    {"layer_cost": {"Top": True}}, {"layer_cost": {"": 1.5}}, {"layer_cost": []},
])
def test_layer_cost_validation(changes):
    with pytest.raises(ValueError):
        Settings(**changes).validate()


def test_layer_controls_persist_and_old_json_loads_defaults(tmp_path):
    path = tmp_path / "settings.json"
    path.write_text('{"fabrication_profile":"original"}', encoding="utf-8")
    original = Settings.load(path)
    assert (original.via_cost_factor, original.max_vias, original.layer_cost) == (1.0, 4, {})
    original.via_cost_factor = 0.3
    original.max_vias = 0
    original.layer_cost = {"F.Cu": 1.5, "B.Cu": 2.25}
    original.save(path)
    assert Settings.load(path) == original


def test_old_checkpoints_use_the_defaults_but_reject_different_costs(tmp_path):
    dsn = tmp_path / "board.dsn"
    dsn.write_bytes(b"unchanged")
    settings = Settings()
    resume = stamp_resume({}, None, dsn, settings)
    assert {"via_cost_factor", "max_vias", "layer_cost"} <= resume["resume_settings"].keys()
    for field in ("via_cost_factor", "max_vias", "layer_cost"):
        del resume["resume_settings"][field]
    verify_resume(dsn, settings, resume)
    for change in ({"via_cost_factor": 0.5}, {"max_vias": 0}, {"layer_cost": {"Top": 1.5}}):
        with pytest.raises(ValueError, match="configurações"):
            verify_resume(dsn, Settings(**change), resume)
