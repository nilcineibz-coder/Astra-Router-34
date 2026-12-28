from shapely.geometry import LineString, Point, box

from weaveengine.board import Board, Obstacle, Pad, Rules
from weaveengine.fabrication import assess_result
from weaveengine.io.dsn import Design
from weaveengine.plan.fanout import fanout
from weaveengine.plan.islands import analyze
from weaveengine.router import Result
from weaveengine.settings import Settings


def board_with_competition(alternative=True, reverse=False):
    board = Board.rectangle(12, 12, Rules(.18, .14, via_diameter=.6, via_drill=.28),
                            layers=["Top", "Plane A", "Plane B"])
    board.estimated_planes = board.native_easyeda = True
    board.plane_nets = {0, 1}
    flex, unique = (1, 0) if reverse else (0, 1)
    board.net_names = {flex: "A", unique: "B"}
    board.pads = [Pad.circle(10, 4, 5, .24, flex, "flex", frozenset({0})),
                  Pad.circle(11, 6, 5, .24, unique, "unique", frozenset({0})),
                  Pad.circle(12, 4.65, 5, .06, flex, layers=frozenset({1})),
                  Pad.circle(13, 5.4, 5, .06, unique, layers=frozenset({2}))]
    board.pours = [(flex, 1, Point(4.80, 5).buffer(.39)), (unique, 2, Point(5.25, 5).buffer(.39))]
    if alternative:
        board.pours.append((flex, 1, Point(4, 6.2).buffer(.39)))
        board.obstacles.append(Obstacle(LineString([(4, 6.2), (4.65, 5)]).buffer(.05), flex, frozenset({1})))
    return board


def physical_credit(board, vias, stubs):
    design = Design("competition", board, "mm", 100000, net_ids={v: k for k, v in board.net_names.items()})
    result = Result(board, [], {}, {i: pts for i, (_, _, pts) in enumerate(stubs)},
                    {i: net for i, (net, _, _) in enumerate(stubs)}, {i: ly for i, (_, ly, _) in enumerate(stubs)},
                    [], [], vias)
    check, _ = assess_result(design, result, Settings(fabrication_profile="original"), (.14, .14))
    assert check.ok
    report = analyze(result)[1]
    return report["plane_valid"], report["plane_total"]


def test_reassigns_shared_passage_and_keeps_each_via_inside_its_plane():
    board = board_with_competition()
    board._joint_fanout = False
    vias, stubs, left = fanout(board, {}, {}, {}, priority=True)
    assert len(left) == 1 and physical_credit(board, vias, stubs) == (1, 2)
    # The inserter iterates by net_id. Swapping net IDs reverses the actual insertions.
    for reverse in (False, True):
        board = board_with_competition(reverse=reverse)
        vias, stubs, left = fanout(board, {}, {}, {}, priority=True)
        assert not left and len(vias) == len(stubs) == 2
        assert physical_credit(board, vias, stubs) == (2, 2)
        by_net = {via.net_id: via for via in vias}
        for net, layer, points in stubs:
            path = LineString(points).buffer(board.rules.drawn(net) / 2)
            assert layer == 0 and path.intersects(next(p.shape for p in board.pads if p.net_id == net))
            assert path.intersects(by_net[net].shape)
            assert any(pnet == net and pour.covers(by_net[net].shape) for pnet, _, pour in board.pours)
            assert path.distance(by_net[1 - net].shape) >= board.rules.clearance - 1e-8
        assert by_net[0].shape.distance(by_net[1].shape) >= board.rules.clearance
        assert by_net[board.pad(10).net_id].centre[1] > 6


def test_single_conflicting_site_cannot_get_double_credit():
    board = board_with_competition(alternative=False)
    vias, stubs, left = fanout(board, {}, {}, {}, priority=True)
    assert len(vias) == len(stubs) == len(left) == 1
    assert physical_credit(board, vias, stubs) == (1, 2)
    assert left[0].net_id != vias[0].net_id


def test_moves_a_shared_generated_via_and_both_branches_together():
    board = board_with_competition()
    board.pads.append(Pad.circle(14, 3.8, 5.3, .16, 0, "branch", frozenset({0})))
    original = board.obstacles[0].shape.wkb
    board._joint_fanout = False
    old_vias, old_traces, _ = fanout(board, {}, {}, {}, priority=True)
    assert physical_credit(board, old_vias, old_traces) == (2, 3)
    board._joint_fanout = True
    vias, traces, left = fanout(board, {}, {}, {}, priority=True)
    assert not left and physical_credit(board, vias, traces) == (3, 3)
    shared, = [via for via in vias if via.net_id == 0]
    assert shared.shape.distance(old_vias[0].shape) > board.rules.clearance
    assert [pts[-1] for net, _, pts in traces if net == 0] == [shared.centre, shared.centre]
    assert board.obstacles[0].shape.wkb == original


def test_real_plane_fanout_keeps_the_only_sampled_signal_exit():
    board = Board.rectangle(12, 12, Rules(.18, .14, via_diameter=.4, via_drill=.2),
                            layers=["Top", "Bottom"])
    board.estimated_planes = board.native_easyeda = True
    board.plane_nets = {0}
    board.pads = [Pad.circle(0, 6.42, 5, .16, 0, layers=frozenset({0})),
                  Pad.circle(1, 5, 5, .10, 1, layers=frozenset({0})),
                  Pad.circle(2, 9.5, 5, .10, 1, layers=frozenset({0}))]
    wall = box(4.60, 4.50, 5.52, 5.50).difference(box(4.80, 4.82, 5.53, 5.18))
    board.obstacles = [Obstacle(wall, -2, frozenset({0}))]
    board.pours = [(0, 1, Point(5.70, 5).buffer(.28)), (0, 1, Point(6.42, 6.10).buffer(.28))]
    board._joint_fanout = False
    old, _, _ = fanout(board, {}, {}, {}, priority=True)
    board._joint_fanout = True
    new, traces, left = fanout(board, {}, {}, {}, priority=True)
    assert not left and len(old) == len(new) == 1
    signal_exit = LineString([(5, 5), (5.63, 5)]).buffer(.09)
    assert old[0].shape.distance(signal_exit) < board.rules.clearance
    assert new[0].shape.distance(signal_exit) >= board.rules.clearance
    assert LineString(traces[0][2]).buffer(.09).distance(signal_exit) >= board.rules.clearance
    assert board.obstacles[0].shape == wall
