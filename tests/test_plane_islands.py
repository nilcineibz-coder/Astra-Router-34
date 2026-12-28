from types import SimpleNamespace

import pytest

from shapely.geometry import Point, box

from weaveengine.board import Board, Obstacle, Pad, Rules
from weaveengine.execution import connection_counts, verified_connectivity
from weaveengine.plan.islands import pending_components


def result(board, *, vias=(), lines=(), wire_net=None, wire_layer=None):
    return SimpleNamespace(board=board, native_proof=None, stats={}, vias=list(vias), polylines=dict(lines),
                           wire_net=wire_net or {}, wire_layer=wire_layer or {}, teardrops={})


def test_foreign_via_row_breaks_plane_and_orphans_do_not_count():
    board = Board.rectangle(12, 10, Rules(.2, .22), layers=["Top", "Plane"])
    board.net_names = {0: "GND", 1: "Foreign"}
    board.plane_nets = {0}
    board.estimated_planes = True
    board.pours = [(0, 1, box(1, 1, 11, 9))]
    board.pads = [
        Pad.circle(0, 3, 3, .3, 0), Pad.circle(1, 3, 7, .3, 0),
        Pad.circle(2, 9, 3, .3, 0), Pad.circle(3, 9, 7, .3, 0, layers=frozenset({0})),
    ]
    board.obstacles = [Obstacle(Point(6, y).buffer(.55), 1, via=True) for y in range(1, 10)]
    routed = result(board)
    groups = verified_connectivity(routed)
    assert groups[0] == {frozenset({0, 1}), frozenset({2}), frozenset({3})}
    assert connection_counts(groups) == (1, 3)
    report = routed.stats["plane_islands"]
    assert (report["plane_valid"], report["trace_valid"]) == (1, 0)
    plane = report["nets"]["GND"]
    assert (plane["islands"], plane["connected_pads"], plane["dead_islands"]) == (2, 3, 0)
    assert plane["orphan_pads"][0]["x"] == pytest.approx(9)
    assert pending_components(report) == {"GND": [0, 2, 3]}

    # A plated via and a same-net stub on the pad's own layer reach the island.
    via = Pad.circle(4, 9, 6, .3, 0, is_via=True)
    stubs = result(board, vias=[via], lines={8: [(9, 7), (9, 6)]}, wire_net={8: 0}, wire_layer={8: 0})
    assert connection_counts(verified_connectivity(stubs)) == (2, 3)
    assert stubs.stats["plane_left"] == []


def test_overlapping_pours_respect_priority_and_preserve_dead_islands():
    board = Board.rectangle(12, 10, Rules(.2, .22), layers=["Top"])
    board.net_names = {0: "GND", 1: "POWER"}
    board.estimated_planes = True
    board.plane_nets = {0}
    board.pours = [(0, 0, box(1, 1, 11, 9)), (1, 0, box(5, 1, 7, 9))]
    board.pour_order = [(2, "background"), (1, "divider")]
    board.pads = [Pad.circle(0, 3, 5, .3, 0), Pad.circle(1, 9, 5, .3, 0)]
    routed = result(board)
    assert connection_counts(verified_connectivity(routed)) == (0, 1)
    assert routed.stats["plane_islands"]["pours"] == [
        dict(id="background", net="GND", layer="Top", islands=2, dead_islands=0),
        dict(id="divider", net="POWER", layer="Top", islands=1, dead_islands=1),
    ]
