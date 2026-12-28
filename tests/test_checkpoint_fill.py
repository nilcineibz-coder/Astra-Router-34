import copy
from time import monotonic
from types import SimpleNamespace

import pytest

from weaveengine import cold, parallel
from weaveengine.board import Board, Pad, Rules
from weaveengine.execution import connection_counts, verified_connectivity
from weaveengine.fabrication import assess_result
from weaveengine.io.dsn import Design
from weaveengine.plan.checkpoint_fill import try_fill
from weaveengine.plan.context import Context, Options
from weaveengine.plan.path import find, place
from weaveengine.plan.regional import improves
from weaveengine.router import _draft, _layers, _realize
from weaveengine.settings import Settings


@pytest.mark.parametrize("disk", [False, True])
def test_spare_worker_fills_validated_checkpoint_without_touching_live_search(tmp_path, disk):
    board = Board.rectangle(20, 15, Rules(.2, .2), layers=["L1"])
    board.native_easyeda = True
    board.net_names = {0: "A", 1: "B"}
    board.pads = [Pad.circle(i, x, y, .4, net) for i, (x, y, net) in
                  enumerate(((2, 4, 0), (15, 4, 0), (2, 10, 1), (15, 10, 1)))]
    opts = Options(vias=False, demand=False, regional_recovery=True, regional_changed_rounds=2)
    ctx = Context(board, _layers(board, 1), [(0, 0, 1), (1, 2, 3)], options=opts, workers=1)
    ctx.resume_maps = []
    ctx.route_started = monotonic()
    ctx.variant = 1
    with cold.scope(tmp_path if disk else None):
        seed = copy.copy(ctx)
        seed.layers = parallel.park(ctx.layers)
        ctx.fill_seed = parallel.park(seed)
        try:
            cold.bind(ctx.layers)
            assert place(ctx, ctx.conns[1], find(ctx, ctx.conns[1], hard_cap=True), hard_cap=True)
            baseline = _draft(ctx, *_realize(ctx))
            before = verified_connectivity(baseline)
            assert connection_counts(before) == (1, 2)
            baseline.stats["checkpoint_pad_groups"] = {
                net: [sorted(part) for part in parts] for net, parts in before.items()}
            saved = cold.save(baseline.summary(), folder=tmp_path)
            # The negotiating variant has already ripped the valid wire up.
            ctx.rip(1)
            root = SimpleNamespace(folder=tmp_path, commands={"fill_best": (1, str(saved.path))},
                                   workers={0: (100, 0), 1: (200, 0)}, updates=[])
            received = []

            def submit(candidate, *, until):
                received.append(candidate)
                return True

            observer = SimpleNamespace(runtime=root, deadline=monotonic() + 30, check=lambda: None, publish=submit)
            try_fill(ctx, observer)
            assert not received
            ctx.rounds = 2
            try_fill(ctx, observer)
            assert len(received) == 1
            candidate = received[0]
            after = verified_connectivity(candidate)
            assert connection_counts(after) == (2, 2) and improves(before, after)
            assert candidate.kept and not candidate.violations
            design = Design("example", board, net_ids={"A": 0, "B": 1})
            assert assess_result(design, candidate, Settings(fabrication_profile="original"), (.2, .2))[0].ok
            assert ctx.unrouted == {1, 2}
            assert root.updates[-1]["submitted"] and root.updates[-1]["attempted"] == 1
            ctx.rounds += 2
            try_fill(ctx, observer)
            assert len(received) == 1
        finally:
            ctx.fill_seed.remove()
            seed.layers.remove()


def test_native_portfolio_parks_a_picklable_fill_seed_and_closes_workers():
    from weaveengine.execution import RunControl, RunLimits
    from weaveengine.realize.drc import check
    from weaveengine.router import route_board

    board = Board.rectangle(12, 10, Rules(.2, .2), layers=["a", "b"])
    board.native_easyeda = True
    board.net_names = {0: "one"}
    board.pads = [Pad.circle(i, x, 5, .3, 0) for i, x in enumerate((2, 10))]
    opts = Options(demand=False, regional_recovery=True, portfolio=2, vias=False)
    events = []
    result = route_board(board, workers=2, options=opts, search_control=RunControl(RunLimits(30, 100, 0)),
                         validate_checkpoint=lambda r: not check(r.board, r.polylines, r.wire_net),
                         events=events.append)
    assert connection_counts(verified_connectivity(result)) == (1, 1)
    assert len({event["variant"] for event in events if event["type"] == "variant_memory"
                and event["action"] == "opened"}) == 2
