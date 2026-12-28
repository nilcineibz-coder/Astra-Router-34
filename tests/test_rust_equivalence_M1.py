"""Compare every layer and half-edge, including the local via mutation path."""
import os
import pickle
from pathlib import Path

import numpy as np
import pytest

from weaveengine.io.dsn import read_dsn
from weaveengine.plan.path import locate
from weaveengine.topo import kernel, planar_map, sites
from weaveengine.topo.state import TopoState
from tests.conftest import grid_board


ROOT = Path(__file__).resolve().parents[1]
R201 = Path(os.environ.get("WEAVEENGINE_R201", ROOT / "R201" / "privada.eprj2"))


def equivalent(left, right):
    for field in ("vx", "vy", "v_obs", "tri_v", "tri_n", "tri_e", "edge_v", "edge_t", "edge_kind",
                  "edge_owner", "edge_cap", "edge_mid", "edge_len", "edge_width", "edge_changed"):
        np.testing.assert_array_equal(getattr(left, field), getattr(right, field), err_msg=field)
    np.testing.assert_array_equal(left.tri_cen, right._centres)
    for field in ("pad_centre", "pad_net", "pad_radius", "pad_obs", "vertex_terminals", "v_nbr", "exit_window"):
        assert getattr(left, field) == getattr(right, field), field
    assert {k:list(v) for k,v in right.pad_edges.items()} == left.pad_edges
    for h in range(2 * left.num_edges):
        assert left.transitions(h) == right.transitions(h), h
    samples = np.vstack((right._centres[::max(1,left.num_triangles//500)], right.edge_mid[::101],
                         np.column_stack((right.vx[::101],right.vy[::101])), [[-1e8,-1e8]]))
    np.testing.assert_array_equal(locate(left, samples), locate(right, samples))


@pytest.mark.parametrize("name", ["pic-programmer", "lily58-pro", "coldfire", "hackrf-one", "R201"])
def test_entire_board(name):
    if name == "R201":
        if not R201.exists():
            pytest.skip("set WEAVEENGINE_R201 to the private acceptance fixture")
        from tools.baseline import open_board
        filename, _ = open_board(R201)
    else:
        filename = str(ROOT/"boards"/name/(name+".dsn"))
    board = read_dsn(filename).board
    for layer in range(len(board.layers)):
        left = planar_map.build(board, layer, core_backend="python")
        right = planar_map.build(board, layer, core_backend="rust")
        assert right.core_backend == "rust"
        equivalent(left,right)
        del left,right


def test_via_and_restored_grid():
    board = grid_board(3)
    maps = [planar_map.build(board, core_backend=b) for b in ("python", "rust")]
    left,right = maps
    with pytest.raises(ValueError):
        right.edge_v.setflags(write=True)
    equivalent(left,right)
    old = right.edge_v
    assert not old.flags.writeable
    equivalent(left, pickle.loads(pickle.dumps(right, protocol=5)))
    states = [TopoState(m) for m in maps]
    for m in maps:
        m._kernel_tables = kernel.Tables(m)
    t = max(range(left.num_triangles), key=lambda i:sites.room(left,i,sites.incentre(left,i)))
    p = sites.incentre(left,t)
    holes = [sites.create(m,s,t,p,99) for m,s in zip(maps,states)]
    for m,s,h in zip(maps,states,holes):
        assert sites.move(m,s,h,(p[0]+1e-6,p[1]))
        m.catch_up()
    equivalent(left,right)
    for f in ("n","tr","length"):
        np.testing.assert_array_equal(getattr(left._kernel_tables,f),getattr(right._kernel_tables,f))
    assert len(old) + 9 == len(right.edge_v)
    equivalent(left,pickle.loads(pickle.dumps(right,protocol=5)))
    for m,s,h in zip(maps,states,holes):
        assert sites.delete(m,s,h)
        m.catch_up()
    equivalent(left,right)

