import pickle
import threading
from concurrent.futures import ThreadPoolExecutor
from inspect import signature as parameters_of

import numpy as np
import pytest

from tests.conftest import grid_board
from tests.test_search_workspace import signature
from weaveengine import cold
from weaveengine.plan.context import Context, Layer
from weaveengine.topo import kernel, planar_map, search


pytest.importorskip("weaveengine._core", reason="shared workspace requires the native extension")


def maps(share, count=3):
    board = grid_board(n=3, seed=12)
    board.layers = [f"L{i}" for i in range(count)]
    board.native_easyeda = share
    layers = [Layer(i, name, planar_map.build(board, i)) for i, name in enumerate(board.layers)]
    Context(board, layers, [], workers=1)
    return layers


def paths(reach):
    return [signature(reach.route_to(int(t))) for t in np.flatnonzero(np.isfinite(reach.placeable))]


def planar(layer):
    return search.route(layer.pmap, layer.state, 0, 8, reach=True)


def test_interleaved_uses_preserve_reach_and_reduce_retained_bytes():
    shared, reference = maps(True), maps(False)
    pool = shared[0].pmap._search_buffers
    kept = []
    for i, (layer, baseline) in enumerate(zip(shared, reference)):
        # Distinct map codecs may borrow the same larger node allocation.
        layer.pmap._kernel_stride = baseline.pmap._kernel_stride = (8, 1, 2)[i]
        found, reach = planar(layer)
        want, expected = planar(baseline)
        assert signature(found) == signature(want)
        np.testing.assert_array_equal(reach.best, expected.best)
        kept.append((reach, paths(expected)))
    for reach, expected_paths in kept:
        assert paths(reach) == expected_paths
    stats = pool.stats()
    assert stats["borrows"] == 3 and stats["cross_layer_reuses"] == 2 and stats["active"] == 0
    assert stats["peak_active"] == 1 and stats["peak_touched_nodes"] > 0 and stats["total_loan_ns"] > 0
    total = lambda layers: sum(layer.pmap._kernel_tables.nbytes for layer in layers)
    assert total(shared) + stats["idle_bytes"] < total(reference)
    clones = pickle.loads(pickle.dumps(shared, protocol=5))
    other = clones[0].pmap._search_buffers
    assert all(layer.pmap._search_buffers is other for layer in clones)
    assert other.stats()["idle_bytes"] == 0
    assert signature(planar(clones[0])[0]) == signature(planar(reference[0])[0])


def test_overlapping_searches_keep_exclusive_scratch_and_dirty_errors_are_discarded(monkeypatch):
    layers = maps(True, 2)
    expected = [signature(planar(layer)[0]) for layer in layers]
    barrier = threading.Barrier(2)

    def simultaneous(layer):
        token = search.search_probe.set(lambda _window: barrier.wait(timeout=10))
        try:
            return signature(planar(layer)[0])
        finally:
            search.search_probe.reset(token)

    with ThreadPoolExecutor(max_workers=2) as thread_pool:
        assert list(thread_pool.map(simultaneous, layers)) == expected
    pool = layers[0].pmap._search_buffers
    assert pool.stats()["peak_active"] == 2
    # A failing plain kernel may have written a node without returning a
    # touched-list. The next borrower must receive clean scratch.
    kernel_parameters = parameters_of(kernel.astar_plain)

    def broken(*args):
        kernel_parameters.bind(*args).arguments["g"][0] = 3.0
        raise ValueError("partial search")

    with monkeypatch.context() as patch:
        patch.setattr(kernel, "AVAILABLE", False)
        patch.setattr(kernel, "astar_plain", broken)
        with pytest.raises(ValueError, match="partial search"):
            planar(layers[0])
    assert pool.stats()["active"] == pool.stats()["idle_bytes"] == 0
    assert signature(planar(layers[1])[0]) == expected[1]


def test_spilled_scratch_restores_to_pool_and_trim_releases_it(tmp_path):
    layers = maps(True, 2)
    layers[0].pmap._kernel_stride = 64
    found, reach = planar(layers[0])
    expected_paths = paths(reach)
    assert cold.spill_workspace(layers, tmp_path) >= 65536
    pool = layers[0].pmap._search_buffers
    record = pool.take_idle()
    assert isinstance(record[2].g, np.memmap)
    pool.put_idle(record)
    del record
    assert signature(planar(layers[1])[0]) == signature(found)
    assert paths(reach) == expected_paths
    pool.take_idle()
    assert pool.stats()["idle_bytes"] == 0


def test_larger_borrowed_heap_keeps_layer_overflow_and_retry_cost(monkeypatch):
    shared, ref = maps(True, 2), maps(False, 2)
    shared[0].pmap._kernel_stride = 64
    planar(shared[0])
    for layer in (shared[1], ref[1]):
        tb = layer.pmap._kernel_tables = kernel.Tables(layer.pmap)
        if tb.shared:
            tb.heap_capacity = 1
        else:
            tb.grow_heap(1)
    capacities, runs = [], []
    plain = kernel.astar_plain
    params = parameters_of(plain)

    def recorded(*args):
        answer = plain(*args)
        capacities.append((len(params.bind(*args).arguments["heap_f"]), answer[0], answer[2]))
        return answer

    monkeypatch.setattr(kernel, "AVAILABLE", False)
    monkeypatch.setattr(kernel, "astar_plain", recorded)
    for layer in (shared[1], ref[1]):
        found, reach = planar(layer)
        runs.append((signature(found), paths(reach), list(capacities)))
        capacities.clear()
    assert runs[0] == runs[1]
    assert runs[0][2][0][1] == -2
