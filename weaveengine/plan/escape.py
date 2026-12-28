"""Price exits of isolated pads only when a chosen path would use one."""
from collections import defaultdict

import numpy as np


def prepare(ctx):
    from weaveengine import _core

    users = defaultdict(set)
    weights = {}
    pads = {p.pad_id: p for p in ctx.board.pads if not p.is_via and not p.fanout}
    for conn in ctx.conns.values():
        if conn.parent is not None:
            continue
        for pad in (conn.src, conn.dst):
            if pad in pads:
                users[pad].add(conn.wire_id)
                weights[pad] = max(weights.get(pad, 0), conn.weight)
    exits = defaultdict(list)
    for layer in ctx.layers:
        pmap, state = layer.pmap, layer.state
        collars = [(pad, pmap.pad_centre[pad], pmap.pad_radius[pad] + 2 * pmap.pitch, weights[pad], edges)
                   for pad, edges in pmap.pad_edges.items() if pad in users
                   and ctx.board.can_route(pads[pad].net_id, layer.index)
                   and users[pad] <= ctx.unrouted]
        for pad, gates in _core.regional_exit_gates(np.asarray(pmap.tri_e, dtype=np.int64),
                                                   np.asarray(pmap.edge_t, dtype=np.int64),
                                                   np.asarray(pmap.edge_kind, dtype=np.int64),
                                                   np.asarray(pmap.tri_cen, dtype=float).reshape(-1, 2),
                                                   state.cap[:pmap.num_edges], collars):
            exits[pad].extend((layer.index, gate) for gate in gates)
    shadow = defaultdict(list)
    for pad, locations in exits.items():
        if len(locations) == 1:
            layer, gate = locations[0]
            pmap = ctx.layers[layer].pmap
            shadow[layer, gate].append((pads[pad].net_id, users[pad],
                                        pmap.edge_mid_list[gate], weights[pad]))
    ctx._escape_gates = dict(shadow)


def penalties(ctx, conn):
    result = defaultdict(dict)
    for (li, gate), entries in ctx._escape_gates.items():
        layer = ctx.layers[li]
        pmap, state = layer.pmap, layer.state
        if gate >= pmap.num_edges or pmap.edge_kind_list[gate] != 0:
            continue
        if any(net != conn.net_id and users <= ctx.unrouted and center == pmap.edge_mid_list[gate]
               and state.fits(gate, weight) and not state.fits(gate, weight + conn.weight)
               for net, users, center, weight in entries):
            result[li][gate] = 16 * pmap.pitch
    return result


def prefer(ctx, conn, path, **how):
    from weaveengine.plan.path import find
    from weaveengine.topo.effort import SearchDeferred, search_effort

    if path is None or not getattr(ctx, "_escape_gates", None):
        return path
    if not any((piece.layer, gate) in ctx._escape_gates for piece in path.routes for gate in piece.gates):
        return path
    price = penalties(ctx, conn)
    if not any(gate in price.get(piece.layer, ()) for piece in path.routes for gate in piece.gates):
        return path
    # An exhausted or unsuccessful soft search keeps the already viable route.
    try:
        with search_effort(ctx.options.search_expansions):
            alternative = find(ctx, conn, penalty=price, **how)
    except SearchDeferred:
        return path
    if alternative is not None:
        ctx.work_metrics["escape_replans"] = ctx.work_metrics.get("escape_replans", 0) + 1
        return alternative
    return path
