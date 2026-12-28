"""Bounded pressure probes, their ordinary costs and the live fallback."""
from types import SimpleNamespace as NS

import pytest

from weaveengine.plan import candidates, path, pressure
from weaveengine.topo import effort
from weaveengine.topo.runs import GatePath
from weaveengine.topo.search import Route


def piece(gates, cost, length=None, layer=0):
    return Route([(g, 0, 0, 0) for g in gates], cost, cost if length is None else length, layer=layer)


@pytest.fixture
def problem(monkeypatch):
    ctx = NS(options=NS(campo_congestionamento=True, lookahead=False, demand=False, search_expansions=90),
             board=NS(native_easyeda=True, layer_factor=lambda *_: 1),
             layers=[NS(index=i, pmap=object(), state=object()) for i in range(2)],
             params=NS(K=1), work_metrics={}, native_search_expired=lambda: False)
    conn = NS(src=3, dst=4, weight=1, net_id=2, layers=[0])
    charges = {(0, 1): 20., (0, 2): 5., (1, 2): 2.}
    monkeypatch.setattr(pressure, "enabled", lambda c: c.options.campo_congestionamento and c.board.native_easyeda)
    monkeypatch.setattr(pressure, "gate_pressure",
                        lambda c, w, layer, gates: {g: charges[layer.index, g] for g in gates if (layer.index, g) in charges})
    monkeypatch.setattr(pressure, "accept_detour", lambda c0, c1, l0, l1, p0, p1: p1 < p0 and c1 + p1 < c0 + p0)
    return ctx, conn, charges


def test_k_one_keeps_ordinary_and_adds_longer_candidate(monkeypatch, problem):
    ctx, conn, _ = problem
    monkeypatch.setattr(candidates, "_use_threads", lambda *_: False)
    monkeypatch.setattr(candidates, "_layer_routes", lambda *_: [piece([1, 2], 10.)])
    monkeypatch.setattr(candidates, "path_from_steps", lambda _, steps: GatePath([s[0] for s in steps], [True]*len(steps)))
    def detour(*args, penalty, **kwargs):
        # One shared gate costs 5 during A*, but must be billed once in the final score.
        assert penalty == {1: 20., 2: 5.}
        return piece([2, 3], 18. + penalty[2], 18.)
    monkeypatch.setattr(path, "route", detour)
    choices = candidates.generate(ctx, conn)
    assert [(c.route.cost, c.score, c.route.length) for c in choices] == [(18., 23., 18.), (10., 35., 10.)]
    assert choices[0].detour_reference == 10.
    assert not ctx.work_metrics


def test_probes_fitting_route_with_hard_cap_and_preserves_ordinary_budget(monkeypatch, problem):
    ctx, conn, _ = problem
    original = path.Path.on_one_layer(piece([1, 2], 10.))
    ctx.commit = lambda c, p: p is original
    def search(*args, **how):
        assert how["hard_cap"] and effort.remaining() == 30
        effort.consume(30)
        raise effort.SearchDeferred()
    monkeypatch.setattr(path, "route", search)
    with effort.search_effort(90):
        assert path.place(ctx, conn, original, hard_cap=True)
        assert effort.remaining() == 60
    assert ctx.work_metrics == {"pressure_probes": 1}


def test_newly_contested_detour_or_expired_deadline_preserves_original(monkeypatch, problem):
    ctx, conn, charges = problem
    original = path.Path.on_one_layer(piece([1], 10.))
    charges[0, 8] = 40.  # on the alternative, outside the original overlay
    monkeypatch.setattr(path, "route", lambda *_a, **_k: piece([8], 12.))
    ctx.commit = lambda c, p: p is original
    assert path.place(ctx, conn, original)
    ctx.native_search_expired = lambda: True
    monkeypatch.setattr(path, "route", lambda *_a, **_k: pytest.fail("searched after deadline"))
    assert path.place(ctx, conn, original)
    assert ctx.work_metrics == {"pressure_probes": 1}


