"""Native and reference via transactions on the same wires and map edits."""
import pickle
from random import Random

import numpy as np
import pytest

from tests.conftest import grid_board
from tests.test_sites import fingerprint
from weaveengine.topo import planar_map, sites
from weaveengine.topo.search import route
from weaveengine.topo.state import TopoState

pytest.importorskip("weaveengine._core")


def signature(pmap, state):
    return (fingerprint(pmap), len(sites.log(pmap)), tuple(state.wire_path.items()),
            tuple(tuple(row) for row in state.gate_order), state.corner.tobytes(),
            state.load.tobytes(), state.count.tobytes(), state.cap.tobytes(), state.epoch)


@pytest.mark.parametrize("seed", [23, 87, 201])
def test_native_via_paths_and_nested_undo_match_reference(seed):
    rng = Random(seed)
    board = grid_board(4, seed=seed)
    maps = [planar_map.build(board, core_backend=backend) for backend in ("python", "rust")]
    py, native = states = [TopoState(pmap) for pmap in maps]
    for w, (a, b) in enumerate(((0, 15), (3, 12), (1, 14), (7, 8), (4, 11), (2, 13)), 1):
        steps = route(maps[0], py, a, b).steps
        for state in states:
            state.insert(w, steps, net=w % 3)
        expected = py.wire_path[w]
        got = native.path_array(w)
        assert got.dtype == np.int32 and got.flags.c_contiguous
        np.testing.assert_array_equal(got, expected)
        assert native._topology.path_len(w) == len(expected)
        assert native._topology.step(w, -1) == expected[-1]
        assert native._topology.find_step(w, expected[1][1]) == 1
        assert native.path_endpoints(w) == (expected[0][0], expected[-1][0])

    operations = dict(create=0, flip=0, delete=0, refused=0, undo=0, portable=0)
    marks = []
    for tick in range(1200):
        base = maps[0]
        if tick % 113 == 0 and not marks:
            portable = pickle.loads(pickle.dumps(native.export_compact(), protocol=5))
            for state in states:
                state.restore(portable)
                sites.clear_journal(state)
            operations["portable"] += 1
        if tick % 19 == 0:
            marks.append([sites.mark(m, state) for m, state in zip(maps, states)])
        if marks and (tick % 41 == 35 or len(marks) == 5):
            pos = rng.randrange(len(marks))
            for pmap, state, mark in zip(maps, states, marks[pos]):
                sites.undo(pmap, state, *mark)
            del marks[pos:]
            operations["undo"] += 1
        else:
            before = [signature(m, state) for m, state in zip(maps, states)]
            op = rng.random()
            if op < .35 and len(base.sites) < 12:
                free = {t for _, _, ts in sites.free_slots(base) for t in ts}
                triangles = set(range(base.num_triangles)) - free
                # Prefer regions with copper so the splice is actually needed.
                occupied = sorted({step[1] for path in py.wire_path.values() for step in path} & triangles)
                pool = occupied if occupied and rng.random() < .7 else sorted(triangles)
                t = rng.choice(pool)
                point = sites.incentre(base, t)
                if sites.room(base, t, point) <= sites.SITE_RADIUS * sites.MIN_ROOM:
                    continue
                ids = [sites.create(m, state, t, point).pad for m, state in zip(maps, states)]
                assert ids[0] == ids[1], (seed, tick, "create", t, point)
                operations["create"] += 1
            elif op < .74 and base.sites:
                pad = rng.choice(sorted(base.sites))
                done = [sites.delete(m, state, m.sites[pad]) for m, state in zip(maps, states)]
                assert done[0] == done[1], (seed, tick, "delete", pad)
                operations["delete" if done[0] else "refused"] += 1
                if not done[0]:
                    assert before == [signature(m, state) for m, state in zip(maps, states)]
            else:
                edge = rng.randrange(base.num_edges)
                done = [sites.flip(m, state, edge) for m, state in zip(maps, states)]
                assert done[0] == done[1], (seed, tick, "flip", edge)
                operations["flip" if done[0] else "refused"] += 1
                if not done[0]:
                    assert before == [signature(m, state) for m, state in zip(maps, states)]
        assert signature(maps[0], py) == signature(maps[1], native), (seed, tick, operations)
        assert not any(note[0] == "wires" for note in native.__dict__.get("_journal", ()))
    assert all(count > 0 for count in operations.values()), operations
