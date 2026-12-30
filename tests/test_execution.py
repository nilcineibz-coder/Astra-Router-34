import copy

import pytest
from shapely.geometry import box

from weaveengine.board import Board, Obstacle, Pad, Rules
from weaveengine.execution import RunControl, RunLimits, FrozenRouting, copper_connectivity, connection_counts
from weaveengine.router import Result


class Clock:
    def __init__(self):
        self.now = 0.0
    def __call__(self):
        return self.now


@pytest.mark.parametrize("seconds,percent,valid,elapsed,reason", [
    (30, 50, 5, 1, "connection_target"), (30, 100, 1, 30, "search_time"),
    (0, 50, 5, 100, "connection_target"), (30, 0, 10, 30, "search_time"),
])
def test_search_stops_on_either_enabled_goal(seconds, percent, valid, elapsed, reason):
    clock = Clock()
    control = RunControl(RunLimits(seconds, percent, 10), clock)
    clock.now = elapsed
    accepted = control.admit_search_checkpoint(valid, 10)
    assert control.stage == "optimize" and control.reason == reason
    assert accepted == (reason != "search_time")
    assert not control.can_search()
    clock.now += 9
    assert control.can_optimize()
    clock.now += 1
    assert not control.can_optimize() and control.stage == "validate"
    assert not control.admit_search_checkpoint(10, 10)


def test_zero_optimization_skips_it_and_clock_goals_do_not_reset():
    clock = Clock()
    control = RunControl(RunLimits(5, 100, 0), clock)
    clock.now = 4
    assert control.admit_search_checkpoint(2, 10)
    clock.now = 5
    assert not control.can_search() and control.stage == "validate"
    control.stop_search("attempt_restarted")
    assert control.search_started == 0 and control.reason == "search_time"
    control.finish_validation()
    assert control.stage == "complete"


@pytest.mark.parametrize("args", [(0, 0, 1), (-1, 100, 1), (5, 101, 1), (5, 20, -1), (float("nan"), 20, 1), (True, 50, 1)])
def test_invalid_limits_are_rejected(args):
    with pytest.raises(ValueError):
        RunLimits(*args)


def routing():
    board = Board.rectangle(20, 20, Rules(trace_width=.2), layers=["F.Cu", "B.Cu"])
    board.pads = [Pad.circle(1, 3, 5, .5, 0, layers=frozenset({0})),
                  Pad.circle(2, 17, 5, .5, 0, layers=frozenset({0})),
                  Pad.circle(3, 10, 15, .5, 0, layers=frozenset({0}))]
    return Result(board, [], {}, {1: [(3, 5), (10, 7), (17, 5)]}, {1: 0}, {1: 0}, [], [])


def test_counts_use_actual_copper_including_unreachable_and_plane_terminals():
    result = routing()
    result.stats = {"routed": 99, "connections": 99}
    result.board.plane_nets = {0}
    result.board.pours = [(0, 0, box(0, 0, 20, 20))]
    assert connection_counts(copper_connectivity(result)) == (1, 2)
    result.polylines = {}
    assert connection_counts(copper_connectivity(result)) == (0, 2)


def test_shortening_preserves_connectivity_but_new_pending_connection_is_rejected():
    result = routing()
    guard = FrozenRouting.capture(result)
    candidate = copy.deepcopy(result)
    candidate.polylines[1] = [(3, 5), (17, 5)]
    calls = []
    assert guard.accepts(candidate, lambda r: calls.append(r) or True)
    assert calls == [candidate]
    candidate.polylines[2] = [(10, 5), (10, 15)]
    candidate.wire_net[2] = candidate.wire_layer[2] = 0
    assert not guard.accepts(candidate, lambda r: True)


def test_same_count_cannot_hide_losing_one_connection_and_gaining_another():
    result = routing()
    guard = FrozenRouting.capture(result)
    result.polylines[1] = [(3, 5), (10, 15)]
    assert connection_counts(copper_connectivity(result)) == (1, 2)
    assert not guard.accepts(result, lambda r: True)


def test_component_movement_rule_changes_and_failed_drc_are_rejected():
    result = routing()
    guard = FrozenRouting.capture(result)
    assert not guard.accepts(result, lambda r: False)
    changed = copy.deepcopy(result)
    changed.board.rules.trace_width = .1
    assert not guard.accepts(changed, lambda r: True)
    changed = copy.deepcopy(result)
    changed.board.pads[2] = Pad.circle(3, 10, 16, .5, 0, layers=frozenset({0}))
    assert not guard.accepts(changed, lambda r: True)


