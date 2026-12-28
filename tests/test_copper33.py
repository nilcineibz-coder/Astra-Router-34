"""Physical reconnection without modifying the original frozen checkpoint."""
from time import monotonic

from shapely.geometry import Point, box

from weaveengine import router
from weaveengine._core import FillSchedule
from weaveengine.board import Board, Obstacle, Pad, Rules
from weaveengine.execution import _length, connection_counts, verified_connectivity
from weaveengine.fabrication import assess_result
from weaveengine.io.dsn import Design
from weaveengine.layer_policy import LayerConstraint
from weaveengine.plan import signal_bridge
from weaveengine.plan.context import Context, Options
from weaveengine.plan.path import find, place
from weaveengine.settings import Settings


def _board33(positions, edges, placed=()):
    board = Board.rectangle(82, 24, Rules(.2, .2), layers=["front", "reserved"])
    board.native_easyeda = True
    board.layer_constraints[1] = LayerConstraint(allowed_nets=frozenset({8}))
    board.net_names = {7: "test", 8: "reserved"}
    board.pads = [Pad.circle(i, x, y, .4, 7, layers=frozenset({0}))
                  for i, (x, y) in enumerate(positions, 10)]
    opts = Options(vias=False, demand=False, regional_recovery=True, reconexao_dinamica33=True)
    ctx = Context(board, router._layers(board, 1), [(7, a, b) for a, b in edges], options=opts, workers=1)
    ctx.variant, ctx.resume_maps, ctx.route_started = 3, [], monotonic()
    for w in placed:
        assert place(ctx, ctx.conns[w], find(ctx, ctx.conns[w], hard_cap=True), hard_cap=True)
    base = router._draft(ctx, *router._realize(ctx)).summary()
    base.stats["checkpoint_pad_groups"] = {n: [sorted(g) for g in groups]
                                           for n, groups in verified_connectivity(base).items()}
    return ctx, base


def _propose(ctx, base, **kwargs):
    metrics = {"attempted": 0}
    result = signal_bridge.propose(ctx, base, lambda: None, monotonic() + 20, metrics, **kwargs)
    return result, metrics


def test_dynamic33_bridges_the_interiors_of_two_existing_trunks(monkeypatch):
    ctx, base = _board33([(4, 5), (78, 5), (31, 14), (51, 14)],
                         [(10, 11), (12, 13), (10, 12)], (1, 2))
    # Even the closest two pads exceed the nominal 24 mm local window.
    route = signal_bridge.regional._route_window
    def block_original_pads(live, result, area, pairs, pins, *args, **kwargs):
        if any(endpoint in (10, 11, 12, 13) for endpoint in pairs[0][1:]):
            return None
        return route(live, result, area, pairs, pins, *args, **kwargs)
    monkeypatch.setattr(signal_bridge.regional, "_route_window", block_original_pads)
    # Simulate pads inaccessible to *both* engines. The separate direct
    # landing check can otherwise connect to pad 12 without a terminal edge.
    physical = signal_bridge._physical33
    def only_inside_trunks(result, job, area, ends, *args, **kwargs):
        if any(p.pad_id in (10, 11, 12, 13) for p in ends):
            return None
        return physical(result, job, area, ends, *args, **kwargs)
    monkeypatch.setattr(signal_bridge, "_physical33", only_inside_trunks)
    before = dict(base.polylines)
    result, metrics = _propose(ctx, base)
    assert result and metrics["copper_bridges33"] == 1
    assert not result.vias and not result.violations
    assert result.stats["regional_patches"][0]["dynamic33"]
    assert result.stats["regional_patches"][0]["source_contact33"] == "trace"
    assert result.stats["regional_patches"][0]["signal_contact"] == "trace"
    design = Design("small", ctx.board, net_ids={"test": 7, "reserved": 8})
    assert assess_result(design, result, Settings(fabrication_profile="original"), (.2, .2))[0].ok
    assert connection_counts(verified_connectivity(result)) == (3, 3)
    assert signal_bridge.witnessed(result.stats["_signal_pairs"], verified_connectivity(result))
    assert base.polylines == before and all(result.polylines[k] == v for k, v in before.items())
    assert connection_counts(verified_connectivity(base)) == (2, 3)
    router._adopt(ctx, result.kept)
    restored = router._draft(ctx, *router._realize(ctx))
    assert verified_connectivity(restored) == verified_connectivity(result)
    assert restored.polylines == result.polylines


