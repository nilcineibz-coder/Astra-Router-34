"""Routes that may change layer (design section 12.3).

A route is a chain of searches, one per layer it runs on, joined by vias. The
first search starts at the connection's pad; each later one starts from every
point the search before could reach, at its cost so far plus the cost of a via.
A via is priced like anything else, so whether a connection takes one, and
where, falls out of the same cost that decides everything else about it.

Where the search before reached copper its net already has on both layers, a
through-hole pad or a via, the next one starts from that as well, at no cost:
the layer change is there already (11).
"""
import math
from contextlib import contextmanager
from dataclasses import dataclass, field, replace

import numpy as np
import shapely

from weaveengine.plan import residual
from weaveengine.plan import layer_balance, pressure
from weaveengine.topo import effort, kernel, sites
from weaveengine.topo.planar_map import PlanarMap
from weaveengine.topo.search import Route, route, serial_on_layer


GRID = 0.25  # mm: cell of the coarse map of where a via may be


@dataclass
class Path:
    """A route from pad to pad, in pieces. Between consecutive pieces is a
    joint: a point (x, y) where a via is to be made, or the id of a pad or via
    of the connection's net that is there already, which the route runs
    through or changes layer at."""
    routes: list[Route]
    joints: list = field(default_factory=list)
    cost: float = 0.0
    first: dict | None = field(default=None, repr=False)  # per layer, what the search from the connection's pad found (``find``)
    detour_reference: float | None = None  # unpriced path length of a pressure-guided choice

    @classmethod
    def on_one_layer(cls, r: Route) -> "Path":
        """What one search found: its pieces, if it came through pads of its net."""
        pieces = [*r.lead, r]
        for piece in pieces:
            piece.layer = r.layer
        return cls(pieces, [piece.pad for piece in r.lead], r.cost)

    @property
    def vias(self) -> list[tuple[float, float]]:
        """The vias to be made."""
        return [j for j in self.joints if not isinstance(j, int)]

    @property
    def blocking(self) -> set[int]:
        return set().union(*(r.blocking for r in self.routes))

    @property
    def length(self) -> float:
        return sum(r.length for r in self.routes)


@serial_on_layer
def locate(pmap: PlanarMap, pts: np.ndarray) -> np.ndarray:
    if not pmap.num_triangles:
        return np.full(len(pts), -1, dtype=np.int64)
    """Triangle of the map containing each point (-1 = none)."""
    if pmap.core_backend == "rust":
        return pmap.locate(pts)
    out = np.zeros(len(pts), dtype=np.int64)
    grid = pmap.__dict__.get("_locate_grid")
    if grid is None:
        # The triangles sorted into cells, about two cells to a triangle. The
        # board's extent, not the tables': unused slots are parked far away.
        x0, y0, x1, y1 = pmap.free_space.free.bounds
        cell = max(x1 - x0, y1 - y0, 1e-6) / max(16.0, math.sqrt(2.0 * pmap.num_triangles))
        nx, ny = int((x1 - x0) / cell) + 1, int((y1 - y0) / cell) + 1
        grid = pmap.__dict__["_locate_grid"] = [x0, y0, cell, nx, ny, np.zeros(nx * ny + 1, dtype=np.int64), np.zeros(0, dtype=np.int32)]
        pmap.moved = True
    if pmap.moved:
        need = kernel.cells(pmap.tri_v, pmap.vx, pmap.vy, *grid)
        if need > len(grid[6]):
            grid[6] = np.zeros(2 * need, dtype=np.int32)
            kernel.cells(pmap.tri_v, pmap.vx, pmap.vy, *grid)
        pmap.moved = False
    kernel.locate(pmap.tri_v, pmap.vx, pmap.vy, np.ascontiguousarray(pts[:, 0]), np.ascontiguousarray(pts[:, 1]), out, *grid)
    return out


