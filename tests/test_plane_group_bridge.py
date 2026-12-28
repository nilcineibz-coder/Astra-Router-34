from types import SimpleNamespace

from shapely.geometry import box

from weaveengine.board import Board, Pad, Rules
from weaveengine.execution import connection_counts, verified_connectivity
from weaveengine.fabrication import assess_result
from weaveengine.io.dsn import Design
from weaveengine.plan import plane_bridge, regional
from weaveengine.plan.context import Connection, Options
from weaveengine.plan.local_rules import LocalRules
from weaveengine.router import Result
from weaveengine.settings import Settings
from weaveengine.topo.costs import CostParams


def sample():
    board = Board.rectangle(26, 12, Rules(.2, .2), layers=["copper"])
    board.native_easyeda = board.estimated_planes = board.allow_empty_layers = True
    board.plane_nets, board.net_names = {0}, {0: "PWR"}
    board.pads = [Pad.circle(i, x, y, .28, 0, layers=frozenset({0}))
                  for i, (x,y) in enumerate([(2,5), (4,5), (15,5), (23,9)])]
    board.pours = [(0, 0, box(8, 4, 16, 7)), (0, 0, box(2, 7, 4, 9)), (0, 0, box(22,8,24,10))]
    # Original MST partner is the distant live group. A different group is accessible.
    conns = {1: Connection(1, 0, 0, 3), 2: Connection(2, 0, 1, 0)}
    base = Result(board, [], conns, {}, {}, {}, [], [1, 2])
    ctx = SimpleNamespace(conns=conns, options=Options(vias=False, demand=False),
                          params=CostParams(max_vias=0), next_wire=3, next_pad=4)
    return base, ctx, box(.6, .6, 12, 11)


def test_two_orphans_join_an_alternate_live_plane_through_one_branch():
    base, ctx, area = sample()
    before = verified_connectivity(base)
    assert connection_counts(before) == (0, 3)
    patch, candidate = next(plane_bridge.proposals(ctx, base, 1, area, 4, lambda: None))
    groups = verified_connectivity(candidate)
    assert regional.improves(before, groups) and regional.plane_witnesses_match(candidate, groups)
    assert groups[0] == {frozenset({0, 1, 2}), frozenset({3})}
    assert patch.roots == {2} and candidate.unrouted == [1]
    assert len(patch.tracks) == 2 and candidate.stats["plane_islands"]["nets"]["PWR"]["dead_islands"] == 1
    assert assess_result(Design("native", base.board, net_ids={"PWR": 0}), candidate,
                         Settings(fabrication_profile="original"), (.2, .2))[0].ok
    assert not regional.plane_witnesses_match(candidate, before)


def test_no_live_destination_and_no_foreign_format_repairs():
    base, ctx, area = sample()
    base.board.native_easyeda = False
    assert not list(plane_bridge.proposals(ctx, base, 1, area, 4, lambda: None))
    base.board.native_easyeda = True
    base.board.pours = [base.board.pours[1]]
    assert not list(plane_bridge.proposals(ctx, base, 1, area, 4, lambda: None))


def test_shared_branch_respects_declared_current_and_project_width():
    base, ctx, area = sample()
    ctx.options.local_rules = LocalRules.for_board(Settings(relaxamento_correntes={"PWR": 4}), base.board)
    assert not list(plane_bridge.proposals(ctx, base, 1, area, 4, lambda: None))


def test_long_mst_partner_can_leave_the_window_without_being_credited():
    base, ctx, _ = sample()
    base.stats["plane_left"] = [0]
    chosen = regional.choose(ctx, base, eligible={1})
    assert chosen[0] == 1
    assert box(*chosen[1]).covers(base.board.pads[0].shape)
    assert not box(*chosen[1]).covers(base.board.pads[3].shape)


def test_branch_lands_on_the_live_trace_outside_the_pour():
    base, ctx, _ = sample()
    base.polylines[7] = [(15, 5), (6, 5)]
    base.wire_net[7], base.wire_layer[7] = 0, 0
    base.wire_pads[7] = (2, 2)
    patch, candidate = next(plane_bridge.proposals(ctx, base, 1, box(.6,.6,7,10), 4, lambda: None))
    assert "trace" in patch.details["anchors"]
    assert regional.plane_witnesses_match(candidate, verified_connectivity(candidate))