@pytest.mark.parametrize("fits", [True, False])
def test_multilayer_fallback_keeps_joint_cost_and_separate_prices(monkeypatch, problem, fits):
    ctx, conn, _ = problem
    original = path.Path([piece([1], 3.), piece([2], 3., layer=1)], [(0., 0.)], 10.)
    # Same id on a different layer has a different cost; the via itself costs 4.
    alternate = path.Path([piece([7], 6.), piece([2], 5., layer=1)], [(1., 1.)], 15. + 2.)
    def probe(*args, penalty, **how):
        assert penalty == {0: {1: 20.}, 1: {2: 2.}}
        return alternate
    monkeypatch.setattr(path, "find", probe)
    tried = []
    def commit(conn, plan):
        tried.append(plan)
        return fits or plan is original
    ctx.commit = commit
    assert path.place(ctx, conn, original)
    assert tried == ([alternate] if fits else [alternate, original])
    assert alternate.cost == 15.
    assert ctx.work_metrics.get("pressure_longer_placements", 0) == int(fits)


@pytest.mark.parametrize("backend", ["python", "rust"])
def test_budget_exhausted_after_first_piece_rolls_back_before_fallback(monkeypatch, backend):
    from weaveengine.board import Board, Pad, Rules
    from weaveengine.plan.context import Context, Options
    from weaveengine.router import _layers

    board = Board.rectangle(12, 8, Rules(.2, .2), layers=["Top"])
    board.native_easyeda = True
    board.pads = [Pad.circle(i, x, 4., .25, 0) for i, x in enumerate((2., 5., 10.))]
    ctx = Context(board, _layers(board, 1, backend), [(0, 0, 2)],
                  options=Options(core_backend=backend, campo_congestionamento=True))
    conn = ctx.conns[1]
    layer, = ctx.layers
    first = path.route(layer.pmap, layer.state, 0, 1, ctx.params)
    original = path.Path.on_one_layer(path.route(layer.pmap, layer.state, 0, 2, ctx.params))
    # On a shared gate, commit recomputes the next piece after laying the
    # first. Exhaust the discretionary budget precisely at that boundary.
    alternative = path.Path([first, first], [1], first.cost * 2)
    monkeypatch.setattr(pressure, "enabled", lambda _: True)
    monkeypatch.setattr(path, "pressure_alternative", lambda *_a, **_k: alternative)
    def deferred(*_args, **_how):
        assert ctx.next_wire in layer.state.wire_path
        assert effort.remaining() == 30
        effort.consume(30)
        raise effort.SearchDeferred()
    monkeypatch.setattr("weaveengine.plan.context.route", deferred)
    with effort.search_effort(90):
        assert path.place(ctx, conn, original)
        assert effort.remaining() == 60
    assert set(layer.state.wire_path) == {conn.wire_id}
    assert layer.state.invariant_errors() == []
    assert conn.routed and not conn.pieces and not ctx.unrouted


@pytest.mark.parametrize("native,field", [(False, True), (True, False)])
def test_inactive_field_never_probes(monkeypatch, problem, native, field):
    ctx, conn, _ = problem
    ctx.board.native_easyeda, ctx.options.campo_congestionamento = native, field
    monkeypatch.setattr(path, "pressure_alternative", lambda *_a, **_k: pytest.fail("unexpected probe"))
    base = path.Path.on_one_layer(piece([1], 10.))
    ctx.commit = lambda c, p: p is base
    assert path.place(ctx, conn, base)


@pytest.mark.parametrize("fails,vias,limit,only_layer,other_allowed,expected_multilayer", [
    (1, True, 2, None, True, True), (0, True, 2, None, True, False),
    (1, False, 2, None, True, False), (1, True, 0, None, True, False),
    (1, True, 2, 0, True, False), (1, True, 2, None, False, False),
])
def test_planar_retry_looks_across_layers_only_when_eligible(
        monkeypatch, problem, fails, vias, limit, only_layer, other_allowed, expected_multilayer):
    ctx, conn, _ = problem
    conn.fails, ctx.vias, ctx.params.max_vias = fails, vias, 4
    ctx.board.can_route = lambda net, li: li == 0 or other_allowed
    base = path.Path.on_one_layer(piece([1], 10.))
    via_path = path.Path([piece([7], 4.), piece([8], 4., layer=1)], [(2., 3.)], 18.)
    def planar(*_args, **kwargs):
        assert not expected_multilayer
        assert "max_vias" not in kwargs and "only_layer" not in kwargs and kwargs["hard_cap"]
        return None
    def multilayer(*_args, **kwargs):
        assert expected_multilayer and kwargs["max_vias"] == limit and kwargs["hard_cap"]
        return via_path
    monkeypatch.setattr(path, "route", planar)
    monkeypatch.setattr(path, "find", multilayer)
    ctx.commit = lambda c, p: p is (via_path if expected_multilayer else base)
    assert path.place(ctx, conn, base, max_vias=limit, only_layer=only_layer, hard_cap=True)
    assert ctx.work_metrics["pressure_probes"] == 1


