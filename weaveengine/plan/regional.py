"""Bridge a bounded local Rust map to a live EasyEDA negotiation."""
from copy import copy
from math import dist
from dataclasses import dataclass, replace
from itertools import islice
from time import monotonic

import numpy as np
import shapely
from shapely.errors import GEOSException
from shapely.affinity import translate
from shapely.geometry import LineString, Point, box
from shapely.ops import nearest_points, substring

from weaveengine.board import Obstacle, Pad, circle_polygon, drawn_width
from weaveengine.execution import _candidate
from weaveengine.plan.local_rules import LEVEL_NAMES, Zone, zone_report

SECONDS = 12.0
PAUSE_SECONDS = 90.0  # Includes the independent whole-board checkpoint audit.
PADDING = 2.5
MAX_SPAN = 24.0
FOCUS_RADIUS = 5.0


class Expired(Exception):
    pass


@dataclass(frozen=True)
class Patch:
    roots: frozenset
    tracks: tuple
    vias: tuple
    zones: tuple
    copper: tuple
    details: dict


@dataclass(frozen=True)
class BoundaryCut:
    pins: tuple
    outside: tuple
    ends: tuple = ()


@dataclass(frozen=True)
class Blockage:
    layer: int
    point: tuple
    guide: tuple
    blockers: tuple = ()
    capacity: float | None = None
    gate: int | None = None

    @property
    def signature(self):
        return self.layer, tuple(round(v * 4) for v in self.point), self.blockers


def _hint(ctx, conn, route, reached):
    source, goal = ctx.pad_centre(conn.src), ctx.pad_centre(conn.dst)
    points = [source]
    blocked = []
    if route is not None:
        for leg in route.routes:
            layer = ctx.layers[leg.layer]
            mids = layer.pmap.edge_mid_list
            points.extend(mids[g] for g in leg.gates)
            for gate in leg.gates:
                if layer.pmap.edge_kind_list[gate] != 0:
                    continue
                fits = layer.state.fits(gate, conn.weight)
                owners = tuple(sorted({(ctx.conns[w].parent or w) for w in layer.state.gate_order[gate]
                                       if w in ctx.conns and (w in route.blocking or not fits)}))
                if owners:
                    point = mids[gate]
                    spare = max(0., layer.state.cap[gate] - layer.state.load[gate])
                    blocked.append((dist(point, goal), leg.layer, point, owners, None,
                                    spare / max(conn.weight, 1e-9), gate))
    else:
        for li, (_, seen) in reached.items():
            if seen is None:
                continue
            costs, ids = seen.via_samples(False)
            if ids is None:
                ids = np.flatnonzero(np.isfinite(costs))
            if not len(ids):
                continue
            layer = ctx.layers[li]
            tri = layer.pmap.tri_e[ids]
            valid = np.all(tri >= 0, axis=1)
            ids = ids[valid]
            if not len(ids):
                continue
            vertices = layer.pmap.tri_v[ids]
            coords = np.column_stack((layer.pmap.vx[vertices].mean(axis=1), layer.pmap.vy[vertices].mean(axis=1)))
            order = np.argmin(np.sum((coords - goal) ** 2, axis=1))
            partial = seen.route_to(int(ids[order]))
            if partial is not None and len(partial.gates) > 1:
                point = tuple(coords[order])
                guide = (source, *(layer.pmap.edge_mid_list[g] for g in partial.gates), point, goal)
                blocked.append((dist(point, goal), li, point, (), guide, None, None))
    if not blocked:
        return None
    best = min(blocked, key=lambda item: item[:2])
    _, layer, point, owners, guide, capacity, gate = best
    guide = guide or (*points, goal)
    simplified = tuple(LineString(guide).simplify(.1).coords)
    return Blockage(layer, point, simplified, owners, capacity, gate)


def observe_path(ctx, conn, path, reached):
    # Keep a single observation per root. Never retain an A* workspace.
    if (hint := _hint(ctx, conn, path, reached)) is not None:
        ctx._regional_hints[conn.wire_id] = hint
    else:
        ctx._regional_hints.pop(conn.wire_id, None)


