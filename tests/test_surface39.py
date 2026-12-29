"""Regression tests for short, same-layer bridges on a validated checkpoint."""
from time import monotonic
from types import SimpleNamespace

import pytest
from shapely.geometry import Point, box

from weaveengine import _core, router
from weaveengine.board import Board, Pad, Rules
from weaveengine.execution import connection_counts, verified_connectivity
from weaveengine.layer_policy import LayerConstraint
from weaveengine.plan import signal_bridge
from weaveengine.plan.context import Context, Options
from weaveengine.realize.drc import check
from weaveengine.realize.local_check import LocalCheck


def fixture39(*, root=False):
    board = Board.rectangle(18, 12, Rules(.508, .21, protect_class_widths=True), layers=["A", "B"])
    board.native_easyeda = True
    board.net_names = {1: "supply", 2: "other"}
    board.pads = [Pad.rect(i, 5 + i * .5, 6, .34, 1.35, net, layers=frozenset({0}))
                  for i, net in enumerate([2, 1, 1, -1])]
    options = Options(demand=False, vias=False, regional_recovery=True)
    options.gestao39 = True
    ctx = Context(board, router._layers(board, 1), [(1, 1, 2)] if root else [],
                  options=options, workers=1)
    ctx.variant, ctx.resume_maps = 0, []
    base = router._draft(ctx, {}, [], {}).summary()
    base.stats["checkpoint_pad_groups"] = {n: [sorted(g) for g in parts]
                                            for n, parts in verified_connectivity(base).items()}
    return ctx, base


def propose(ctx, base, **kwargs):
    return signal_bridge.propose(ctx, base, lambda: None, monotonic()+15, {"attempted": 0}, **kwargs)


@pytest.mark.parametrize("root", [True, False])
def test_short_bridge_at_nominal_width_survives_resume(root):
    ctx, base = fixture39(root=root)
    local = LocalCheck(base)
    centres = [base.board.pad(i).centre for i in (1, 2)]
    assert not local.allows_copper(local.track(("probe",), 0, 1, centres, .508))
    candidate = propose(ctx, base)
    assert candidate and len(candidate.polylines) == 1 and not candidate.vias
    patch = candidate.kept["snapshot"]["regional_patches"][-1]
    assert patch.details["surface39"] and bool(patch.roots) == root
    wire, points = next(iter(candidate.polylines.items()))
    assert local.allows_copper(local.track(("probe",), 0, 1, points, .508))
    assert all(base.board.pad(i).shape.contains(Point(xy)) and xy != base.board.pad(i).centre
               for i, xy in zip((1, 2), points))
    assert candidate.wire_pads[wire] == (1, 2)
    assert candidate.wire_layer[wire] == 0
    assert not check(candidate.board, candidate.polylines, candidate.wire_net, 0)
    assert not signal_bridge.retained_contacts(candidate, verified_connectivity(base))
    groups = verified_connectivity(candidate)
    assert connection_counts(groups) == (1, 1)
    assert signal_bridge.retained_contacts(candidate, groups)
    assert not base.polylines and connection_counts(verified_connectivity(base)) == (0, 1)
    router._adopt(ctx, candidate.kept)
    restored = router._draft(ctx, *router._realize(ctx))
    assert restored.polylines == candidate.polylines
    assert verified_connectivity(restored) == groups


@pytest.mark.parametrize("constraint", ["plane", "other_layer", "reserved", "keepout", "width"])
def test_surface_checker_obeys_project_constraints(constraint):
    ctx, base = fixture39()
    b = base.board
    if constraint == "plane":
        b.plane_nets = {1}
    elif constraint == "other_layer":
        b.pad(2).layers = frozenset({1})
    elif constraint == "reserved":
        b.layer_constraints[0] = LayerConstraint(allowed_nets=frozenset({2}))
    elif constraint == "keepout":
        b.add_keepout([(5.74, 4.), (5.76, 4.), (5.76, 8.), (5.74, 8.)])
    else:
        b.width_regions = [(0, box(5., 4., 7., 8.), .1, .25, "narrow")]
    groups = [(1, [[1], [2]])]
    terminals = {i: (1, b.pad(i).centre, [layer for layer in (0, 1) if b.pad(i).on(layer)])
                 for i in (1, 2)}
    assert not signal_bridge._surface_sweep39(base, groups, terminals, [], {i: b.pad(i) for i in (1, 2)},
                                              1, lambda: None, {})
    assert not base.polylines


def test_sweep_does_not_consume_the_supervised_page_on_rejection():
    ctx, base = fixture39()
    ctx.search_observer = SimpleNamespace(runtime=SimpleNamespace(commands={"fill_best": (0, "v1")}))
    schedule = _core.FillSchedule()
    schedule.bridge_due38(0, 2, 0, [0], "v1", True)
    seen = []
    def visit(i):
        seen.append(i)
        return True
    first = propose(ctx, base, schedule=schedule, visit38=visit)
    assert first and first.stats["regional_patches"][0]["surface39"] and not seen
    assert schedule.advance_bridges38(seen, 1)
    propose(ctx, base, schedule=schedule, visit38=visit)
    assert seen == [0] and not base.polylines


def test_bounded_deterministic_pairs():
    rows = [(1, i, i, (.05*i, .3), [0]) for i in range(96)]
    nearest = _core.surface_pairs39(rows, 2., lambda: None)
    assert len(nearest) == 64
    assert nearest == _core.surface_pairs39(rows[::-1], 2., lambda: None)
    assert not _core.surface_pairs39([(0, 3, 5, (1., 2.), [0]), (0, 3, 7, (1.5, 2.), [0])],
                                     2., lambda: None)
