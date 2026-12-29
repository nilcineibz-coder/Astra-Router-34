"""The slot-aware topological search (design section 8): one A*, in ``kernel.py``.

This module prepares its arguments and reads its answer. A search runs on one
layer. It may start from a pad or from seeds, points a via could come through
from another layer, and it reports what it reached besides the goal, so that a
route across layers is a chain of these searches (``plan/path.py``).
"""
import math
from time import perf_counter_ns
from contextvars import ContextVar
from dataclasses import dataclass, field
from functools import wraps

import numpy as np
from scipy import ndimage

from weaveengine.plan import repulsion
from weaveengine.topo import kernel
from weaveengine.topo.costs import CostParams
from weaveengine.topo.planar_map import PlanarMap
from weaveengine.topo.sites import FAR
from weaveengine.topo.state import Step, TopoState

# Reference switch for equivalence and isolated before/after measurements.
reuse_reach_workspace = ContextVar("reuse_reach_workspace", default=True)
growing_area = ContextVar("growing_area", default=False)
search_probe = ContextVar("search_probe", default=None)
layer_locks = ContextVar("search_layer_locks", default=None)


def serial_on_layer(fn):
    """Different maps can search concurrently; a map owns one workspace."""
    @wraps(fn)
    def guarded(pmap, *args, **kwargs):
        locks = layer_locks.get()
        if locks is None:
            return fn(pmap, *args, **kwargs)
        with locks[id(pmap)]:
            return fn(pmap, *args, **kwargs)
    return guarded

_DEFAULT = CostParams()
_NO_SEEDS = (np.zeros(0, dtype=np.int64), np.zeros(0), np.zeros(0), np.zeros(0))


@dataclass
class Route:
    steps: list[Step]
    cost: float
    length: float                                    # midpoint-to-midpoint estimate
    blocking: set[int] = field(default_factory=set)  # relaxed mode: wires it would cross
    layer: int = 0                                   # set by the planner
    seed: int = -1                                   # the seed it starts from; -1 = it starts on a pad
    lead: list = field(default_factory=list)         # the pieces before this one: it came through pads of its net (11)
    pad: int = -1                                    # the pad its last step ends on (-1: it ends in a triangle)

    @property
    def gates(self) -> tuple[int, ...]:
        return tuple(s[0] for s in self.steps)


class ReachWorkspace:
    """Reusable dense search buffers. Published reaches keep their own records."""

    def __init__(self, capacity):
        from weaveengine import parallel
        required = 20 * capacity
        try:
            self.best = np.full(capacity, np.inf)
            self.node = np.empty(capacity, dtype=np.int64)
            self.touched = np.empty(capacity, dtype=np.int32)
        except MemoryError as error:
            raise parallel.allocation_failed("reach_workspace", required, "Falha ao alocar o alcance da busca") from error

    @property
    def nbytes(self):
        return self.best.nbytes + self.node.nbytes + self.touched.nbytes


