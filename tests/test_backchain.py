"""Reconstructing a long legal chain must not silently turn it into no route."""
from types import SimpleNamespace

import numpy as np
import pytest

from weaveengine.topo import kernel
from weaveengine.topo.search import _read, _trace_chain


def walker(compiled):
    if compiled and not kernel.AVAILABLE:
        pytest.skip("Compiled kernel unavailable")
    return kernel.walk_back if compiled else kernel.walk_back_plain


@pytest.mark.parametrize("compiled", [False, True])
@pytest.mark.parametrize("length,stride", [(128, 1), (8191, 2), (8192, 8), (9000, 16)])
def test_long_chain_is_decoded_without_truncation(compiled, length, stride):
    # A corridor of distinct gates. Nodes are real half-edge/slot encodings,
    # with matching transition metadata consumed by the production decoder.
    nodes = np.arange(length, dtype=np.int32) * (2 * stride)
    parent = np.full(int(nodes[-1]) + 1, -1, dtype=np.int32)
    parent[nodes[1:]] = nodes[:-1]
    parent_tr = np.zeros(len(parent), dtype=np.int8)
    transitions = np.zeros((2 * length, 2, 6), dtype=np.int32)
    transitions[2 * np.arange(length - 1), 0, 2] = np.arange(length - 1)
    tables = SimpleNamespace(parent=parent, tr=transitions)
    pmap = SimpleNamespace(_kernel_tables=tables, edge_mid_list=[(float(i), 0.0) for i in range(length)],
                           edge_owner_list=[0] + [-1] * (length - 2) + [1])
    walked = _trace_chain(parent, int(nodes[-1]), length, walker(compiled), seed_count=0)
    assert walked is not None
    chain, root = walked
    assert root == -1 and len(chain) == length and chain.dtype == np.int32
    np.testing.assert_array_equal(chain, nodes[::-1])
    back = dict(zip(chain.tolist(), zip(chain[1:].tolist() + [root], parent_tr[chain].tolist())))
    decoded = _read(pmap, None, int(nodes[-1]), back.__getitem__, float(length - 1), False,
                    max_steps=length, storage_stride=stride)
    assert decoded is not None and decoded.gates == tuple(range(length))
    assert decoded.length == decoded.cost == length - 1 and decoded.seed == -1
    assert not decoded.lead and decoded.pad == 1
    if length == 128:
        assert chain.base.nbytes == 512  # former unconditional scratch allocation: 65,536 bytes


@pytest.mark.parametrize("compiled", [False, True])
@pytest.mark.parametrize("parents,goal,touched", [([1, 0], 0, 2), ([0], 0, 1), ([99], 0, 1),
                                                ([-1], 99, 1), ([-1], -1, 1), ([-1], 0, 0)])
def test_invalid_or_cyclic_chain_is_rejected(compiled, parents, goal, touched):
    parent = np.array(parents, dtype=np.int32)
    assert _trace_chain(parent, goal, touched, walker(compiled), seed_count=0) is None


@pytest.mark.parametrize("compiled", [False, True])
def test_seed_root_is_preserved_but_invalid_seed_is_rejected(compiled):
    parent = np.array([-3, 0, 1], dtype=np.int32)
    chain, root = _trace_chain(parent, 2, 3, walker(compiled), seed_count=2)
    assert chain.tolist() == [2, 1, 0] and root == -3
    assert _trace_chain(parent, 2, 3, walker(compiled), seed_count=1) is None


def test_decoder_bounds_reach_chains_as_well_as_final_routes():
    tables = SimpleNamespace(parent=np.full(64, -1, dtype=np.int32), tr=np.zeros((4, 2, 6), dtype=np.int32))
    pmap = SimpleNamespace(_kernel_tables=tables, edge_mid_list=[(0., 0.), (1., 0.)], edge_owner_list=[0, 1])
    assert _read(pmap, None, 32, lambda n: (32, 0), 1., False, max_steps=2) is None
    def missing(n):
        raise KeyError(n)
    assert _read(pmap, None, 32, missing, 1., False, max_steps=2) is None