def test_no_new_vias_even_when_the_via_count_is_unchanged():
    result = routing()
    result.vias = [Pad.circle(90, 10, 7, .3, 0, is_via=True)]
    guard = FrozenRouting.capture(result)
    candidate = copy.deepcopy(result)
    candidate.vias = [Pad.circle(91, 10, 7, .3, 0, is_via=True)]
    assert not guard.accepts(candidate, lambda r: True)
    candidate.vias = [Pad.circle(90, 10, 6, .3, 0, is_via=True)]
    assert guard.accepts(candidate, lambda r: True)
    candidate.vias = []
    assert guard.accepts(candidate, lambda r: True)


def test_crossing_layers_require_a_real_vertical_interconnect():
    result = routing()
    result.board.pads[1].layers = frozenset({1})
    result.polylines = {1: [(3, 5), (10, 5)], 2: [(10, 5), (17, 5)]}
    result.wire_net, result.wire_layer = {1: 0, 2: 0}, {1: 0, 2: 1}
    assert connection_counts(copper_connectivity(result)) == (0, 2)
    result.board.obstacles = [Obstacle(box(9, 4, 11, 6), net_id=0)]
    assert connection_counts(copper_connectivity(result)) == (0, 2)
    result.vias = [Pad.circle(90, 10, 5, .3, 0, is_via=True)]
    assert connection_counts(copper_connectivity(result)) == (1, 2)


def test_duplicate_via_ids_and_real_copper_gaps_are_not_hidden():
    result = routing()
    guard = FrozenRouting.capture(result)
    result.polylines[1] = [(3, 5), (16.39, 5)]
    assert connection_counts(copper_connectivity(result)) == (0, 2)
    assert not guard.accepts(result, lambda r: True)
    result.vias = [Pad.circle(90, 5, 10, .3, 0, is_via=True), Pad.circle(90, 6, 10, .3, 0, is_via=True)]
    with pytest.raises(ValueError, match="Duplicate via IDs"):
        FrozenRouting.capture(result)


def validator_for(result):
    from weaveengine.fabrication import assess_result
    from weaveengine.io.dsn import Design
    from weaveengine.settings import Settings
    board = copy.copy(result.board)
    board.pads = [p for p in board.pads if not p.is_via]
    design = Design("optimization", board, net_ids={"N0": 0})
    return lambda candidate: assess_result(design, candidate, Settings(fabrication_profile="original"), (.2, .2))[0].ok


def test_real_optimizer_shortens_only_existing_connections_and_invalidates_resume():
    from weaveengine.execution import optimize_geometry
    result = routing()
    result.kept = {"old": "topology"}
    control = RunControl(RunLimits(10, 50, 5))
    control.stop_search("connection_target")
    optimized = optimize_geometry(result, control, validator_for(result))
    assert optimized.polylines[1] == [(3, 5), (17, 5)]
    assert optimized.stats["optimization_accepted"] == 1
    assert optimized.kept is None and result.kept == {"old": "topology"}
    assert connection_counts(copper_connectivity(optimized)) == (1, 2)
    assert control.stage == "validate"


def test_optimizer_keeps_legal_detour_around_keepout():
    from weaveengine.execution import optimize_geometry
    result = routing()
    result.board.obstacles = [Obstacle(box(9, 4, 11, 6))]
    control = RunControl(RunLimits(10, 50, 5))
    control.stop_search("connection_target")
    validate = validator_for(result)
    assert validate(result)
    optimized = optimize_geometry(result, control, validate)
    assert optimized.polylines == result.polylines
    assert optimized.stats["optimization_accepted"] == 0


def test_late_validation_result_is_discarded():
    from weaveengine.execution import optimize_geometry
    clock = Clock()
    result = routing()
    control = RunControl(RunLimits(10, 50, 1), clock)
    control.stop_search("connection_target")
    def slow_validation(candidate):
        clock.now = 1.01
        return True
    optimized = optimize_geometry(result, control, slow_validation)
    assert optimized.polylines == result.polylines
    assert optimized.stats["optimization_accepted"] == 0 and control.stage == "validate"


def test_zero_optimization_does_no_candidate_work():
    from weaveengine.execution import optimize_geometry
    result = routing()
    control = RunControl(RunLimits(10, 50, 0))
    control.stop_search("connection_target")
    calls = []
    optimized = optimize_geometry(result, control, lambda candidate: calls.append(candidate) or True)
    assert not calls and optimized.polylines == result.polylines
    assert optimized.stats["optimization_attempted"] == 0


