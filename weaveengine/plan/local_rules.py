"""Fabrication floors for opt-in, spatially bounded routing changes."""
from dataclasses import dataclass, replace
from decimal import Decimal, ROUND_HALF_UP
from collections import Counter
from copy import copy
import math

import shapely
from shapely.geometry import LineString, Point
from shapely.ops import substring

from weaveengine.fabrication import Limits, limits


LEVEL_NAMES = ("Bom", "25%", "50%", "75%", "Razoável")
ZONE_MARGIN = .25  # mm beyond affected copper or a congested gate
THERMAL_RISE = 10.0  # °C, still air, with no cooling credit for planes
MIN_CHART_WIDTH_MIL = 5.0


@dataclass(frozen=True)
class LocalRules:
    levels: tuple[Limits, ...]
    copper: str
    maximum: int
    neck_reach: float
    stall_limit: int
    amps: dict[str, float]
    layer_count: int

    @classmethod
    def for_board(cls, settings, board):
        maximum = {"25": 1, "50": 2, "75": 3, "razoavel": 4}[settings.relaxamento_maximo]
        return cls(fabrication_levels(settings, board), settings.copper_weight, maximum,
                   settings.relaxamento_saida_mm, settings.relaxamento_rodadas,
                   {net.strip().casefold(): amps for net, amps in settings.relaxamento_correntes.items()},
                   len(board.layers) + len(board.unrouted))

    def minimum_width(self, net, layer, level):
        thermal = current_width(self.amps.get(net.strip().casefold()), self.copper,
                                internal=0 < layer < self.layer_count - 1)
        return max(self.levels[level].trace_width, thermal)


def _level_value(good, reasonable, level, grid):
    if level in (0, 4):
        return good if level == 0 else reasonable
    high, low, step = (Decimal(str(val)) for val in (good, reasonable, grid))
    units = (high + level * (low - high) / 4) / step
    return max(reasonable, min(good, float(units.quantize(1, rounding=ROUND_HALF_UP) * step)))


def fabrication_levels(settings, board) -> tuple[Limits, ...]:
    """Interpolate the current manufacturing profile, then apply electrical floors."""
    layers = len(board.layers) + len(board.unrouted)
    good = limits(settings, layers, recommended=True)
    reasonable = limits(settings, layers)
    rules = board.rules
    edge = rules.clearance if rules.edge_clearance is None else rules.edge_clearance
    result = []
    for level in range(len(LEVEL_NAMES)):
        width = _level_value(good.trace_width, reasonable.trace_width, level, .005)
        clearance = _level_value(good.clearance, reasonable.clearance, level, .005)
        drill = max(_level_value(good.via_drill, reasonable.via_drill, level, .05), rules.electrical_via_drill)
        annulus = _level_value(good.via_annulus, reasonable.via_annulus, level, .025)
        result.append(replace(good,
            trace_width=max(width, rules.electrical_min_width),
            clearance=max(clearance, rules.electrical_clearance + rules.margin),
            via_drill=drill,
            via_annulus=max(annulus, rules.electrical_via_annulus, (rules.electrical_via_diameter - drill) / 2),
            via_hole_spacing=max(rules.via_hole_spacing, rules.electrical_hole_clearance,
                                 _level_value(good.via_hole_spacing, reasonable.via_hole_spacing, level, .05)),
            edge_clearance=max(edge, good.edge_clearance, rules.electrical_edge + rules.margin)))
    return tuple(result)


def current_width(amps, copper, *, internal):
    """Invert the Brooks–Adam fits of IPC-2152 curves, Appendix 6.

    Width and conductor thickness are in mils in the fitted equations. We use
    the conservative chart width at the small-size boundary rather than
    extrapolating below the smallest trace in the study.
    """
    if not amps:
        return 0.0
    weight = {"1oz": 1, "2oz": 2}[copper]
    thickness = (0.033 if weight == 1 else 0.066) / .0254
    if not internal:
        coefficient, current_exp, width_exp, thickness_exp = 215.3, 2, 1.15, 1
    elif weight == 1:
        coefficient, current_exp, width_exp, thickness_exp = 200, 1.9, 1.10, 1.52
    else:
        coefficient, current_exp, width_exp, thickness_exp = 300.3, 2, 1.15, 1.52
    width = (coefficient / THERMAL_RISE * amps**current_exp / thickness**thickness_exp)**(1 / width_exp)
    return max(width, MIN_CHART_WIDTH_MIL) * .0254


@dataclass(frozen=True)
class Zone:
    layer: int
    area: object
    level: int
    reason: str