class Reach:
    """What a search reached on the way to its goal: per triangle, the cost of
    getting to its middle cell (the part no wire has cut off, where a via site
    would go; inf = not reached), and how to get there."""

    def __init__(self, pmap, state, relaxed, best, node, touched, parent, parent_tr, pads, storage_stride=16,
                 triangles=None, triangle_count=None):
        self._best, self._node = best, node
        self._triangles, self._triangle_count = triangles, triangle_count
        self.pads = pads  # pad of the wire's net that was reached -> (cost, node)
        self._pmap, self._state, self._relaxed = pmap, state, relaxed
        self._touched, self._parent, self._parent_tr = touched, parent, parent_tr
        self._storage_stride = storage_stride
        self._at = None

    def _densify(self):
        if self._triangles is None:
            return
        best = np.full(self._triangle_count, np.inf)
        node = np.full(self._triangle_count, -1, dtype=np.int64)
        best[self._triangles], node[self._triangles] = self._best, self._node
        self._best, self._node, self._triangles = best, node, None

    @property
    def best(self):
        self._densify()
        return self._best

    @property
    def placeable(self) -> np.ndarray:
        """``best``, less the triangles whose cheapest way in is a seed itself
        (a via from another layer): no route can be read back to those, and a
        second via in the triangle of the first would be refused anyway."""
        best = self.best
        return np.where(self._node >= 0, best, np.inf)

    def route_to(self, t: int) -> Route | None:
        """The way to the middle of triangle ``t`` (its last step crosses into
        ``t``), or None if there is none that could be inserted."""
        index = t
        if self._triangles is not None:
            index = int(np.searchsorted(self._triangles, t))
            if index == len(self._triangles) or self._triangles[index] != t:
                return None
        return self._back(int(self._node[index]), float(self._best[index]))

    def via_samples(self, placeable):
        """Visited triangle IDs and costs, in the old dense iteration order."""
        triangles = self._triangles
        if triangles is None:
            return (self.placeable if placeable else self._best), None
        if placeable:
            allowed = self._node >= 0
            return self._best[allowed], triangles[allowed]
        return self._best, triangles

    def route_to_pad(self, pad: int) -> Route | None:
        """The way to a pad of the wire's net that the search reached."""
        return self._back(self.pads[pad][1], self.pads[pad][0])

    def _back(self, node: int, cost: float) -> Route | None:
        if node < 0 or not len(self._touched):
            return None
        if self._at is None:  # where each node the search touched stands in its record
            self._at = np.full(int(self._touched.max()) + 1, -1, dtype=np.int64)
            self._at[self._touched] = np.arange(len(self._touched))
        at, parent, parent_tr = self._at, self._parent, self._parent_tr
        def parent_of(n):
            if not 0 <= n < len(at) or at[n] < 0:
                raise KeyError(n)
            return int(parent[at[n]]), int(parent_tr[at[n]])
        return _read(self._pmap, self._state, node, parent_of, cost, self._relaxed,
                     max_steps=len(self._touched), storage_stride=self._storage_stride)


FAR_CELLS = 64  # along the board's longer side: the coarse map of how far a net's copper is


def _far(pmap: PlanarMap, edges: list[int]):
    """A coarse map of the board: how far each cell is, at the least, from the
    middle of the nearest of ``edges`` (``kernel.estimate``). Returns (map,
    x0, y0, cell)."""
    extent = pmap.__dict__.get("_extent")
    if extent is None:
        on_board = pmap.vx < 0.5 * FAR  # not the parked slots of via sites
        x0, x1, y0, y1 = pmap.vx[on_board].min(), pmap.vx[on_board].max(), pmap.vy[on_board].min(), pmap.vy[on_board].max()
        cell = max(x1 - x0, y1 - y0, 1e-6) / FAR_CELLS
        extent = pmap.__dict__["_extent"] = (float(x0), float(y0), float(cell), int((x1 - x0) / cell) + 1, int((y1 - y0) / cell) + 1)
    x0, y0, cell, nx, ny = extent
    clear = np.ones((nx, ny), dtype=bool)
    mids = pmap.edge_mid[edges]
    clear[np.clip(((mids[:, 0] - x0) / cell).astype(np.int64), 0, nx - 1), np.clip(((mids[:, 1] - y0) / cell).astype(np.int64), 0, ny - 1)] = False
    # Between two points in cells whose middles are d apart there is at least d less a cell's diagonal.
    return np.maximum(ndimage.distance_transform_edt(clear) * cell - math.sqrt(2.0) * cell, 0.0), x0, y0, cell


_NOWHERE = (np.full((1, 1), np.inf), 0.0, 0.0, 1.0)
_NO_RIDE = (np.zeros(0, dtype=np.int64), np.zeros(0, dtype=np.int64))