def choose(ctx, result, visited=frozenset(), eligible=None):
    from weaveengine import _core

    locked = locked_roots(ctx)
    terminals = {p.pad_id: p for p in result.board.pads if not p.is_via}
    plane_mode = result.board.native_easyeda and result.board.estimated_planes
    if plane_mode:
        terminals.update((p.pad_id, p) for p in result.vias if p.net_id in result.board.plane_nets)
    rows = [
        (w, terminals[c.src].centre, terminals[c.dst].centre,
         (max(c.fails, 2) if eligible is not None else max(c.fails, 2 if c.dead else 0))
         if w in result.unrouted and w not in visited and (eligible is None or w in eligible) else 0,
         c.layer is not None and not c.pieces)
        for w, c in ctx.conns.items()
        if c.parent is None and w not in locked and c.src in terminals and c.dst in terminals
    ]
    hints = getattr(ctx, "_regional_hints", {})
    stalls = getattr(ctx, "_regional_stalls", None)
    observations, plane_windows = [], {}
    orphan_ids = set(result.stats.get("plane_left", ())) if plane_mode else set()
    for wire, src, dst, failures, _ in rows:
        if wire not in result.unrouted or wire in visited:
            continue
        hint = hints.get(wire)
        point = hint.point if hint else tuple((a+b)/2 for a, b in zip(src, dst))
        if hint is None and max(abs(a-b) for a, b in zip(src, dst)) + 2 * PADDING > MAX_SPAN:
            c = ctx.conns[wire]
            orphan = next((p for p in (c.src, c.dst) if p in orphan_ids), None)
            if orphan is None:
                continue
            point = terminals[orphan].centre
            x, y = point
            plane_windows[wire] = (x-FOCUS_RADIUS, y-FOCUS_RADIUS, x+FOCUS_RADIUS, y+FOCUS_RADIUS)
        recurrence = stalls.rows.get(wire, (None, 0, failures))[2] if stalls is not None else failures
        observations.append((wire, point, hint.capacity if hint else None, recurrence, failures >= 2))
    ranked = _core.congested_regions(observations, FOCUS_RADIUS)
    if getattr(getattr(ctx, "options", None), "gestao40", False) and getattr(stalls, "early40", None):
        # Preserve the native congestion ranking within each class. A
        # confirmed occupying trace gives the solver a more useful target
        # than a frontier that might only be blocked by a fixed pad.
        ranked = sorted(ranked, key=lambda row: not bool(getattr(hints.get(row[0]), "blockers", ())))
    ctx._regional_priorities = {wire: (count, capacity, recurrence) for wire, count, capacity, recurrence in ranked}
    priority = {wire: len(ranked) - index + 1 for index, (wire, *_) in enumerate(ranked)}
    rows = [(w, a, b, priority.get(w, 0), placed) for w, a, b, _, placed in rows]
    short = _core.regional_window(rows, PADDING, MAX_SPAN, 7)
    long = []
    for wire, bounds in plane_windows.items():
        if priority.get(wire, 0) >= 2:
            long.append((-priority[wire], wire, bounds, None))
    for wire, src, dst, failures, _ in rows:
        if failures < 2 or wire not in hints or max(abs(a-b) for a, b in zip(src, dst)) + 2 * PADDING <= MAX_SPAN:
            continue
        focus = hints[wire]
        x, y = focus.point
        bounds = x-FOCUS_RADIUS, y-FOCUS_RADIUS, x+FOCUS_RADIUS, y+FOCUS_RADIUS
        if dist(src, focus.point) > FOCUS_RADIUS and dist(dst, focus.point) > FOCUS_RADIUS:
            long.append((-failures, wire, bounds, focus))
    long.sort(key=lambda item: item[:2])
    if long and (short is None or long[0][:2] < next((-fails, w) for w, _, _, fails, _ in rows if w == short[0])):
        _, wire, bounds, focus = long[0]
        peers = [w for w, a, b, _, _ in rows if w != wire and all(
            bounds[0] + 1 <= x <= bounds[2] - 1 and bounds[1] + 1 <= y <= bounds[3] - 1 for x, y in (a, b))]
        return (wire, bounds, peers[:7], focus) if focus is not None else (wire, bounds, [])
    return short


def locked_roots(ctx):
    return frozenset().union(*(patch.roots for patch in getattr(ctx, "regional_patches", ())))


def next_ids(wire, pad, patch):
    return (max(wire, max(w for w, *_ in patch.tracks) + 1),
            max(pad, max(p for *_, ends in patch.tracks for p in ends) + 1,
                max((p.pad_id + 1 for p in patch.vias), default=0)))


def install(ctx, patch):
    for wire in sorted(patch.roots):
        conn = ctx.conns[wire]
        if conn.routed:
            ctx.rip(wire)
        if wire in ctx.unrouted:
            ctx._waiting(conn, False)
    ctx.regional_patches = (*getattr(ctx, "regional_patches", ()), patch)
    ctx.next_wire, ctx.next_pad = next_ids(ctx.next_wire, ctx.next_pad, patch)
    refresh(ctx)
    ctx.rebuild_barrier()


def refresh(ctx):
    patches = getattr(ctx, "regional_patches", ())
    for layer in ctx.layers:
        shapes = [item.shape.buffer(ctx.board.rules.inflation)
                  for patch in patches for item in patch.copper if item.on(layer.index)]
        shapes.extend(via.shape.buffer(ctx.board.rules.inflation)
                      for patch in patches for via in patch.vias if via.on(layer.index))
        if shapes:
            layer.pmap._regional_obstacles = shapely.union_all(shapes)
        else:
            layer.pmap.__dict__.pop("_regional_obstacles", None)
        layer.pmap.__dict__.pop("_regional_mask", None)
    ctx._legal = None


def gates_available(pmap):
    cached = pmap.__dict__.get("_regional_mask")
    if cached is not None and cached[0] == pmap.changes:
        return cached[1]
    obstacle = pmap._regional_obstacles
    bounds = obstacle.bounds
    active = pmap.tri_e[:, 0] >= 0
    vertices = pmap.tri_v[active]
    xs, ys = pmap.vx[vertices], pmap.vy[vertices]
    near = ((xs.max(axis=1) >= bounds[0]) & (xs.min(axis=1) <= bounds[2])
            & (ys.max(axis=1) >= bounds[1]) & (ys.min(axis=1) <= bounds[3]))
    candidates = np.flatnonzero(active)[near]
    mask = np.ones(pmap.num_edges, dtype=np.uint8)
    if len(candidates):
        triangles = shapely.polygons(np.stack((xs[near], ys[near]), axis=-1))
        blocked = candidates[shapely.intersects(obstacle, triangles)]
        edges = pmap.tri_e[blocked].ravel()
        mask[edges[edges >= 0]] = 0
    pmap._regional_mask = pmap.changes, mask
    return mask


def with_vias(pads, patches):
    """A site shared with a frozen regional leg may still be on the active map."""
    unique = {pad.pad_id: pad for pad in pads}
    for patch in patches:
        for via in patch.vias:
            unique.setdefault(via.pad_id, via)
    return list(unique.values())


