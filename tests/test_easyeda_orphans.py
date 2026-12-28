import pytest
from shapely.geometry import box

from weaveengine.board import Board, Pad, Rules
from weaveengine.bounded import _finish_checkpoint
from weaveengine.execution import connection_counts, verified_connectivity
from weaveengine.plan.context import Options
from weaveengine.router import route_board
from weaveengine.settings import Settings


def plane_board(pads, pours):
    board = Board(box(0, 0, 26, 12), Rules(.25, .2, via_diameter=.65, via_drill=.3),
                  layers=["TopLayer", "BottomLayer"])
    board.pads = [Pad.circle(i, x, y, .35, 0, layers=frozenset({layer}))
                  for i, (x, y, layer) in enumerate(pads)]
    board.net_names = {0: "plano"}
    board.plane_nets = {0}
    board.pours = [(0, layer, shape) for layer, shape in pours]
    board.estimated_planes = True
    return board


def route(board, **overrides):
    options = dict(portfolio=1, smooth=False, teardrops=False, easyeda_orfaos=True)
    return route_board(board, options=Options(**(options | overrides)), workers=1)


def test_fanout_reaches_a_useful_island_with_a_larger_limit():
    board = plane_board([(4, 5, 1), (5, 6, 1), (11, 5, 0)], [(1, box(2, 2, 8, 9))])
    short = route(board, easyeda_orfaos=False)
    long = route(board, fanout_reach=4)
    assert short.stats["plane_left"] == [2]
    assert long.stats["plane_left"] == []
    assert long.stats["fanout"] == 1
    before = long.polylines.copy()
    _finish_checkpoint(long, Options(smooth=False, teardrops=True), lambda: None)
    assert long.polylines == before and not long.teardrops


@pytest.mark.parametrize("second_island", [False, True])
def test_mst_connects_an_orphan_or_a_separate_island_by_trace(second_island):
    pours = [(0, box(2, 2, 8, 9)), (0, box(22, 2, 24, 9))]
    if second_island:
        pours.append((0, box(16, 2, 20, 9)))
    board = plane_board([(4, 5, 0), (6, 6, 0), (18, 5, 0)], pours)
    original = route(board, fanout=False, easyeda_orfaos=False)
    recovered = route(board, fanout=False)
    assert connection_counts(verified_connectivity(original)) == (1, 2)
    assert connection_counts(verified_connectivity(recovered)) == (2, 2)
    assert recovered.polylines and not recovered.violations
    assert recovered.stats["plane_islands"]["nets"]["plano"]["dead_islands"] == 1
    assert all(max(x for x, y in points) < 22 for points in recovered.polylines.values())


def test_orphan_reach_settings_roundtrip(tmp_path):
    path = tmp_path / "profile.json"
    path.write_text("{}")
    assert Settings.load(str(path)).fanout_reach == 2.0
    Settings(fanout_reach=4.0).save(str(path))
    assert Settings.load(str(path)).options().fanout_reach == 4.0
    with pytest.raises(ValueError, match="Alcance"):
        Settings(fanout_reach=6.1).validate()