class Legal:
    """Where a via's centre may be: inside every layer's free space, shrunk so
    that the via copper keeps its clearance from fixed copper and the board
    edge, and not so near an area no via may touch (``Board.no_via``) that its
    copper does. The exact regions, and a coarse grid of them for testing many
    points at once. Other vias and the traces are checked separately."""

    def __init__(self, ctx):
        rules = ctx.board.rules
        # (A via that asks more than the rule's clearance of fixed copper keeps that much more off it.)
        margin = rules.via_diameter / 2.0 / math.cos(math.pi / 16.0) - rules.base_width / 2.0 + 0.01 + rules.apart(rules.via_clearance) - rules.clearance
        no_via = (shapely.union_all(ctx.board.no_via).buffer(rules.via_diameter / 2.0 / math.cos(math.pi / 16.0) + 0.01)
                  if ctx.board.no_via else None)
        self.regions = []
        for layer in ctx.layers:
            region = layer.pmap.free_space.free.buffer(-margin)
            if (regional := getattr(layer.pmap, "_regional_obstacles", None)) is not None:
                region = region.difference(regional.buffer(max(0, margin)))
            if no_via is not None:
                region = region.difference(no_via)
            shapely.prepare(region)
            self.regions.append(region)
        # Copper and keepouts on layers left out of the routing (``Board.unrouted``) are in no map, but a via goes through them too.
        n = len(ctx.layers)
        below = [o.shape for o in ctx.board.obstacles if o.layers and min(o.layers) >= n]
        if below:
            below = shapely.union_all(below).buffer(rules.via_diameter / 2.0 / math.cos(math.pi / 16.0) + rules.apart(rules.via_clearance) + 0.01)
            self.regions = [region.difference(below) for region in self.regions]
            for region in self.regions:
                shapely.prepare(region)
        x0, y0, x1, y1 = ctx.board.outline.bounds
        self.x0, self.y0 = x0, y0
        gx, gy = np.meshgrid(x0 + (np.arange(int((x1 - x0) / GRID) + 1) + 0.5) * GRID,
                             y0 + (np.arange(int((y1 - y0) / GRID) + 1) + 0.5) * GRID, indexing="ij")
        self.grid = np.ones(gx.shape, dtype=bool)
        for region in self.regions:
            self.grid &= shapely.contains_xy(region, gx, gy)

    def exactly(self, x: float, y: float) -> bool:
        return all(shapely.contains_xy(region, x, y) for region in self.regions)


def _taken(ctx, struck) -> np.ndarray:
    """The points a new via must keep its distance from: the vias there are,
    and ``struck``. In order of x."""
    pts = np.array([s.centre for s in ctx.layers[0].pmap.sites.values() if s.active]
                   + [p.centre for p in ctx.board.pads if p.is_via]
                   + [via.centre for patch in getattr(ctx, "regional_patches", ()) for via in patch.vias]
                   + list(struck), dtype=float).reshape(-1, 2)
    return pts[np.argsort(pts[:, 0], kind="stable")]


def _via_points(ctx, la: int, seen, goal, bound: float, taken, via_cost: float, onward: float, net: int = -1):
    """Where a route that the search ``seen`` brought this far on layer ``la``
    may change layer: the points it reached where a via is legal and fits,
    each at its cost so far plus a via. Points that cannot lead to a route
    cheaper than ``bound`` are left out. Returns (points, costs, where each
    came from as (layer, triangle)), or None. ``onward``: the part of the
    straight line from a point to the goal that the way on costs at least."""
    rules, legal, pmap = ctx.board.rules, ctx.legal, ctx.layers[la].pmap
    # With a layer made dear, a via's own triangle can be the cheapest place for the next one, a way that cannot be
    # read back (``Reach.placeable``). Left as it was otherwise: the filter changes where vias stand on every board,
    # and is to be judged on its own (ROADMAP.md, 1.0.2).
    priced = ctx.params.layer_cost or any(ctx.board.layer_factor(net, layer.index) != 1 for layer in ctx.layers)
    reach, triangles = seen.via_samples(priced)
    x, y, cost, tris = kernel.via_points(reach, via_cost, bound, goal[0], goal[1], onward, pmap.tri_v, pmap.vx, pmap.vy,
                                         ctx.layers[la].state.corner, pmap.pitch, sites.keep_off(rules), sites.MIN_ROOM * sites.SITE_RADIUS,
                                         legal.grid, legal.x0, legal.y0, GRID, np.ascontiguousarray(taken[:, 0]),
                                         np.ascontiguousarray(taken[:, 1]), rules.via_site_spacing, triangles)
    return (np.stack([x, y], axis=1), cost, np.stack([np.full(len(tris), la), tris], axis=1)) if len(x) else None