def output(result, patches):
    if not patches:
        return result
    result.board = copy(result.board)
    result.board._local_zones = (*getattr(result.board, "_local_zones", ()),
                                 *(zone for patch in patches for zone in patch.zones))
    result.stats["regional_patches"] = [*result.stats.get("regional_patches", ()),
                                        *(patch.details for patch in patches)]
    result.stats["local_zones"] = zone_report(result.board)
    result.unrouted = [w for w in result.unrouted if not any(w in p.roots for p in patches)]
    fixed = list(result.stats.get("regional_wires", ()))
    result.vias = with_vias(result.vias, patches)
    for patch in patches:
        for wire, net, layer, points, ends in patch.tracks:
            result.polylines[wire], result.wire_net[wire], result.wire_layer[wire] = points, net, layer
            result.wire_pads[wire] = ends
            fixed.append(wire)
    result.stats["regional_wires"] = fixed
    result.stats["regional_vias"] = list(dict.fromkeys([*result.stats.get("regional_vias", ()),
                                                       *(via.pad_id for patch in patches for via in patch.vias)]))
    return result


def _material(result, removed, area):
    # Copper crossing the boundary stays fixed and participates in inflation.
    for wire, points in result.polylines.items():
        if wire in removed:
            continue
        net, layer = result.wire_net[wire], result.wire_layer[wire]
        copper = LineString(points).buffer(drawn_width(result.board, net, wire, result.stats) / 2)
        if area.intersects(copper):
            yield Obstacle(copper, net_id=net, layers=frozenset({layer}))


def dimensions(rules, local):
    if local is None:
        return rules.clearance, rules.via_drill, rules.via_diameter
    return (min(rules.clearance, local.clearance), min(rules.via_drill, local.via_drill),
            min(rules.via_diameter, local.via_diameter))

def boundary_cut(points, conn, area, width, padding, first, choke=None):
    """Replace one contiguous interval. Preserve true pad IDs at original ends."""
    line = LineString(points)
    if not line.is_simple:
        return None
    inside = line.intersection(area.buffer(-padding))
    if inside.is_empty:
        return None
    spans = []
    for part in shapely.get_parts(inside):
        if part.geom_type == "LineString":
            a, b = sorted(line.project(Point(pt)) for pt in (part.coords[0], part.coords[-1]))
            spans.append((a, b, part.distance(choke) if choke is not None else 0.))
    if choke is None:
        if inside.geom_type != "LineString" or not spans:
            return None
        start, stop, _ = spans[0]
        if start < width or line.length - stop < width:
            return None
    else:
        from weaveengine import _core
        interval = _core.regional_cut_interval(spans, line.length, width)
        if interval is None:
            return None
        start, stop = interval
    pins, outside = [], []
    ends = [conn.src, conn.dst]
    for side, at, lo, hi in ((0, start, 0., start), (1, stop, stop, line.length)):
        if lo == hi:
            continue
        identifier = first + len(pins)
        pins.append(Pad.circle(identifier, *line.interpolate(at).coords[0], width/2, conn.net_id,
                               layers=frozenset({conn.layer})))
        ends[side] = identifier
        original = (conn.src, identifier) if side == 0 else (identifier, conn.dst)
        outside.append((conn.net_id, conn.layer, tuple(substring(line, lo, hi).coords), original))
    return BoundaryCut(tuple(pins), tuple(outside), tuple(ends))


