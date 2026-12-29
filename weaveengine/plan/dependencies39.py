"""Build a short-lived contact graph for each repaired net actually at risk.

Before realization only the endpoint topology is trusted. Mid-gate sketches of
traces can hint at a patch tap, but never join unrelated runs. During DRC use
the actual realized traces. All predictions affect order only; final contact
and repour checks remain independent of this module.
"""
from collections import defaultdict

from shapely import STRtree
from shapely.errors import GEOSException
from shapely.geometry import LineString, Point

from weaveengine.plan.regional import locked_roots


class _Limit(Exception):
    """Use the existing conservative preference for this individual net."""


def _graph(ctx, net, repairs, lines):
    board = ctx.board
    owners, terminals, witnesses = [], {}, []
    drawn = defaultdict(list)
    edges = set()
    # Limits are per net. No shapes or indexes are retained on a Context.
    vertices = 0
    count = 0

    def node(ids=()):
        if len(owners) >= 1024:
            raise _Limit
        owners.append(sorted(ids))
        return len(owners) - 1

    def shape(index, layer, geom, radius=0., kind="fixed"):
        nonlocal count
        if count >= 4096:
            raise _Limit
        drawn[layer].append((index, geom, radius, kind))
        count += 1

    def touch(a, b):
        if a != b:
            edges.add((min(a, b), max(a, b)))
            if len(edges) > 4096:
                raise _Limit

    layers = range(len(board.layers) + len(board.unrouted))
    pins = {}
    via_owners = defaultdict(set)
    moving = []
    for w, conn in ctx.conns.items():
        if conn.net_id != net or conn.layer is None or (lines is not None and w not in lines):
            continue
        parent = w if conn.parent is None else conn.parent
        moving.append((w, conn, parent))
        if len(moving) > 1024:
            raise _Limit
        for pid in (conn.src, conn.dst):
            via_owners[pid].add(parent)
    frozen = [p for p in ctx.regional_patches if p.details.get("net") == net
              or any(track[1] == net for track in p.tracks)]
    shared = {p.pad_id for patch in frozen for p in patch.vias if p.net_id == net}
    for pad in board.pads:
        if pad.net_id != net or (pad.is_via and pad.pad_id not in via_owners):
            continue
        users = via_owners[pad.pad_id] if pad.is_via and pad.pad_id not in shared else ()
        idx = pins[pad.pad_id] = node(users)
        if not pad.is_via:
            terminals[pad.pad_id] = idx
        for li in layers:
            if pad.on(li):
                if pad.radius:
                    shape(idx, li, Point(pad.centre), pad.radius)
                else:
                    shape(idx, li, pad.shape)
    for patch in frozen:
        for pad in patch.vias:
            if pad.net_id == net and pad.pad_id not in pins:
                idx = pins[pad.pad_id] = node()
                for li in layers:
                    if pad.on(li):
                        shape(idx, li, pad.shape, kind="patch")
        for item in patch.copper:
            if item.net_id == net:
                for li in layers:
                    if item.on(li):
                        shape(node(), li, item.shape, kind="patch")
    for item in board.obstacles:
        if item.net_id != net or item.copper:
            continue
        # A copper obstacle repeated on two layers is only a through contact
        # if the importer explicitly identified a plated via.
        for piece in getattr(item.shape, "geoms", (item.shape,)):
            through = node() if item.via else None
            for li in layers:
                if item.on(li):
                    shape(through if item.via else node(), li, piece)
    sites = ctx.layers[0].pmap.sites
    for pid, users in via_owners.items():
        if pid in pins:
            continue
        site = sites.get(pid)
        if site is None or not site.active or site.net != net:
            raise _Limit
        idx = pins[pid] = node(users)
        radius = board.rules.via_diameter / 2
        if getattr(board, "_local_zones", ()):
            from weaveengine.board import Pad
            from weaveengine.plan.local_rules import size_vias
            via = Pad.circle(pid, *site.centre, radius, net, is_via=True)
            radius = size_vias(board, [via])[0].radius
        for li in range(len(board.layers)):
            shape(idx, li, Point(site.centre), radius)
    tap = any("trace" in (p.get("signal_contact"), p.get("source_contact33")) for p in repairs)
    for w, conn, parent in moving:
        idx = node((parent,))
        if lines is None:
            touch(idx, pins[conn.src])
            touch(idx, pins[conn.dst])
            if not tap:
                continue
            layer = ctx.layers[conn.layer]
            if w not in layer.paths:
                continue
            mid, centre = layer.pmap.edge_mid_list, layer.pmap.pad_centre
            gates = layer.paths[w].gates
            if len(gates) + vertices > 8192:
                raise _Limit
            path = [centre[conn.src], *(mid[g] for g in gates), centre[conn.dst]]
        else:
            path = lines[w]
        vertices += len(path)
        if vertices > 8192:
            raise _Limit
        if len(path) >= 2:
            shape(idx, conn.layer, LineString(path), board.rules.drawn(net) / 2,
                  "sketch" if lines is None else "real")
    for items in drawn.values():
        tree = STRtree([item[1] for item in items])
        radius = max(item[2] for item in items)
        for i, (a, x, dx, kind) in enumerate(items):
            for j in tree.query(x, predicate="dwithin", distance=dx + radius):
                if j <= i:
                    continue
                b, y, dy, other = items[j]
                if (kind == "sketch" and other != "patch") or (other == "sketch" and kind != "patch"):
                    continue
                if x.distance(y) <= dx + dy:
                    touch(a, b)
    for details in repairs:
        pads = details.get("witnesses", ())
        if len(pads) < 2 or any(k not in terminals for k in pads):
            raise _Limit
        witnesses.extend((terminals[pads[0]], terminals[end]) for end in pads[1:])
        if len(witnesses) > 1024:
            raise _Limit
    return owners, sorted(edges), sorted(terminals.values()), sorted(set(witnesses))


