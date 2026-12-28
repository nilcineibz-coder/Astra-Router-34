"""Commit against real maps and check the realized copper on a one-slot passage."""
import pytest
from shapely.geometry import box

from tests.test_congestion_detour_board import throat_board
from weaveengine import _core
from weaveengine.execution import connection_counts, verified_connectivity
from weaveengine.fabrication import assess_result
from weaveengine.io.dsn import Design
from weaveengine.layer_policy import apply_policies
from weaveengine.plan import layer_balance
from weaveengine.plan.candidates import generate_all
from weaveengine.plan.commit import commit_all
from weaveengine.plan.context import Context, Options, decompose
from weaveengine.plan.escape import prepare
from weaveengine.plan.select import select
from weaveengine.router import _draft, _layers, _realize, route_board
from weaveengine.settings import Settings


def board_with_throat(count, competing, native, restriction):
    board = throat_board(competing)
    board.native_easyeda = native
    board.layers = ["Primary"] + [f"Aux {i}" for i in range(1, count)]
    board.allow_empty_layers = True
    # Close the long planar bypass. Only the primary layer has the throat.
    board.obstacles[1].shape = box(8.5, 5 + .79 / 2, 9.5, 15.99)
    for obs in board.obstacles:
        obs.layers = frozenset({0})
    if count > 2 or restriction == "plane":
        board.net_names[2] = "reference"
        board.pours = [(2, 1, board.outline)]
    if restriction == "policy":
        apply_policies(board, [{"layer": "Aux 1", "mode": "exclusive", "nets": ["short"]}])
    if restriction == "keepout":
        board.no_via = [board.outline]
    return board


def route(*, active=True, backend="rust", count=2, competing=True, field=False,
          native=True, restriction="", via_limit=4, use_vias=True):
    board = board_with_throat(count, competing, native, restriction)
    opts = Options(core_backend=backend, balanceamento_camadas=active, campo_congestionamento=field,
                   vias=use_vias, ordem_ligacoes="comp_star_v2", ripup=False, refine=False,
                   smooth=False, portfolio=1)
    layers = _layers(board, 1, backend)
    ctx = Context(board, layers, decompose(board, layers)[0], options=opts, seed=0, workers=1)
    ctx.params.max_vias = via_limit
    if field or layer_balance.enabled(ctx):
        prepare(ctx)
    candidates = generate_all(ctx)
    original = ctx.params.via_cost
    commit_all(ctx, candidates, select(ctx, candidates))
    assert ctx.params.via_cost == original
    result = _draft(ctx, *_realize(ctx))
    design = Design("throat", board, net_ids={name: net for net, name in board.net_names.items()})
    measured, _ = assess_result(design, result, Settings(fabrication_profile="original"), (.20, .20))
    return ctx.work_metrics, result, measured


@pytest.mark.parametrize("backend", ["python", "rust"])
@pytest.mark.parametrize("count,field", [(2, False), (4, True), (6, False)])
def test_long_connection_changes_layer_and_keeps_the_short_exit(backend, count, field):
    metrics, result, measured = route(count=count, backend=backend, field=field)
    assert measured.ok and not result.violations
    assert connection_counts(verified_connectivity(result)) == (2, 2)
    assert len(result.vias) == 2
    assert metrics["layer_balance_placements"] == 1
    assert {li for w, li in result.wire_layer.items() if result.wire_net[w] == 1} == {0}
    transit = {li for li in result.wire_layer.values() if li != 0}
    assert len(transit) == 1
    if count > 2:
        assert 1 not in transit  # the through vias may cross the plane, no longitudinal track


@pytest.mark.parametrize("backend", ["python", "rust"])
def test_quiet_and_non_native_paths_are_unchanged(backend):
    for kw in (dict(competing=False), dict(native=False), dict(count=1)):
        _, old, _ = route(backend=backend, active=False, **kw)
        metrics, result, _ = route(backend=backend, **kw)
        assert "layer_balance_probes" not in metrics
        assert old.polylines == result.polylines and not result.vias
    _, base, measured = route(backend=backend, active=False)
    assert base.violations and not measured.ok  # both traces contested the same slot


@pytest.mark.parametrize("kw", [dict(restriction="policy"), dict(restriction="keepout"),
                                dict(restriction="plane"), dict(via_limit=0), dict(via_limit=1),
                                dict(use_vias=False)])
def test_restricted_transfer_preserves_the_original_attempt(kw):
    _, old, _ = route(active=False, **kw)
    metrics, result, _ = route(**kw)
    assert "layer_balance_placements" not in metrics
    assert not result.vias and result.polylines == old.polylines


def test_access_failure_keeps_the_direct_path(monkeypatch):
    _, old, _ = route(active=False)
    monkeypatch.setattr(layer_balance, "_access", lambda ctx, path: False)
    metrics, result, _ = route()
    assert metrics["layer_balance_access_rejections"] == 1
    assert result.polylines == old.polylines and not result.vias


def test_plane_cut_checks_both_vias_and_the_complete_corridor():
    pours = [(10, 4, box(0., 0., 10., 2.))]
    def clear(vias, net=5, tracks=(), bridges=()):
        return _core.balance_clear(net, 0, tracks, vias, (.2, .6), pours, bridges)
    # Both disks together split the pour, including on a layer not used by the trace.
    pair = [(5., .5), (5., 1.5)]
    assert all(clear([p]) for p in pair)
    assert not clear(pair)
    assert not _core.balance_clear(5, 0, [], [pair[0]], (.2, .6), pours, [], [(9, pair[1])])
    assert _core.balance_clear(5, 0, [], [pair[0]], (.2, .6), pours, [], [(10, pair[1])])
    assert clear(pair, net=10)
    assert not clear([], tracks=[(4, [(-1., 1.), (11., 1.)])])
    assert not clear([pair[0]], bridges=[(10, 4, box(5., .4, 6., .7))])
    assert clear([], tracks=[(4, [(1., 3.), (9., 3.)])])


def test_small_partial_pour_does_not_disable_a_whole_layer():
    chord = ((1., 2.), (6., 2.))
    pours = [(10, 1, box(0., 1.9, 7., 2.1)), (20, 2, box(0., 0., 8., 4.))]
    assert _core.balance_mask(5, 0, chord, pours, .7) == {2}
    assert not _core.balance_mask(20, 0, chord, pours, .7)


@pytest.mark.parametrize("backend", ["python", "rust"])
def test_complete_pipeline_keeps_the_reference_layer_free(backend):
    board = board_with_throat(4, True, True, "")
    board.plane_nets = {2}
    board.estimated_planes = True
    opts = Options(core_backend=backend, vias=True, balanceamento_camadas=True,
                   campo_congestionamento=True, ordem_ligacoes="comp_star_v2", ripup=False,
                   refine=False, smooth=False, portfolio=1, teardrops=False, fanout=True)
    result = route_board(board, options=opts, workers=1, drc_rounds=0)
    assert not result.violations and connection_counts(verified_connectivity(result)) == (2, 2)
    assert len(result.vias) == 2 and 1 not in result.wire_layer.values()
    design = Design("throat", board, net_ids={name: net for net, name in board.net_names.items()})
    measured, _ = assess_result(design, result, Settings(fabrication_profile="original"), (.20, .20))
    assert measured.ok