def _route_window(ctx, base, area, pairs, pins, removed, outside, level, check, next_pad, moved=None,
                  fixed_layers=None):
    from weaveengine.plan.context import Context, Layer
    from weaveengine.plan.path import find, place
    from weaveengine.router import _drawn, _realize
    from weaveengine.topo.effort import search_effort
    from weaveengine.topo.planar_map import build

    board = replace(base.board, outline=area, allow_empty_layers=True)
    guard = area.buffer(max(board.rules.clearance, board.rules.via_site_spacing, board.rules.edge_clearance or 0))
    all_pads = {p.pad_id: p for p in (*base.board.pads, *base.vias, *pins)}
    if moved is not None:
        all_pads[moved.pad_id] = moved
    board.pads = [p for p in all_pads.values() if guard.intersects(p.shape)]
    board.obstacles = [o for o in base.board.obstacles if guard.intersects(o.shape)]
    board.obstacles.extend(_material(base, removed, guard))
    board.obstacles.extend(Obstacle(LineString(points).buffer(board.rules.drawn(net)/2),
                                    net_id=net, layers=frozenset({layer}))
                           for net, layer, points, _ in outside)
    zones = ()
    if level:
        clearance, drill, diameter = dimensions(board.rules, ctx.options.local_rules.levels[level])
        via_guard = max(board.rules.via_clearance, board.rules.electrical_hole_clearance - (diameter-drill)/2)
        board.rules = replace(board.rules, clearance=clearance, via_drill=drill,
                              via_diameter=diameter, via_clearance=via_guard)
        zones = tuple(Zone(i, area, level, "regional_recovery") for i in range(len(board.layers)))
    check()
    layers = []
    for idx, name in enumerate(board.layers):
        layers.append(Layer(idx, name, build(board, idx, core_backend="rust")))
        check()
    if any(not any(board.can_route(net, layer.index) and pid in layer.pmap.pad_edges
                   for layer in layers) for net, a, b in pairs for pid in (a, b)):
        return None  # A clipped terminal may become accessible in a larger window.
    opts = replace(ctx.options, regional_recovery=False, local_rules=None, demand=False)
    experiment = getattr(ctx.options, "_harmonic_run", None)
    params = copy(ctx.params)
    if experiment:
        from weaveengine.topo.costs import CostParams
        params = CostParams.for_map(layers[0].pmap, **experiment[1])
    work = Context(board, layers, pairs, params=params, options=opts, workers=1)
    if experiment and opts.repulsao_peso:
        from weaveengine.plan import repulsion
        repulsion.prepare(work)
    work.next_pad = max(next_pad, max(all_pads, default=0) + 1)
    if board.native_easyeda:
        work._regional_arrival_check = check
    with search_effort(min(25000, ctx.options.search_expansions)):
        for conn in work.conns.copy().values():
            check()
            how = dict(hard_cap=True, through=False)
            fixed = (fixed_layers or {}).get((conn.net_id, conn.src, conn.dst))
            if fixed is not None:
                how.update(only_layer=fixed, max_vias=0)
            search = dict(how)
            search.setdefault("max_vias", min(2, work.params.max_vias) if opts.vias else 0)
            if experiment:
                experiment[0]["maps"] += 1
            if experiment and experiment[2]:
                from weaveengine.plan.harmonic import guide
                guide(work, conn, search["max_vias"], check, experiment[0])
            path = find(work, conn, **search)
            if not place(work, conn, path, **how):
                return None
    work_board = work.board_with_vias()
    lines, violations, nets = _realize(work)
    check()
    # These vias are terminals of the window. The other incident legs lie
    # on the original board and are invisible to its dangling-via pruning.
    terminal_vias = {pid for _, src, dst in (fixed_layers or {}) for pid in (src, dst)}
    if board.native_easyeda:
        terminal_vias.update(pid for _, src, dst in pairs for pid in (src, dst)
                             if pid in all_pads and all_pads[pid].is_via)
    lines, violations, wire_layers, vias = _drawn(work, work_board, lines, violations, terminal_vias=terminal_vias)
    vias = [via for via in vias if via.pad_id not in all_pads]
    if violations or not lines:
        return None
    tracks = tuple((nets[w], wire_layers[w], tuple(points), (work.conns[w].src, work.conns[w].dst))
                   for w, points in lines.items())
    if level:
        vias = [replace(via, drill=board.rules.via_drill, clearance=board.rules.via_clearance) for via in vias]
    return tracks, tuple(vias), zones, sum(layer.pmap.num_triangles for layer in layers), work.next_pad


def long_approaches(base, conn, area, focus, first):
    """Two Bom approaches to the cut, following only this connection's observed corridor."""
    cut = boundary_cut(focus.guide, replace(conn, layer=focus.layer), area, base.board.rules.drawn(conn.net_id),
                       (base.board.rules.edge_clearance or base.board.rules.clearance) + base.board.rules.base_width,
                       first)
    if cut is None:
        return None
    reach = max(1.5, 5 * (base.board.rules.base_width + base.board.rules.clearance))
    corridors = tuple((LineString(track[2]).buffer(reach).intersection(base.board.outline), track[3])
                      for track in cut.outside)
    return BoundaryCut(cut.pins, ()), corridors


@dataclass(frozen=True)
class ViaMove:
    via: Pad
    roots: frozenset
    removed: frozenset
    tracks: tuple


def via_move(ctx, base, target, guide, area):
    return next(via_moves(ctx, base, target, guide, area), None)


def via_moves(ctx, base, target, guide, area, owners=(), choke_layer=None):
    """Try movable vias near the choke in order of distance to the target path."""
    from weaveengine.execution import fixed_fanout_ids

    sites = getattr(ctx.layers[0].pmap, "sites", {}) if getattr(ctx, "layers", ()) else {}
    fixed = set(fixed_fanout_ids(base, "via"))
    if getattr(ctx.options, "gestao40", False):
        fixed.update(base.stats.get("manual_vias", ()))
    owner_sites = {pid for w in owners for pid in ctx.conns[w].sites}
    valid = [via for via in base.vias if via.pad_id in sites and sites[via.pad_id].active
             and not sites[via.pad_id].keep and via.pad_id not in fixed and via.net_id != target.net_id
             and (choke_layer is None or via.on(choke_layer))
             and area.contains(via.shape) and guide.distance(via.shape) <= base.board.rules.clearance]
    for via in sorted(valid, key=lambda pad: (pad.pad_id not in owner_sites, guide.distance(Point(pad.centre)), pad.pad_id)):
        yield from _move_via(ctx, base, target, guide, area, via)