def test_optimizer_moves_existing_via_without_breaking_layer_connection():
    from weaveengine.execution import optimize_geometry
    result = routing()
    result.board.pads[1].layers = frozenset({1})
    result.polylines = {1: [(3, 5), (10, 8)], 2: [(10, 8), (17, 5)]}
    result.wire_net, result.wire_layer = {1: 0, 2: 0}, {1: 0, 2: 1}
    result.vias = [Pad.circle(90, 10, 8, .3, 0, is_via=True)]
    control = RunControl(RunLimits(10, 50, 5))
    control.stop_search("connection_target")
    optimized = optimize_geometry(result, control, validator_for(result))
    assert len(optimized.vias) == 1 and optimized.vias[0].pad_id == 90
    assert optimized.vias[0].centre == pytest.approx((10, 5))
    assert connection_counts(copper_connectivity(optimized)) == (1, 2)


def test_abandoned_unexported_via_sites_do_not_prove_connection():
    result = routing()
    result.board.pads[1].layers = frozenset({1})
    result.polylines = {1: [(3, 5), (10, 5)], 2: [(10, 5), (17, 5)]}
    result.wire_net, result.wire_layer = {1: 0, 2: 0}, {1: 0, 2: 1}
    result.board.pads.append(Pad.circle(90, 10, 5, .3, 0, is_via=True))
    assert not result.vias
    assert connection_counts(copper_connectivity(result)) == (0, 2)


def test_disconnected_copper_islands_in_one_native_shape_do_not_join_terminals():
    from shapely.geometry import MultiPolygon
    result = routing()
    result.polylines = {}
    result.board.obstacles = [Obstacle(MultiPolygon([box(2, 4, 4, 6), box(16, 4, 18, 6)]), net_id=0)]
    assert connection_counts(copper_connectivity(result)) == (0, 2)
    result.board.obstacles.append(Obstacle(box(3, 4.9, 17, 5.1), net_id=0, layers=frozenset({0})))
    assert connection_counts(copper_connectivity(result)) == (1, 2)


def test_exported_teardrop_tracks_participate_in_connectivity():
    from weaveengine.realize.teardrop import _round
    result = routing()
    result.polylines[1] = [(3, 5), (16, 5)]
    assert connection_counts(copper_connectivity(result)) == (0, 2)
    result.teardrops = {1: [_round((17, 5), .5, (16, 5), .1)]}
    assert connection_counts(copper_connectivity(result)) == (1, 2)
    guard = FrozenRouting.capture(result)
    without = copy.deepcopy(result)
    without.teardrops = {}
    assert not guard.accepts(without, lambda _: True)
    result.stats["teardrops_in_ses"] = False
    assert connection_counts(copper_connectivity(result)) == (0, 2)


@pytest.mark.parametrize("attribute,value", [("radius", .4), ("anchor", (3.1, 5)),
                                               ("clearance", .5), ("mask_expansion", .1)])
def test_optimizer_cannot_change_fixed_pad_metadata(attribute, value):
    result = routing()
    guard = FrozenRouting.capture(result)
    candidate = copy.deepcopy(result)
    setattr(candidate.board.pads[0], attribute, value)
    assert not guard.accepts(candidate, lambda _: True)


def test_optimizer_cannot_change_fixed_vertical_interconnect_or_plane_metadata():
    result = routing()
    result.board.obstacles = [Obstacle(box(9, 9, 10, 10), net_id=0)]
    guard = FrozenRouting.capture(result)
    candidate = copy.deepcopy(result)
    candidate.board.obstacles[0].via = True
    assert not guard.accepts(candidate, lambda _: True)
    candidate = copy.deepcopy(result)
    candidate.board.pours = [(0, 0, box(0, 0, 20, 20))]
    assert not guard.accepts(candidate, lambda _: True)
    candidate = copy.deepcopy(result)
    candidate.board.unrouted = [candidate.board.layers.pop()]
    assert not guard.accepts(candidate, lambda _: True)


