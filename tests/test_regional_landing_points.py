from types import SimpleNamespace

from shapely.geometry import LineString, box

from weaveengine.board import Board, Obstacle, Pad, Rules
from weaveengine.execution import connection_counts, verified_connectivity
from weaveengine.fabrication import assess_result
from weaveengine.io.dsn import Design
from weaveengine.plan import regional
from weaveengine.plan.context import Connection, Options
from weaveengine.router import Result
from weaveengine.settings import Settings
from weaveengine.topo.costs import CostParams


def test_local_recovery_uses_a_clear_side_of_the_live_plane_island():
    board = Board.rectangle(18, 14, Rules(.2, .2), layers=["outer", "return"])
    board.native_easyeda = board.estimated_planes = board.allow_empty_layers = True
    board.net_names = {0: "plane", 1: "barrier"}
    board.plane_nets = {0}
    board.pads = [Pad.circle(i, x, 6., .3, 0, layers=frozenset({0})) for i, x in enumerate((2., 13.))]
    live, dead = box(8, 2, 15, 11), box(2.9, 8.2, 4., 10.)
    board.pours = [(0, 0, live), (0, 0, dead)]
    obstacle = box(4.8, 5.3, 5.2, 6.7)
    board.obstacles = [Obstacle(obstacle, net_id=1, layers=frozenset({0}))]
    conn = Connection(1, 0, 0, 1)
    base = Result(board, [], {1: conn}, {}, {}, {}, [], [1])
    bounds = (0.7, 0.7, 16.5, 12.)
    single = regional._plane_landings(base, conn, box(*bounds), 2, lambda: None)
    choices = regional._plane_landings(base, conn, box(*bounds), 2, lambda: None, limit=4)
    start = board.pads[0].centre
    assert LineString([start, single[0][1].centre]).intersects(obstacle)
    assert len(choices) >= 2
    assert all(source == 0 and live.covers(pad.shape) for source, pad in choices)
    assert LineString([start, choices[0][1].centre]).distance(obstacle) > .3
    assert connection_counts(verified_connectivity(base)) == (0, 1)
    ctx = SimpleNamespace(conns={1: conn}, options=Options(vias=False, demand=False),
                          params=CostParams(max_vias=0), next_wire=2, next_pad=2)
    trials = regional.proposals(ctx, base, (1, bounds, []), lambda: None)
    patch, result = next((patch, result) for patch, result in trials if "plane_landing" in patch.details)
    assert patch.details["plane_landing"] == choices[0][1].centre
    assert connection_counts(verified_connectivity(result)) == (1, 1)
    assert result.stats["plane_islands"]["nets"]["plane"]["dead_islands"] == 1
    design = Design("native", board, net_ids={"plane": 0, "barrier": 1})
    assert assess_result(design, result, Settings(fabrication_profile="original"), (.2, .2))[0].ok
