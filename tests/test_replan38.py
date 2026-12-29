"""Local negotiation on synthetic boards with real maps, placement and DRC."""
from dataclasses import replace

import pytest

from weaveengine import resources, router
from weaveengine.board import Board, Component, LayerConstraint, Pad, Rules
from weaveengine.execution import connection_counts, verified_connectivity
from weaveengine.plan import candidates, replan38, residual, ripup
from weaveengine.plan.context import Context, Options
from weaveengine.topo.effort import SearchDeferred


def _board(backend="rust", via=False):
    board = Board.rectangle(30, 20, Rules(.2, .2), layers=["Top", "Plane", "Bottom"])
    board.native_easyeda = board.allow_empty_layers = True
    board.layer_constraints[1] = LayerConstraint(allowed_nets=frozenset({99}))
    board.net_names = {0: "A", 1: "B"}
    # Opposite terminal order needs a change of corridor or layer. In the
    # second fixture there is no common layer between either pad pair.
    board.pads = [Pad.circle(2 * side + n, x, 6 + (n if via else n ^ side) * 7, .45, n,
                             layers=frozenset({2 * side}) if via else None)
                  for side, x in enumerate((3, 27)) for n in range(2)]
    board.components = [Component("A", x=-3, y=10, pads=[0, 1]),
                        Component("B", x=33, y=10, pads=[2, 3])]
    return Context(board, router._layers(board, 1, backend), [(n, n, n + 2) for n in range(2)],
                   options=Options(core_backend=backend, coordenacao37=True, gestao38=True), workers=1)


def _clean(ctx):
    assert not ctx.unrouted and ctx.trail is None
    assert not ctx.layers[1].state.wire_path
    assert all(layer.state.check_invariants() for layer in ctx.layers)
    result = router._draft(ctx, *router._realize(ctx))
    assert connection_counts(verified_connectivity(result)) == (2, 2)
    assert not result.violations


@pytest.mark.parametrize("backend", ["python", "rust"])
def test_negotiation_changes_crossing_choices_without_double_booking(backend, monkeypatch):
    ctx = _board(backend)
    ctx._recurring38 = True  # exercise the real supervisor's DRC trigger
    ctx._groups37 = {1: 17, 2: 17}
    ctx.work_metrics["groups37"] = 19
    residual.prepare(ctx, None)
    book = ctx._flow
    original = candidates.generate

    def once(view, *args, **kwargs):
        assert view._pricing37 and view._flow is None
        return original(view, *args, **kwargs)

    monkeypatch.setattr(candidates, "generate", once)
    ripup.negotiate(ctx, max_rounds=1)
    assert ctx._groups37 == {1: 17, 2: 17} and ctx.work_metrics["groups37"] == 19
    assert not hasattr(ctx, "_coordinator37") and not hasattr(ctx, "_pricing37")
    assert ctx._flow is book
    assert ctx.work_metrics["replan_placed38"] == 2
    assert ctx.work_metrics["replan_changed38"] >= 1
    assert 0 < ctx.work_metrics["replan_nodes38"] <= 4 + 4**2
    assert {ctx.conns[w].layer for w in (1, 2)} == {0, 2}
    assert all(not any(layer.demand) for layer in ctx.layers)
    _clean(ctx)


@pytest.mark.parametrize("backend", ["python", "rust"])
def test_resumed_component_can_replan_both_vias(backend):
    ctx = _board(backend, via=True)
    assert not hasattr(ctx, "_groups37")
    assert replan38.replan38(ctx, [2, 1]) == []
    for w in (1, 2):
        assert len(ctx.conns[w].sites) == 1
        assert [ctx.conns[p].layer for p in ctx.conns[w].pieces] == [0, 2]
    _clean(ctx)


