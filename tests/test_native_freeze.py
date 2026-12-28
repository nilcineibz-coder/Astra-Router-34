"""Native optimization preserves terminal partitions, not just their counts."""
import copy
from dataclasses import dataclass

from tests.test_execution import Clock, routing
from weaveengine.board import Obstacle, Pad
from weaveengine.execution import (FrozenRouting, RunControl, RunLimits, geometry_candidates,
                                   optimize_geometry, verified_connectivity)
from weaveengine.plan.context import Connection
from shapely.geometry import box

import pytest


@dataclass(frozen=True)
class Proof:
    partitions: dict
    admissible: bool = True
    matches: bool = True
    context_sha256: str = "a" * 64
    complete: bool = True

    def matches_result(self, result):
        return self.matches


def test_native_freeze_accepts_refilled_plane_but_rejects_changed_partition():
    result = routing()
    groups = {0: frozenset({frozenset({1, 3}), frozenset({2})})}
    result.native_proof = Proof(groups)
    frozen = FrozenRouting.capture(result)
    assert frozen.context_sha256 == result.native_proof.context_sha256
    candidate = copy.deepcopy(result)
    candidate.polylines.clear()  # native plane can retain connectivity without this wire
    def refill(value):
        value.native_proof = Proof(groups)
        return True
    assert frozen.accepts(candidate, refill)
    def different_connections(value):
        value.native_proof = Proof({0: frozenset({frozenset({1, 2}), frozenset({3})})})
        return True
    assert not frozen.accepts(candidate, different_connections)
    assert not frozen.accepts(candidate, lambda value: True)  # cached proof was invalidated


def test_native_freeze_rejects_changed_or_missing_context_after_validation():
    result = routing()
    groups = {0: frozenset({frozenset({1, 3}), frozenset({2})})}
    result.native_proof = Proof(groups)
    frozen = FrozenRouting.capture(result)
    for context in ("b" * 64, "", None):
        candidate = copy.deepcopy(result)
        def refill(value):
            value.native_proof = Proof(groups, context_sha256=context)
            return True
        assert not frozen.accepts(candidate, refill)
    result.native_proof = Proof(groups, context_sha256=None)
    with pytest.raises(ValueError, match="identidade do contexto"):
        FrozenRouting.capture(result)


def test_stale_incomplete_or_rejected_proof_cannot_assert_completion():
    result = routing()
    all_pads = {0: frozenset({frozenset({1, 2, 3})})}
    result.native_proof = Proof(all_pads)
    assert result.complete and result.summary().native_proof is result.native_proof
    assert all(candidate.native_proof is None for candidate in geometry_candidates(result))
    for proof in (Proof(all_pads, matches=False), Proof(all_pads, admissible=False),
                  Proof({0: frozenset({frozenset({1, 2})})})):
        result.native_proof = proof
        assert not result.complete
        with pytest.raises(ValueError):
            verified_connectivity(result)


def test_native_completion_requires_complete_proof_even_with_connected_partitions():
    result = routing()
    groups = {0: frozenset({frozenset({1, 2, 3})})}
    result.native_proof = Proof(groups, complete=False)
    assert verified_connectivity(result) == groups
    assert not result.complete  # empty zones/native unconnected items can remain outside these partitions
    result.native_proof = None
    result.stats.update(native_validation_required=True, routed=2, connections=2)
    result.unrouted.clear()
    assert not result.complete
    result.native_proof = Proof(groups)
    assert result.complete


