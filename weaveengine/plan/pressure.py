"""Provide live, route-local observations to the native congestion price."""
from array import array
from collections import defaultdict
from math import fsum

from weaveengine.topo.planar_map import GATE

try:
    from weaveengine._core import accept_pressure_detour, gate_pressures
except ImportError:
    accept_pressure_detour = gate_pressures = None


def enabled(ctx):
    return (getattr(ctx.options, "campo_congestionamento", False)
            and ctx.board.native_easyeda and gate_pressures is not None)


def known_layers_only(ctx):
    return (getattr(getattr(ctx, "options", None), "coordenacao37", False)
            and ctx.board.native_easyeda)


def demand_share(ctx, conn):
    # An empty route may be real (no intermediate gates). Only a missing
    # key means phase 0 found no path on that layer in coordinated mode.
    count = len(conn.demand_gates if known_layers_only(ctx) else conn.layers)
    return conn.weight / count if count else 0.0


def invalidate_demand(ctx, conn):
    # Dynamic bridge endpoints can change the gate blocks of a large net.
    index = getattr(ctx, "_pressure_demand_index", None)
    if index is not None and known_layers_only(ctx):
        for layer in ctx.layers:
            index[1].pop((conn.net_id, layer.index), None)


def accept_detour(base_cost, alt_cost, base_length, alt_length, base_pressure, alt_pressure):
    return accept_pressure_detour(base_cost, alt_cost, base_length, alt_length, base_pressure, alt_pressure)


def _own_demand(ctx, net, layer_id, gates):
    # Original connection IDs survive rip-up and checkpoint restoration. Store
    # only those IDs; demand, paths and the waiting set are read live each time.
    index = getattr(ctx, "_pressure_demand_index", None)
    if index is None:
        by_net = defaultdict(list)
        for wire, peer in ctx.conns.items():
            if peer.parent is None:
                by_net[peer.net_id].append(wire)
        index = ctx._pressure_demand_index = dict(by_net), {}
    by_net, demand_blocks = index
    wires = by_net.get(net, ())
    if len(wires) > 64:
        # Index only large nets and queried layers, in 64-gate blocks. This
        # keeps a short query away from the thousands of unrelated branches
        # of a large net; the index stores IDs, not copies of demand paths.
        key = net, layer_id
        blocks = demand_blocks.get(key)
        if blocks is None:
            blocks = defaultdict(lambda: array("I"))
            for wire in wires:
                for block in {g // 64 for g in ctx.conns[wire].demand_gates.get(layer_id, ())}:
                    blocks[block].append(wire)
            blocks = demand_blocks[key] = dict(blocks)
        wires = {wire for block in {g // 64 for g in gates} for wire in blocks.get(block, ())}
    result = defaultdict(float)
    for wire in wires:
        if wire in ctx.unrouted:
            peer = ctx.conns[wire]
            path = peer.demand_gates.get(layer_id)
            if path:
                share = demand_share(ctx, peer)
                for gate in path.intersection(gates):
                    result[gate] += share
    return result


def bridge_prices(ctx, net, li, points):
    import shapely
    from weaveengine._core import bridge_costs
    cache = ctx.__dict__.setdefault("_bridge_index", {})
    if li not in cache:
        rows = [(n, shape) for n, layer, shape in ctx.board._bridges if li is None or li == layer]
        cache[li] = ([n for n, _ in rows], shapely.STRtree([shape for _, shape in rows]))
    nets, tree = cache[li]
    if not nets or not points:
        return {}
    ids, shapes = tree.query(shapely.points(points), predicate="intersects")
    return bridge_costs(net, [(int(i), nets[j]) for i, j in zip(ids, shapes)], ctx.board.rules.pitch, li is None)


def via_pressure(ctx, conn, path):
    if getattr(getattr(ctx, "board", None), "_bridges", None) and path.vias:
        return sum(bridge_prices(ctx, conn.net_id, None, path.vias).values())
    return 0.


def gate_pressure(ctx, conn, layer, gates, *, balance=False):
    """Sparse additional costs in mm for the traversed gates on one layer."""
    if not balance and not enabled(ctx):
        return {}
    pmap, state = layer.pmap, layer.state
    gates = {g for g in gates if 0 <= g < pmap.num_edges and pmap.edge_kind_list[g] == GATE}
    if not gates:
        return {}
    li, net = layer.index, conn.net_id
    own = _own_demand(ctx, net, li, gates) if ctx.options.demand else {}
    exits = getattr(ctx, "_escape_gates", {})
    load, cap, hist = state.load, state.cap, state.hist
    same_net_routed = bool(state.by_net.get(net))
    known = ctx.options.demand and known_layers_only(ctx)
    rows = []
    for g in gates:
        used, capacity = load[g], cap[g]
        if same_net_routed and used and all(state.net.get(wire) == net for wire in state.gate_order[g]):
            continue  # copper of this net can share the whole occupied run
        nominal = layer.demand[g] - own.get(g, 0.0) if ctx.options.demand else 0.0
        aerial = 0.0
        if ctx.options.lookahead:
            aerial = fsum(demand_share(ctx, peer) if known else peer.weight / len(peer.layers)
                          for wire in layer.air_index.get(g, ())
                          if (peer := ctx.conns[wire]).net_id != net
                          and (not known or li in peer.demand_gates))
        exit_width = max((width for owner, users, centre, width in exits.get((li, g), ())
                          if owner != net and users <= ctx.unrouted and centre == pmap.edge_mid_list[g]
                          and width <= capacity - used + 1e-9), default=0.0)
        if used or nominal > 1e-9 or aerial or exit_width:
            rows.append((g, capacity, used, nominal, aerial, exit_width, hist[g]))
    price = gate_pressures
    if balance:
        from weaveengine._core import balance_gate_pressures as price
    costs = dict(price(rows, conn.weight, pmap.pitch)) if rows else {}
    if getattr(ctx.board, "_bridges", None):
        ids = sorted(gates)
        for i, extra in bridge_prices(ctx, net, li, [pmap.edge_mid_list[g] for g in ids]).items():
            costs[ids[i]] = costs.get(ids[i], 0.) + extra
    return costs
