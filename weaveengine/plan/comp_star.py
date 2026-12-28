"""Board-wide Comp-Star scheduling of the original two-terminal connections."""
from collections import defaultdict
from dataclasses import dataclass
from enum import IntEnum
from math import atan2, tau


class Band(IntEnum):
    LOCAL = 0
    MEDIUM = 1
    LONG = 2


@dataclass(frozen=True)
class StarRank:
    position: int
    band: Band


def length_band(length, local_limit, medium_limit):
    if length <= local_limit:
        return Band.LOCAL
    if length <= medium_limit:
        return Band.MEDIUM
    return Band.LONG


def ranks(board, connections, positions, *, limits=None):
    # A DSN may flatten a whole board into one footprint or omit placements.
    # Use only explicit pad membership; anonymous pads share a geometric centre.
    owner = {pad: part.reference for part in board.components for pad in part.pads}
    centres = {part.reference: (part.x, part.y) for part in board.components}
    anonymous = ""
    nets, edges = defaultdict(set), set()
    for conn in connections.values():
        a, b = owner.get(conn.src, anonymous), owner.get(conn.dst, anonymous)
        nets[a].add(conn.net_id)
        nets[b].add(conn.net_id)
        if a != b:
            edges.add(tuple(sorted((a, b))))
    if not nets:
        return {}
    if len(nets) == 1 or anonymous in nets:
        ref = next(iter(nets)) if len(nets) == 1 else anonymous
        points = [xy for pad, xy in positions.items() if owner.get(pad, anonymous) == ref]
        centres[ref] = tuple(sum(axis) / len(points) for axis in zip(*points))

    largest = max(map(len, nets.values()))
    weights = {ref: largest + 1 - len(ids) + 1 / len(ids) for ref, ids in nets.items()}
    stars = set()
    for a, b in sorted(edges):
        if a in stars or b in stars:
            continue
        centre, other = sorted((a, b), key=lambda ref: (weights[ref], ref))
        weights[other] -= weights[centre]
        stars.add(centre)

    def importance(ref):
        return -len(nets[ref]), ref

    groups = defaultdict(list)
    for wire, conn in connections.items():
        ends = [conn.src, conn.dst]
        refs = {owner.get(p, anonymous) for p in ends}
        centre = min(stars.intersection(refs) or refs, key=importance)
        pad = min(p for p in ends if owner.get(p, anonymous) == centre)
        x, y = positions[pad]
        cx, cy = centres[centre]
        groups[centre].append((wire, conn.air_len, atan2(y - cy, x - cx)))
    order = []
    for centre in sorted(groups, key=importance):
        group = groups[centre]
        start = min(group, key=lambda row: (row[1], row[0]))[2]
        order.extend(wire for wire, _, _ in sorted(group, key=lambda row: ((row[2] - start) % tau, row[1], row[0])))
    if limits is None:
        return {wire: index for index, wire in enumerate(order)}
    return {wire: StarRank(index, length_band(connections[wire].air_len, *limits))
            for index, wire in enumerate(order)}


def ordered(ctx, wires, key=None):
    """Preserve the existing phase's sort unless the operator enables Comp-Star."""
    rank = getattr(ctx, "comp_star_rank", None)
    if rank is None:
        return sorted(wires, key=key)
    def original(wire):
        parent = ctx.conns[wire].parent
        return wire if parent is None else parent

    if getattr(ctx, "connection_order", None) != "comp_star_v2":
        return sorted(wires, key=lambda wire: (rank[original(wire)], wire))

    # Keys supplied by a phase may only know the wire IDs it supplied. Use
    # the original where present, or its earliest piece in this call.
    roots, representatives, failed = {}, {}, set()
    for wire in wires:
        root = roots[wire] = original(wire)
        representative = representatives.get(root)
        if representative is None or wire == root or (representative != root and wire < representative):
            representatives[root] = wire
        conn = ctx.conns[wire]
        if conn.fails or conn.search_deferred or conn.ordering_failed:
            failed.add(root)
    priorities = {}
    for root, wire in representatives.items():
        conn = ctx.conns[root]
        row = rank[root]
        retry = root in failed or bool(conn.fails or conn.search_deferred or conn.ordering_failed)
        within_band = key(wire) if row.band == Band.LONG and key is not None else row.position
        priorities[root] = (row.band, retry, within_band, row.position)
    return sorted(roots, key=lambda wire: (*priorities[roots[wire]], wire))