def test_native_whole_wire_proposals_are_ordered_private_and_keep_pending_metadata():
    result = routing()
    result.polylines.update({9: [(2, 2), (4, 2)], 5: [(1, 3), (19, 3)], 3: [(1, 2), (19, 2)]})
    result.wire_net = {wire: 0 for wire in result.polylines}
    result.wire_layer = dict(result.wire_net)
    result.wire_pads = {wire: (1, 2) for wire in result.polylines}
    result.vias = [Pad.circle(90, 10, 7, .3, 0, is_via=True)]
    result.board.obstacles = [Obstacle(box(1, 1, 2, 1.2), net_id=0)]
    result.connections = {100: Connection(100, 0, 2, 3)}
    result.unrouted = [100]
    result.teardrops = {1: [[(3, 5), (4, 5), (3, 6)]]}
    result.native_proof = Proof({0: frozenset({frozenset({1, 2}), frozenset({3})})}, complete=False)
    candidates = list(geometry_candidates(result))
    assert not candidates[0].vias and candidates[0].polylines == result.polylines
    deletions = candidates[1:5]
    assert [set(result.polylines) - set(candidate.polylines) for candidate in deletions] == [{3}, {5}, {1}, {9}]
    for candidate in deletions:
        removed, = set(result.polylines) - set(candidate.polylines)
        for name in ("wire_net", "wire_layer", "wire_pads"):
            assert getattr(candidate, name) is not getattr(result, name)
            assert removed not in getattr(candidate, name)
        assert candidate.connections is not result.connections and candidate.unrouted is not result.unrouted
        assert candidate.summary().connections == result.connections and candidate.unrouted == [100]
        assert candidate.board.obstacles == result.board.obstacles
        assert not candidate.teardrops and candidate.native_proof is None
    assert set(result.polylines) == {1, 3, 5, 9} and result.teardrops and result.native_proof is not None
    result.native_proof = None
    assert all(set(candidate.polylines) == set(result.polylines) for candidate in geometry_candidates(result))


def test_native_wire_removal_rejects_both_lost_and_new_terminal_connections():
    result = routing()
    frozen_groups = {0: frozenset({frozenset({1, 2}), frozenset({3})})}
    result.native_proof = Proof(frozen_groups, complete=False)
    guard = FrozenRouting.capture(result)
    for groups, accepted in ((frozen_groups, True),
                             ({0: frozenset({frozenset({1}), frozenset({2}), frozenset({3})})}, False),
                             ({0: frozenset({frozenset({1, 2, 3})})}, False)):
        candidate = next(geometry_candidates(result))
        assert not candidate.polylines and candidate.native_proof is None
        calls = []
        def refill(value):
            calls.append(value)
            value.native_proof = Proof(groups, complete=False)
            return True
        assert guard.accepts(candidate, refill) is accepted
        assert calls == [candidate]


def test_native_complete_checkpoint_cannot_regress_with_same_partition():
    result = routing()
    groups = {0: frozenset({frozenset({1, 2, 3})})}
    result.native_proof = Proof(groups)
    guard = FrozenRouting.capture(result)
    assert guard.native_complete
    candidate = next(geometry_candidates(result))
    def refill(value):
        value.native_proof = Proof(groups, complete=False)
        return True
    assert not guard.accepts(candidate, refill)
    assert result.native_proof.complete and result.polylines


def test_native_completion_becomes_monotonic_after_intermediate_acceptance():
    result = routing()
    result.polylines.update({2: [(1, 1), (6, 1)], 3: [(1, 2), (6, 2)]})
    result.wire_net = {wire: 0 for wire in result.polylines}
    result.wire_layer = dict(result.wire_net)
    groups = {0: frozenset({frozenset({1, 2, 3})})}
    result.native_proof = Proof(groups, complete=False)
    control = RunControl(RunLimits(1, 100, 10), Clock())
    control.stop_search()
    def refill(value):
        value.native_proof = Proof(groups, complete=len(value.polylines) == 2)
        return True
    optimized = optimize_geometry(result, control, refill)
    assert set(optimized.polylines) == {2, 3} and optimized.native_proof.complete
    assert optimized.stats["optimization_accepted"] == 1
    assert set(result.polylines) == {1, 2, 3} and not result.native_proof.complete


def test_native_wire_removal_finishing_after_optimization_deadline_is_discarded():
    result = routing()
    groups = {0: frozenset({frozenset({1, 2, 3})})}
    result.native_proof = Proof(groups)
    clock = Clock()
    control = RunControl(RunLimits(1, 100, 1), clock)
    control.stop_search()
    def refill(value):
        value.native_proof = Proof(groups)
        clock.now = 2
        return True
    optimized = optimize_geometry(result, control, refill)
    assert optimized.polylines == result.polylines and optimized.native_proof is result.native_proof
    assert optimized.stats["optimization_accepted"] == 0