def _seeds(ctx, sources: dict, onto, goal, bound: float, onward: float):
    """Where the next search, on layer ``onto``, may start: the via points of
    the other layers (``sources``, per layer) that have room on this one too
    and can still lead to a route cheaper than ``bound``. Returns (triangles
    on ``onto``, costs, points, where each came from)."""
    parts = [found for la, found in sources.items() if la != onto.index and found is not None]
    if not parts:
        return None
    pts, cost, source = (np.concatenate(x) for x in zip(*parts))
    pmap = onto.pmap
    affordable = cost + onward * np.hypot(pts[:, 0] - goal[0], pts[:, 1] - goal[1]) < bound
    tris = locate(pmap, pts)
    at = np.flatnonzero((tris >= 0) & affordable)
    at = at[kernel.rooms(pmap.tri_v, pmap.vx, pmap.vy, onto.state.corner, pmap.pitch, sites.keep_off(ctx.board.rules),
                         sites.MIN_ROOM * sites.SITE_RADIUS, tris[at], np.ascontiguousarray(pts[at, 0]), np.ascontiguousarray(pts[at, 1]))]
    return (tris[at], cost[at], pts[at], source[at]) if len(at) else None


def _prices(ctx, conn, path, *, balance=False):
    gates = {}
    for piece in path.routes:
        gates.setdefault(piece.layer, set()).update(piece.gates)
    if balance:
        return {li: pressure.gate_pressure(ctx, conn, ctx.layers[li], ids, balance=True)
                for li, ids in gates.items()}
    return {li: pressure.gate_pressure(ctx, conn, ctx.layers[li], ids) for li, ids in gates.items()}


def _charge(path, prices):
    return sum(prices[piece.layer].get(gate, 0.0)
               for piece in path.routes if piece.layer in prices for gate in piece.gates)


def _admit(ctx, conn, base, alt, before=None, *, balance_scale=None):
    if before is None:
        before = _charge(base, _prices(ctx, conn, base)) + pressure.via_pressure(ctx, conn, base)
    if balance_scale is not None:
        after = balance_scale * (_charge(alt, _prices(ctx, conn, alt, balance=True))
                                 + pressure.via_pressure(ctx, conn, alt))
    else:
        after = _charge(alt, _prices(ctx, conn, alt)) + pressure.via_pressure(ctx, conn, alt)
    if getattr(ctx.options, "geometry_guidance", False):
        from weaveengine._core import geometry_advice
        sites = [s.centre for s in ctx.layers[0].pmap.sites.values() if s.active]
        def advice(path):
            return geometry_advice([[ctx.layers[r.layer].pmap.edge_mid_list[g] for g in r.gates]
                                    for r in path.routes], path.vias, sites)
        before += advice(base)
        after += advice(alt)
    reference = base.detour_reference if base.detour_reference is not None else base.length
    if extra := getattr(ctx.options, "desvio_extra_mm", 0.0):
        from weaveengine._core import accept_extra_detour
        if not accept_extra_detour(base.cost, alt.cost, min(reference, base.length), alt.length, before, after, extra):
            return False
    elif not pressure.accept_detour(base.cost, alt.cost, min(reference, base.length), alt.length, before, after):
        return False
    alt.detour_reference = reference
    return True


def choose_by_pressure(ctx, conn, direct, through):
    """Compare complete costs, respecting only an explicit extra length."""
    base, alt = (through, direct) if through.cost < direct.cost else (direct, through)
    return alt if _admit(ctx, conn, base, alt) else base


