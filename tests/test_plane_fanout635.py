"""Exercise the Rust fine grid via the physical predicates of the router."""
from shapely.geometry import box
from tests.test_easyeda_orphans import plane_board
from weaveengine.plan import fanout as module


def test_internal_plane_neck_uses_net_width_and_keepout(monkeypatch):
    from weaveengine.board import Obstacle
    board = plane_board([(4, 5, 0)], [(1, box(3, 4, 5.5, 6))])
    board.layers = ["TopLayer", "Inner1", "BottomLayer"]
    board.native_easyeda = True
    board._orphan_fanout = True
    board._orphan_attempts = {}
    # Compare after the existing coarse finder has exhausted its locations.
    monkeypatch.setattr(module, "_spot_in_fill", lambda *a, **kw: None)
    def run():
        return module.fanout(board, {}, {}, {}, reach=2, priority=False)
    vias, stubs, left = run()
    assert len(vias) == len(stubs) == 1 and not left
    assert board._orphan_attempts == {0: 0}
    assert board.pours[0][2].covers(vias[0].shape)
    board.no_via = [box(0,0,12,12)]
    assert not run()[0]
    board.no_via = []
    board.obstacles = [Obstacle(box(5.8,4,6,6), 1, frozenset({0}), clearance=4)]
    assert not run()[0]
    board.obstacles = []
    board.pours = [(0,1,box(20,3,22,6))]
    assert not run()[0]
