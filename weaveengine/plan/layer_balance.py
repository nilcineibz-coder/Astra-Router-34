"""Adapter between the Rust layer comparison and the router's live maps."""
import math

import numpy as np

from weaveengine.plan import pressure
from weaveengine.topo import effort, kernel, sites

try:
    from weaveengine._core import balance_clear, balance_mask, balance_quote
except ImportError:
    balance_clear = balance_mask = balance_quote = None


def enabled(ctx):
    return (getattr(ctx.options, "balanceamento_camadas", False)
            and ctx.board.native_easyeda and ctx.vias and ctx.params.max_vias > 0
            and balance_quote is not None)


def _count(ctx, key):
    metrics = ctx.work_metrics
    metrics[key] = metrics.get(key, 0) + 1


def _access(ctx, path):
    """Check the complete batch before mutating the first mesh. The final
    transactional insertion additionally verifies the newly split gates."""
    from weaveengine.plan.path import locate

    if not path.vias:
        return True
    points = np.asarray(path.vias, dtype=float)
    rules = ctx.board.rules
    if any(not ctx.legal.exactly(*p) or any(math.dist(p, q) < rules.via_site_spacing
                                           for q in path.vias[:i]) for i, p in enumerate(path.vias)):
        return False
    xs, ys = (np.ascontiguousarray(v) for v in points.T)
    for layer in ctx.layers:
        pm = layer.pmap
        triangles = locate(pm, points)
        if np.any(triangles < 0) or not np.all(kernel.rooms(
                pm.tri_v, pm.vx, pm.vy, layer.state.corner, pm.pitch, sites.keep_off(rules),
                sites.MIN_ROOM * sites.SITE_RADIUS, triangles, xs, ys)):
            return False
    return True


def _clear(ctx, conn, origin, path):
    from shapely.errors import GEOSException

    board, rules = ctx.board, ctx.board.rules
    bridges = getattr(board, "_balance_bridges", getattr(board, "_bridges", ()))
    islands = getattr(getattr(ctx, "plane_plan", None), "balance_islands", ())
    if not board.pours and not bridges and not islands:
        return True
    terminals = [ctx.pad_centre(p) if isinstance(p, int) else p
                 for p in (conn.src, *path.joints, conn.dst)]
    segments = [(r.layer, [terminals[i], *(ctx.layers[r.layer].pmap.edge_mid_list[g] for g in r.gates),
                           terminals[i + 1]]) for i, r in enumerate(path.routes)]
    try:
        return balance_clear(conn.net_id, origin, segments, path.vias,
                             (rules.drawn(conn.net_id) / 2 + rules.clearance,
                              rules.via_diameter / 2 + rules.apart(rules.via_clearance)),
                             [*board.pours, *islands], bridges,
                             [(v.net, v.centre) for v in ctx.layers[0].pmap.sites.values() if v.active])
    except GEOSException:
        return False  # Never spend a plane on an unverified shortcut.


def try_transfer(ctx, conn, base):
    """One strictly feasible probe, after batch replay and before insertion.
    Sample only the two candidate corridors; no per-board pressure cache."""
    from weaveengine.plan.path import _admit, _charge, _optional_effort, _prices, find
    from weaveengine.plan.escape import penalties
    from shapely.errors import GEOSException

    origin = base.routes[0].layer
    if base.joints or ctx.native_search_expired():
        return False
    prices = _prices(ctx, conn, base, balance=True)
    # Trigger a physical transfer probe for costly component crossings too.
    # The field is already in both A* costs, never re-add it to the overlay.
    probe = list(prices[origin].values())
    pm = ctx.layers[origin].pmap
    if getattr(pm, "_model03", False):
        from weaveengine._core import repulsion_round
        field, ell, weight, exemption = pm._repulsion
        ends = [ctx.pad_centre(conn.src), ctx.pad_centre(conn.dst)]
        _, _, paid = repulsion_round(field, ell, pm.edge_mid[:pm.num_edges],
                                     [(base.routes[0].gates, ends)], weight, exemption)
        probe.append(paid)
    quote = balance_quote(probe, base.length, ctx.layers[origin].pmap.pitch,
                          ctx.params.via_cost, ctx.params.pres_cap,
                          conn.air_len <= ctx.options.limite_local_mm + 1e-9)
    if quote is None:
        return False
    via, scale = quote
    try:
        skip = balance_mask(conn.net_id, origin, (ctx.pad_centre(conn.src), ctx.pad_centre(conn.dst)),
                            ctx.board.pours, ctx.board.rules.via_site_spacing)
    except GEOSException:
        return False
    if not any(l.index != origin and l.index not in skip and ctx.board.can_route(conn.net_id, l.index)
               for l in ctx.layers):
        return False
    overlay = {origin: {g: v * scale for g, v in prices[origin].items()}}
    before = _charge(base, overlay)
    try:
        with _optional_effort(ctx):
            _count(ctx, "layer_balance_probes")
            # At most one new outbound and one return via. find() also
            # enforces the operator's bound and all hard layer policies.
            alt = find(ctx, conn, penalty=overlay, via_cost=via, max_vias=2, hard_cap=True,
                       avoid_layers=skip)
            if alt is None or ctx.native_search_expired() or all(r.layer == origin for r in alt.routes):
                return False
            alt.first = None
            alt.cost -= _charge(alt, overlay)
            if not _admit(ctx, conn, base, alt, before, balance_scale=scale):
                return False
            if getattr(ctx, "_escape_gates", None):
                exits = penalties(ctx, conn)
                if any(g in exits.get(r.layer, ()) for r in alt.routes for g in r.gates):
                    return False
            if not _access(ctx, alt):
                _count(ctx, "layer_balance_access_rejections")
                return False
            if not _clear(ctx, conn, origin, alt):
                _count(ctx, "layer_balance_plane_rejections")
                return False
            if ctx.native_search_expired():
                return False
            if not ctx.commit(conn, alt):
                _count(ctx, "layer_balance_access_rejections")
                return False
            _count(ctx, "layer_balance_placements")
            return True
    except effort.SearchDeferred:
        _count(ctx, "layer_balance_deferred")
        return False