def test_via_area_alone_cannot_hide_a_reshaped_or_different_span_via():
    from shapely import affinity
    result = routing()
    result.vias = [Pad.circle(90, 10, 10, .3, 0, is_via=True)]
    guard = FrozenRouting.capture(result)
    candidate = copy.deepcopy(result)
    candidate.vias[0].shape = affinity.scale(candidate.vias[0].shape, xfact=2, yfact=.5)
    assert candidate.vias[0].shape.area == pytest.approx(result.vias[0].shape.area)
    assert not guard.accepts(candidate, lambda _: True)
    candidate = copy.deepcopy(result)
    candidate.vias[0].layers = frozenset({0})
    assert not guard.accepts(candidate, lambda _: True)


def test_connectivity_rejects_duplicate_terminals_and_colliding_via_identifiers():
    result = routing()
    result.board.pads.append(copy.copy(result.board.pads[0]))
    with pytest.raises(ValueError, match="Duplicate terminal IDs"):
        copper_connectivity(result)
    result.board.pads.pop()
    result.vias = [Pad.circle(1, 10, 10, .3, 0, is_via=True)]
    with pytest.raises(ValueError, match="conflict with terminal IDs"):
        copper_connectivity(result)


def test_disabled_optimization_skips_connectivity_graph_work(monkeypatch):
    from weaveengine import execution
    control = RunControl(RunLimits(10, 50, 0))
    control.stop_search()
    def unexpected_graph(*args):
        pytest.fail("Optimization disabled: no graph construction is necessary")
    monkeypatch.setattr(execution, "copper_connectivity", unexpected_graph)
    result = routing()
    assert execution.optimize_geometry(result, control, unexpected_graph).polylines == result.polylines


def test_optimizer_retains_teardrops_rebuilt_and_validated_by_proposal_provider():
    from weaveengine.execution import geometry_candidates, optimize_geometry
    from weaveengine.realize.teardrop import _round
    result = routing()
    control = RunControl(RunLimits(10, 50, 5))
    control.stop_search()
    marker = _round((3, 5), .5, (4, 5), .1)
    def proposals(best):
        for candidate in geometry_candidates(best):
            candidate.teardrops = {1: [marker]}
            yield candidate
    def validate(candidate):
        assert candidate.teardrops == {1: [marker]}
        return True
    optimized = optimize_geometry(result, control, validate, proposals=proposals)
    assert optimized.stats["optimization_accepted"] == 1
    assert optimized.teardrops == {1: [marker]}


@pytest.mark.parametrize("stage", ["search", "optimize"])
def test_cancellation_retains_last_checkpoint_and_skips_remaining_work(stage):
    cancelled = []
    control = RunControl(RunLimits(10, 50, 5), cancelled=lambda: bool(cancelled))
    if stage == "optimize":
        control.stop_search("connection_target")
    cancelled.append(True)
    assert not control.can_search() and not control.can_optimize()
    assert control.stage == "validate" and control.history[-1]["reason"] == "cancelled"
    assert control.reason == ("cancelled" if stage == "search" else "connection_target")
    assert control.summary()["cancelled"] is True
    assert not control.admit_search_checkpoint(10, 10)
    control.finish_validation()
    assert control.refresh() == "complete"


def test_cancellation_during_optimizer_validation_discards_candidate():
    from weaveengine.execution import optimize_geometry
    cancelled = []
    result = routing()
    control = RunControl(RunLimits(10, 50, 5), cancelled=lambda: bool(cancelled))
    control.stop_search("connection_target")
    def validation(candidate):
        cancelled.append(True)
        return True
    optimized = optimize_geometry(result, control, validation)
    assert optimized.polylines == result.polylines
    assert optimized.stats["optimization_accepted"] == 0
    assert control.history[-1]["reason"] == "cancelled"


def test_mask_openings_and_copper_graphics_do_not_prove_electrical_connection(tmp_path):
    from weaveengine.io.check import session_connectivity
    from weaveengine.io.dsn import Design
    from weaveengine.io.ses import write_ses
    result = routing()
    result.polylines = {}
    result.board.obstacles = [Obstacle(box(2.5, 4.5, 17.5, 5.5), net_id=0,
                                       layers=frozenset({0}), copper=True)]
    design = Design("mask-opening", result.board, net_ids={"A": 0})
    path = tmp_path / "no-routing.ses"
    write_ses(design, result, str(path))
    assert connection_counts(copper_connectivity(result)) == (0, 2)
    assert connection_counts(session_connectivity(design, result, str(path))) == (0, 2)
    result.board.obstacles[0].copper = False  # the same geometry is now a fixed trace
    assert connection_counts(copper_connectivity(result)) == (1, 2)
    assert connection_counts(session_connectivity(design, result, str(path))) == (1, 2)
