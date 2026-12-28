"""Session-level tuning must never change manufacturing or layer permissions."""
from copy import deepcopy
import json
from types import SimpleNamespace

import pytest

from weaveengine.mcp_params30 import adjust, describe
from weaveengine.resume import compatible_settings
from weaveengine.settings import Settings


LAYERS = ["TopLayer", "Inner1", "Inner2", "BottomLayer"]


def _base():
    return Settings(layer_cost={"TopLayer": 1.6, "Inner2": 1.2}, layer_policies=[
        dict(layer="Inner1", mode="exclusive", nets=["Plane"]),
        dict(layer="BottomLayer", mode="blocked"),
    ])


def test_session_settings_route_through_existing_search_options():
    from weaveengine.session import _router_options
    source = _base()
    old = deepcopy(source)
    patch = dict(repulsao_peso=2, repulsao_alcance_mm=15, repulsao_paralelismo=1.1,
                 fluxo_residual=False, recuperacao_local=True, campo_congestionamento=False,
                 fanout_reach=3, via_cost_factor=.75, layer_cost={"TopLayer": 1})
    updated, report = adjust(source, patch, layers=LAYERS)
    assert report["changes"] == patch and not report["warnings"]
    assert type(updated.repulsao_alcance_mm) is float
    assert report["values"]["layer_cost"] == {"TopLayer": 1, "Inner2": 1.2}
    assert json.loads(json.dumps(report, allow_nan=False)) == report
    design = SimpleNamespace(board=SimpleNamespace(native_easyeda=True, layers=LAYERS))
    opts = _router_options(design, updated)
    assert opts.regional_recovery and opts.managed_recovery
    assert not opts.fluxo_residual and not opts.campo_congestionamento
    assert (opts.repulsao_peso, opts.repulsao_alcance_mm, opts.fanout_reach) == (2, 15, 3)
    assert updated.cost_overrides(LAYERS)["via_cost_factor"] == .75
    assert updated.cost_overrides(LAYERS)["layer_cost"] == {2: 1.2}
    assert updated.layer_policies == source.layer_policies
    assert source == old and compatible_settings(updated) != compatible_settings(source)
    assert adjust(source, report["changes"], layers=LAYERS)[0] == updated
    patch["layer_cost"]["TopLayer"] = 2.
    report["values"]["layer_cost"]["TopLayer"] = 3.
    report["changes"]["layer_cost"]["TopLayer"] = 4.
    assert updated.layer_cost["TopLayer"] == 1
    reset, summary = adjust(source, {})
    assert summary["changes"] == {} and reset == old and reset is not source
    reset.layer_policies[0]["nets"].clear()
    assert source == old


@pytest.mark.parametrize("name", [
    "clearance", "ignore_keepouts", "require_good_dfm", "native_plane_validation",
    "relaxamento_congestionado", "layer_policies", "search_time_limit", "workers",
    "max_vias", "use_vias", "seed", "via_drill", "trace_width", "margin",
    "__dict__", "save", "core_backend", "repulsao_mostrar",
])
def test_unsafe_keys_reject_whole_request(name):
    source = _base()
    with pytest.raises(ValueError, match="permitidos"):
        adjust(source, {"via_cost_factor": .2, name: True})
    assert source == _base()


@pytest.mark.parametrize("patch", [
    [], None, {1: True}, {"via_cost_factor": True}, {"repulsao_peso": "1"},
    {"fluxo_residual": 1}, {"campo_congestionamento": 0}, {"repulsao_base_pct": 25.0},
    {"repulsao_peso": float("nan")}, {"repulsao_paralelismo": float("inf")},
    {"repulsao_alcance_mm": 10 ** 400}, {"via_cost_factor": 0}, {"fanout_reach": 6.1},
    {"layer_cost": {}}, {"layer_cost": {"toplayer": 2}}, {"layer_cost": {"BottomLayer": 3}},
    {"layer_cost": {"TopLayer": 1.7, "Inner1": 2}}, {"layer_cost": {"Inner2": True}},
    {"layer_cost": {"Inner2": float("nan")}}, {"layer_cost": {"Inner2": .99}},
])
def test_malformed_or_out_of_range(patch):
    with pytest.raises(ValueError):
        adjust(_base(), patch, layers=LAYERS)


def test_cost_requires_board_and_keeps_sibling_prices():
    with pytest.raises(ValueError):
        adjust(_base(), dict(layer_cost={"TopLayer": 1.3}))
    base = _base()
    copy, report = adjust(base, dict(layer_cost={"TopLayer": 1.6}), layers=LAYERS)
    assert not report["changes"] and copy.layer_cost == base.layer_cost


def test_description_bounds_match_settings_and_are_independent():
    description = describe()
    assert json.loads(json.dumps(description, allow_nan=False)) == description
    _, initial = adjust(_base(), {})
    assert description.keys() == initial["values"].keys()
    for name, schema in description.items():
        if schema["type"] == "boolean":
            adjust(_base(), {name: True})
        else:
            model = schema.get("additionalProperties", schema)
            for key in ("minimum", "maximum"):
                value = model[key]
                if name == "layer_cost":
                    value = {"Inner2": value}
                adjust(_base(), {name: value}, layers=LAYERS)
    description["via_cost_factor"].clear()
    assert describe()["via_cost_factor"]["maximum"] == 5


def test_inactive_adjustments_report_dependencies_without_enabling_them():
    base = Settings(use_vias=False)
    updated, report = adjust(base, dict(via_cost_factor=.7, repulsao_base_pct=0))
    assert not updated.use_vias and updated.repulsao_modelo03
    assert len(report["warnings"]) == 2
