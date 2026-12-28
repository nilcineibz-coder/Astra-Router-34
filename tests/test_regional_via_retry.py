"""Through vias in a native recovery window need room even on unused maps."""
import math
from types import SimpleNamespace

import numpy as np
import pytest

from weaveengine import _core
from weaveengine.board import Board, Pad, Rules
from weaveengine.plan import path, regional
from weaveengine.plan.context import Context, Options
from weaveengine.router import _layers, _realize
from weaveengine.topo import sites


@pytest.mark.parametrize("layer_count", [4, 6])
def test_recover_a_through_via_near_a_triangle_edge_on_an_unused_layer(monkeypatch, layer_count):
    board = Board.rectangle(14, 11, Rules(.2, .2), layers=[str(i) for i in range(layer_count)])
    board.allow_empty_layers = board.native_easyeda = True
    board.pads = [
        Pad.circle(0, 2., 4.2, .4, 0, layers=frozenset({0})),
        Pad.circle(1, 11., 6., .4, 0, layers=frozenset({1})),
        Pad.circle(2, 6.05, 1.5, .4, 1, layers=frozenset({2})),
    ]
    ctx = Context(board, _layers(board, 1, "rust"), [(0, 0, 1)], options=Options(demand=False))
    ctx._regional_arrival_check = lambda: None
    conn = ctx.conns[1]
    how = dict(max_vias=1, through=False, hard_cap=True)
    plan = path.find(ctx, conn, **how)
    point, = plan.vias
    assert [r.layer for r in plan.routes] == [0, 1] and ctx.legal.exactly(*point)
    pm = ctx.layers[2].pmap
    tri = int(path.locate(pm, np.array([point]))[0])
    assert tri >= 0 and sites.room(pm, tri, point) < sites.MIN_ROOM * sites.SITE_RADIUS
    assert not ctx.commit(conn, plan)

    # Moving the via must not bypass exact copper checks or leave partial sites.
    with monkeypatch.context() as guard:
        guard.setattr(ctx.legal, "exactly", lambda *_: False)
        assert not path._retry_regional_vias(ctx, conn, plan)
        assert not conn.routed and all(not layer.pmap.sites for layer in ctx.layers)

    monkeypatch.setattr(path, "find", lambda *_a, **_kw: pytest.fail("unexpected new search"))
    assert path.place(ctx, conn, plan, **how)
    assert plan.vias == [point] and conn.routed
    pad, = conn.sites
    moved = ctx.pad_centre(pad)
    assert moved != point and ctx.legal.exactly(*moved)
    assert all(layer.pmap.sites[pad].centre == moved for layer in ctx.layers)
    assert [ctx.conns[w].layer for w in conn.pieces] == [0, 1]
    lines, violations, _ = _realize(ctx)
    assert not violations and set(lines) == set(conn.pieces)


@pytest.mark.parametrize("native,window", [(True, False), (False, True)])
def test_ordinary_search_and_non_native_windows_keep_the_original_retry(monkeypatch, native, window):
    ctx = SimpleNamespace(board=SimpleNamespace(native_easyeda=native), options=Options(), commit=lambda *_: False)
    if window:
        ctx._regional_arrival_check = lambda: None
    requested = []
    monkeypatch.setattr(path, "_retry_regional_vias", lambda *_: pytest.fail("unexpected via displacement"))
    monkeypatch.setattr(path, "find", lambda *args, **kw: requested.extend(kw["struck"]))
    plan = path.Path([], [(5., 2.)])
    assert not path.place(ctx, None, plan)
    assert requested == plan.vias


def test_only_new_sites_without_room_move_and_each_reserves_drill_pitch():
    fresh = [(2, (1., 1.), 0.), (4, (1.8, 1.), .001), (5, (4., 1.), .02)]
    fixed = np.asarray([[1., 1.8]])
    chosen = {}

    def check(joint, points):
        assert joint in (2, 4)
        neighbours = [fresh[1][1]] if joint == 2 else [chosen[2]]
        for p in points:
            assert all(math.dist(p, other) >= .8 for other in [*neighbours, *fixed])
        chosen[joint] = points[0]
        return 0

    edits = _core.regional_retry_vias(fresh, fixed, .02, .8, check)
    assert edits == [(2, chosen[2]), (4, chosen[4])]
    assert math.dist(chosen[2], chosen[4]) >= .8
    assert _core.regional_retry_vias(fresh, fixed, .02, .8, lambda n, pts: 0 if n == 2 else None) == []

    def expired(*_):
        raise regional.Expired()

    with pytest.raises(regional.Expired):
        _core.regional_retry_vias(fresh, fixed, .02, .8, expired)