def test_dynamic33_isolated_terminal_can_land_on_fixed_copper_but_not_a_logo():
    ctx, base = _board33([(4, 6), (68, 12)], [(10, 11)])
    trunk = box(4, 5.9, 70, 6.1)
    base.board.obstacles = [Obstacle(trunk, net_id=7, layers=frozenset({0}), copper=True)]
    job = (1, 7, (10, 11), (10, 11), "isolated")
    assert signal_bridge._contacts33(ctx, base, job, lambda: None) == []
    base.board.obstacles = [Obstacle(trunk, net_id=7, layers=frozenset({0}))]
    assert _propose(ctx, base, focus_roots33={987})[0] is None
    result, metrics = _propose(ctx, base, focus_roots33={1})
    assert result and metrics["copper_bridges33"] == 1
    assert connection_counts(verified_connectivity(result)) == (1, 1)
    assert result.board.obstacles == base.board.obstacles
    assert not result.vias and not result.violations
    design = Design("fixed", base.board, net_ids={"test": 7, "reserved": 8})
    assert assess_result(design, result, Settings(fabrication_profile="original"), (.2, .2))[0].ok
    ctx.options.reconexao_dinamica33 = False
    original, old_metrics = _propose(ctx, base)
    assert "copper_bridges33" not in old_metrics
    assert original and all("dynamic33" not in p for p in original.stats["regional_patches"])
    assert _length(result) < 6 < 64 <= _length(original)


def test_dynamic33_uses_proven_vias_only_and_never_a_reserved_layer():
    ctx, base = _board33([(4, 6), (68, 12)], [(10, 11)])
    base.board.obstacles = [Obstacle(box(4, 5.9, 70, 6.1), net_id=7, layers=frozenset({0})),
                            Obstacle(Point(68, 6).buffer(.3), net_id=7, via=True)]
    base.vias = [Pad.circle(90, 68, 8, .3, 7, is_via=True)]
    job = (1, 7, (10, 11), (10, 11), "isolated")
    def contacts():
        return signal_bridge._contacts33(ctx, base, job, lambda: None)
    choices = contacts()
    assert choices and all(a[0] == b[0] == 0 for a, b in choices)
    assert any(a[1] == 4 for a, b in choices)
    assert all(a[1] != 1 for a, b in choices)
    base.board.obstacles.pop()  # use the generated via instead of the fixed via
    base.vias[0] = Pad.circle(90, 68, 6.2, .3, 7, is_via=True)
    assert any(a[1] == 1 and a[2] == 90 for a, b in contacts())
    base.board.obstacles.append(Obstacle(box(67.9, 6, 68.1, 12), net_id=7, layers=frozenset({0})))
    assert contacts() is None


def test_dynamic33_schedule_only_the_elected_worker():
    schedule = FillSchedule()
    assert schedule.dynamic_due33(92, 1, 10, 0, [0, 1], "a") is None
    assert schedule.dynamic_due33(92, 4, 10, 0, [0, 1], "a") is None
    assert schedule.dynamic_due33(92, 4, 10, 1, [0, 1], "a") == 0
    schedule.advance_bridges(1, 1)
    assert schedule.dynamic_due33(92, 7, 10, 1, [0, 1], "a") is None


def test_tap_without_terminal_edge_still_respects_foreign_copper_and_keepout(monkeypatch):
    ctx, base = _board33([(4, 6), (68, 12)], [(10, 11)])
    trunk = Obstacle(box(4, 5.9, 70, 6.1), net_id=7, layers=frozenset({0}))
    base.board.obstacles = [trunk]
    monkeypatch.setattr(signal_bridge.regional, "_route_window", lambda *args, **kwargs: None)
    res, metrics = _propose(ctx, base)
    assert res and metrics["physical_attempts33"] > 0
    assert res.stats["regional_patches"][0]["physical_tap33"]
    assert connection_counts(verified_connectivity(res)) == (1, 1)
    assert not res.vias and not res.violations
    for owner in (-1, 8):
        base.board.obstacles = [trunk, Obstacle(box(0, 8, 82, 9), net_id=owner, layers=frozenset({0}))]
        assert _propose(ctx, base)[0] is None


def test_pad_can_reach_a_live_trunk_with_no_topological_terminal(monkeypatch):
    ctx, base = _board33([(4, 5), (78, 5), (31, 14), (51, 14)],
                         [(10, 11), (12, 13), (10, 12)], (1, 2))
    monkeypatch.setattr(signal_bridge.regional, "_route_window", lambda *args, **kwargs: None)
    result, _ = _propose(ctx, base)
    info = result.stats["regional_patches"][0]
    assert info["physical_tap33"] and {info["source_contact33"], info["signal_contact"]} == {"trace", "pad"}
    assert connection_counts(verified_connectivity(result)) == (3, 3)
    assert not result.vias and not result.violations


def test_dynamic33_a_topological_success_without_physical_contact_is_discarded(monkeypatch):
    ctx, base = _board33([(4, 6), (68, 12)], [(10, 11)])
    base.board.obstacles = [Obstacle(box(4, 5.9, 70, 6.1), net_id=7, layers=frozenset({0}))]
    def detached(live, result, area, pairs, pins, *args, **kwargs):
        if not pins:
            return None
        # Real endpoint IDs but deliberately detached geometry.
        return ((7, 0, ((67., 8.), (67., 9.)), pairs[0][1:]),), (), (), 1, 50
    monkeypatch.setattr(signal_bridge.regional, "_route_window", detached)
    result, metrics = _propose(ctx, base)
    assert result is None and metrics["copper_unproven33"] > 0
    assert not base.polylines and not base.vias and set(base.unrouted) == {1}