@contextmanager
def _optional_effort(ctx):
    """Charge actual work, reserving at least two thirds of the caller's
    remaining expansions for the original placement and any mandatory retry."""
    bounded = effort.active()
    budget = ctx.options.search_expansions
    if bounded:
        budget = min(budget, effort.remaining() // 3)
    if budget < 1:
        raise effort.SearchDeferred()
    spent = budget
    try:
        with effort.search_effort(budget):
            try:
                yield
            finally:
                try:
                    spent -= effort.remaining()
                except effort.SearchDeferred:
                    pass
    finally:
        if bounded:
            effort.consume(spent)


def pressure_alternative(ctx, conn, path, *, one_layer=False, metrics=None, **how):
    """Probe once with a gate surcharge. Return an affordable, lower-pressure
    path, with its ordinary cost (including vias). The original stays usable."""
    if ctx.native_search_expired():
        return None
    prices = _prices(ctx, conn, path)
    before = _charge(path, prices) + pressure.via_pressure(ctx, conn, path)
    if before <= 0:
        return None
    try:
        with _optional_effort(ctx):
            if metrics is not None:
                metrics["pressure_probes"] = metrics.get("pressure_probes", 0) + 1
            if one_layer:
                li = path.routes[0].layer
                layer = ctx.layers[li]
                how.pop("only_layer", None)
                how.pop("max_vias", None)
                r = route(layer.pmap, layer.state, conn.src, conn.dst, ctx.params,
                          penalty=prices[li], weight=conn.weight, net=conn.net_id, forecast=residual.data(ctx, conn, layer),
                          length_factor=ctx.board.layer_factor(conn.net_id, li), **how)
                if r is not None:
                    r.layer = li
                alt = Path.on_one_layer(r) if r is not None else None
            else:
                overlay = {li: dict(layer_prices) for li, layer_prices in prices.items()}
                for li, layer_prices in (how.pop("penalty", None) or {}).items():
                    dest = overlay.setdefault(li, {})
                    for g, price in layer_prices.items():
                        dest[g] = dest.get(g, 0.0) + price
                how.pop("first", None)
                if getattr(ctx.board, "_bridges", None) and path.vias:
                    hits = pressure.bridge_prices(ctx, conn.net_id, None, path.vias)
                    if hits:
                        how["struck"] = [*how.get("struck", ()), *(path.vias[i] for i in hits)]
                alt = find(ctx, conn, penalty=overlay, **how)
    except effort.SearchDeferred:
        return None
    if alt is None or ctx.native_search_expired():
        return None
    # A* charged just the seed corridor's overlay. Assess the returned route
    # on all its own gates, including congestion outside that corridor.
    alt.cost -= _charge(alt, prices)
    if not _admit(ctx, conn, path, alt, before):
        return None
    if one_layer:
        alt.routes[0].cost = alt.cost
    alt.first = None  # reaches computed under a surcharge cannot seed an ordinary retry
    return alt


def _planar_probe(ctx, conn, path, how):
    if path.joints or how.keys() - {"hard_cap", "mode", "congestion", "only_layer", "max_vias"}:
        return False  # find honours the caller's full multilayer options
    li = path.routes[0].layer
    if how.get("only_layer") is not None:
        return li == how["only_layer"]
    if not getattr(conn, "fails", 0) or not ctx.vias or ctx.params.max_vias <= 0 or how.get("max_vias") == 0:
        return True
    return not any(layer.index != li and ctx.board.can_route(conn.net_id, layer.index) for layer in ctx.layers)


def _retry_regional_vias(ctx, conn, path):
    """One retry before striking a rejected via's entire neighbourhood.

    A multilayer search tested room on its two incident layers. Insertion
    splits a triangle on every layer, even those with no trace at the via.
    Keep both incident triangles, so the original gate sequences still apply.
    """
    from weaveengine import _core

    check = getattr(ctx, "_regional_arrival_check", None) or (lambda: None)
    check()
    rules = ctx.board.rules
    least = sites.MIN_ROOM * sites.SITE_RADIUS
    fresh, original = [], {}
    for n, point in enumerate(path.joints):
        if isinstance(point, int):
            continue
        xy = np.asarray([point], dtype=float)
        tris = [int(locate(layer.pmap, xy)[0]) for layer in ctx.layers]
        if min(tris) < 0:
            return False
        original[n] = tris
        room = min(sites.room(layer.pmap, tri, point) for layer, tri in zip(ctx.layers, tris))
        fresh.append((n, point, room))

    def validate(n, samples):
        check()
        pts = np.asarray(samples, dtype=float)
        incident = path.routes[n].layer, path.routes[n + 1].layer
        at = np.arange(len(pts))
        for layer in ctx.layers:
            pm = layer.pmap
            tris = locate(pm, pts)
            if layer.index in incident:
                at = at[tris[at] == original[n][layer.index]]
            else:
                at = at[tris[at] >= 0]
            at = at[kernel.rooms(pm.tri_v, pm.vx, pm.vy, layer.state.corner, pm.pitch, sites.keep_off(rules),
                                 least, tris[at], np.ascontiguousarray(pts[at, 0]), np.ascontiguousarray(pts[at, 1]))]
            if not len(at):
                return None
        return next((int(k) for k in at if ctx.legal.exactly(*samples[k])), None)

    edits = _core.regional_retry_vias(fresh, _taken(ctx, ()), least, rules.via_site_spacing, validate)
    if not edits:
        return False
    joints = path.joints.copy()
    for n, point in edits:
        joints[n] = point
    check()
    return ctx.commit(conn, replace(path, joints=joints))


def place(ctx, conn, path: "Path | None", **how) -> bool:
    """Commits ``path``. If it does not fit as planned, plans again (``how``:
    as the first plan was made), twice at most: without the point where a via
    did not fit, or, if it has no via, without going through pads of its net."""
    if (not how and getattr(ctx, "_roots33", None) and conn.net_id in ctx._roots33
            and ctx.options.reconexao_dinamica33):
        from weaveengine.plan.dynamic33 import try_bridge
        if try_bridge(ctx, conn, path):
            return True
    struck: list = []
    field_on = path is not None and pressure.enabled(ctx)
    original = path
    protected = getattr(ctx, "_escape_gates", None) and getattr(ctx.options, "regional_recovery", False)
    if protected:
        from weaveengine.plan.escape import prefer
        path = prefer(ctx, conn, path, **how)
        if field_on and path is not original and path.joints == original.joints and len(path.routes) == len(original.routes):
            if all(p.layer == q.layer and p.gates == q.gates for p, q in zip(path.routes, original.routes)):
                path = original  # the escape surcharge found the same corridor
    # Only normal commit and negotiation. Leave constrained repair,
    # refinement and checkpoint probes within their original budgets.
    if path is not None and not how and layer_balance.enabled(ctx) and layer_balance.try_transfer(ctx, conn, path):
        return True
    if field_on and path is original:
        alternative = pressure_alternative(ctx, conn, path, one_layer=_planar_probe(ctx, conn, path, how),
                                           metrics=ctx.work_metrics, **how)
        if alternative is not None and protected:
            from weaveengine.plan.escape import penalties
            # Preserve the last outlet of an isolated pad if the current path
            # already avoids it, even when the detour otherwise reduces pressure.
            if any((p.layer, g) in ctx._escape_gates for p in alternative.routes for g in p.gates):
                exits = penalties(ctx, conn)
                original_gates = {(p.layer, g) for p in path.routes for g in p.gates}
                if any(g in exits.get(p.layer, {}) and (p.layer, g) not in original_gates
                       for p in alternative.routes for g in p.gates):
                    alternative = None
        if alternative is not None:
            try:
                with _optional_effort(ctx):
                    if ctx.commit(conn, alternative):
                        _count_detour(ctx, alternative)
                        return True
            except effort.SearchDeferred:
                pass  # the speculative commit rolled back; the original can still fit
    for attempt in range(3):
        if path is None:
            return False
        if ctx.commit(conn, path) or (
                (getattr(ctx, "_regional_arrival_check", None) is not None
                 or (not how and attempt == 0 and getattr(ctx.options, "reconexao_dinamica33", False)
                     and not ctx.late()))
                and ctx.board.native_easyeda and path.vias and _retry_regional_vias(ctx, conn, path)):
            if field_on and path.detour_reference is not None:
                _count_detour(ctx, path)
            return True
        if attempt == 2:
            break
        if attempt == 0 and path is not original and original is not None and ctx.board.native_easyeda:
            # A preferred escape is speculative. Keep the original as a fallback.
            path = original
            continue
        struck += path.vias
        if not path.vias:
            if not path.joints and getattr(getattr(ctx, "board", None), "native_easyeda", False):
                how["_failed_direct"] = (*how.get("_failed_direct", ()),
                                         (path.routes[0].layer, tuple(path.routes[0].gates)))
            how["through"] = False
        # Nothing has changed (a refused plan leaves no trace), so the searches from the pad stand.
        path = find(ctx, conn, struck=struck, first=path.first, **how)
    return False


def _count_detour(ctx, path):
    metrics = ctx.work_metrics
    metrics["pressure_placements"] = metrics.get("pressure_placements", 0) + 1
    if path.length > path.detour_reference + 1e-9:
        metrics["pressure_longer_placements"] = metrics.get("pressure_longer_placements", 0) + 1


def find(ctx, conn, max_vias: int | None = None, struck=(), penalty: dict | None = None, first: dict | None = None,
         via_cost: float | None = None, bound: float = math.inf, through: bool = True, *, only_layer=None,
         _failed_direct=(), _retry_arrivals=False, **how) -> Path | None:
    """Cheapest route for the connection, with at most ``max_vias`` new vias
    (default: as many as the parameters allow). It may run through pads and
    vias of its net and change layer at them (unless ``through`` is False:
    then it touches nothing but its own two pads). ``how`` goes to every
    search (``mode``, ``hard_cap``, ``congestion``); ``penalty`` is per layer.
    ``struck``: points where a via has been found not to fit. ``first``: per
    layer, the outcome of the search from the connection's own pad, where the
    caller has made it already. ``via_cost``: what a via costs, if not what
    the parameters say. ``bound``: only a route cheaper than this is of
    interest (the searches stop short of anything else)."""
    from weaveengine.topo import effort
    if ctx.search_observer is not None:
        ctx.search_observer.check()
        if not effort.active():
            conn.search_deferred = False
            try:
                with effort.search_effort(ctx.options.search_expansions * 4 ** min(conn.fails, 3)):
                    return find(ctx, conn, max_vias, struck, penalty, first, via_cost, bound, through,
                                only_layer=only_layer, _failed_direct=_failed_direct,
                                _retry_arrivals=_retry_arrivals, **how)
            except effort.SearchDeferred:
                conn.search_deferred = True
                ctx.work_metrics["deferred_searches"] += 1
                return None
    params = ctx.params
    via_cost = params.via_cost if via_cost is None else via_cost
    if max_vias is None:
        max_vias = params.max_vias if ctx.vias else 0
    else:
        max_vias = min(max_vias, params.max_vias)
    changes = params.max_vias if len(ctx.layers) > 1 else 0  # of layer: at a new via, or at copper the net has on both
    goal = ctx.pad_centre(conn.dst)
    penalty = penalty or {}
    avoid = how.pop("avoid_layers", ())
    search = dict(weight=conn.weight, net=conn.net_id, reach=True, target=goal, through=through, **how)
    # What the way on from a via costs at least, of the straight line: all of it if the net has
    # no copper but this connection's; else next to nothing, since it may lead along that copper.
    allowed = [layer for layer in ctx.layers if layer.index not in avoid and ctx.board.can_route(conn.net_id, layer.index)]
    if only_layer is not None:
        allowed = [layer for layer in allowed if layer.index == only_layer]
        changes = 0
    if not allowed:
        return None
    onward = (1.0 if conn.net_id in ctx.pairs else kernel.RIDE) * min(1.0, min(
        layer.pmap.length_cost * ctx.board.layer_factor(conn.net_id, layer.index) for layer in allowed))
    best = None  # (cost, hop, layer, route)
    regional_check = getattr(ctx, "_regional_arrival_check", None)
    keep_arrivals = regional_check is not None or ctx.board.native_easyeda
    arrivals = [] if keep_arrivals else None
    from_pad: dict = {}
    reached = {}  # per layer: what the search saw, the via points it started from, the layer each pad it started from was reached on
    for layer in allowed:
        if conn.src not in layer.pmap.pad_edges:
            continue
        if first and layer.index in first and through:
            r, seen = first[layer.index]
        else:
            r, seen = route(layer.pmap, layer.state, conn.src, conn.dst, params, penalty=penalty.get(layer.index), bound=bound,
                            length_factor=ctx.board.layer_factor(conn.net_id, layer.index), onward=onward, forecast=residual.data(ctx, conn, layer), **search)
        from_pad[layer.index] = (r, seen)
        reached[layer.index] = (seen if changes else None, None, {})
        if r is not None and (not _failed_direct or (layer.index, tuple(r.gates)) not in _failed_direct):
            arrival = (r.cost, 0, layer.index, r)
            if arrivals is not None:
                arrivals.append(arrival)
            if best is None or r.cost < best[0]:
                best = arrival
    hops = [reached]
    taken = _taken(ctx, struck) if max_vias else None
    had: dict[tuple[int, int], float] = {}  # (layer, pad of the net) -> the least cost at which a search has been at it there
    for hop in range(1, changes + 1):
        limit = best[0] if best and not _retry_arrivals else bound
        sources = {la: _via_points(ctx, la, seen, goal, limit, taken, via_cost, onward, conn.net_id)
                   for la, (seen, _, _) in reached.items() if seen is not None} if hop <= max_vias else {}
        pads: dict[int, tuple[float, int]] = {}  # copper of the net that was reached: pad -> (cost, on which layer)
        for la, (seen, _, _) in reached.items():
            for pad, (cost, _) in (seen.pads.items() if seen is not None else ()):
                had[la, pad] = min(cost, had.get((la, pad), math.inf))
                if cost < limit and cost < pads.get(pad, (math.inf, 0))[0]:
                    pads[pad] = (cost, la)
        reached = {}
        for layer in allowed:
            seeds = _seeds(ctx, sources, layer, goal, limit, onward)
            # A pad the net has on this layer too is where the route may go on here, unless a search has been at it here for less.
            starts = {pad: (cost, la) for pad, (cost, la) in pads.items()
                      if la != layer.index and pad in layer.pmap.pad_edges and cost < had.get((layer.index, pad), math.inf)}
            had.update({(layer.index, pad): cost for pad, (cost, _) in starts.items()})
            if seeds is None and not starts:
                continue
            tris, cost, pts, source = seeds if seeds is not None else (None, None, None, None)
            r, seen = route(layer.pmap, layer.state, None, conn.dst, params, starts={pad: c for pad, (c, _) in starts.items()},
                            seeds=None if seeds is None else (tris, cost, pts[:, 0], pts[:, 1]),
                            bound=limit, penalty=penalty.get(layer.index),
                            length_factor=ctx.board.layer_factor(conn.net_id, layer.index), onward=onward,
                            repulsion_origin=ctx.pad_centre(conn.src), forecast=residual.data(ctx, conn, layer), **search)
            reached[layer.index] = (seen if hop < changes else None, (pts, source), {pad: la for pad, (_, la) in starts.items()})
            if r is not None:
                arrival = (r.cost, hop, layer.index, r)
                if arrivals is not None:
                    arrivals.append(arrival)
                if best is None or r.cost < best[0]:
                    best = arrival
        if not reached:
            break
        hops.append(reached)
    if best is None:
        if how.get("mode") == "relaxed" and hasattr(ctx, "_regional_hints"):
            from weaveengine.plan.regional import observe_path
            observe_path(ctx, conn, None, from_pad)
        return None
    first_search = from_pad if through else None
    path = _reconstruct(ctx, hops, best, first_search)
    if path is None and arrivals is not None and len(arrivals) > 1:
        try:
            from weaveengine._core import regional_arrival_order
        except ImportError:
            return None
        failed = next(i for i, arrival in enumerate(arrivals) if arrival is best)
        for idx in regional_arrival_order([row[0] for row in arrivals], failed):
            if regional_check is not None:
                regional_check()
            elif ctx.search_observer is not None:
                ctx.search_observer.check()
            if ctx.native_search_expired():
                break
            path = _reconstruct(ctx, hops, arrivals[idx], first_search)
            if path is not None:
                break
    # A cheaper arrival with a repeated gate is not a valid incumbent.
    # Reuse the same effort budget and prices, without that provisional bound.
    if (path is None and changes and ctx.board.native_easyeda and not _retry_arrivals
            and not ctx.native_search_expired()):
        return find(ctx, conn, max_vias, struck, penalty, from_pad, via_cost, bound, through,
                    only_layer=only_layer, avoid_layers=avoid, _failed_direct=_failed_direct,
                    _retry_arrivals=True, **how)
    if path is not None and how.get("mode") == "relaxed" and hasattr(ctx, "_regional_hints"):
        from weaveengine.plan.regional import observe_path
        observe_path(ctx, conn, path, from_pad)
    return path


def _reconstruct(ctx, hops, arrival, first_search):
    cost, hop, li, r = arrival
    chain, joints = [], []  # from the goal back to the connection's pad
    for level in range(hop, -1, -1):
        r.layer = li
        chain.append(Path.on_one_layer(r))
        if level == 0:
            break
        if r.seed >= 0:  # it starts at a new via
            pts, source = hops[level][li][1]
            joints.append((float(pts[r.seed, 0]), float(pts[r.seed, 1])))
            li, tri = int(source[r.seed, 0]), int(source[r.seed, 1])
            r = hops[level - 1][li][0].route_to(tri)
        else:            # it starts at copper of its net that the search before came to on another layer
            pad = ctx.layers[li].pmap.edge_owner_list[chain[-1].routes[0].steps[0][0]]
            joints.append(pad)
            li = hops[level][li][2][pad]
            r = hops[level - 1][li][0].route_to_pad(pad)
        if r is None:
            return None  # that way crosses a gate twice: it cannot be inserted
    routes, between = [], []
    for part, joint in zip(chain[::-1], [*joints[::-1], None]):
        routes += part.routes
        between += part.joints + ([joint] if joint is not None else [])
    return Path(routes, between, cost, first_search)