def _move_via(ctx, base, target, guide, area, via):
    from weaveengine import _core

    incident = {w for w, ends in base.wire_pads.items() if w in base.polylines and via.pad_id in ends}
    if not incident or any(w not in ctx.conns for w in incident):
        return None
    owners = frozenset(ctx.conns[w].parent or w for w in incident)
    live = getattr(ctx, "_regional_via_owners", {}).get(via.pad_id, owners)
    if owners != live or target.wire_id in owners or owners & locked_roots(ctx):
        return None
    removed = frozenset(w for w in base.polylines if w in ctx.conns and (ctx.conns[w].parent or w) in owners)
    untouched = set().union(*(base.stats.get(key, ()) for key in
                              ("regional_wires", "local_necks", "humanization_widths", "fanout_wires")))
    if getattr(ctx.options, "gestao40", False):
        untouched.update(base.stats.get("manual_locks", ()))
        untouched.update(int(w) for w, pins in base.stats.get("manual_pins", {}).items() if pins)
    other_sites = {p.pad_id for p in base.vias if p.pad_id != via.pad_id}
    if (removed & untouched or any(w not in base.wire_pads or other_sites.intersection(base.wire_pads[w])
                                  for w in removed)):
        return None
    x, y = via.centre
    at = guide.project(Point(x, y))
    foot = guide.interpolate(at)
    dx, dy = x - foot.x, y - foot.y
    if abs(dx) + abs(dy) < 1e-9:
        a, b = guide.interpolate(max(0, at-.25)), guide.interpolate(min(guide.length, at+.25))
        dx, dy = a.y-b.y, b.x-a.x
    norm = (dx*dx + dy*dy)**.5
    if norm == 0:
        return None
    rules = base.board.rules
    shift = min(1.5, via.radius + rules.inflation)
    for point in _core.regional_via_positions((x, y), (dx, dy), shift):
        sx, sy = point[0]-x, point[1]-y
        copper = translate(via.shape, sx, sy)
        if not area.covers(copper.buffer(rules.clearance)) or any(
                other.pad_id != via.pad_id and dist(other.centre, point) < rules.via_site_spacing
                for other in base.vias):
            continue
        if any(zone.intersects(copper) for zone in base.board.no_via):
            continue
        if any(pad.pad_id != via.pad_id and pad.net_id != via.net_id and
               copper.distance(pad.shape) < max(rules.clearance, pad.clearance)
               for pad in base.board.pads):
            continue
        tracks = []
        for w in sorted(removed):
            points, ends = tuple(base.polylines[w]), base.wire_pads[w]
            if w in incident:
                backwards = ends[1] == via.pad_id
                line = LineString(points[::-1] if backwards else points)
                at = min(shift + 2 * via.radius, line.length * .75)
                tail = tuple(substring(line, at, line.length).coords)
                if not area.covers(LineString((point, *tail[:1]))):
                    break
                points = (point, *tail)
                if backwards:
                    points = points[::-1]
            tracks.append((base.wire_net[w], base.wire_layer[w], points, ends))
        else:
            yield ViaMove(replace(via, anchor=point, shape=copper), owners, removed, tuple(tracks))


def _approach_obstacles(fill, net, layer, area, half):
    tree = fill.trees[layer]
    if tree is None:
        return None
    shapes = []
    for idx in tree.query(area, predicate="dwithin", distance=fill.widest + half):
        shape, other, asks = fill.things[layer][idx]
        if other != net:
            shapes.append(shape.buffer(half + (0 if other == -2 else asks)))
    if not shapes:
        return None
    shape = shapely.union_all(shapes)
    shapely.prepare(shape)
    return shape


def _landing_contacts(space, origin, obstacles, inside, pitch, limit, check):
    from weaveengine import _core
    from weaveengine.plan.islands import polygons

    nearest, _ = nearest_points(space, origin)
    points = [(nearest.x, nearest.y)]
    for polygon in polygons(space):
        for ring in (polygon.exterior, *polygon.interiors):
            check()
            length = ring.length
            if length <= 1e-9:
                continue
            # Include contacts on either side of the nearest border even
            # when the exposed island is much larger than the obstruction.
            foot = ring.project(origin)
            offsets = np.concatenate((np.arange(24) * (length / 24),
                                      (foot + pitch * np.array([-2, -1, 0, 1, 2])) % length))
            points.extend(map(tuple, shapely.get_coordinates(shapely.line_interpolate_point(ring, offsets))))
    xy = np.asarray(points)
    rays = shapely.linestrings(np.stack((np.broadcast_to((origin.x, origin.y), xy.shape), xy), axis=1))
    blocked = ~shapely.covers(inside, rays)
    if obstacles is not None:
        blocked |= shapely.intersects(obstacles, rays)
    return _core.regional_landing_points((origin.x, origin.y), list(zip(points, blocked.tolist())), pitch, limit)


def _plane_landings(base, conn, area, first, check, limit=1):
    from weaveengine.plan.islands import analyze

    board = base.board
    if conn.net_id not in board.plane_nets:
        return ()
    pads = {p.pad_id: p for p in (*board.pads, *getattr(base, "vias", ()))}
    check()
    access = {"fill_geometry": None} if limit > 1 else {}
    analyze(base, access=access)
    check()
    half = board.rules.drawn(conn.net_id) / 2
    inset = circle_polygon(0., 0., half).bounds[2] + 1e-9
    landings = []
    obstacles = {}
    for source, target in ((conn.src, conn.dst), (conn.dst, conn.src)):
        origin = Point(pads[source].centre)
        for net, layer, island, connected in access["islands"]:
            if net != conn.net_id or target not in connected or source in connected or not board.can_route(net, layer):
                continue
            space = island.intersection(area).buffer(-inset)
            if space.is_empty:
                continue
            check()
            if limit == 1:
                point, _ = nearest_points(space, origin)
                contacts = [((point.x, point.y), False)]
            else:
                fill = access["fill_geometry"]
                if layer not in obstacles:
                    obstacles[layer] = _approach_obstacles(fill, net, layer, area, half)
                pitch = max(half * 2 + board.rules.clearance, board.rules.via_diameter)
                contacts = _landing_contacts(space, origin, obstacles[layer], fill.inside, pitch, limit, check)
            for rank, ((x, y), blocked) in enumerate(contacts):
                point = Point(x, y)
                if not pads[target].on(layer) or point.distance(pads[target].shape) > half:
                    landings.append((blocked, rank, origin.distance(point), source, layer, x, y))
    return [(source, Pad.circle(first, x, y, half, conn.net_id, layers=frozenset({layer})))
            for _, _, _, source, layer, x, y in sorted(set(landings))]