def level_inside(zones, layer, shape):
    """Require the entire tested geometry to be in a zone of sufficient level."""
    return max((zone.level for zone in zones if zone.layer == layer and zone.area.covers(shape)), default=0)


def copper_clearance(board, layer, first, second, base):
    """Lower the gap only when the full interaction lies in eligible zones."""
    policy = getattr(board, "_local_rules", None)
    zones = [zone for zone in getattr(board, "_local_zones", ()) if zone.layer == layer and zone.level]
    if not zones or policy is None:
        return base
    nearby = [zone for zone in zones if zone.area.intersects(first) or zone.area.intersects(second)]
    if not nearby:
        return base
    interaction = first.intersection(second.buffer(base)).union(second.intersection(first.buffer(base)))
    if interaction.is_empty:
        return base
    for level in sorted({zone.level for zone in nearby}, reverse=True):
        domain = shapely.union_all([zone.area for zone in nearby if zone.level >= level])
        if domain.covers(interaction):
            # A user-specified base below Bom is never increased here.
            return min(base, policy.levels[level].clearance)
    return base


@dataclass(frozen=True)
class Neck:
    width: float
    narrow: tuple
    full: tuple


def neck_down(pad, route, *, full_width, minimum, current_min=0, maximum=2, via=False, fits):
    """Return a legal exit from the pad edge to a via or full-width copper.

    ``fits(points, width)`` checks the copper with the electrical and zone
    rules applicable to that piece, including endpoint caps.
    """
    path = LineString(route)
    if path.length == 0 or fits(route, full_width):
        return None
    width = max(minimum, current_min)
    corners = list(pad.minimum_rotated_rectangle.exterior.coords)
    pad_width = min(math.dist(a, b) for a, b in zip(corners, corners[1:]))
    if width > pad_width or width >= full_width:
        return None
    intersections = path.intersection(pad.boundary)
    ends = [point for point in getattr(intersections, "geoms", (intersections,)) if isinstance(point, Point)]
    if not ends or not pad.covers(Point(route[0])) or pad.covers(Point(route[-1])):
        return None
    start = max(path.project(point) for point in ends)
    end = min(start + maximum, path.length)
    if end <= start:
        return None
    # Any full-width continuation contains the copper of this thinner exit.
    # Reject blocked rays before testing multiple transition points on them.
    if not fits(tuple(substring(path, start, path.length).coords), width):
        return None
    # Try the first legal return to the class width, at 0.025 mm resolution.
    # Always also test the exact length cap and the actual arrival at a via.
    count = math.ceil((end - start) / .025)

    def position(step):
        return min(start + step * .025, end)

    lo, hi = 1, count
    while lo < hi:
        mid = (lo + hi) // 2
        suffix = tuple(substring(path, position(mid), path.length).coords)
        if fits(suffix, full_width):
            hi = mid
        else:
            lo = mid + 1
    cut = position(lo)
    narrow = tuple(substring(path, start, cut).coords)
    if cut == path.length:
        return Neck(width, narrow, ()) if via else None
    full = tuple(substring(path, cut, path.length).coords)
    if fits(full, full_width):
        return Neck(width, narrow, full)
    return None


@dataclass
class Escalation:
    maximum: int
    stall_limit: int
    level: int = 0
    stalled: int = 0
    best: tuple[int, int] | None = None

    def round_finished(self, valid, overflowing, remaining):
        score = valid, -overflowing
        if self.best is None or score > self.best:
            self.best, self.stalled = score, 0
        else:
            self.stalled += 1
        if remaining and self.stalled >= self.stall_limit and self.level < self.maximum:
            self.level += 1
            self.stalled = 0
            return self.level
        return None


