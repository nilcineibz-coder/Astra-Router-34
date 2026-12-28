import pytest
import numpy as np
from types import SimpleNamespace
from tests.test_algorithm_effort import context
from weaveengine.plan import ripup
from weaveengine.plan.path import find

@pytest.mark.parametrize("fail_restore", [False, True])
def test_passage_keeps_displaced_connection_or_reverts(monkeypatch, fail_restore):
    ctx = context()
    owner, target = list(ctx.conns)[:2]
    assert ctx.commit(ctx.conns[owner], find(ctx, ctx.conns[owner], hard_cap=True))
    old = ctx.snapshot()
    initial = set(ctx.unrouted)
    if fail_restore:
        monkeypatch.setattr(ripup, "find", lambda board, conn, **kw: None if conn.wire_id == owner else find(board, conn, **kw))
    path = SimpleNamespace(blocking={owner}, routes=[])
    assert ripup.open_passage(ctx, target, path) == (not fail_restore)
    assert ctx.conns[owner].routed
    if fail_restore:
        np.testing.assert_equal(ctx.snapshot(), old)
    else:
        assert ctx.unrouted == initial - {target}

def test_saved_batch_pad_partitions_match_copper():
    from tests.test_bounded_routing import board, valid
    from weaveengine.execution import RunControl, RunLimits, copper_connectivity
    from weaveengine.plan.context import Options
    from weaveengine.router import route_board
    events = []
    result = route_board(board(), options=Options(portfolio=1, global_selection=False), workers=1,
                         search_control=RunControl(RunLimits(60, 50, 0)), validate_checkpoint=valid,
                         events=events.append)
    checkpoints = [event["result"] for event in events if event["type"] == "checkpoint"]
    assert len(checkpoints) >= 2
    for saved in checkpoints + [result]:
        expected = {n: sorted(sorted(group) for group in parts) for n, parts in copper_connectivity(saved).items()}
        assert saved.stats["checkpoint_pad_groups"] == expected
