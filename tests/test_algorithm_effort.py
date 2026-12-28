import threading
from types import SimpleNamespace
from unittest.mock import Mock

import numpy as np
import pytest

from weaveengine import router
from weaveengine.bounded import SearchObserver
from weaveengine.plan.context import Context, Layer, Options, decompose
from weaveengine.topo import planar_map
from weaveengine.topo.effort import SearchDeferred, search_effort
from weaveengine.topo.search import route
from tests.test_router import crossing_board


def context():
    board = crossing_board()
    layers = [Layer(i, n, planar_map.build(board, i)) for i, n in enumerate(board.layers)]
    return Context(board, layers, decompose(board, layers)[0], options=Options(portfolio=1), workers=1)


def test_expensive_checkpoint_does_not_repeat_unchanged_state(monkeypatch):
    clock = [100.0]
    ctx = SimpleNamespace(conns={}, options=None, layers=[SimpleNamespace(
        state=SimpleNamespace(epoch=0), pmap=SimpleNamespace(changes=0))], snapshot=lambda: None)
    ctx.restore = lambda snap: setattr(ctx.layers[0].state, 'epoch', ctx.layers[0].state.epoch + 1)
    observer = SearchObserver(None, threading.Event(), None, 0, 1)
    observer.publish = Mock()
    def expensive(context):
        clock[0] += 2
        return {}, [], {}
    monkeypatch.setattr('weaveengine.bounded.time.monotonic', lambda: clock[0])
    monkeypatch.setattr(router, '_realize', expensive)
    monkeypatch.setattr(router, '_draft', lambda *args: SimpleNamespace(stats={}))
    monkeypatch.setattr('weaveengine.bounded._finish_checkpoint', lambda *args: None)
    observer(ctx, 'commit')
    observer(ctx, 'commit')
    clock[0] += 100
    observer(ctx, 'commit')
    assert observer.publish.call_count == 1
    ctx.layers[0].state.epoch += 1
    observer(ctx, 'commit')
    assert observer.publish.call_count == 2
    ctx.layers[0].state.epoch += 1
    observer(ctx, 'commit')
    assert observer.publish.call_count == 2  # cooldown counted from completion
    observer(ctx, 'finished')
    assert observer.publish.call_count == 3  # changed final geometry bypasses cooldown
    observer.stop.set()
    from weaveengine.parallel import Stopped
    with pytest.raises(Stopped):
        observer(ctx, 'commit')  # cancellation is checked even on a duplicate


def test_exhausted_astar_is_deferred_and_workspace_can_be_reused():
    ctx = context()
    conn = next(iter(ctx.conns.values()))
    layer = ctx.layers[0]
    with pytest.raises(SearchDeferred), search_effort(1):
        route(layer.pmap, layer.state, conn.src, conn.dst, ctx.params)
    found = route(layer.pmap, layer.state, conn.src, conn.dst, ctx.params)
    assert found is not None
    assert not conn.dead
    tables = layer.pmap._kernel_tables
    assert np.isinf(tables.g).all()
    assert (tables.parent == -1).all()


def test_deferred_connections_get_fair_progressive_retries(monkeypatch):
    from weaveengine.plan import commit
    ctx = context()
    ctx.options.ripup = False
    ctx.options.search_retry_passes = 2
    calls = []
    def defer(shared, wire):
        calls.append((wire, ctx._attempt_effort[wire]))
        return commit.DeferredRoute()
    monkeypatch.setattr(commit, '_place_task', defer)
    failed = commit.commit_all(ctx, {}, {})
    ids = set(ctx.conns)
    assert set(failed) == ctx.unrouted == ids
    for attempt in range(3):
        batch = calls[attempt * len(ids):(attempt + 1) * len(ids)]
        assert {w for w, _ in batch} == ids
        assert {budget for _, budget in batch} == {ctx.options.search_expansions * 4 ** attempt}
    assert all(not conn.dead for conn in ctx.conns.values())


def test_failed_early_repair_restores_every_connection(monkeypatch):
    from weaveengine.plan.path import find
    from weaveengine.plan import ripup
    ctx = context()
    for conn in list(ctx.conns.values()):
        assert ctx.commit(conn, find(ctx, conn, hard_cap=True))
    layer = next(l for l in ctx.layers if l.paths)
    gate = next(i for i, n in enumerate(layer.state.count) if n > 0)
    layer.state.cap[gate] = 0
    before = ctx.snapshot()
    wires = set(ctx.conns)
    monkeypatch.setattr(ripup, 'find', lambda *args, **kwargs: None)
    ripup.repair_congested(ctx, limit=1)
    assert ctx.work_metrics['early_repair_attempts'] == 1
    assert ctx.work_metrics['early_repair_improvements'] == 0
    assert set(ctx.conns) == wires and not ctx.unrouted
    np.testing.assert_equal(ctx.snapshot(), before)