def _solve(ctx, base, roots, removed, cuts, area, level, check, approach=None, move=None, landing=None):
    pins = [pin for w in roots if w in cuts for pin in cuts[w].pins]
    outside = tuple(track for w in roots if w in cuts for track in cuts[w].outside)
    vias, triangles, next_id = (), 0, ctx.next_pad
    if move is not None:
        removed = removed | move.removed
        outside += move.tracks
    if approach is not None:
        for corridor, endpoints in approach:
            conn = ctx.conns[roots[0]]
            raw = _route_window(ctx, base, corridor, [(conn.net_id, *endpoints)], pins+list(vias),
                                move.removed if move else frozenset(), outside, 0, check, next_id,
                                move.via if move else None)
            if raw is None:
                return None
            lines, fresh, _, count, next_id = raw
            outside += lines
            vias += fresh
            triangles += count
    pairs = [(ctx.conns[w].net_id, *((cuts[w].ends or tuple(pin.pad_id for pin in cuts[w].pins)) if w in cuts
                                    else (ctx.conns[w].src, ctx.conns[w].dst))) for w in roots]
    if landing is not None:
        source, anchor = landing
        pins.append(anchor)
        pairs[0] = (pairs[0][0], source, anchor.pad_id)
    fixed = {pair: ctx.conns[w].layer for w, pair in zip(roots, pairs) if ctx.conns[w].parent is not None}
    raw = _route_window(ctx, base, area, pairs, pins+list(vias), removed, outside, level, check, next_id,
                        move.via if move else None, fixed)
    if raw is None:
        return None
    lines, fresh, zones, count, _ = raw
    vias += fresh + ((move.via,) if move is not None and move.via is not None else ())
    first = max(ctx.next_wire, max(base.polylines, default=0) + 1)
    tracks = tuple((index, *trace) for index, trace in enumerate((*outside, *lines), first))
    copper = tuple(Obstacle(LineString(points).buffer(base.board.rules.drawn(net)/2), net_id=net, layers=frozenset({layer}))
                   for _, net, layer, points, _ in tracks)
    return Patch(frozenset(roots) | (move.roots if move else frozenset()), tracks, vias, zones, copper,
                 dict(level=LEVEL_NAMES[level], bounds=area.bounds, roots=list(roots),
                      triangles=triangles+count, tracks=len(tracks), vias=len(vias),
                      **({"long_connection": roots[0]} if approach else {}),
                      **({"plane_landing": anchor.centre, "plane_layer": min(anchor.layers)} if landing else {}),
                      **({"moved_via": move.via.pad_id} if move is not None and move.via is not None else {}),
                      **getattr(move, "details", {})))


def try_region(ctx, base, selected, check):
    return next(proposals(ctx, base, selected, check), None)


def _keep_sibling_legs(ctx, base, patch, removed):
    """Installing a patch retires whole roots. Carry their untouched legs and
    joint vias into the patch under their original IDs and geometry."""
    parents = {ctx.conns[w].parent for w in removed if ctx.conns[w].parent is not None}
    if not parents:
        return patch
    legs = {w for root in parents for w in ctx.conns[root].pieces}
    kept = tuple((w, base.wire_net[w], base.wire_layer[w], tuple(base.polylines[w]), base.wire_pads[w])
                 for w in sorted(legs - removed))
    ends = {pid for w in legs for pid in base.wire_pads[w]}
    vias = tuple(via for via in base.vias if via.pad_id in ends)
    copper = tuple(Obstacle(LineString(points).buffer(drawn_width(base.board, net, w, base.stats) / 2),
                            net_id=net, layers=frozenset({layer})) for w, net, layer, points, _ in kept)
    roots = frozenset(ctx.conns[w].parent or w for w in patch.roots)
    details = dict(patch.details, roots=sorted(roots), rerouted_gate_legs=sorted(legs & removed),
                   tracks=len(patch.tracks) + len(kept), vias=len(patch.vias) + len(vias))
    return replace(patch, roots=roots, tracks=patch.tracks + kept, vias=patch.vias + vias,
                   copper=patch.copper + copper, details=details)