class ZoneTracker:
    """Keep routing state and only change the caps of existing covered gates."""

    def __init__(self, policy, failed_pads):
        self.policy = policy
        self.failed_pads = set(failed_pads)
        self.progress = Escalation(policy.maximum, policy.stall_limit)
        self.hot = Counter()
        self.fanout_pending = False
        self.regions = {}
        self.connected = set()
        self.critical = set()

    def _regional(self, ctx, overflow):
        from weaveengine._core import region_round
        board = ctx.board
        runtime = getattr(ctx.search_observer, "runtime", None)
        current = (runtime.commands.get(("region_contacts", ctx.variant), self.connected)
                   if runtime is not None else self.connected)
        gains = current - self.connected
        self.connected = current
        pads = {pad.pad_id: pad for pad in board.pads}
        blocked = self.failed_pads - current
        for w in ctx.unrouted:
            c = ctx.conns[w]
            blocked.update((c.src, c.dst))
        sites = [(pads[i].centre, pads[i], None) for i in sorted(blocked) if i in pads]
        sites.extend((layer.pmap.edge_mid_list[e], layer, e) for layer, e in overflow)
        previous = list(getattr(board, "_local_zones", ()))
        floors = {z.reason: z.level for z in previous if z.reason.startswith("pad:")}
        self.critical = {i for i in blocked if f"pad:{i}" in floors}
        pitch = 2 * (self.policy.neck_reach + ZONE_MARGIN)
        self.regions, changes = region_round(self.regions, [
            (point, floors.get(f"pad:{item.pad_id}", 0) if e is None else 0)
            for point, item, e in sites], [pads[i].centre for i in gains if i in pads],
            pitch, self.progress.maximum)
        self.progress.level = min((v[0] for v in self.regions.values()), default=self.progress.maximum)
        if not changes:
            return False
        zones = {(z.layer, z.reason, z.area.bounds): z for z in previous}
        for cell, level, indices in changes:
            for i in indices:
                point, item, e = sites[i]
                if e is None:
                    self.critical.add(item.pad_id)
                    area = item.shape.buffer(self.policy.neck_reach + ZONE_MARGIN)
                    layers = [layer.index for layer in ctx.layers if item.on(layer.index)]
                    reason = f"pad:{item.pad_id}"
                else:
                    area = self._edge(item, e).buffer(ZONE_MARGIN)
                    layers = [item.index]
                    reason = f"gate:{e}"
                for li in layers:
                    key = li, reason, area.bounds
                    if key not in zones or zones[key].level < level:
                        zones[key] = Zone(li, area, level, reason)
            if ctx.events is not None:
                ctx.events(dict(type="relaxation_level", variant=ctx.variant, round=ctx.rounds,
                                level=LEVEL_NAMES[level], region=cell, blocked=len(indices),
                                reason="local_stall", zones=len(zones)))
        board._local_zones = list(zones.values())
        self.fanout_pending = True
        self._capacity(ctx)
        self.update_free_space(ctx)
        for wire in ctx.unrouted:
            ctx.conns[wire].dead = False
        return True

    def round_finished(self, ctx):
        overflow = [(layer, int(edge)) for layer in ctx.layers for edge in layer.state.overflowed_gates()]
        if getattr(ctx.board, "_regional_auto", False):
            return self._regional(ctx, overflow)
        present = {(layer.index, edge) for layer, edge in overflow}
        self.hot = Counter({key: self.hot[key] + 1 for key in present})
        valid = self.validated(ctx)
        level = self.progress.round_finished(valid, len(overflow), len(ctx.unrouted))
        if level is None:
            return False
        board = ctx.board
        zones = list(getattr(board, "_local_zones", ()))
        for pad in board.pads:
            if pad.pad_id in self.failed_pads:
                for layer in ctx.layers:
                    if pad.on(layer.index):
                        area = pad.shape.buffer(self.policy.neck_reach + ZONE_MARGIN)
                        zones.append(Zone(layer.index, area, level, f"pad:{pad.pad_id}"))
        prices = sorted(layer.state.hist[e] for layer, e in overflow if layer.state.hist[e] > 0)
        high = prices[len(prices) // 2] if prices else math.inf
        for layer, edge in overflow:
            if self.hot[(layer.index, edge)] >= 2 and layer.state.hist[edge] >= high:
                line = self._edge(layer, edge)
                zones.append(Zone(layer.index, line.buffer(ZONE_MARGIN), level, f"gate:{edge}"))
        if len(zones) == len(getattr(board, "_local_zones", ())):
            return False
        board._local_zones = zones
        self.fanout_pending = True
        self._capacity(ctx)
        self.update_free_space(ctx)
        for wire in ctx.unrouted:
            conn = ctx.conns[wire]
            if conn.src in self.failed_pads or conn.dst in self.failed_pads:
                conn.dead = False
        if ctx.events is not None:
            ctx.events(dict(type="relaxation_level", variant=ctx.variant, round=ctx.rounds,
                            level=LEVEL_NAMES[level], zones=len(zones)))
        return True

    @staticmethod
    def validated(ctx):
        observer = ctx.search_observer
        if observer is not None and getattr(observer, "runtime", None) is not None:
            return observer.runtime.commands.get(("local_validated", ctx.variant), 0)
        return 0

    @staticmethod
    def _edge(layer, edge):
        a, b = layer.pmap.edge_v_list[edge]
        return LineString((layer.pmap.vxy[a], layer.pmap.vxy[b]))

    def _capacity(self, ctx):
        board = ctx.board
        from weaveengine.topo.planar_map import WALL_EDGE
        for layer in ctx.layers:
            keep = [zone for zone in board._local_zones if zone.layer == layer.index]
            if not keep:
                continue
            tree = shapely.STRtree([zone.area for zone in keep])
            geometries = [self._edge(layer, i) for i in range(layer.pmap.num_edges)]
            edges, occupants = tree.query(geometries, predicate="covered_by")
            for edge, index in zip(edges, occupants):
                if layer.pmap.edge_kind[edge] == WALL_EDGE:
                    continue
                clearance = self.policy.levels[keep[index].level].clearance
                pitch = board.rules.base_width + min(clearance, board.rules.clearance)
                capacity = layer.pmap.edge_width[edge] / pitch + 1.0
                layer.state.cap[edge] = max(layer.state.cap[edge], capacity)

    @staticmethod
    def update_free_space(ctx):
        from weaveengine.geom.inflate import regional_free
        for layer in ctx.layers:
            if any(zone.layer == layer.index for zone in ctx.board._local_zones):
                free, pads = regional_free(ctx.board, layer.index, ctx.board._local_zones)
                layer.pmap.free_space.free = free
                layer.pmap.free_space.inflated_pads = pads
                layer.pmap.__dict__.pop("_free_prepared", None)
        ctx._legal = None


def zone_report(board):
    from dataclasses import asdict
    policy = getattr(board, "_local_rules", None)
    if policy is None:
        return []
    return [dict(layer=board.layers[zone.layer], level=LEVEL_NAMES[zone.level], index=zone.level,
                 geometry=zone.area.wkt, reason=zone.reason, rules=asdict(policy.levels[zone.level]))
            for zone in getattr(board, "_local_zones", ())]


def size_vias(board, vias):
    """Apply zone sizes to generated vias whose complete copper overlaps the zone."""
    from weaveengine.board import circle_polygon
    zones = getattr(board, "_local_zones", ())
    if not zones:
        return vias
    sized = []
    for via in vias:
        level = max((zone.level for zone in zones if zone.area.covers(via.shape)), default=0)
        if level:
            local = board._local_rules.levels[level]
            r = local.via_diameter / 2
            if (via.radius is not None and r <= via.radius and local.via_drill <= board.rules.via_drill
                    and (r, local.via_drill) != (via.radius, board.rules.via_drill)):
                required = max(via.clearance, board.rules.electrical_hole_clearance - local.via_annulus)
                via = replace(via, shape=circle_polygon(*via.centre, r), radius=r,
                              drill=local.via_drill, clearance=required)
        sized.append(via)
    return sized


def rescue_fanout(result, tracker, *, reach, check):
    """Offer a local fanout candidate around copper already drawn in the checkpoint."""
    if not tracker.fanout_pending or not tracker.failed_pads:
        return
    tracker.fanout_pending = False
    return retry_pads(result, tracker.failed_pads, tracker.policy, reach, check)


def retry_pads(result, targets, policy, reach, check):
    from weaveengine.plan.fanout import fanout
    board = copy(result.board)
    pads = {pad.pad_id: pad for pad in board.pads}
    pads.update((pad.pad_id, pad) for pad in result.vias)
    board.pads = list(pads.values())
    audit = []
    vias, stubs, _ = fanout(board, result.polylines, result.wire_net, result.wire_layer,
                           reach=reach, check=check, priority=True, audit=audit, local_rules=policy,
                           only_pads=targets, stats=result.stats)
    if not stubs:
        return 0
    wire = max([*result.connections, *result.polylines, *result.stats.get("checkpoint_roots", {})], default=0) + 1
    result.vias.extend(vias)
    result.stats.setdefault("fanout_wires", []).extend(range(wire, wire + len(stubs)))
    for index, (net, layer, points) in enumerate(stubs, wire):
        result.polylines[index], result.wire_net[index], result.wire_layer[index] = points, net, layer
    for row in audit:
        if "neck" in row:
            result.stats.setdefault("local_necks", {})[wire + row["stub"]] = dict(
                row["neck"], pad=row["pad"], name=row["name"], net=row["net"])
    result.stats.update(vias=len(result.vias), wires=len(result.polylines),
                        fanout=result.stats.get("fanout", 0) + len(vias))
    return len(stubs)
