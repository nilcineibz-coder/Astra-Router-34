"""Exact Euclidean connection trees with linear-size working storage.

Fixed copper contracts pad groups before the MST. Every shortest edge of a
cut between these groups is a Gabriel edge of the original point set, hence
belongs to its Delaunay triangulation. Pre-unioning the fixed groups and
running Kruskal on those edges therefore preserves the complete graph's MST.
Coincident/degenerate points use Prim over implicit distances instead.
"""
import numpy as np
from scipy.spatial import Delaunay, QhullError


class Groups:
    def __init__(self, size):
        self.parent = list(range(size))

    def root(self, item):
        while self.parent[item] != item:
            self.parent[item] = self.parent[self.parent[item]]
            item = self.parent[item]
        return item

    def join(self, a, b):
        a, b = self.root(a), self.root(b)
        if a == b:
            return False
        # Canonical representatives make the result independent of set order.
        self.parent[max(a, b)] = min(a, b)
        return True


def components(size, touching):
    """Canonical labels and members of the already-connected pad groups."""
    groups = Groups(size)
    for a, b in touching:
        groups.join(a, b)
    roots = [groups.root(i) for i in range(size)]
    names = {root: i for i, root in enumerate(sorted(set(roots)))}
    labels = np.array([names[root] for root in roots], dtype=np.intp)
    members = [[] for _ in names]
    for i, label in enumerate(labels):
        members[label].append(i)
    return labels, members


def _sparse(pts, labels, count):
    """Delaunay/Kruskal, or None when an exact implicit fallback is needed."""
    if len(np.unique(pts, axis=0)) != len(pts):
        return None  # Qhull can omit coincident pads belonging to distinct groups.
    try:
        triangles = Delaunay(pts).simplices
    except QhullError:
        return None  # no jitter: perturbing pad positions would change the metric
    if len(np.unique(triangles)) != len(pts):
        return None  # Qhull omitted a point (e.g. a precision/coplanarity limit).
    edges = np.concatenate((triangles[:, [0, 1]], triangles[:, [1, 2]], triangles[:, [2, 0]]))
    edges.sort(axis=1)
    edges = np.unique(edges, axis=0)
    a, b = edges.T
    keep = labels[a] != labels[b]
    a, b = a[keep], b[keep]
    distance = np.hypot(pts[a, 0] - pts[b, 0], pts[a, 1] - pts[b, 1])
    forward = labels[a] < labels[b]
    src, dst = np.where(forward, a, b), np.where(forward, b, a)
    # Same deterministic total order as Prim: length, canonical group pair,
    # then the pad indices within those groups. No epsilon alters distances.
    order = np.lexsort((dst, src, labels[dst], labels[src], distance))
    groups, out = Groups(count), []
    for edge in order:
        i, j = int(a[edge]), int(b[edge])
        if groups.join(int(labels[i]), int(labels[j])):
            out.append((i, j, float(distance[edge])))
            if len(out) == count - 1:
                return out
    return None


def _prim(pts, labels, members):
    """Exact complete-graph Prim without materializing any N-by-N array.

    Add every pad of a fixed group together. Each pad relaxes one distance
    vector, so the worst case remains quadratic time but only linear memory.
    """
    size = len(pts)
    best = np.full(size, np.inf)
    source = np.full(size, -1, dtype=np.intp)
    active = np.zeros(size, dtype=bool)
    indices = np.arange(size)
    current, out = 0, []
    for _ in range(len(members) - 1):
        active[members[current]] = True
        for i in members[current]:
            distance = np.hypot(pts[:, 0] - pts[i, 0], pts[:, 1] - pts[i, 1])
            better = distance < best
            # Equal lengths use the same complete edge order as sparse Kruskal.
            equal = np.flatnonzero((distance == best) & ~active)
            if len(equal):
                earlier, same = np.zeros(len(equal), dtype=bool), np.ones(len(equal), dtype=bool)
                for new, old in zip(_edge_columns(i, equal, labels), _edge_columns(source[equal], equal, labels)):
                    earlier |= same & (new < old)
                    same &= new == old
                better[equal] |= earlier
            better &= ~active
            best[better], source[better] = distance[better], i
        available = np.where(active, np.inf, best)
        distance = float(available.min())
        tied = indices[(available == distance) & ~active]
        j = tied[0] if len(tied) == 1 else tied[np.lexsort(_edge_columns(source[tied], tied, labels)[::-1])[0]]
        i, j = int(source[j]), int(j)
        out.append((*sorted((i, j)), distance))
        current = int(labels[j])
    return out


def _edge_columns(i, j, labels):
    forward = labels[i] < labels[j]
    return (np.minimum(labels[i], labels[j]), np.maximum(labels[i], labels[j]),
            np.where(forward, i, j), np.where(forward, j, i))


def spanning_pairs(pads, centre, touching=frozenset()):
    """Exact minimum-length tree between fixed groups; sorted pad-ID pairs.

    Tie order is length, groups ordered by their first input pad, then input
    pad indices. Zero-length edges remain valid (e.g. opposite-layer pads).
    """
    if len(pads) < 2:
        return []
    labels, members = components(len(pads), touching)
    if len(members) < 2:
        return []
    pts = np.array([centre[p] for p in pads], dtype=np.float64)
    if pts.shape != (len(pads), 2) or not np.isfinite(pts).all():
        raise ValueError("pad centres must be finite two-dimensional coordinates")
    edges = _sparse(pts, labels, len(members)) if len(pads) > 32 else None
    if edges is None:
        edges = _prim(pts, labels, members)
    return sorted((pads[i], pads[j], distance) for i, j, distance in edges)
