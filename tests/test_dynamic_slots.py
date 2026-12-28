"""Dense real routes keep their order without a 15- or 63-wire ceiling."""
import numpy as np
import pytest

from tests.test_search_workspace import signature
from tests.test_sites import fingerprint, map_errors
from weaveengine.resources import ResourceLimit
from weaveengine.topo import kernel, planar_map, sites
from weaveengine.topo.search import route
from weaveengine.topo.state import TopoState


def corridor_map():
    # Both possible diagonals separate the terminals. Seventy independent
    # wires fit physically too: the gate is 28 mm wide, with a 0.1 mm pitch.
    return planar_map.from_triangles(
        np.array([(0., 0.), (20., 0.), (20., 20.), (0., 20.)]),
        np.array([(0, 1, 2), (0, 2, 3)]), np.full(4, -1),
        {(0, 1): 0, (2, 3): 1}, pitch=.1,
        pad_centre={0: (10., 0.), 1: (10., 20.)}, pad_net={0: 7, 1: 7})


def fill(pmap, same_net=True):
    state = TopoState(pmap)
    paths = []
    retained = None
    for wire in range(70):
        net = 7 if same_net else wire
        found, seen = route(pmap, state, 0, 1, net=net, hard_cap=True, reach=True)
        assert found is not None, wire
        paths.append(signature(found))
        if retained is None:
            retained = seen
        state.insert(wire, found.steps, net=net)
    return state, paths, retained


@pytest.mark.parametrize("compiled", [False, True])
@pytest.mark.parametrize("same_net", [False, True])
def test_seventy_routed_wires_keep_costs_order_and_same_net_positions(monkeypatch, compiled, same_net):
    if compiled and not kernel.AVAILABLE:
        pytest.skip("Compiled kernel unavailable")
    monkeypatch.setattr(kernel, "AVAILABLE", compiled)
    pmap = corridor_map()
    state, paths, retained = fill(pmap, same_net)
    diagonal = pmap.edge_v_list.index((0, 2))
    assert state.count[diagonal] == 70
    tables = pmap.__dict__["_kernel_tables"]
    assert tables.storage_stride == 128
    assert tables.nbytes == tables.estimate_bytes(tables.room, 128, len(tables.heap_f))
    assert state.invariant_errors() == []
    if same_net:
        assert state.beside(7)[diagonal] == tuple(range(71))
        assert state.load[diagonal] == 1
    else:
        net = state.net[state.gate_order[diagonal][64]]
        assert state.beside(net)[diagonal] == (64, 65)
        assert state.load[diagonal] == 70
        assert route(pmap, state, 0, 1, net=net, hard_cap=True) is not None
    # A retained Reach keeps its original codec after six workspace growths.
    assert retained._storage_stride == 1
    assert any(retained.route_to(int(t)) is not None for t in np.flatnonzero(np.isfinite(retained.placeable)))
    assert not tables.ride.any()
    # Pre-reserving the final capacity changes neither paths nor tie-breaking.
    fixed = corridor_map()
    fixed.__dict__["_kernel_stride"] = 128
    _, fixed_paths, _ = fill(fixed, same_net)
    assert fixed_paths == paths
    monkeypatch.setattr(kernel, "AVAILABLE", False)
    _, plain_paths, _ = fill(corridor_map(), same_net)
    assert plain_paths == paths


@pytest.mark.parametrize("compiled", [False, True])
def test_dense_flip_via_delete_replay_and_undo(monkeypatch, compiled):
    if compiled and not kernel.AVAILABLE:
        pytest.skip("Compiled kernel unavailable")
    monkeypatch.setattr(kernel, "AVAILABLE", compiled)
    pmap = corridor_map()
    state, _, _ = fill(pmap)
    original_map, original_state = fingerprint(pmap), state.snapshot()
    mark = len(sites.log(pmap)), len(sites.journal(state))
    diagonal = pmap.edge_v_list.index((0, 2))
    assert sites.flip(pmap, state, diagonal)
    assert len(state.gate_order[diagonal]) == 70
    site = sites.create(pmap, state, 0, sites.incentre(pmap, 0))
    # Legalisation expands the site to a quadrilateral. Deleting it must
    # recreate an internal gate carrying 70 wires (the old guard refused).
    plan = sites._plan_delete(pmap, site)
    new_diagonals = tuple(plan[-2].values())
    assert new_diagonals
    assert sites.delete(pmap, state, site)
    assert any(state.count[e] == 70 for e in new_diagonals)
    assert state.invariant_errors() == [] and map_errors(pmap) == []
    found = route(pmap, state, 0, 1, net=7, hard_cap=True)
    assert found is not None
    rebuilt = corridor_map()
    sites.replay(rebuilt, sites.log(pmap))
    replayed = TopoState(rebuilt)
    replayed.restore(state.snapshot())
    assert fingerprint(rebuilt) == fingerprint(pmap)
    assert replayed.invariant_errors() == []
    assert signature(route(rebuilt, replayed, 0, 1, net=7, hard_cap=True)) == signature(found)
    assert sites.undo(pmap, state, *mark) == set(range(70))
    assert fingerprint(pmap) == original_map
    assert state.wire_path == original_state[2]
    assert state.invariant_errors() == [] and map_errors(pmap) == []


def test_node_codec_boundary_refuses_without_allocating(monkeypatch):
    tables = kernel.Tables(corridor_map())
    previous = tables.nbytes, tables.storage_stride, id(tables.g)
    def forbidden(*args, **kwargs):
        pytest.fail("allocation before index-range validation")
    monkeypatch.setattr(np, "zeros", forbidden)
    monkeypatch.setattr(np, "full", forbidden)
    with pytest.raises(ResourceLimit, match="int32"):
        tables.ensure_slots(1 << 24)
    assert (tables.nbytes, tables.storage_stride, id(tables.g)) == previous


def test_pad_end_hop_accepts_dense_gate_only_with_physical_room():
    from weaveengine.realize.terminals import hop
    pmap = planar_map.from_triangles(
        np.array([(0., 0.), (20., 0.), (20., 20.), (0., 20.)]),
        np.array([(0, 1, 2), (0, 2, 3)]), np.full(4, -1),
        {(0, 1): 0, (0, 3): 0, (2, 3): 1, (1, 2): 2}, pitch=.1,
        pad_centre={0: (0., 0.), 1: (10., 20.), 2: (20., 10.)}, pad_net={0: 7, 1: 7, 2: 7})
    state = TopoState(pmap)
    for wire in range(70):
        found = route(pmap, state, 1, 2, net=7, hard_cap=True)
        state.insert(wire, found.steps, net=7)
    found = route(pmap, state, 0, 2, net=8, hard_cap=True)
    state.insert(70, found.steps, net=8)
    diagonal = pmap.edge_v_list.index((0, 2))
    assert state.count[diagonal] == 70 and diagonal not in found.gates
    cap = state.cap[diagonal]
    state.cap[diagonal] = state.load[diagonal]
    assert not hop(state, 70, True, 0)
    assert state.wire_path[70] == found.steps
    state.cap[diagonal] = cap
    assert hop(state, 70, True, 0)
    assert state.count[diagonal] == 71
    assert state.invariant_errors() == []
