"""Electrical gaps can outlive every open edge of the routing tree."""
import pickle
from time import monotonic

import pytest
from shapely.geometry import box

from weaveengine import router
from weaveengine.board import Board, Pad, Rules
from weaveengine.execution import connection_counts, verified_connectivity
from weaveengine.fabrication import assess_result
from weaveengine.io.dsn import Design
from weaveengine.plan import regional, signal_bridge
from weaveengine.plan.context import Context, Options
from weaveengine.plan.local_rules import LocalRules
from weaveengine.realize import drc
from weaveengine.settings import Settings


def _without_roots(*, plane=False, layers=2):
    board = Board.rectangle(26, 12, Rules(.2, .2), layers=[f"face-{i}" for i in range(layers)])
    board.native_easyeda = board.allow_empty_layers = True
    net = 0 if plane else 7
    board.net_names = {net: "supply" if plane else "bus_x"}
    board.pads = [Pad.circle(pid, x, 6, .28, net, layers=frozenset({0}))
                  for pid, x in ((21, 5), (42, 8.5))]
    if plane:
        board.estimated_planes = True
        board.plane_nets = {net}
        board.pours = [(net, 0, box(7.4, 4.5, 10, 7.5))]
    opts = Options(vias=False, demand=False, regional_recovery=True, easyeda_orfaos=True)
    ctx = Context(board, router._layers(board, 1), [], options=opts, workers=1)
    ctx.resume_maps, ctx.route_started = [], monotonic()
    base = router._draft(ctx, *router._realize(ctx)).summary()
    base.stats["checkpoint_pad_groups"] = {n: [sorted(g) for g in groups]
                                           for n, groups in verified_connectivity(base).items()}
    return ctx, base


def _propose(ctx, base):
    return signal_bridge.propose(ctx, base, lambda: None, monotonic() + 30, {"attempted": 0})


def _check_recovery(ctx, base):
    before = verified_connectivity(base)
    assert connection_counts(before) == (0, 1)
    assert not ctx.conns and not ctx.unrouted
    candidate = _propose(ctx, base)
    assert candidate is not None and candidate.polylines
    after = verified_connectivity(candidate)
    assert regional.improves(before, after) and connection_counts(after) == (1, 1)
    assert signal_bridge.witnessed(candidate.stats["_signal_pairs"], after)
    assert not signal_bridge.witnessed(candidate.stats["_signal_pairs"], before)
    assert signal_bridge.retained_contacts(candidate, after)
    assert not signal_bridge.retained_contacts(candidate, before)
    assert not candidate.violations
    for layer in set(candidate.wire_layer.values()):
        lines = {w: pts for w, pts in candidate.polylines.items() if candidate.wire_layer[w] == layer}
        assert not drc.check(candidate.board, lines, candidate.wire_net, layer)
    design = Design("small", ctx.board, net_ids={name: n for n, name in ctx.board.net_names.items()})
    assert assess_result(design, candidate, Settings(fabrication_profile="original"), (.2, .2))[0].ok

    # The physical gain must not make the count of pending tree edges negative.
    assert not base.polylines and base.kept["key"] == (0, 0, 0)
    assert not getattr(ctx, "regional_patches", ())
    assert not candidate.connections and not candidate.unrouted
    kept = pickle.loads(pickle.dumps(candidate.kept, protocol=5))
    assert kept["key"][:2] == (0, 0) and kept["key"][2] > 0
    assert kept["snapshot"]["next"][0] > max(candidate.polylines)
    assert all(not patch.roots for patch in kept["snapshot"]["regional_patches"])
    router._adopt(ctx, kept)
    assert not ctx.conns and not ctx.unrouted and not regional.locked_roots(ctx)
    assert kept["key"] == router._key(ctx, kept["lines"], [])
    restored = router._draft(ctx, *router._realize(ctx))
    assert restored.polylines == candidate.polylines and verified_connectivity(restored) == after
    assert not signal_bridge.retained_contacts(restored, before)
    router._adopt(ctx, base.kept)
    assert not getattr(ctx, "regional_patches", ())
    assert verified_connectivity(router._draft(ctx, *router._realize(ctx))) == before
    return candidate


@pytest.mark.parametrize("layers", [2, 6])
def test_missing_signal_root_recovers_without_creating_a_tree_edge(layers):
    ctx, base = _without_roots(layers=layers)
    _check_recovery(ctx, base)


def test_orphan_recovers_to_a_live_plane_without_a_tree_edge():
    ctx, base = _without_roots(plane=True, layers=1)
    assert base.stats["plane_left"] == [21]
    candidate = _check_recovery(ctx, base)
    assert not candidate.stats["plane_left"]
    assert candidate.stats["plane_islands"]["nets"]["supply"]["connected_pads"] == 2
    assert regional.plane_witnesses_match(candidate, verified_connectivity(candidate))
    assert not regional.plane_witnesses_match(candidate, verified_connectivity(base))
    ctx.options.easyeda_orfaos = False
    assert _propose(ctx, base) is None


@pytest.mark.parametrize("plane", [False, True])
def test_missing_root_never_bypasses_declared_current(plane):
    ctx, base = _without_roots(plane=plane)
    settings = Settings(relaxamento_correntes={"SUPPLY" if plane else "BUS_X": 4})
    ctx.options.local_rules = LocalRules.for_board(settings, ctx.board)
    assert _propose(ctx, base) is None
