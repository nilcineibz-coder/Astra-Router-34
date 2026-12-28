from copy import deepcopy

from shapely.geometry import box

from tests.test_easyeda_orphans import plane_board
from weaveengine import router
from weaveengine.board import Pad
from weaveengine.execution import connection_counts, verified_connectivity
from weaveengine.plan.context import Options


def test_no_gain_keeps_exact_audited_fanout_and_regional_geometry():
    board = plane_board([(4, 5, 1), (5, 6, 1), (7, 5, 0)], [(1, box(2, 2, 10, 9))])
    board.native_easyeda = board.allow_empty_layers = True
    board.net_names[1] = "signal"
    board.pads += [Pad.circle(i, x, 10., .3, 1, layers=frozenset({0})) for i, x in ((3, 4.), (4, 19.))]
    options = Options(portfolio=1, core_backend="rust", easyeda_orfaos=True, smooth=False, teardrops=False)
    seen = []
    result = router.route_board(board, options=options, workers=1, checkpoint=lambda _, item: seen.append(item))
    draft = seen[-1]
    stubs = draft.stats["fanout_wires"]
    assert stubs and not set(stubs).intersection(draft.kept["lines"])
    baseline = result.summary()
    kept = deepcopy(result.kept)
    baseline.kept = None
    trace = next(w for w in kept["lines"] if w in baseline.polylines)
    src, dst = baseline.wire_pads[trace]
    start, end = baseline.polylines[trace][0], baseline.polylines[trace][-1]
    mid = tuple((a+b)/2 for a,b in zip(start,end))
    # A bounded repair split this trace at a generated endpoint. The first
    # leg reuses the former trace ID, whose topological endpoints differ.
    reg = max(baseline.polylines) + 1
    pin = max(p.pad_id for p in (*baseline.board.pads, *baseline.vias)) + 1
    baseline.polylines[trace], baseline.polylines[reg] = [start, mid], [mid, end]
    baseline.wire_pads[trace], baseline.wire_pads[reg] = (src, pin), (pin, dst)
    baseline.wire_net[reg], baseline.wire_layer[reg] = baseline.wire_net[trace], baseline.wire_layer[trace]
    baseline.stats["regional_wires"] = [trace, reg]
    kept["validated_result"] = baseline
    # This is how older published drafts aliased their lines to an export.
    kept["lines"].update(baseline.polylines)
    kept["key"] = (-1, 0, 0)  # every new proposal loses to the retained state
    repeated = router.route_board(board, options=options, workers=1, resume=kept)
    assert repeated.stats["improved"] is False and repeated.kept
    assert repeated.polylines == baseline.polylines
    assert repeated.wire_pads == baseline.wire_pads == repeated.summary().wire_pads
    assert repeated.wire_net == baseline.wire_net and repeated.wire_layer == baseline.wire_layer
    assert repeated.vias == baseline.vias and repeated.stats["fanout_wires"] == baseline.stats["fanout_wires"]
    assert not set(repeated.kept["lines"]).intersection([*stubs, trace, reg])
    assert connection_counts(verified_connectivity(repeated)) == connection_counts(verified_connectivity(baseline))
