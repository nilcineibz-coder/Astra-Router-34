"""End-to-end local searches against synthetic native copper."""
from time import monotonic

import pytest
from shapely.geometry import LineString, box

from weaveengine import router
from weaveengine.board import Board, Obstacle, Pad, Rules
from weaveengine.execution import connection_counts, verified_connectivity
from weaveengine.fabrication import assess_result
from weaveengine.io.dsn import Design
from weaveengine.plan import regional, signal_bridge
from weaveengine.plan.context import Context, Options
from weaveengine.settings import Settings


def prepare(distance, layers, barrier=None):
    board = Board.rectangle(distance + 20, 24, Rules(.2, .2), layers=[f"cu-{i}" for i in range(layers)])
    board.native_easyeda = True
    board.net_names = {7: "signal", 9: "fixed"}
    board.pads = [Pad.circle(10, 10, 12, .4, 7), Pad.circle(40, 10 + distance, 12, .4, 7)]
    if barrier is not None:
        board.obstacles.append(Obstacle(barrier, net_id=9))
    options = Options(vias=False, demand=False, regional_recovery=True)
    ctx = Context(board, router._layers(board, 1), [(7, 10, 40)], options=options, workers=1)
    ctx.variant, ctx.resume_maps, ctx.route_started = 0, [], monotonic()
    base = router._draft(ctx, *router._realize(ctx)).summary()
    base.stats["checkpoint_pad_groups"] = {n: [sorted(g) for g in parts]
                                           for n, parts in verified_connectivity(base).items()}
    assert connection_counts(verified_connectivity(base)) == (0, 1)
    return ctx, base


def recover(ctx, base):
    result = signal_bridge.propose(ctx, base, lambda: None, monotonic() + 30, {"attempted": 0})
    assert result and not result.violations and not result.vias
    assert ctx.unrouted == {1} and not base.polylines
    assert connection_counts(verified_connectivity(result)) == (1, 1)
    design = Design("native", ctx.board, net_ids={"signal": 7, "fixed": 9})
    assert assess_result(design, result, Settings(fabrication_profile="original"), (.2, .2))[0].ok
    router._adopt(ctx, result.kept)
    assert not ctx.unrouted
    assert router._draft(ctx, *router._realize(ctx)).polylines == result.polylines
    return LineString(next(iter(result.polylines.values())))


@pytest.mark.parametrize("layers", [2, 6])
def test_window_grows_only_after_fixed_copper_blocks_the_first_attempt(monkeypatch, layers):
    wall = box(15, 7.5, 17, 16.5)
    ctx, base = prepare(12, layers, wall)
    route = regional._route_window
    attempts = []

    def observed(live, result, area, *args, **kwargs):
        attempts.append(area)
        return route(live, result, area, *args, **kwargs)

    monkeypatch.setattr(regional, "_route_window", observed)
    line = recover(ctx, base)
    first, last = attempts[0], attempts[-1]
    assert first.bounds == pytest.approx((6., 8., 26., 16.))
    assert last.covers(first) and last.area > first.area
    assert not first.covers(line) and last.covers(line)
    assert line.distance(wall) >= ctx.board.rules.drawn(7) / 2 + ctx.board.rules.clearance - 1e-8
    assert base.board.obstacles[0].shape.equals(wall)


def test_long_pair_gets_a_local_map_even_when_its_span_exceeds_the_old_limit():
    ctx, base = prepare(35, 2)
    assert 35 > regional.MAX_SPAN
    assert recover(ctx, base).length == pytest.approx(35.)


def test_wider_windows_never_cross_a_full_height_foreign_wall():
    ctx, base = prepare(12, 2, box(15, 0, 17, 24))
    assert signal_bridge.propose(ctx, base, lambda: None, monotonic() + 30, {"attempted": 0}) is None
    assert ctx.unrouted == {1} and not base.polylines
    assert connection_counts(verified_connectivity(base)) == (0, 1)
