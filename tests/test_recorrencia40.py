"""Bounded early shoves must leave both ordinary recovery and the original board intact."""
from copy import deepcopy

import pytest
from shapely.geometry import LineString

from tests.test_shove29 import _window
from weaveengine.execution import connection_counts, verified_connectivity
from weaveengine.plan import regional, shove29
from weaveengine.plan.regional_policy import Stalls


def _case():
    ctx, base, guide, area = _window()
    ctx.board = base.board
    ctx.options.gestao39 = ctx.options.gestao40 = True
    ctx.unrouted = {1}
    ctx._regional_hints = {1: regional.Blockage(0, (10., 5.), tuple(guide.coords), (2,), 0., None)}
    ctx._regional_stalls = Stalls()
    ctx._repeats39 = {}
    return ctx, base, guide, area


def _observe(ctx, n, validated=frozenset()):
    ctx._repeats39 = {1: n} if n > 1 else {}
    stalls = ctx._regional_stalls
    stalls.step(ctx, validated)
    return stalls.due(ctx.options)


@pytest.mark.parametrize("flag", ["gestao40", "geometria_incremental", "regional_recovery"])
def test_early_shove_requires_all_opt_ins(flag):
    ctx, *_ = _case()
    setattr(ctx.options, flag, False)
    assert not _observe(ctx, 1)
    assert not _observe(ctx, 2)
    assert not _observe(ctx, 3)
    assert _observe(ctx, 4) == {1}  # Old stall threshold still present.


def test_early_shove_does_not_consume_normal_retry_or_repeat_on_stale_copper():
    ctx, *_ = _case()
    s = ctx._regional_stalls
    assert not _observe(ctx, 1)
    assert _observe(ctx, 2) == {1}
    assert s.early40 == {1}
    s.mark(1, b"stable")
    assert s.rows[1][2] == 2
    assert not _observe(ctx, 3)
    # The conventional fallback still runs even when material is unchanged.
    assert _observe(ctx, 4) == {1}
    assert not s.early40 and 1 not in s.tried
    s.mark(1, b"normal")
    assert not _observe(ctx, 5)
    assert _observe(ctx, 6) == {1}
    assert s.tried[1] == b"stable"
    s.mark(1, b"stable")
    assert s.tried[1] == b"normal"


def test_gain_near_the_wire_discards_early_push():
    ctx, *_ = _case()
    assert not _observe(ctx, 1)
    ctx._regional_hints[2] = regional.Blockage(0, (11., 5.), ())
    assert not _observe(ctx, 2, {2})
    assert ctx._regional_stalls.rows[1][2] == 0


def test_early_shove_solves_real_window_before_removing_neighbors(monkeypatch):
    ctx, base, guide, area = _case()
    events = []
    ctx.events = events.append
    assert not _observe(ctx, 1)
    assert _observe(ctx, 2) == {1}
    original = deepcopy(base.polylines)
    solves = []
    solve = regional._solve

    def record(ctx, base, roots, removed, cuts, area, level, check, approach, move, landing):
        solves.append((level, move))
        return solve(ctx, base, roots, removed, cuts, area, level, check, approach, move, landing)

    monkeypatch.setattr(regional, "_solve", record)
    patch, result = next(regional.proposals(ctx, base, (1, area.bounds, []), lambda: None))
    assert all(level == 0 and isinstance(move, shove29.Move) for level, move in solves)
    assert len(solves) <= 4
    assert any(a.get("action") == "before_rip40" for a in events)
    assert result.stats["_shove29_trial"]["shove29_contact"] == (0, 0, 1)
    assert patch.details["shove29"] == "cascade"
    assert connection_counts(verified_connectivity(result)) == (3, 3)
    assert base.polylines == original and connection_counts(verified_connectivity(base)) == (2, 3)


def test_guides_have_bounded_reach_and_propose_distinct_changes():
    ctx, _, _, area = _case()
    guide = LineString([(1., 5.), (19., 5.)])
    alternatives = list(shove29._guides40(guide, area, (10., 5.), .4))
    assert [name for name, _ in alternatives] == ["route", "left", "right"]
    flanks = [line for _, line in alternatives[1:]]
    assert all(area.covers(line) for line in flanks)
    assert flanks[0].distance(flanks[1]) == pytest.approx(.8)

    def solve(points):
        common = ("compact", 0., [(2, [(0., 0.), (0., 1.)])])
        return [common, ("lateral", 1., [(2, points)])]

    moves = list(shove29._changes40(ctx, ctx.conns[1], alternatives, lambda: None, solve, None, True))
    assert len(moves) == 4
    assert sum(m[0] == "compact" for m in moves) == 1


@pytest.mark.parametrize("key,value", [("manual_locks", [2]), ("manual_pins", {2: [(1., 5.1)]})])
def test_manual_locks_are_never_displaced(key, value):
    ctx, base, guide, area = _case()
    base.stats[key] = value
    ctx._repeats39 = {1: 2}
    for move in shove29.moves(ctx, base, ctx.conns[1], guide, area, {2}, 0, lambda: None):
        assert 2 not in move.removed


def test_cancel_aborts_before_displacement_without_changing_copper():
    ctx, base, guide, area = _case()
    original = deepcopy(base.polylines)
    _observe(ctx, 1)
    _observe(ctx, 2)
    def stop():
        raise regional.Expired()
    with pytest.raises(regional.Expired):
        list(regional.proposals(ctx, base, (1, area.bounds, []), stop))
    assert base.polylines == original
