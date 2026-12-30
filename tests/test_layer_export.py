import copy

from weaveengine.board import Board, Pad, Obstacle
from shapely.geometry import LineString
from weaveengine.execution import FrozenRouting, connection_counts, copper_connectivity
from weaveengine.fabrication import assess_result, export_checked, report
from weaveengine.io.dsn import Design, read_dsn
from weaveengine.layer_policy import LayerConstraint
from weaveengine.router import Result
from weaveengine.settings import Settings
from tests.test_io import KICAD_STYLE

import pytest


def sample():
    board = Board.rectangle(20, 20, layers=["F.Cu", "B.Cu"])
    board.net_names = {0: "GND", 1: "SIGNAL"}
    board.pads = [Pad.circle(0, 3, 5, .5, 1), Pad.circle(1, 17, 5, .5, 1)]
    board.layer_constraints = {0: LayerConstraint(allowed_nets=frozenset({0}))}
    design = Design("policy", board, net_ids={"GND": 0, "SIGNAL": 1})
    result = Result(board, [], {}, {0: [(3, 5), (17, 5)]}, {0: 1}, {0: 0}, [], [])
    return design, result


def test_export_rechecks_exclusive_layer_and_preserves_previous_ses(tmp_path):
    design, result = sample()
    settings = Settings(fabrication_profile="original")
    measured, _ = assess_result(design, result, settings, (.2, .2))
    assert not measured.ok and "SIGNAL" in measured.layer_policy_errors[0]
    path = tmp_path / "kept.ses"
    path.write_text("previous", encoding="utf-8")
    with pytest.raises(ValueError, match="prohibited layer"):
        export_checked(design, result, str(path), settings, (.2, .2))
    assert path.read_text() == "previous"
    result.wire_layer[0] = 1
    assert assess_result(design, result, settings, (.2, .2))[0].ok


def test_optimization_cannot_change_layer_constraints_to_admit_candidate():
    _, result = sample()
    result.wire_layer[0] = 1
    frozen = FrozenRouting.capture(result)
    trial = copy.deepcopy(result)
    trial.board.layer_constraints = {}
    assert not frozen.accepts(trial, lambda candidate: True)


def test_nonrouted_layers_keep_all_terminals_in_completion_count(tmp_path):
    path = tmp_path / "physical.dsn"
    path.write_text(KICAD_STYLE, encoding="utf-8")
    design = read_dsn(str(path), layers=["B.Cu"])
    result = Result(design.board, [], {}, {}, {}, {}, [], [])
    assert design.board.unrouted == ["F.Cu"]
    assert len(design.board.pads) == 5
    assert connection_counts(copper_connectivity(result)) == (0, 3)
    assert {p.name for p in design.board.pads_on(0)} == {"TP1-1"}


def test_fixed_copper_on_nonrouted_layer_requires_explicit_policy_to_reject():
    design, result = sample()
    result.polylines.clear()
    design.board.unrouted = ["In1.Cu"]
    design.board.obstacles.append(Obstacle(LineString([(4, 12), (16, 12)]).buffer(.1),
                                           net_id=1, layers=frozenset({2})))
    settings = Settings(fabrication_profile="original")
    assert not assess_result(design, result, settings, (.2, .2))[0].layer_policy_errors
    design.board.layer_constraints[2] = LayerConstraint(allowed_nets=frozenset({0}))
    measured, _ = assess_result(design, result, settings, (.2, .2))
    assert "Fixed copper on net SIGNAL" in measured.layer_policy_errors[0]


def test_dfm_reports_applied_layer_policies_and_unverified_native_fills():
    design, _ = sample()
    design.board.native_fills = [(0, 0, design.board.outline)]
    details = report(design, Settings())
    assert details["layer_policies"] == [{"layer": "F.Cu", "routable": True,
        "allowed_nets": ["GND"], "forbidden_nets": [], "preferred_nets": [], "preference_factor": .5}]
    assert not details["native_fills"]["used_for_connectivity"]
    assert details["native_fills"]["requires_native_validation"]
    assert any("Cached plane fills" in item for item in details["pending"])
