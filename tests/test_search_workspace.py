"""Heap size must affect storage, never paths or reachability."""
import numpy as np
import pytest

from tests.conftest import grid_board
from weaveengine.topo import kernel, planar_map
from weaveengine.topo.search import route
from weaveengine.topo.state import TopoState


def install_heap(pmap, size, storage_stride=16):
    pmap.__dict__["_kernel_stride"] = storage_stride
    tables = pmap.__dict__["_kernel_tables"] = kernel.Tables(pmap, storage_stride)
    tables.heap_f = np.zeros(size)
    tables.heap_g = np.zeros(size)
    tables.heap_n = np.zeros(size, dtype=np.int32)
    return tables


def signature(result):
    if result is None:
        return None
    return (result.steps, result.cost, result.length, result.blocking, result.layer,
            result.seed, result.pad, [signature(r) for r in result.lead])


@pytest.mark.parametrize("compiled", [False, True])
@pytest.mark.parametrize("kind", ["normal", "relaxed", "corridor", "seeds", "through"])
def test_adaptive_slots_and_overflowed_heaps_preserve_paths_and_reach(monkeypatch, compiled, kind):
    if compiled and not kernel.AVAILABLE:
        pytest.skip("Compiled kernel unavailable")
    monkeypatch.setattr(kernel, "AVAILABLE", compiled)
    board = grid_board(n=3, seed=12)
    if kind == "through":
        for pad in board.pads:
            pad.net_id = 1
    pmap = planar_map.build(board)
    state = TopoState(pmap)
    for wire, (src, dst) in enumerate([(0, 8), (1, 6), (3, 5)], 1):
        found = route(pmap, state, src, dst)
        if found is not None:
            state.insert(wire, found.steps)
    options = {"reach": True}
    src = 2
    if kind in ("relaxed", "corridor"):
        options["mode"] = kind
    if kind == "corridor":
        options["corridor"] = set(range(pmap.num_edges))
    elif kind == "through":
        options.update(net=1, through=True)
    elif kind == "seeds":
        src = None
        tris = np.arange(min(30, pmap.num_triangles), dtype=np.int64)
        vertices = pmap.tri_v[tris]
        options["seeds"] = (tris, np.arange(len(tris), dtype=float) * .1,
                            pmap.vx[vertices].mean(axis=1), pmap.vy[vertices].mean(axis=1))
    stride = kernel.slot_stride(state.count)
    nodes = kernel.Tables(pmap, stride).g.size
    install_heap(pmap, 4 * nodes)
    expected, expected_reach = route(pmap, state, src, 7, **options)
    for capacity in (nodes, 1):
        tables = install_heap(pmap, capacity, stride)
        actual, actual_reach = route(pmap, state, src, 7, **options)
        assert signature(actual) == signature(expected)
        np.testing.assert_array_equal(actual_reach.best, expected_reach.best)
        assert {p: c for p, (c, _) in actual_reach.pads.items()} == {p: c for p, (c, _) in expected_reach.pads.items()}
        for pad in expected_reach.pads:
            assert signature(actual_reach.route_to_pad(pad)) == signature(expected_reach.route_to_pad(pad))
        # Read the actual retained parents too: equal costs alone can hide a
        # corrupted path after the heap overflows and the kernel restarts.
        for triangle in np.flatnonzero(np.isfinite(expected_reach.placeable)):
            assert signature(actual_reach.route_to(triangle)) == signature(expected_reach.route_to(triangle))
        if capacity == 1:
            assert tables.heap_f.size > capacity
        assert np.isinf(tables.g).all()
        assert (tables.parent == -1).all()
        assert not tables.ride.any() and not tables.own.any()
        assert state.check_invariants()


def test_initial_heap_reduces_retained_numpy_workspace():
    pmap = planar_map.build(grid_board(n=5))
    tables = kernel.Tables(pmap, 16)
    compact_bytes = sum(value.nbytes for value in vars(tables).values() if isinstance(value, np.ndarray))
    compact_heap = sum(getattr(tables, name).nbytes for name in ("heap_f", "heap_g", "heap_n"))
    old_heap = max(4 * tables.g.size, 1024) * (8 + 8 + 4)
    old_bytes = compact_bytes - compact_heap + old_heap
    assert compact_heap <= old_heap / 4
    assert compact_bytes < old_bytes * .45


def test_slots_grow_at_power_of_two_boundaries_and_keep_prior_reach():
    pmap = planar_map.build(grid_board(n=3, seed=12))
    state = TopoState(pmap)
    found, retained = route(pmap, state, 0, 8, reach=True)
    assert found is not None
    tables = pmap.__dict__["_kernel_tables"]
    initial_bytes = tables.nbytes
    assert tables.storage_stride == 1
    triangles = np.flatnonzero(np.isfinite(retained.placeable))
    expected = [signature(retained.route_to(t)) for t in triangles]
    for count, stride in ((0, 1), (1, 2), (2, 4), (3, 4), (4, 8), (7, 8), (8, 16), (14, 16), (15, 16)):
        assert kernel.slot_stride(np.array([count], dtype=np.int32)) == stride
        tables.ensure_slots(stride)
        assert tables.storage_stride == stride
        assert len(tables.g) == tables.room * stride
        assert [signature(retained.route_to(t)) for t in triangles] == expected
    assert initial_bytes < tables.nbytes * .25
    tables.ensure_slots(1)
    assert tables.storage_stride == 16
    route(pmap, state, 0, 8)
    del pmap.__dict__["_kernel_tables"]  # the map can outgrow its transition room after via insertion
    assert signature(route(pmap, state, 0, 8)) == signature(found)
    assert pmap.__dict__["_kernel_tables"].storage_stride == 16
    assert [signature(retained.route_to(t)) for t in triangles] == expected
