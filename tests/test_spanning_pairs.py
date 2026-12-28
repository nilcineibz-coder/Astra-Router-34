"""Connection preparation keeps the exact MST while avoiding dense matrices."""
import math
from types import SimpleNamespace

import numpy as np
import pytest
from scipy.sparse.csgraph import minimum_spanning_tree
from shapely.geometry import LineString

from weaveengine.board import Board, Obstacle, Pad
from weaveengine.plan import mst
from weaveengine.plan.context import _locked, _touching, decompose, spanning_pairs


def dense_reference(points, touching):
    labels, members = mst.components(len(points), touching)
    distance = np.hypot(points[:, None, 0] - points[None, :, 0], points[:, None, 1] - points[None, :, 1])
    weights = np.full((len(members), len(members)), np.inf)
    np.minimum.at(weights, (labels[:, None], labels[None, :]), distance)
    weights[weights == 0] = 1e-6
    np.fill_diagonal(weights, 0)
    tree = minimum_spanning_tree(weights).tocoo()
    return sum(min(distance[i, j] for i in members[a] for j in members[b]) for a, b in zip(tree.row, tree.col))


@pytest.mark.parametrize("geometry", ["random", "grid", "line", "duplicates"])
def test_tree_matches_dense_mst_with_fixed_groups_and_deterministic_ties(geometry):
    rng = np.random.default_rng(14)
    if geometry == "random":
        points = rng.random((80, 2)) * 100
    elif geometry == "grid":
        points = np.array([(i, j) for i in range(9) for j in range(9)], dtype=float)
    elif geometry == "line":
        points = np.array([(i, 2 * i) for i in range(80)], dtype=float)
    else:
        points = np.repeat(rng.random((40, 2)), 2, axis=0) * 100
    pads = [100 + 3 * i for i in range(len(points))]
    centres = dict(zip(pads, points))
    # Contract distant pads as well as neighbours: ordinary EMST with some
    # edges deleted afterwards is not the MST of these fixed copper groups.
    touching = {(0, 29), (29, 63), (4, 7), (12, 70), (17, 41)}
    actual = spanning_pairs(pads, centres, touching)
    assert math.fsum(length for _, _, length in actual) == pytest.approx(dense_reference(points, touching), abs=1e-12)
    labels, members = mst.components(len(points), touching)
    exact = sorted((pads[i], pads[j], d) for i, j, d in mst._prim(points, labels, members))
    assert actual == exact  # tie order is part of the contract, not just total length
    assert actual == spanning_pairs(pads, centres, list(reversed(sorted(touching))))
    groups = mst.Groups(len(points))
    for i, j in touching:
        groups.join(i, j)
    for a, b, _ in actual:
        assert groups.join(pads.index(a), pads.index(b))
    assert len(actual) == len(members) - 1
    assert len({groups.root(i) for i in range(len(points))}) == 1


def test_empty_single_connected_and_coincident_pads_need_no_sentinel_distance():
    assert spanning_pairs([], {}) == []
    assert spanning_pairs([9], {9: (0, 0)}) == []
    centres = {2: (0, 0), 7: (0, 0), 9: (1e-7, 0)}
    assert spanning_pairs([2, 7, 9], centres) == [(2, 7, 0.), (2, 9, 1e-7)]
    assert spanning_pairs([2, 7, 9], centres, {(0, 1), (1, 2)}) == []


def test_fixed_copper_and_touching_groups_are_linear_forests_and_remain_reachable():
    board = Board.rectangle(120, 10)
    board.pads = [Pad.circle(i, i + 1, 5, .3, net_id=0) for i in range(100)]
    board.obstacles = [Obstacle(LineString([(1, 5), (100, 5)]).buffer(.1), net_id=0)]
    pairs, led = _locked(board, board.pads)
    assert len(pairs) == len(board.pads) - 1 and led == set(range(100))
    layer = SimpleNamespace(pmap=SimpleNamespace(pad_edges={0: [0]}))
    assert decompose(board, [layer]) == ([], [])
    coincident = [Pad.circle(i, 5, 5, .3, net_id=0, layers=frozenset({i % 2})) for i in range(100)]
    touching = _touching(coincident)
    _, groups = mst.components(len(coincident), touching)
    assert len(touching) == 98 and sorted(map(len, groups)) == [50, 50]