@pytest.mark.parametrize("via", [False, True])
def test_second_insert_deferred_undoes_first_and_preserves_retry_order(via, monkeypatch):
    ctx = _board(via=via)
    before = ctx.snapshot()
    old = replan38.place

    def defer_second(ctx, *args, **kwargs):
        if len(ctx.unrouted) == 1:
            raise SearchDeferred()
        return old(ctx, *args, **kwargs)

    monkeypatch.setattr(replan38, "place", defer_second)
    assert replan38.replan38(ctx, [2, 1]) == [2, 1]
    assert ctx.unrouted == {1, 2} and ctx.trail is None
    assert ctx.work_metrics["replan_deferred38"] == 1
    assert all(not c.routed and not c.dead and not c.fails for c in ctx.conns.values())
    assert all(layer.state.check_invariants() for layer in ctx.layers)
    ripup._same(ctx, before)


def test_a_rejected_group_sleeps_until_its_corridor_changes(monkeypatch):
    ctx = _board()
    monkeypatch.setattr(replan38, "place", lambda *a, **kw: False)
    assert replan38.replan38(ctx, [1, 2]) == [1, 2]
    ctx.rounds += 1
    ctx.conns[2].fails += 1
    assert replan38.replan38(ctx, [2, 1]) == [2, 1]
    assert ctx.work_metrics["replan_groups38"] == ctx.work_metrics["replan_skips38"] == 1
    gate = ctx.layers[0].pmap.pad_edges[0][0]
    ctx.layers[0].state.hist[gate] += 1.0
    assert replan38.replan38(ctx, [2, 1]) == [2, 1]
    assert ctx.work_metrics["replan_groups38"] == 2


def test_no_work_outside_mode_or_under_memory_pressure_or_during_undo(monkeypatch):
    ctx = _board()
    before = ctx.snapshot()
    ctx.options.gestao38 = False
    assert replan38.replan38(ctx, [2, 1]) == [2, 1]
    ctx.options.gestao38 = True
    ctx.record()
    trail = ctx.trail
    assert replan38.replan38(ctx, [2, 1]) == [2, 1]
    assert ctx.trail is trail and not trail
    ctx.undo()
    ctx.deadline = 1.
    assert replan38.replan38(ctx, [1, 2]) == [1, 2]
    ctx.deadline = None
    monkeypatch.setattr(resources, "memory_info", lambda: resources.MemoryInfo(100, 1, "test"))
    assert replan38.replan38(ctx, [1, 2]) == [1, 2]
    assert "replan_groups38" not in ctx.work_metrics
    ripup._same(ctx, before)


@pytest.mark.parametrize("deferred", [True, False])
def test_empty_or_deferred_candidates_do_not_mark_a_connection_dead(deferred, monkeypatch):
    ctx = _board()
    ctx.options.vias = False

    def miss(*args, **kwargs):
        if deferred:
            raise SearchDeferred()
        return []

    monkeypatch.setattr(candidates, "generate", miss)
    assert replan38.replan38(ctx, [2, 1]) == [2, 1]
    assert replan38.replan38(ctx, [2, 1]) == [2, 1]
    assert ctx.work_metrics["replan_groups38"] == 1
    assert ctx.work_metrics.get("replan_deferred38", 0) == int(deferred)
    assert ctx.unrouted == {1, 2} and all(not c.dead and not c.fails for c in ctx.conns.values())
    assert not hasattr(ctx, "_pricing37")


def test_local_work_limit_is_per_group_and_per_round(monkeypatch):
    ctx = _board()
    todo = list(range(1, 1 + (replan38.MAX_GROUPS + 1) * replan38.MAX_WIRES))
    for w in todo[2:]:
        ctx.conns[w] = replace(ctx.conns[1], wire_id=w)
    ctx.unrouted.update(todo)
    seen = []

    def observe(ctx, group, history):
        seen.append(group)
        return []

    monkeypatch.setattr(replan38, "_plan", observe)
    assert replan38.replan38(ctx, todo) == todo
    assert len(seen) == replan38.MAX_GROUPS
    assert all(len(group) == replan38.MAX_WIRES for group in seen)
    assert [w for group in seen for w in group] == todo[:-replan38.MAX_WIRES]
