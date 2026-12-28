"""Compare the topology implementations across edits and rollback branches."""
import pickle
import random
from types import SimpleNamespace

import numpy as np
import pytest

from weaveengine.topo.state import TopoState

pytest.importorskip("weaveengine._core")


def make_map(backend, edges=29, triangles=13):
    return SimpleNamespace(
        core_backend=backend, num_edges=edges, num_triangles=triangles,
        pitch=0.25, edge_kind=np.arange(edges) % 3, edge_width=np.linspace(0.1, 1.7, edges),
        edge_kind_list=(np.arange(edges) % 3).tolist(),
        edge_v_list=[(i, i + 1) for i in range(edges)], sites={},
        _site_of_vertex={2: SimpleNamespace(net=0), 8: SimpleNamespace(net=2)},
    )


def assert_same(py, rust):
    assert list(rust.gate_order) == py.gate_order
    assert list(rust.corner_cnt) == py.corner_cnt
    assert dict(rust.wire_path) == py.wire_path
    assert list(rust.wire_path) == list(py.wire_path)
    assert (rust.weight, rust.net, rust.by_net, rust.epoch) == (py.weight, py.net, py.by_net, py.epoch)
    for field in ("cap", "load", "count", "corner", "stamp", "hist"):
        np.testing.assert_array_equal(getattr(rust, field), getattr(py, field), strict=True)
    if len(py.load) == len(py.cap):
        assert rust.overflowed_gates() == py.overflowed_gates()
    for edge in range(len(py.gate_order)):
        assert (rust.usage(edge), rust.fits(edge, 1.5), rust.full(edge), rust.tally(edge)) == (
            py.usage(edge), py.fits(edge, 1.5), py.full(edge), py.tally(edge))
    for net in range(4):
        assert rust.beside(net) == py.beside(net)


@pytest.mark.parametrize("seed", [73, 108, 201, 1000])
def test_random_topology_and_nested_snapshots(seed):
    rng = random.Random(seed)
    states = [TopoState(make_map(backend)) for backend in ("python", "rust")]
    py, rust = states
    assert type(py) is TopoState and type(rust) is not TopoState
    saved = []
    for _ in range(400):
        op = rng.randrange(10)
        active = list(py.wire_path)
        free = [w for w in range(22) if w not in py.wire_path]
        if op < 4 and free:
            wire = rng.choice(free)
            steps = []
            for e in rng.sample(range(py.map.num_edges), rng.randrange(0, 9)):
                t = rng.choice([-1, *range(py.map.num_triangles)])
                steps.append((e, t, rng.randrange(3), rng.randrange(py.usage(e) + 1)))
            weight = rng.choice([1.0, 1.15, 1.75, 2.1])
            net = rng.choice([None, -1, 0, 1, 2, 3])
            for state in states:
                state.insert(wire, steps, weight, net)
        elif op < 6 and active:
            wire = rng.choice(active)
            for state in states:
                state.remove(wire)
        elif op < 8 and len(saved) < 5:
            saved.append(tuple(state.snapshot() for state in states))
        elif saved:
            i = rng.randrange(len(saved))
            for state, snap in zip(states, saved[i]):
                state.restore(snap)
            if rng.randrange(3) == 0:
                del saved[i]
        assert_same(py, rust)


def test_resize_and_portable_snapshot_inside_local_snapshot():
    py, rust = [TopoState(make_map(backend)) for backend in ("python", "rust")]
    small = [state.snapshot() for state in (py, rust)]
    for state in py, rust:
        state.map = make_map(state.map.core_backend, edges=37, triangles=17)
        state.resize()
        state.insert(2, [(34, 14, 1, 0), (8, -1, -1, 0)], 1.15, 1)
    large = [state.snapshot() for state in (py, rust)]
    portable = pickle.loads(pickle.dumps(large[1]))
    carried = pickle.loads(pickle.dumps(rust))
    assert_same(py, carried)
    for state, snap in zip((py, rust), small):
        state.restore(snap)
    assert_same(py, rust)
    for state, snap in zip((py, rust), large):
        state.restore(snap)
    assert_same(py, rust)

    outer = [state.snapshot() for state in (py, rust)]
    for state in py, rust:
        state.remove(2)
        state.insert(1, [(0, 1, 1, 0)], 1.15, 2)
        state.restore(portable)
    assert_same(py, rust)
    for state, snap in zip((py, rust), outer):
        state.restore(snap)
    assert_same(py, rust)