@pytest.mark.parametrize("more_expensive", ["direct", "through"])
@pytest.mark.parametrize("ratio,accept", [(1.8, True), (2.51, True), (15., True)])
def test_best_route_ranks_a_pressure_inversion_in_both_directions(monkeypatch, problem, more_expensive, ratio, accept):
    from weaveengine import _core
    ctx, conn, charges = problem
    ctx.vias = True
    monkeypatch.setattr(pressure, "accept_detour", _core.accept_pressure_detour)
    expensive_through = more_expensive == "through"
    direct = piece([1] if expensive_through else [6], 10. if expensive_through else 18.,
                   10. if expensive_through else 10. * ratio)
    # Independent layers and a via whose cost participates in the full path cost.
    cost = 18. if expensive_through else 10.
    length = 10. * ratio if expensive_through else 10.
    through = path.Path([piece([6] if expensive_through else [1], 3., length / 2),
                         piece([8], 3., length / 2, layer=1)], [(2., 3.)], cost)
    charges[0, 1] = 30.
    monkeypatch.setattr(candidates, "generate", lambda *_: [NS(route=direct, detour_reference=None)])
    monkeypatch.setattr(candidates, "find", lambda *_a, **_k: through)
    chosen = candidates.best_route(ctx, conn)
    assert (chosen is through) == (expensive_through == accept)
    assert chosen.detour_reference == (10. if accept else None)


def test_escape_returning_same_gates_still_probes_without_using_another_last_exit(monkeypatch, problem):
    from weaveengine.plan import escape
    ctx, conn, _ = problem
    ctx.options.regional_recovery = True
    ctx._escape_gates = {(0, 8): [object()]}
    base = path.Path.on_one_layer(piece([1], 10.))
    same = path.Path.on_one_layer(piece([1], 30., length=10.))
    monkeypatch.setattr(escape, "prefer", lambda *_a, **_k: same)
    monkeypatch.setattr(escape, "penalties", lambda *_: {0: {8: 4.}})
    monkeypatch.setattr(path, "route", lambda *_a, **_k: piece([8], 12.))
    ctx.commit = lambda c, p: p is base
    assert path.place(ctx, conn, base)
    assert ctx.work_metrics == {"pressure_probes": 1}


def test_expensive_arrival_survives_failed_cheap_commit(monkeypatch, problem):
    ctx, conn, _ = problem
    ctx.options.campo_congestionamento = False
    ctx.vias = False
    ctx.params.max_vias = 0
    ctx.params.via_cost = 10.
    ctx.search_observer = None
    ctx.board.can_route = lambda *_: True
    ctx.pairs = set()
    ctx.pad_centre = lambda _: (1., 2.)
    for layer in ctx.layers:
        layer.pmap = NS(index=layer.index, pad_edges={conn.src: []}, length_cost=1.)
    costs = [100., 15000.]
    monkeypatch.setattr(path, "route", lambda pm, *a, **kw: (piece([pm.index], costs[pm.index]), None))
    attempts = []
    def commit(c, p):
        attempts.append(p.cost)
        return p.cost == costs[1]
    ctx.commit = commit
    assert path.place(ctx, conn, path.find(ctx, conn))
    assert attempts == costs


def test_alternative_not_discarded_by_first_cost(monkeypatch, problem):
    ctx, conn, _ = problem
    ctx.board.can_route = lambda *_: True
    ctx.layers[0].pmap = NS(length_cost=1.)
    ctx.params.alpha = 0.5
    def search(*a, penalty=None, **kw):
        return piece([2], 300.) if penalty else piece([1], 100.)
    monkeypatch.setattr(candidates, "route", search)
    assert [r.cost for r in candidates._layer_routes(ctx, conn, 0, 2)] == [100., 300.]
    ctx.board.native_easyeda = False
    assert [r.cost for r in candidates._layer_routes(ctx, conn, 0, 2)] == [100.]
