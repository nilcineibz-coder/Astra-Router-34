"""No board-specific identities, no routing or checkpoints required."""
from types import SimpleNamespace as NS

import pytest
from shapely.geometry import LineString

from weaveengine.board import Board, Pad, Obstacle
from weaveengine.plan.context import Connection
from weaveengine.plan.dependencies39 import assess, protect_batch
from weaveengine.plan.regional import Patch
from weaveengine.plan.ripup import evict_overflow, weighted_retirements


def _case(tap="via"):
    board = Board.rectangle(16, 16, layers=["F.Cu", "B.Cu"])
    board.pads = [Pad.circle(i, x, y, .3, 4, layers=frozenset([li]))
                  for i, x, y, li in ((1, 2, 5, 0), (2, 9, 5, 1),
                                      (3, 6, 9, 0), (4, 12, 5, 1))]
    site = NS(active=True, centre=(6, 5), net=4)
    conns = {
        1: Connection(1, 4, 1, 2, pieces=(10, 11), sites=(8,)),
        2: Connection(2, 4, 2, 4, layer=1),
        3: Connection(3, 4, 3, 2),
        10: Connection(10, 4, 1, 8, parent=1, layer=0),
        11: Connection(11, 4, 8, 2, parent=1, layer=1),
    }
    lines = {10: [(2, 5), (6, 5)], 11: [(6, 5), (9, 5)], 2: [(9, 5), (12, 5)]}
    end = (6, 5) if tap == "via" else (4, 5)
    copper = Obstacle(LineString([(6, 9), end]).buffer(.1), net_id=4, layers=frozenset([0]))
    patch = Patch(frozenset([3]), (), (), (), (copper,),
                  dict(net=4, signal_contact=tap, witnesses=[3, 2]))
    layers = [NS(pmap=NS(sites={8: site}), paths={}) for _ in range(2)]
    ctx = NS(board=board, conns=conns, regional_patches=(patch,), layers=layers,
             options=NS(gestao39=True), late=lambda: False, rounds=1, work_metrics={})
    return ctx, lines


@pytest.mark.parametrize("kind", ["trace", "via"])
def test_tapped_root_is_spared_in_favour_of_an_unrelated_branch_of_the_same_net(kind):
    ctx, lines = _case(kind)
    audit = {}
    result = weighted_retirements(ctx, [NS(wires=(11, 2))], lines39=lines, audit39=audit)
    assert list(result) == [2]
    assert audit["support_ids39"] == [1]
    assert not audit["support_evictions39"]
    assert ctx.conns[1].pieces == (10, 11) and len(ctx.regional_patches) == 1


def test_phase_and_layer_matter_and_disabling_the_feature_keeps_the_legacy_choice():
    ctx, lines = _case("trace")
    ctx.regional_patches[0].copper[0].layers = frozenset([1])
    assert not assess(ctx, {1}, {1: (1., 2.)}, {1}, lines=lines)
    ctx.options.gestao39 = False
    audit = {}
    assert weighted_retirements(ctx, [NS(wires=(11, 2))], lines39=lines, audit39=audit) == [1]
    assert not audit


def test_trial_can_still_rewire_a_support_and_plane_preference_is_conservative():
    ctx, lines = _case()
    audit = {}
    assert weighted_retirements(ctx, [NS(wires=(10,))], lines39=lines, audit39=audit) == [1]
    assert audit["support_evictions39"] == 1
    ctx.board.plane_nets.add(4)
    guard = {1, 2}
    assert not assess(ctx, guard, {1: (1., 2.), 2: (1., 1.)}, guard, lines=lines, audit=audit)
    assert guard == {1, 2} and audit["dependency_skips39"] == 1


def test_negotiation_can_release_shared_gate_without_removing_a_via_support():
    ctx, _ = _case()
    gate = [(NS(state=NS(gate_order=[[11, 2]])), 0)]
    assert protect_batch(ctx, {1, 2}, gate) == {2}
    assert protect_batch(ctx, {1}, gate) == {1}
    ctx.rounds = 5
    assert protect_batch(ctx, {1, 2}, gate) == {1, 2}


def test_gate_legalization_picks_the_other_owner_first():
    ctx, _ = _case()
    row = [11, 2]
    ctx.layers[0].state = NS(overflowed_gates=lambda: [])
    ctx.layers[1].state = NS(overflowed_gates=lambda: [0] if len(row) > 1 else [],
                             cap=[1], load=[2], gate_order=[row],
                             tally=lambda edge, remaining: len(remaining))
    ctx.rip = lambda w: row.remove(11 if w == 1 else w)
    ctx.rebuild_barrier = lambda: None
    audit = {}
    assert evict_overflow(ctx, audit39=audit) == [2]
    assert audit["support_ids39"] == [1]