def _own(pmap: PlanarMap, state: TopoState, net: int, through: bool):
    """What a search for a wire of ``net`` reads about its net: the places
    beside the net's wires (gates, and the places on each), the net's pads on this layer (if the wire may go
    ``through`` them) and how far its wires are from everywhere. Kept while
    neither the wires nor the map change: a connection is searched several
    times over before anything moves."""
    key = (net, through, state.epoch, pmap.changes)
    kept = pmap.__dict__.get("_own")
    if kept is None or kept[0] != key:
        riding = state.beside(net)
        by_net = pmap.__dict__.get("_net_pads")
        if by_net is None or by_net[0] != pmap.changes:  # the pads of every net: they change only with the map (vias)
            by_net = pmap.__dict__["_net_pads"] = (pmap.changes, {})
            for p in sorted(pmap.pad_edges):
                by_net[1].setdefault(pmap.pad_net.get(p, -1), []).append(p)
        pads = by_net[1].get(net, []) if through else []
        at = np.fromiter(riding, dtype=np.int64, count=len(riding))
        sizes = np.fromiter((len(row) for row in riding.values()), dtype=np.int64, count=len(riding))
        positions = np.fromiter((p for row in riding.values() for p in row), dtype=np.int64, count=int(sizes.sum()))
        kept = pmap.__dict__["_own"] = (key, (np.repeat(at, sizes), positions), pads,
                                        _far(pmap, at) if riding else _NOWHERE)
    return kept[1:]


def _windows(pmap, start_edges, start_cost, xs, ys, costs, target, radius, price, proof):
    """Yield windows with a lower bound for reaching the goal via an exit.

    The box contains all entries and the goal. A path leaving the box must
    pay at least the perpendicular distance to one side and back to the
    goal. A start's cost and the cheapest possible price per mm apply even
    when the path follows its own net or switches layers.
    """
    tx, ty = target
    points = [(float(x), float(y), c) for (x, y), c in zip(pmap.edge_mid[start_edges], start_cost)]
    points.extend(zip(xs, ys, costs))
    x0 = min(tx, min(x for x, _, _ in points))
    x1 = max(tx, max(x for x, _, _ in points))
    y0 = min(ty, min(y for _, y, _ in points))
    y1 = max(ty, max(y for _, y, _ in points))
    margin = max(5.0, 0.5 * math.hypot(x1 - x0, y1 - y0))
    bx0, by0, bx1, by1 = pmap.free_space.free.bounds
    proof = min(price, proof)
    # All source/goal coordinates lie on the board; only gate midpoints are
    # tested by the kernel. Parked, disconnected via slots are outside it.
    while True:
        left, bottom, right, top = x0 - margin, y0 - margin, x1 + margin, y1 + margin
        if left <= bx0 and bottom <= by0 and right >= bx1 and top >= by1:
            break
        lower = min(
            min((x - left + max(0.0, tx - left - radius)) * proof + c,
                (right - x + max(0.0, right - tx - radius)) * proof + c,
                (y - bottom + max(0.0, ty - bottom - radius)) * proof + c,
                (top - y + max(0.0, top - ty - radius)) * proof + c)
            for x, y, c in points
        )
        yield (left, bottom, right, top), lower
        margin *= 2.0
    yield None, math.inf


