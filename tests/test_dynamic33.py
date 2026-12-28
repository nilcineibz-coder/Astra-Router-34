"""A committed bridge connects two routed groups, never two arbitrary pads."""
import pickle

import pytest

from weaveengine import router
from weaveengine.board import Board, Pad, Rules
from weaveengine.execution import connection_counts, verified_connectivity
from weaveengine.plan.context import Context, Layer, Options
from weaveengine.plan.path import find, place
from weaveengine.plan.ripup import _same


def make(backend, enabled=True):
    board = Board.rectangle(24, 16, Rules(.2, .2), layers=["L1"])
    board.native_easyeda = True
    board.net_names = {0: "Group", 1: "Neighbour"}
    board.pads = [Pad.circle(i, x, y, .45, net) for i, (x, y, net) in enumerate(
        ((3, 4, 0), (11, 8, 0), (19, 8, 0), (3, 12, 1), (19, 12, 1)))]
    opts = Options(vias=False, ordem_ligacoes="comp_star_v2", reconexao_dinamica33=enabled,
                   core_backend=backend)
    layers = [Layer(0, "L1", router._build_task(board, (0, backend)))]
    ctx = Context(board, layers, [(0, 0, 1), (0, 0, 2), (1, 3, 4)], options=opts, workers=1)
    first = ctx.conns[1]
    assert ctx.commit(first, find(ctx, first, hard_cap=True))
    return ctx


@pytest.mark.parametrize("backend", ["python", "rust"])
def test_bridge_reaches_pad_in_other_group_and_survives_resume(backend):
    ctx = make(backend)
    old = ctx.snapshot()
    rank = ctx.comp_star_rank.copy()
    c = ctx.conns[2]
    # The initial pair failed. Only 1--2 remains between the two groups.
    assert place(ctx, c, None)
    assert (c.src, c.dst) == (1, 2) and c.routed
    assert ctx.unrouted == {3} and ctx.comp_star_rank == rank
    assert ctx.work_metrics["bridge33_placed"] == 1
    result = router._draft(ctx, *router._realize(ctx))
    assert connection_counts(verified_connectivity(result)) == (2, 3)
    assert not result.violations
    new = pickle.loads(pickle.dumps(ctx.snapshot(portable=True, compact=True)))
    worker = make(backend)
    worker.restore(new)
    assert worker.conns[2].src == 1
    worker.rip(2)
    assert worker.unrouted == {2, 3}
    assert all(2 in worker.layers[0].air_index[g] for g in worker.conns[2].airwire[0].gates)
    worker.restore(old)
    assert worker.conns[2].src == 0
    ctx.restore(old)
    assert (c.src, c.dst) == (0, 2) and not c.routed
    # Taking out the only supporting wire must invalidate the previous union.
    ctx.rip(1)
    assert not place(ctx, c, None)
    ctx.restore(new)
    assert (c.src, c.dst) == (1, 2) and c.routed
    assert ctx.layers[0].state.check_invariants()
    # No speculative change in record/undo, even with a bridge in the seed.
    saved = ctx.lift(c)
    ctx.record()
    assert not place(ctx, c, None)
    assert ctx.commit(c, find(ctx, c, hard_cap=True))
    ctx.undo()
    ctx.put_back(c, saved)
    assert (c.src, c.dst) == (1, 2) and c.routed
    assert ctx.layers[0].state.check_invariants()


@pytest.mark.parametrize("backend", ["python", "rust"])
def test_lift_restores_neighbour_bridge_and_demand(backend):
    ctx = make(backend)
    c, neighbour = ctx.conns[2], ctx.conns[3]
    assert ctx.commit(neighbour, find(ctx, neighbour, hard_cap=True))
    before = dict(ctx.snapshot(), states=[l.state.export() for l in ctx.layers])
    demand = ctx.layers[0].demand.copy()
    saved = ctx.lift(neighbour)
    assert place(ctx, c, None) and c.src == 1
    ctx.put_back(neighbour, saved)
    _same(ctx, before)
    assert (c.src, c.dst) == (0, 2) and not c.routed
    assert ctx.unrouted == {2} and ctx.layers[0].demand == pytest.approx(demand)
    assert ctx.layers[0].state.check_invariants()


def test_bypass_when_disabled_or_constrained():
    off = make("rust", False)
    assert not place(off, off.conns[2], None)
    ctx = make("rust")
    assert not place(ctx, ctx.conns[2], None, hard_cap=True)
    assert not place(ctx, ctx.conns[3], None)
    assert "bridge33_probes" not in ctx.work_metrics


@pytest.mark.parametrize("backend", ["python", "rust"])
def test_existing_plated_pad_changes_the_usable_layer(backend):
    board = Board.rectangle(24, 16, Rules(.2, .2), layers=["Top", "Bottom"])
    board.native_easyeda = True
    board.net_names = {6: "Rail"}
    board.pads = [Pad.circle(10, 3, 5, .45, 6, layers=frozenset({0})),
                  Pad.circle(11, 9, 7, .45, 6),
                  Pad.circle(12, 19, 9, .45, 6, layers=frozenset({1}))]
    opts = Options(vias=False, reconexao_dinamica33=True, core_backend=backend)
    layers = [Layer(i, n, router._build_task(board, (i, backend))) for i, n in enumerate(board.layers)]
    ctx = Context(board, layers, [(6, 10, 11), (6, 10, 12)], options=opts, workers=1)
    first, c = ctx.conns.values()
    assert ctx.commit(first, find(ctx, first, through=False, hard_cap=True))
    direct = find(ctx, c, max_vias=0, through=False)
    assert not c.layers and direct is None
    assert place(ctx, c, direct)
    assert (c.src, c.dst, c.layer, c.layers) == (11, 12, 1, (1,))
    assert not c.sites
    result = router._draft(ctx, *router._realize(ctx))
    assert connection_counts(verified_connectivity(result)) == (2, 2)
    assert not result.violations
