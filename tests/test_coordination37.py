"""Integration of the native group planner with ordinary topology and DRC."""
import pytest

from weaveengine import router
from weaveengine.board import Board, Component, LayerConstraint, Pad, Rules
from weaveengine.execution import connection_counts, verified_connectivity
from weaveengine.plan import candidates, coordinator37
from weaveengine.plan.commit import commit_all
from weaveengine.plan.context import Context, Layer, Options
from weaveengine.plan.select import select
from weaveengine.settings import Settings


def parallel_board(backend, *, enabled=True, native=True):
    board = Board.rectangle(24, 16, Rules(.2, .2), layers=["Top", "Plane", "Bottom"])
    board.native_easyeda = native
    board.layer_constraints[1] = LayerConstraint(allowed_nets=frozenset({99}))
    board.net_names = {n: f"N{n}" for n in range(4)}
    board.pads = [Pad.circle(4 * side + n, x, 3 + n * 3, .45, n)
                  for side, x in enumerate((3, 21)) for n in range(4)]
    board.components = [Component("Left", x=2, y=7.5, pads=list(range(4))),
                        Component("Right", x=22, y=7.5, pads=list(range(4, 8)))]
    options = Options(core_backend=backend, coordenacao37=enabled, ordem_ligacoes="comp_star_v2",
                      global_selection=True, vias=False, demand=True)
    layers = [Layer(i, name, router._build_task(board, (i, backend))) for i, name in enumerate(board.layers)]
    events = []
    ctx = Context(board, layers, [(n, n, n + 4) for n in range(4)], options=options,
                  workers=1, events=events.append)
    return ctx, events


@pytest.mark.parametrize("backend", ["python", "rust"])
@pytest.mark.parametrize("missing", [set(), {2}, {1, 2, 3, 4}])
def test_native_group_commit_includes_connections_without_candidates(backend, missing):
    ctx, events = parallel_board(backend)
    paths = candidates.generate_all(ctx)
    assert all({c.layer for c in row} == {0, 2} for row in paths.values())
    for w in missing:
        paths[w] = []  # a limited first search can miss a later feasible route
    pending = set(ctx.unrouted)
    selected = select(ctx, paths)
    assert selected == {} and ctx.work_metrics["wires37"] == len(pending)
    assert not hasattr(ctx, "_buses28")
    assert not commit_all(ctx, paths, selected)
    assert set(selected) == pending - missing
    assert set(ctx._groups37) == pending and not ctx.unrouted
    assert all(c.layer in (0, 2) for c in ctx.conns.values())
    assert not ctx.layers[1].state.wire_path
    assert all(layer.state.check_invariants() for layer in ctx.layers)
    metrics = ctx.work_metrics
    assert 0 < metrics["groups37"] <= len(pending)
    assert metrics["no_candidates37"] == len(missing)
    assert metrics["planner_ms37"] >= 0
    assert all(metrics[k] >= 0 for k in ("nodes37", "triggered8537", "truncated37", "changed37"))
    groups = [event for event in events if event["type"] == "coordination37"]
    assert groups[0]["pending"] == len(pending)
    assert groups[-1]["totals"]["no_candidates37"] == len(missing)
    assert groups[-1]["totals"]["groups37"] == metrics["groups37"]
    result = router._draft(ctx, *router._realize(ctx))
    assert connection_counts(verified_connectivity(result)) == (4, 4)
    assert not result.violations


@pytest.mark.parametrize("enabled,native", [(False, True), (True, False)])
def test_legacy_selector_keeps_its_initial_choices(enabled, native):
    ctx, events = parallel_board("rust", enabled=enabled, native=native)
    assert not coordinator37.enabled(ctx)
    paths = candidates.generate_all(ctx)
    chosen = select(ctx, paths)
    assert chosen.keys() == ctx.unrouted
    previous = chosen.copy()
    assert not commit_all(ctx, paths, chosen)
    assert chosen == previous and not ctx.unrouted
    assert not hasattr(ctx, "_coordinator37") and "wires37" not in ctx.work_metrics
    assert not any(event["type"] == "coordination37" for event in events)


def test_full_pass_keeps_group_ids_but_releases_planner_and_avoids_double_forecast(monkeypatch):
    ctx, _ = parallel_board("rust")
    ctx.options.fluxo_residual = True
    ctx.options.campo_congestionamento = True
    original = candidates.demand_overflow
    calls = []

    def check_forecast(ctx, *args):
        assert not getattr(ctx, "_pricing37", False)
        calls.append(args[1].wire_id)
        return original(ctx, *args)

    monkeypatch.setattr(candidates, "demand_overflow", check_forecast)
    result = router._draft(ctx, *router._route_once(ctx, drc_rounds=1, drop_violators=True))
    assert not result.violations
    assert connection_counts(verified_connectivity(result)) == (4, 4)
    assert not hasattr(ctx, "_coordinator37") and not hasattr(ctx, "_pricing37")
    assert set(ctx._groups37) == {1, 2, 3, 4}
    assert ctx.work_metrics["flow_refreshes"] >= 1
    assert "escape_reservations21" not in ctx.work_metrics
    # The same forecast is still available for ordinary topology after planning.
    calls.clear()
    ctx.rip(1)
    assert candidates.generate(ctx, ctx.conns[1]) and set(calls) == {1}


def test_saved_opt_in_requires_global_selection(tmp_path):
    profile = tmp_path / "test.weaveengine.json"
    settings = Settings.load(profile)
    assert not settings.coordenacao37
    settings.coordenacao37 = True
    settings.save(profile)
    saved = Settings.load(profile)
    assert saved.options().coordenacao37
    saved.global_selection = False
    assert not saved.options().coordenacao37
