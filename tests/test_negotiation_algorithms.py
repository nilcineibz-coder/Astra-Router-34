"""Phase 3 search, batching and congestion policy regressions."""
import random
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from types import SimpleNamespace

import numpy as np
import pytest

from tests.conftest import grid_board
from tests.test_search_workspace import signature
from weaveengine.board import Board, Pad
from weaveengine.plan.candidates import route_batch
from weaveengine.plan.context import Connection, Context, Options, decompose
from weaveengine.plan.ripup import _selective_rip, negotiate
from weaveengine.router import _layers
from weaveengine.topo import planar_map
from weaveengine.topo.search import growing_area, reuse_reach_workspace, route, search_probe
from weaveengine.topo.state import TopoState


def snapshot_search(pmap, state, a, b, **options):
    found, reached = route(pmap, state, a, b, reach=True, **options)
    return signature(found), None if reached is None else reached.best.copy()


def test_recycled_tables_match_fresh_tables_for_thousands_of_searches():
    pmap = planar_map.build(grid_board(n=5, seed=17))
    state = TopoState(pmap)
    for wire, a, b in [(30, 0, 24), (31, 5, 9), (32, 18, 6)]:
        found = route(pmap, state, a, b)
        if found is not None:
            state.insert(wire, found.steps)
    rng = random.Random(133)
    for index in range(1024):
        a, b = rng.sample(range(25), 2)
        mode = "relaxed" if index % 2 else "normal"
        baseline = reuse_reach_workspace.set(False)
        try:
            expected, expected_best = snapshot_search(pmap, state, a, b, mode=mode)
        finally:
            reuse_reach_workspace.reset(baseline)
        actual, actual_best = snapshot_search(pmap, state, a, b, mode=mode)
        assert actual == expected
        np.testing.assert_array_equal(actual_best, expected_best)


def test_growing_window_finds_mandatory_detour():
    board = Board.rectangle(40, 40)
    board.pads.extend([Pad.circle(0, 17.8, 20, 0.7, 0), Pad.circle(1, 22.2, 20, 0.7, 0)])
    board.add_keepout([(19, 2), (21, 2), (21, 35), (19, 35)])
    pmap = planar_map.build(board)
    state = TopoState(pmap)
    expected = route(pmap, state, 0, 1)
    assert expected is not None
    windows = []
    active = growing_area.set(True)
    probe = search_probe.set(windows.append)
    try:
        actual = route(pmap, state, 0, 1)
    finally:
        search_probe.reset(probe)
        growing_area.reset(active)
    assert windows[0] is not None and windows[-1] is None
    assert signature(actual) == signature(expected)


def test_growing_window_accepts_local_path_without_whole_board():
    board = Board.rectangle(60, 60)
    board.pads.extend([Pad.circle(0, 17.8, 20, 0.7, 0), Pad.circle(1, 22.2, 20, 0.7, 0)])
    pmap = planar_map.build(board)
    state = TopoState(pmap)
    expected = route(pmap, state, 0, 1)
    windows = []
    active = growing_area.set(True)
    probe = search_probe.set(windows.append)
    try:
        actual = route(pmap, state, 0, 1)
    finally:
        search_probe.reset(probe)
        growing_area.reset(active)
    assert expected is not None and signature(actual) == signature(expected)
    assert len(windows) == 1 and windows[0] is not None


def test_growing_area_negotiation_finishes_identically_with_one_or_three_workers():
    board = grid_board(n=4)
    board.layers = ["top", "bottom"]
    board.native_easyeda = True
    for pad in board.pads:
        pad.net_id %= 8
    results = []
    for workers in (1, 3):
        layers = _layers(board, 1)
        pairs, _ = decompose(board, layers)
        opts = Options(busca_area_crescente=True)
        ctx = Context(board, layers, pairs, options=opts, workers=workers)
        negotiate(ctx, max_rounds=1)
        assert len(ctx.unrouted) < len(pairs)
        results.append((ctx.unrouted, [dict(layer.state.wire_path) for layer in layers],
                        [list(layer.state.load) for layer in layers]))
    assert results[0] == results[1]


def test_default_batch_can_run_three_connection_searches_at_once():
    ctx = SimpleNamespace(params=SimpleNamespace(batch=1), conns=dict.fromkeys(range(6)))
    started = Barrier(3)

    def compute(ctx, wire):
        started.wait(timeout=10)
        return None

    with ThreadPoolExecutor(max_workers=3) as pool:
        assert list(route_batch(ctx, list(range(6)), compute, executor=pool, check_changes=True)) == [
            (wire, None) for wire in range(6)
        ]


def test_selective_rip_removes_only_one_root_for_two_shared_overflows():
    state = SimpleNamespace(gate_order=[[1, 2, 3], [1, 2, 4]], cap=[2, 2], hist=[1, 2, 3, 0],
                            tally=lambda edge, row: len(row))
    layer = SimpleNamespace(index=0, state=state, pmap=SimpleNamespace(edge_kind_list=[0, 0], length_cost=1))
    layer.paths = {w: SimpleNamespace(gates=gates) for w, gates in {1: [0, 1, 2], 2: [0, 1, 3], 3: [0], 4: [1]}.items()}
    conns = {w: Connection(w, w, 0, 1, layer=0) for w in layer.paths}
    board = SimpleNamespace(layer_factor=lambda net, layer: 1)
    ctx = SimpleNamespace(conns=conns, layers=[layer], board=board, wire_copper=lambda layer, w: 1)
    assert _selective_rip(ctx, [(layer, 0), (layer, 1)]) == {1}


@pytest.mark.parametrize("name", ["busca_area_crescente", "arrancar_seletivo"])
def test_negotiation_settings_roundtrip_and_resume(tmp_path, name):
    from weaveengine.settings import Settings
    from weaveengine.resume import stamp_resume, verify_resume

    config = tmp_path / "options.json"
    source = tmp_path / "board.dsn"
    source.write_text("fixture", encoding="utf-8")
    original = Settings()
    assert getattr(original.options(), name) is False
    saved = stamp_resume({}, None, source, original)
    del saved["resume_settings"][name]
    verify_resume(source, original, saved)
    setattr(original, name, True)
    original.save(config)
    assert getattr(Settings.load(config).options(), name) is True
    with pytest.raises(ValueError, match="have changed"):
        verify_resume(source, original, saved)

@pytest.mark.parametrize("name", ["paralelo_negociacao", "localizar_em_lote"])
def test_retired_search_options_are_never_silently_reactivated(tmp_path, name):
    import json
    from weaveengine.settings import Settings
    from weaveengine.resume import stamp_resume, verify_resume
    config = tmp_path / "options.json"
    config.write_text(json.dumps({name: True}))
    with pytest.warns(UserWarning, match=name):
        settings = Settings.load(config)
    assert not hasattr(settings.options(), name)
    state = stamp_resume({}, None, config, settings)
    state["resume_settings"][name] = False
    verify_resume(config, settings, state)
    state["resume_settings"][name] = True
    with pytest.raises(ValueError, match="have changed"):
        verify_resume(config, settings, state)
