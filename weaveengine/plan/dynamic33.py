"""Adapter for native, per-net bridge selection on the topology in use."""
from collections import defaultdict
from dataclasses import replace

from weaveengine.plan import pressure
from weaveengine.topo import effort
from weaveengine.topo.runs import GatePath, path_from_steps


def _binding(c):
    return c.src, c.dst, c.air_len, c.layers, c.airwire, c.demand_gates


def _bind(c, row, demand):
    c.src, c.dst, c.air_len, c.layers, li, gates, left = row
    c.airwire = {li: GatePath(gates, left)}
    c.demand_gates = {li: frozenset(gates)} if demand else {}


def prepare(ctx, centres):
    # Permanent pad ids only. Via sites created by the search may disappear.
    roots, pads = defaultdict(list), defaultdict(set)
    ctx._initial33 = {}
    ctx._bridges33 = {}
    for w, c in ctx.conns.items():
        if c.parent is None and c.net_id not in ctx.pairs:
            roots[c.net_id].append(w)
            pads[c.net_id].update((c.src, c.dst))
            ctx._initial33[w] = _binding(c)
    ctx._roots33 = dict(roots)
    ctx._pads33 = {
        net: [(p, centres[p], [l.index for l in ctx.layers
                              if ctx.board.can_route(net, l.index) and p in l.pmap.pad_edges])
              for p in sorted(ids)] for net, ids in pads.items()}


def restore(ctx, snapshot):
    # A snapshot may come from a different worker or predate dynamic bridges.
    if not hasattr(ctx, "_initial33"):
        prepare(ctx, {p.pad_id: p.centre for p in ctx.board.pads})
    bridges = snapshot.get("bridges33", {})
    for w in ctx._bridges33.keys() | bridges.keys():
        c = ctx.conns[w]
        if w in bridges:
            _bind(c, bridges[w], ctx.options.demand)
        else:
            c.src, c.dst, c.air_len, c.layers, c.airwire, c.demand_gates = ctx._initial33[w]
        pressure.invalidate_demand(ctx, c)
    ctx._bridges33 = bridges.copy()


def _quote(ctx, conn, path):
    if path is None:
        return None
    over = any(not ctx.layers[r.layer].state.fits(g, conn.weight)
               for r in path.routes for g in r.gates)
    return path.cost, path.length, len(path.vias), over


def try_bridge(ctx, conn, path):
    """Probe the other real pads of both components, in the same effort budget."""
    from weaveengine import _core
    from weaveengine.plan.escape import penalties
    from weaveengine.plan.path import _optional_effort, find

    if (ctx.trail is not None or conn.parent is not None or conn.wire_id not in ctx.unrouted
            or conn.search_deferred or ctx.late()):
        return False
    placed = [(c.src, c.dst) for w in ctx._roots33[conn.net_id] if (c := ctx.conns[w]).routed]
    baseline = _quote(ctx, conn, path)
    targets = _core.pad_targets33(conn.src, conn.dst, ctx._pads33[conn.net_id], placed, baseline)
    if not targets:
        return False
    exits = penalties(ctx, conn) if getattr(ctx, "_escape_gates", None) and ctx.options.regional_recovery else {}
    metrics = ctx.work_metrics
    plans, quotes = [], []
    try:
        with _optional_effort(ctx):
            for a, b, length, layers in targets:
                if ctx.late():
                    return False
                probe = replace(conn, src=a, dst=b, air_len=length, layers=tuple(layers))
                metrics["bridge33_probes"] = metrics.get("bridge33_probes", 0) + 1
                proposal = find(ctx, probe, max_vias=0, through=False, hard_cap=True, penalty=exits)
                if proposal is None or proposal.joints:
                    continue
                plans.append((probe, proposal))
                quotes.append(_quote(ctx, probe, proposal))
    except effort.SearchDeferred:
        metrics["bridge33_deferred"] = metrics.get("bridge33_deferred", 0) + 1
    choice = _core.pad_choice33(baseline, quotes)
    if choice is None or ctx.late():
        return False
    probe, proposal = plans[choice]
    route = proposal.routes[0]
    # Unregister the *old* demand exactly once in commit. After that the
    # accepted path itself forecasts the corridor on the next rip, with no
    # additional full-map searches. Keep root identity and Comp-Star rank.
    corridor = path_from_steps(ctx.layers[route.layer].pmap, route.steps)
    row = (probe.src, probe.dst, probe.air_len, probe.layers, route.layer, corridor.gates, corridor.u_left)
    probe.layers = conn.layers
    if not ctx.commit(probe, proposal):
        return False
    _bind(conn, row, ctx.options.demand)
    pressure.invalidate_demand(ctx, conn)
    conn.layer = probe.layer
    ctx._bridges33 = {**ctx._bridges33, conn.wire_id: row}
    metrics["bridge33_placed"] = metrics.get("bridge33_placed", 0) + 1
    return True