def proposals(ctx, base, selected, check):
    from weaveengine import _core
    from weaveengine.execution import fixed_fanout_ids
    from weaveengine.topo.effort import SearchDeferred

    target, bounds, peers, *focus = selected
    area = box(*bounds).intersection(base.board.outline)
    if area.is_empty:
        return None
    hint = focus[0] if focus else getattr(ctx, "_regional_hints", {}).get(target)
    if hint is not None and not area.covers(Point(hint.point)):
        hint = None
    # Hints come from a previous failed search. Re-read ownership after the
    # checkpoint's DRC pruning before using the gate as a reason to move copper.
    owners, occupied = set(), set()
    if hint is not None and hint.gate is not None:
        layer = ctx.layers[hint.layer]
        if (0 <= hint.gate < layer.pmap.num_edges
                and dist(layer.pmap.edge_mid_list[hint.gate], hint.point) < 1e-6):
            occupied = {w for w in layer.state.gate_order[hint.gate] if w in ctx.conns
                        and (ctx.conns[w].parent or w) in hint.blockers}
            owners = {ctx.conns[w].parent or w for w in occupied}
    protected = (fixed_fanout_ids(base, "stub") | locked_roots(ctx)
                 | set(base.stats.get("local_necks", ())) | set(base.stats.get("humanization_widths", ())))
    managed40 = getattr(ctx.options, "gestao40", False)
    early40 = managed40 and target in getattr(getattr(ctx, "_regional_stalls", None), "early40", ())
    if managed40:
        protected.update(base.stats.get("manual_locks", ()))
        protected.update(int(w) for w, pins in base.stats.get("manual_pins", {}).items() if pins)
        if target in protected:
            return
    roots = [target]
    removed = set()
    cuts = {}
    inside_peers = set()
    for wire in peers:
        conn = ctx.conns[wire]
        if wire in base.unrouted:
            roots.append(wire)
        elif (conn.layer is not None and not conn.pieces and wire in base.polylines and wire not in protected
              and (hint is None or conn.layer == hint.layer)):
            stroke = LineString(base.polylines[wire]).buffer(base.board.rules.drawn(conn.net_id)/2)
            if area.covers(stroke):
                if base.board.native_easyeda:
                    inside_peers.add(wire)
                else:
                    removed.add(wire)
                    roots.append(wire)
    # Wires that traverse the window can move between artificial terminal pads.
    # Their prefixes and suffixes become fixed copper and keep their original endpoints.
    pad_by_id = {pad.pad_id: pad for pad in (*base.board.pads, *base.vias)}
    conn = ctx.conns[target]
    target_guide = LineString(hint.guide if hint and hint.guide else (pad_by_id[conn.src].centre, pad_by_id[conn.dst].centre))
    likely_blockers = target_guide.buffer(base.board.rules.inflation)
    next_pin = max(ctx.next_pad, max((p.pad_id + 1 for p in (*base.board.pads, *base.vias)), default=0))
    approach = None
    if focus:
        outside = long_approaches(base, conn, area, focus[0], next_pin)
        if outside is None:
            return
        cuts[target], approach = outside
        next_pin += 2
    crossing = 0
    confirmed = set()
    cut_limit = _core.regional_cut_limit(sorted(owners)) if base.board.native_easyeda else 2
    strokes = [(w, base.wire_layer[w]) for w in base.polylines if w not in protected]
    for wire in _core.regional_crossings(strokes, sorted(occupied), hint.layer if hint else None):
        points = base.polylines[wire]
        conn = ctx.conns.get(wire)
        if crossing >= cut_limit or (crossing >= 2 and len(confirmed) != crossing):
            break
        if conn is None or conn.layer is None or conn.pieces or wire in roots:
            continue
        owner = conn.parent or wire
        if crossing >= 2 and wire not in occupied:
            break
        if conn.parent is not None:
            if not base.board.native_easyeda or wire not in occupied or owner in confirmed or owner in protected:
                continue
            # A physically pruned leg or a custom-width sibling cannot be
            # safely frozen from this checkpoint.
            if any(w not in base.polylines or w not in base.wire_pads or w in protected
                   for w in ctx.conns[owner].pieces):
                continue
        line = LineString(points)
        if wire in inside_peers or (wire in occupied and area.covers(line.buffer(base.board.rules.drawn(conn.net_id)/2))):
            removed.add(wire)
            roots.append(wire)
            if wire in occupied:
                confirmed.add(owner)
            crossing += 1
            continue
        if wire not in occupied and not line.intersects(likely_blockers):
            continue
        width = drawn_width(base.board, conn.net_id, wire, base.stats)
        padding = (base.board.rules.edge_clearance or base.board.rules.clearance) + width
        cut = boundary_cut(points, conn, area, width, padding, next_pin,
                           Point(hint.point) if wire in occupied else None)
        if cut is not None:
            cuts[wire] = cut
            removed.add(wire)
            roots.append(wire)
            if wire in occupied:
                confirmed.add(owner)
            next_pin += len(cut.pins)
            crossing += 1
        elif wire in occupied and getattr(ctx, "events", None) is not None:
            ctx.events(dict(type="regional_cut_skipped", target=target, owner=wire, layer=hint.layer,
                            gate=hint.gate, reason="self_intersection" if not line.is_simple
                            else "no_safe_interval_at_choke"))
    maximum = ctx.options.local_rules.maximum if ctx.options.local_rules is not None and not early40 else 0
    start = monotonic()
    by_work = getattr(ctx.options, "gestao38", False)

    def within():
        check()
        if not by_work and monotonic() - start > SECONDS:
            raise Expired()

    # First try the shortest group, then offer the blockers together with it.
    if not early40 and approach is None and base.board.native_easyeda and ctx.conns[target].net_id in base.board.plane_nets:
        from weaveengine.plan import plane_bridge

        try:
            for trial in plane_bridge.proposals(ctx, base, target, area, next_pin, within):
                submitted = monotonic()
                yield trial
                start += monotonic() - submitted
        except Expired:
            return
        except (SearchDeferred, GEOSException):
            pass
        if not all(area.covers(Point(pad_by_id[p].centre)) for p in (ctx.conns[target].src, ctx.conns[target].dst)):
            # This is an orphan-centred window for an original distant MST pair.
            return
    from weaveengine.plan import shove29
    push = shove29.enabled(ctx, base.board)
    if early40:
        if not push:
            return
        shove29._emit(ctx, ctx.conns[target], "before_rip40",
                      recurrence=getattr(ctx, "_repeats39", {}).get(target, 0),
                      owners=sorted(owners), via_allowed=ctx.options.vias)
    layer29 = hint.layer if hint is not None else None
    used_dimensions = set()
    landings = None
    for level in range(maximum + 1):
        key = dimensions(base.board.rules, ctx.options.local_rules.levels[level] if level else None)
        if key in used_dimensions:
            continue
        used_dimensions.add(key)
        def batches():
            nonlocal landings
            # Retry a recurring local cut as a group before probing the
            # same single wire again. Still verify the complete boundary.
            hits39 = getattr(ctx, "_repeats39", {}).get(target, 0) if level == 0 else 0
            # An early request is a bounded attempt at existing dimensions,
            # never a complete second regional negotiation. The ordinary
            # stall counters and all subsequent fallback paths remain live.
            if early40:
                for proposal in islice(shove29.moves(ctx, base, ctx.conns[target], target_guide,
                                                    area, owners, layer29, within), 4):
                    yield [target], proposal.removed, proposal, None
                within()
                if ctx.options.vias:
                    first = next(via_moves(ctx, base, ctx.conns[target], target_guide,
                                           area, owners, layer29), None)
                    if first is not None:
                        combined = next(shove29.moves(ctx, base, ctx.conns[target], target_guide,
                                                      area, owners, layer29, within, first), None)
                        if combined is not None:
                            yield [target], combined.removed, combined, None
                        yield [target], first.removed, first, None
                return
            collective = hits39 >= 5 and len(roots) > 1
            if collective:
                yield roots, removed, None, None
            push_first = hits39 >= 4 or (managed40 and push and hits39 >= 2)
            if not push_first:
                yield [target], set(), None, None
            if level == 0 and push:
                for index, proposal in enumerate(shove29.moves(ctx, base, ctx.conns[target], target_guide,
                                                               area, owners, layer29, within)):
                    if (index >= 4 if by_work else monotonic() - start > SECONDS * .4):
                        break
                    yield [target], proposal.removed, proposal, None
            if push_first:
                yield [target], set(), None, None
            moved = (via_moves(ctx, base, ctx.conns[target], target_guide, area, owners, hint.layer if hint else None)
                     if level == 0 else iter(()))
            if (first := next(moved, None)) is not None:
                if push and (by_work or monotonic() - start < SECONDS * .5):
                    for index, proposal in enumerate(shove29.moves(ctx, base, ctx.conns[target], target_guide,
                                                                   area, owners, layer29, within, first)):
                        if (index >= 4 if by_work else monotonic() - start > SECONDS * .55):
                            break
                        yield [target], proposal.removed, proposal, None
                yield [target], first.removed, first, None
            involved = sorted(occupied & removed)
            if len(confirmed) >= 3:
                yield [target, *involved[:2]], set(involved[:2]), None, None
            if involved and set(involved) != set(roots[1:]):
                yield [target, *involved], set(involved), None, None
            if approach is None:
                if landings is None:
                    landings = _plane_landings(base, ctx.conns[target], area, next_pin, within, limit=4)
                if landings:
                    yield [target], set(), None, landings[0]
            if len(roots) > 1 and not collective:
                yield roots, removed, None, None
            if landings:
                for landing in landings[1:]:
                    yield [target], set(), None, landing
            # One window holds the other variants at a barrier. Bound its local
            # neighborhood by proposals so that peers can return to negotiation.
            for index, move in enumerate(moved):
                if by_work and index >= 7:  # first plus seven more nearby alternatives
                    break
                yield [target], move.removed, move, None

        for batch, rip, move, landing in batches():
            try:
                patch = _solve(ctx, base, batch, rip, cuts, area, level, within, approach, move, landing)
            except Expired:
                if getattr(ctx, "events", None) is not None:
                    ctx.events(dict(type="regional_budget", variant=ctx.variant, round=ctx.rounds,
                                    level=LEVEL_NAMES[level], reason="deadline"))
                return None
            except SearchDeferred:
                continue
            except (GEOSException, RuntimeError, ValueError) as error:
                if getattr(ctx, "events", None) is not None:
                    ctx.events(dict(type="regional_mesh_rejected", variant=ctx.variant,
                                    round=ctx.rounds, level=LEVEL_NAMES[level], reason=str(error)))
                continue
            if isinstance(move, shove29.Move):
                shove29._emit(ctx, ctx.conns[target], "window_ok" if patch else "window_blocked", **move.details)
            if patch is None:
                continue
            if move is None:
                patch = _keep_sibling_legs(ctx, base, patch, rip)
            touched = owners.intersection(patch.roots)
            if touched:
                patch.details.update(rerouted_gate_owners=sorted(touched), gate_layer=hint.layer, gate=hint.gate)
            candidate = _candidate(base)
            candidate.wire_net = dict(base.wire_net)
            candidate.wire_layer = dict(base.wire_layer)
            candidate.wire_pads = dict(base.wire_pads)
            for w in rip:
                for mapping in (candidate.polylines, candidate.wire_layer, candidate.wire_net, candidate.wire_pads):
                    mapping.pop(w, None)
            if isinstance(move, shove29.Move):
                wanted = ctx.conns[target]
                candidate.stats["_shove29_trial"] = dict(move.details, shove29_source="regional",
                                                        shove29_contact=(wanted.net_id, wanted.src, wanted.dst))
            if move is not None and move.via is not None:
                candidate.vias = [p for p in candidate.vias if p.pad_id != move.via.pad_id]
                candidate.board.pads = [p for p in candidate.board.pads if p.pad_id != move.via.pad_id]
            output(candidate, (patch,))
            check()
            submitted = monotonic()
            yield patch, candidate
            start += monotonic() - submitted


def plane_witnesses_match(candidate, groups):
    attempts = candidate.stats.get("regional_patches", ())
    return all(any(set(bridge["witnesses"]) <= part for part in groups.get(bridge["net"], ()))
               for bridge in attempts if bridge.get("plane_bridge"))


def improves(before, after, *, allow_exchange=False):
    from weaveengine.execution import connection_counts

    if connection_counts(after)[0] <= connection_counts(before)[0]:
        return False
    if allow_exchange:
        return True
    return all(any(part <= current for current in after.get(net, ()))
               for net, parts in before.items() for part in parts)
