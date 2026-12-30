import copy

import pytest

from weaveengine.board import Board, Pad, Rules
from weaveengine.execution import RunControl, RunLimits, connection_counts, copper_connectivity
from weaveengine.io.dsn import Design
from weaveengine.router import Result
from weaveengine.session import route_design
from weaveengine.settings import Settings


class Clock:
    now = 0.0
    def __call__(self):
        return self.now


def design_fixture():
    board = Board.rectangle(20, 20, Rules(edge_clearance=.3), layers=["F.Cu", "B.Cu"])
    board.net_names = {0: "A", 1: "B"}
    board.pads = [Pad.circle(0, 3, 5, .5, 0), Pad.circle(1, 17, 5, .5, 0),
                  Pad.circle(2, 3, 15, .5, 1), Pad.circle(3, 17, 15, .5, 1)]
    return Design("fixture", board, net_ids={"A": 0, "B": 1})


def install_search(monkeypatch, clock, count=2, elapsed=1):
    original = design_fixture()
    calls = []
    monkeypatch.setattr("weaveengine.io.dsn.read_dsn", lambda path: copy.deepcopy(original))

    def search(board, **kwargs):
        control = kwargs["search_control"]
        relaxed = board.rules.trace_width < .2
        calls.append((relaxed, control.search_started, control.deadline))
        n = count if relaxed else 1
        points = {0: [(3, 5), (10, 7), (17, 5)]}
        if n == 2:
            points[1] = [(3, 15), (17, 15)]
        result = Result(board, [], {}, points, {w: w for w in points}, {w: 0 for w in points}, [], [],
                        stats={"routed": 123, "connections": 123}, wire_pads={0: (0, 1), 1: (2, 3)})
        clock.now += elapsed
        assert kwargs["validate_checkpoint"](result)
        valid, total = connection_counts(copper_connectivity(result))
        control.admit_search_checkpoint(valid, total)
        return result

    monkeypatch.setattr("weaveengine.router.route_board", search)
    return calls


@pytest.mark.parametrize("relaxed_count,expected_relaxed,expected_routed", [(1, False, 1), (2, True, 2)])
def test_policies_share_one_search_budget_and_select_actual_connections(monkeypatch, relaxed_count, expected_relaxed, expected_routed):
    clock = Clock()
    control = RunControl(RunLimits(10, 100, 0), clock)
    calls = install_search(monkeypatch, clock, count=relaxed_count)
    settings = Settings(require_good_dfm=False, teardrops=False)
    result, design, _ = route_design("fixture.dsn", settings, control=control)
    assert calls == [(False, 0, 10), (True, 0, 10)]
    assert bool(design.fabrication["relaxed"]) is expected_relaxed
    assert result.stats["routed"] == expected_routed and result.stats["connections"] == 2
    assert result.stats["execution"]["stage"] == "complete"
    assert result.kept is None  # mocked geometry has no topological checkpoint


def test_percent_target_prevents_relaxation_and_frozen_optimizer_preserves_pending_net(monkeypatch):
    clock = Clock()
    control = RunControl(RunLimits(10, 50, 5), clock)
    calls = install_search(monkeypatch, clock)
    events = []
    settings = Settings(require_good_dfm=False, teardrops=False)
    result, _, _ = route_design("fixture.dsn", settings, control=control, events=events.append)
    assert len(calls) == 1
    assert result.stats["execution"]["search_stop_reason"] == "connection_target"
    assert result.stats["optimization_accepted"] == 1
    assert result.polylines[0] == [(3, 5), (17, 5)]
    assert connection_counts(copper_connectivity(result)) == (1, 2)
    assert result.vias == [] and result.stats["final_drc_ok"]
    assert {e["stage"] for e in events if e["type"] == "execution"} == {"search", "optimize", "validate", "complete"}


def test_zero_optimization_keeps_search_geometry(monkeypatch):
    clock = Clock()
    control = RunControl(RunLimits(10, 50, 0), clock)
    install_search(monkeypatch, clock)
    result, _, _ = route_design("fixture.dsn", Settings(teardrops=False), control=control)
    assert len(result.polylines[0]) == 3
    assert result.stats["optimization_attempted"] == 0
    assert all(h["stage"] != "optimize" for h in control.history)


def test_regenerated_teardrops_are_validated_and_preserved(monkeypatch):
    clock = Clock()
    control = RunControl(RunLimits(10, 50, 5), clock)
    install_search(monkeypatch, clock)
    result, _, _ = route_design("fixture.dsn", Settings(teardrops=True), control=control)
    assert result.stats["optimization_accepted"] == 1
    assert result.teardrops
    assert result.stats["final_drc_ok"]
    assert connection_counts(copper_connectivity(result)) == (1, 2)


def test_invalid_search_settings_fail_before_reading(monkeypatch):
    monkeypatch.setattr("weaveengine.io.dsn.read_dsn", lambda path: pytest.fail("Should reject before reading"))
    with pytest.raises(ValueError, match="at least one search target"):
        route_design("fixture.dsn", Settings(search_time_limit=0, connection_target=0))


def test_release_ignores_saved_native_switch_and_regions_without_starting_cad(monkeypatch):
    from weaveengine.native_session import NativeCheckpoints
    monkeypatch.setattr("weaveengine.features.NATIVE_INTEGRATIONS_ENABLED", False)
    monkeypatch.setattr("weaveengine.native_session.NativeProofProvider",
                        lambda *args, **kwargs: pytest.fail("Deferred CAD integration must stay inactive"))
    settings = Settings(native_plane_validation=True, teardrops=False, native_regions=[
        dict(layer="old-native-layer", net="old-native-net", area="board", connection="solid")])
    design = design_fixture()
    design.board.native_fill_status = dict(source_path="old-source.kicad_pcb", zones=1)
    want_clearance, want_edge, _ = settings.apply_rules(design)
    assert NativeCheckpoints.create(design, settings, (want_clearance, want_edge),
                                    RunControl(RunLimits()), lambda event: None) is None
    clock = Clock()
    install_search(monkeypatch, clock)
    result, _, _ = route_design("fixture.dsn", settings, control=RunControl(RunLimits(10, 50, 0), clock))
    assert result.native_proof is None and result.stats["final_accepted"]
    assert not result.stats["native_validation_required"]
