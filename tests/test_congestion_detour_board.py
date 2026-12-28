"""Route real copper across a throat wide enough for exactly one legal trace."""
import math

import pytest
from shapely.geometry import box

from weaveengine.board import Board, Obstacle, Pad, Rules
from weaveengine.execution import connection_counts, verified_connectivity
from weaveengine.fabrication import assess_result
from weaveengine.io.dsn import Design
from weaveengine.plan.candidates import generate_all
from weaveengine.plan.commit import commit_all
from weaveengine.plan.context import Context, Options, decompose
from weaveengine.plan.escape import prepare
from weaveengine.plan.select import select
from weaveengine.router import _draft, _layers, _realize
from weaveengine.settings import Settings


def throat_board(competing):
    board = Board.rectangle(18, 16, Rules(.20, .20), layers=["Cobre"])
    board.native_easyeda = True
    # One trace needs 0.60 mm; two with their clearance need 1.00 mm.
    gap = .79
    board.obstacles = [Obstacle(box(8.5, .01, 9.5, 5 - gap / 2)),
                       Obstacle(box(8.5, 5 + gap / 2, 9.5, 13))]
    nets = [("flex", (2., 5.32), (16., 5.32))]
    if competing:
        nets.append(("short", (6., 5.), (12., 5.)))
    for net, (name, src, dst) in enumerate(nets):
        board.net_names[net] = name
        for x, y in (src, dst):
            board.pads.append(Pad.circle(len(board.pads), x, y, .22, net, layers=frozenset({0})))
    return board


def route_throat(competing, field, backend):
    board = throat_board(competing)
    opts = Options(campo_congestionamento=field, ordem_ligacoes="comp_star_v2", core_backend=backend,
                   ripup=False, refine=False, vias=False, smooth=False, portfolio=1)
    layers = _layers(board, 1, backend)
    ctx = Context(board, layers, decompose(board, layers)[0], options=opts, seed=0, workers=1)
    if field:
        prepare(ctx)
    candidates = generate_all(ctx)
    commit_all(ctx, candidates, select(ctx, candidates))
    result = _draft(ctx, *_realize(ctx))
    design = Design("two corridors", board, net_ids={name: net for net, name in board.net_names.items()})
    measured, _ = assess_result(design, result, Settings(fabrication_profile="original"), (.20, .20))
    return result, measured, candidates


@pytest.mark.parametrize("backend", ["python", "rust"])
def test_long_route_frees_single_trace_throat(backend):
    baseline, before, _ = route_throat(True, False, backend)
    result, measured, candidates = route_throat(True, True, backend)
    # Even without the live pressure probe the expensive corridor is now
    # available to the normal candidate selection.
    assert before.ok and not baseline.violations
    assert connection_counts(verified_connectivity(baseline)) == (2, 2)
    assert measured.ok and not result.violations
    assert connection_counts(verified_connectivity(result)) == (2, 2)
    assert not result.vias
    baseline_flex, = (baseline.polylines[w] for w, n in baseline.wire_net.items() if n == 0)
    flex, = (result.polylines[w] for w, n in result.wire_net.items() if n == 0)
    short, = (result.polylines[w] for w, n in result.wire_net.items() if n == 1)
    assert max(y for x, y in flex) > 13
    assert max(y for x, y in short) < 6
    # The old cutoff applied to the A* path before the elastic is pulled.
    flex_id, = (w for w, n in result.wire_net.items() if n == 0)
    assert any(c.detour_reference and c.route.length > 1.5 * c.detour_reference for c in candidates[flex_id])
    assert max(y for x, y in baseline_flex) > 13
    assert sum(map(math.dist, flex, flex[1:])) > math.dist(flex[0], flex[-1])


@pytest.mark.parametrize("backend", ["python", "rust"])
def test_quiet_throat_preserves_exact_copper(backend):
    baseline, before, _ = route_throat(False, False, backend)
    result, after, _ = route_throat(False, True, backend)
    assert baseline.polylines == result.polylines
    assert before.ok and after.ok
    assert not result.violations and not result.vias
    assert connection_counts(verified_connectivity(result)) == (1, 1)