@serial_on_layer
def route(pmap: PlanarMap, state: TopoState, src_pad: int | None, dst_pad: int, params: CostParams | None = None,
          mode: str = "normal", corridor: set[int] | None = None, penalty: dict[int, float] | None = None,
          congestion: bool = True, hard_cap: bool = False, weight: float = 1.0, seeds=None, reach: bool = False,
          target: tuple[float, float] | None = None, bound: float = math.inf, net: int = -1,
          through: bool = False, starts: dict[int, float] | None = None, length_factor: float = 1.0,
          onward: float | None = None, repulsion_origin=None, forecast=None):
    """Cheapest planar path to ``dst_pad`` on this layer, or None.

    It starts from ``src_pad``, from the pads ``starts`` (pad -> cost so far)
    and from ``seeds`` = (triangles, costs, x, y): points in the middle cells
    of those triangles, each at its cost so far.

    mode: "normal"   - only crossing-free slots are explored;
          "relaxed"  - crossings allowed at ``cross_penalty`` each, reported in
                       ``Route.blocking`` (the result cannot be inserted);
          "corridor" - like normal, restricted to the edge set ``corridor``.
    ``penalty`` adds a per-gate cost (candidate diversification). ``hard_cap``
    forbids exceeding capacity instead of pricing it. ``weight`` is the load
    the wire puts on a gate (1 for a base-width trace). ``net``: the wire's
    net; beside a wire of the same net it is the same trace and costs no room
    and next to no length (11). ``through``: it may also run into a pad of its
    net that is on its way and go on from there; the route then has a
    ``lead``, the pieces before the last.

    With ``reach``, returns (route or None, Reach). ``target``: where the
    goal is, for a search on a layer the pad itself is not on (it then cannot
    end there, only say what it reached). ``bound``: nothing dearer than this
    is of interest.

    ``length_factor`` is this net's soft preference for this layer. It scales
    new length and the heuristic without changing the shared map, accumulated
    seed/start costs, congestion history, crossing penalties or via prices.
    """
    if mode not in ("normal", "relaxed", "corridor"):
        raise ValueError(f"unknown search mode {mode!r}")
    if mode == "corridor" and corridor is None:
        raise ValueError("corridor mode needs a corridor")
    params = params or _DEFAULT
    if type(length_factor) not in (int, float) or not math.isfinite(length_factor) or not 0 < length_factor <= 1:
        raise ValueError("length_factor must be finite and greater than zero, at most 1")
    entry_factor = pmap.length_cost * length_factor
    relaxed = mode == "relaxed"
    start = {} if src_pad is None else {src_pad: 0.0}
    start.update(starts or {})
    from_edges = [e for pad in start for e in pmap.pad_edges.get(pad, ())]
    from_costs = [start[pad] for pad in start for _ in pmap.pad_edges.get(pad, ())]
    tris, costs, xs, ys = seeds if seeds is not None else _NO_SEEDS
    here = dst_pad in pmap.pad_edges
    if not (here or (reach and target is not None)) or src_pad == dst_pad or not (len(from_edges) or len(tris)):
        return (None, None) if reach else None
    pen = no_pen = np.zeros(1)
    if toll := getattr(pmap, "_harmonic_toll", None):
        from collections import Counter
        merged = Counter(toll)
        if penalty:
            merged.update(penalty)
        penalty = merged
    field = getattr(pmap, "_repulsion", None)
    if field is not None and field[2] and not repulsion.suspended.get():
        pen = repulsion.search_cost(pmap, penalty, src_pad, dst_pad, target, repulsion_origin)
    elif penalty:
        pen = np.zeros(pmap.num_edges)
        for e, v in penalty.items():
            pen[e] = v
    if forecast is not None:
        from weaveengine.plan.residual import arrays
        book, owner, li = forecast
        if pen is no_pen:
            pen = np.zeros(pmap.num_edges)
        book.add(li, owner, weight, arrays(pmap, state), pen)
    if getattr(state, "_feedback34", None) or getattr(state, "_tolls39", None):
        from weaveengine.plan.feedback34 import add_cost
        pen = add_cost(pmap, state, net, pen, no_pen)
    cor = np.zeros(1, dtype=np.uint8)
    if mode == "corridor":
        cor = np.zeros(pmap.num_edges, dtype=np.uint8)
        cor[list(corridor)] = 1
    reserved = getattr(pmap, "_regional_obstacles", None) is not None
    if reserved:
        from weaveengine.plan.regional import gates_available
        available = gates_available(pmap)
        cor = available & cor if mode == "corridor" else available
    tx, ty = pmap.pad_centre[dst_pad] if here else target
    radius = pmap.pad_radius[dst_pad] if here else 0.0
    reusable = reuse_reach_workspace.get()
    best_touched = None
    if not reusable:
        best = np.full(pmap.num_triangles, np.inf)
        best_node = np.full(pmap.num_triangles, -1, dtype=np.int64)
    search = kernel.astar if kernel.AVAILABLE else kernel.astar_plain
    pmap.catch_up()
    found, seen = None, None
    tb, loaded = None, False
    (ride_at, ride_places), pads, far = _own(pmap, state, net, through) if net >= 0 else (_NO_RIDE, [], _NOWHERE)
    pads = [p for p in pads if p != dst_pad and p not in start]
    own_edges = [pmap.pad_edges[p] for p in pads]
    own_ptr = np.cumsum([0, *map(len, own_edges)]).astype(np.int64)
    own_edge = np.array([e for edges in own_edges for e in edges], dtype=np.int64)
    own_cost, own_node = np.full(len(pads), np.inf), np.full(len(pads), -1, dtype=np.int64)
    windows = iter(((None, math.inf),))
    if growing_area.get() and mode != "corridor" and (not reach or onward is not None) and here:
        price = entry_factor * (kernel.RIDE if len(ride_at) or pads else 1.0)
        windows = _windows(pmap, from_edges, from_costs, xs, ys, costs, (tx, ty), radius,
                           price, price if onward is None else onward)
    window, exit_cost = next(windows)
    storage_stride = max(pmap.__dict__.get("_kernel_stride", 1), kernel.slot_stride(state.count[:pmap.num_edges]))
    pool = getattr(pmap, "_search_buffers", None)
    buffers = None
    dirty = False
    peak_touched = 0
    if pool is not None:
        started = perf_counter_ns()
        buffers = pool.acquire(pmap._buffer_layer)
    try:
        while True:
            loaded = False
            tb = pmap.__dict__.get("_kernel_tables")
            if tb is None:
                tb = pmap.__dict__["_kernel_tables"] = kernel.Tables(pmap, storage_stride)
            else:
                tb.ensure_slots(storage_stride)
            storage_stride = pmap.__dict__["_kernel_stride"] = tb.storage_stride
            if pool is None:
                buffers = tb
                heap_f, heap_g, heap_n = tb.heap_f, tb.heap_g, tb.heap_n
            else:
                if buffers is None:
                    buffers = kernel.SearchScratch()
                buffers.ensure_capacity(tb.room * storage_stride, tb.heap_capacity)
                # An overflow charges search effort before retry. A larger
                # borrowed heap must still overflow at this map's old boundary.
                heap_f = buffers.heap_f[:tb.heap_capacity]
                heap_g = buffers.heap_g[:tb.heap_capacity]
                heap_n = buffers.heap_n[:tb.heap_capacity]
            tb.ride[ride_at, ride_places] = 1
            for k, edges in enumerate(own_edges):
                tb.own[edges] = k + 1
            loaded = True
            if reusable:
                scratch = getattr(tb, "reach", None)
                if scratch is None or len(scratch.best) < pmap.num_triangles:
                    scratch = tb.reach = ReachWorkspace(pmap.num_triangles + pmap.num_triangles // 4)
                best, best_node, best_touched = scratch.best, scratch.node, scratch.touched
            else:
                best[:], best_node[:] = np.inf, -1
            own_cost[:], own_node[:] = np.inf, -1
            from weaveengine.topo import effort
            expansion_limit = effort.remaining()
            probe = search_probe.get()
            if probe is not None:
                probe(window)
            dirty = True
            try:
                goal, cost, touched, triangle_hits = search(
                    np.array(from_edges, dtype=np.int32), np.array(from_costs, dtype=np.float64),
                    np.ascontiguousarray(tris, dtype=np.int64), np.ascontiguousarray(costs, dtype=np.float64),
                    np.ascontiguousarray(xs, dtype=np.float64), np.ascontiguousarray(ys, dtype=np.float64), dst_pad,
                    pmap.tri_e, pmap.tri_v, pmap.edge_v, pmap.edge_t,
                    tb.tr, tb.length, tb.n, pmap.edge_kind, pmap.edge_owner, pmap.edge_mid,
                    state.count, state.corner, state.load, state.cap, state.hist, pen, pen is not no_pen, cor, mode == "corridor" or reserved,
                    relaxed, params.pres_fac if congestion else 0.0, congestion, params.cross_penalty, hard_cap, weight, tb.ride,
                    tb.own, own_ptr, own_edge, own_cost, own_node,
                    tx, ty, radius, params.h_weight * min(1.0, entry_factor), *far, bound, buffers.g, buffers.parent,
                    buffers.parent_tr, buffers.touched, heap_f, heap_g, heap_n,
                    best, best_node, length_factor, entry_factor, tb.storage_stride, expansion_limit,
                    best_touched, window)
            except Exception as error:  # the compiled kernel itself failed: never crash, fall back for good
                if search is kernel.astar_plain:
                    raise
                from weaveengine import accel
                accel.failed("search", error)
                pmap.__dict__.pop("_kernel_tables", None)  # its workspace may be half-used
                buffers = None  # the kernel may have written nodes absent from a returned touched-list
                dirty = False
                search = kernel.astar_plain
                continue
            peak_touched = max(peak_touched, touched)
            idx = buffers.touched[:touched]
            triangles = None
            saved_best, saved_node = best, best_node
            hit = best_touched[:triangle_hits] if reusable else None
            # Clean touched workspace before propagating a cooperative yield.
            # Never treat it as a compiler failure or an impossible connection.
            if goal == -3:
                buffers.g[idx] = np.inf
                buffers.parent[idx] = -1
                if hit is not None:
                    best[hit] = np.inf
                dirty = False
                if window is not None:
                    # A blocked window may exhaust effort that the full search
                    # would spend following a different, cheap route.
                    window, exit_cost = None, math.inf
                    continue
                effort.consume(expansion_limit)
                raise effort.SearchDeferred()
            found = None
            if goal >= 0:
                walked = _trace_chain(buffers.parent, int(goal), touched,
                                      kernel.walk_back if search is kernel.astar else kernel.walk_back_plain,
                                      seed_count=len(tris))
                if walked is not None:
                    chain, root = walked
                    back = dict(zip(chain.tolist(), zip(chain[1:].tolist() + [root], buffers.parent_tr[chain].tolist())))
                    found = _read(pmap, state, int(goal), back.__getitem__, float(cost), relaxed,
                                  max_steps=len(chain), storage_stride=tb.storage_stride)
            if reach and goal != -2 and (window is None or (found is not None and cost < exit_cost)):
                if hit is not None:
                    triangles = np.sort(hit)
                    saved_best, saved_node = best[triangles], best_node[triangles]
                seen = Reach(pmap, state, relaxed, saved_best, saved_node, idx.copy(), buffers.parent[idx], buffers.parent_tr[idx],
                             {p: (float(c), int(n)) for p, c, n in zip(pads, own_cost, own_node) if n >= 0},
                             tb.storage_stride, triangles, pmap.num_triangles)
            buffers.g[idx] = np.inf
            buffers.parent[idx] = -1
            if hit is not None:
                best[hit] = np.inf
            dirty = False
            if goal != -2:
                if window is not None and (found is None or cost >= exit_cost):
                    window, exit_cost = next(windows)
                    continue
                effort.consume(max(1, touched))
                break
            effort.consume(max(1, touched))
            size = 4 * len(heap_f)  # the workspace was too small (many seeds): a larger one, and again
            if pool is not None:
                tb.heap_capacity = size
            else:
                buffers.grow_heap(size)
            buffers.g[:] = np.inf
            buffers.parent[:] = -1
    finally:
        if loaded and tb is not None and pmap.__dict__.get("_kernel_tables") is tb:
            tb.ride[ride_at, ride_places] = 0
            tb.own[own_edge] = 0
        if dirty and pmap.__dict__.get("_kernel_tables") is tb:
            if pool is not None and tb is not None:
                tb.__dict__.pop("reach", None)
            else:
                pmap.__dict__.pop("_kernel_tables", None)
        if pool is not None:
            pool.release(pmap._buffer_layer, buffers.nbytes if buffers is not None else 0, peak_touched,
                         perf_counter_ns() - started, None if dirty else buffers)
    return (found, seen) if reach else found


def _trace_chain(parent, goal, touched, walk, *, seed_count=None):
    """Read a complete parent chain with bounded, proportional scratch space.

    Every distinct parent was touched. An unfinished chain at that bound is
    cyclic or inconsistent; it must not become a truncated exported route.
    """
    if not 0 <= goal < len(parent) or not 0 < touched <= len(parent):
        return None
    capacity = min(256, touched)
    while True:
        chain = np.empty(capacity, dtype=np.int32)
        count, root = walk(parent, goal, chain)
        if count <= 0 or count > capacity:
            return None
        if root < 0:
            if seed_count is not None and root < -1 and -2 - root >= seed_count:
                return None
            return chain[:count], int(root)
        if capacity == touched:
            return None
        capacity = min(touched, 2 * capacity)


def _read(pmap: PlanarMap, state: TopoState, node: int, parent_of, cost: float, relaxed: bool,
          max_steps: int | None = None, storage_stride: int = 16) -> Route | None:
    """The route that ends at ``node``. ``parent_of(node)`` gives (parent,
    how it led here: which transition, or ``kernel.THROUGH``); a parent below
    zero ends the walk: -1 at a pad edge, -2 - i at seed i. A route that came
    through pads of its net is returned as its last piece, with the pieces
    before it as its ``lead``.

    None if a piece crosses a gate twice. Such a route runs along one side of a
    wire, round its end and back along the other: it cannot be inserted (7.3),
    and what it says is that the wire is in the way. No other route is looked
    for: the next cheapest go round by the same wire, further out (8.4)."""
    tables = pmap.__dict__["_kernel_tables"]
    mids = pmap.edge_mid_list
    pieces: list[Route] = []
    rev: list[Step] = []
    blocking: set[int] = set()
    if max_steps is None:
        max_steps = tables.room * storage_stride if getattr(tables, "shared", False) else len(tables.parent)
    for _ in range(max_steps):
        try:
            prev, j = parent_of(node)
        except (KeyError, IndexError):
            return None
        if prev < 0 or j == kernel.THROUGH:  # where this piece starts: on the edge of a pad
            rev.append(((node // storage_stride) >> 1, -1, -1, node % storage_stride))
            gates = [s[0] for s in rev]
            if not relaxed and len(set(gates)) != len(gates):
                return None
            pieces.append(Route(rev[::-1], 0.0, sum(math.dist(mids[a], mids[b]) for a, b in zip(gates, gates[1:])),
                                pad=pmap.edge_owner_list[gates[0]]))
            rev = []
            if prev < 0:
                break
        else:
            he = prev // storage_stride
            t, k = int(tables.tr[he, j, 2]), int(tables.tr[he, j, 3])
            rev.append(((node // storage_stride) >> 1, t, k, node % storage_stride))
            if relaxed:
                e, p = he >> 1, prev % storage_stride
                wires = state.gate_order[e]
                if pmap.tri_v_list[t][k] != pmap.edge_v_list[e][0]:
                    wires = wires[::-1]
                    p = len(wires) - p
                blocking.update(wires[state.corner_cnt[t][k]:p])
        node = prev
    else:
        return None  # a cycle or a chain longer than the search's touched nodes
    last = pieces[0]
    last.cost, last.blocking, last.seed, last.lead = cost, blocking, -1 if prev == -1 else -2 - prev, pieces[:0:-1]
    return last