def _count(audit, name, more=1):
    if audit is not None:
        audit[name] = audit.get(name, 0) + more


def assess(ctx, roots, costs, protected, *, lines=None, audit=None, collective=False):
    """Replace net-wide preferences only where actual supports were identified."""
    from weaveengine._core import dependency_risk39

    patches = getattr(ctx, "regional_patches", ())
    if not roots or not patches:
        return set()
    locked = locked_roots(ctx)
    repairs = defaultdict(list)
    for patch in patches:
        info = patch.details
        if info.get("signal_contact") or info.get("plane_bridge"):
            repairs[info["net"]].append(info)
    nets = defaultdict(list)
    for root in sorted(set(roots) - locked):
        n = ctx.conns[root].net_id
        if n in repairs:
            nets[n].append(root)
    supports = set()
    for net, ids in nets.items():
        # A plane may need a full repour to prove an alternate path. Keep its
        # prior protection and let the independent verifier resolve it.
        if len(ids) > 256 or net in ctx.board.plane_nets or ctx.late():
            _count(audit, "dependency_skips39")
            continue
        try:
            graph = _graph(ctx, net, repairs[net], lines)
        except (_Limit, GEOSException):
            _count(audit, "dependency_skips39")
            continue
        _count(audit, "nets_checked39")
        scores = dependency_risk39(*graph, {w: costs[w][0] for w in ids}, collective)
        for root, (risk, broken, splits) in scores.items():
            costs[root] = risk, costs[root][1]
            if broken:
                supports.add(root)
            elif splits <= 1:
                protected.discard(root)
    protected.update(supports)
    _count(audit, "support_roots39", len(supports))
    if audit is not None and supports:
        audit["support_ids39"] = sorted(supports.union(audit.get("support_ids39", ())))[:32]
    return supports


def protect_batch(ctx, rip, over):
    """Prefer rerouting the other users of a saturated passage.

    Keep a periodic unrestricted attempt. A topology sketch can miss a
    replacement contact, so these preferences must never become locks.
    """
    if not rip or not getattr(ctx, "regional_patches", ()) or ctx.rounds % 5 == 0:
        return rip
    support = assess(ctx, rip, dict.fromkeys(rip, (1., 0.)), set(), collective=True)
    if not support:
        return rip
    spare, on_gate = set(), set()
    for layer, gate in over:
        row = {w if ctx.conns[w].parent is None else ctx.conns[w].parent
               for w in layer.state.gate_order[gate]}
        on_gate.update(row)
        if row.intersection(rip - support):
            spare.update(row.intersection(support))
    # A witness can also appear only in the blockers of an open connection.
    # Keep it while other unlocked blockers are being reconsidered.
    if rip - support:
        spare.update(support - on_gate)
    _count(ctx.work_metrics, "negotiation_supports39", len(support))
    _count(ctx.work_metrics, "negotiation_spared39", len(spare))
    return rip - spare
