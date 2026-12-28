"""Bridge physically checked fanout alternatives and signal escape witnesses to Rust."""
from collections import defaultdict
from dataclasses import dataclass
import math

import numpy as np
import shapely
from shapely.geometry import LineString, Point
from shapely.ops import nearest_points


@dataclass(frozen=True)
class Option:
    pad: object
    layer: int
    reason: str
    point: tuple
    stub: object
    via: object = None
    radius: float = 0.
    drill: float = 0.
    via_keep: float = 0.
    neck: object = None


class JointFanout:
    def __init__(self, board, lonely, reach, select):
        self.board = board
        self.select = select
        signals = board.nets()
        self.planes, self.signals = set(), {}
        nearby = [p for p in board.pads if not p.is_via and (p.net_id in signals or p.net_id in board.plane_nets)]
        tree = shapely.STRtree([p.shape for p in nearby])
        lonely_ids = {p.pad_id for p in lonely}
        for pad in lonely:
            distance = 2 * (reach + board.rules.via_diameter) + board.rules.clearance
            for other_index in tree.query(pad.shape, predicate="dwithin", distance=distance):
                other = nearby[other_index]
                if other.net_id == pad.net_id:
                    continue
                if other.net_id in signals or other.pad_id in lonely_ids:
                    self.planes.add(pad.pad_id)
                if other.net_id in signals:
                    self.signals[other.pad_id] = other
        self.options = []
        self.winners = {}
        self.reserved = None
        self.holes = None
        self.released = set()

    def shared_sites(self, pads, distance):
        """Pass existing physical via positions to the inserter to validate each other branch."""
        sites = [opt for opt in self.options if opt.via is not None]
        if not sites:
            return {}
        tree = shapely.STRtree([Point(opt.point) for opt in sites])
        by_pad = {}
        for pad in pads:
            if pad.pad_id not in self.planes:
                continue
            nearby = tree.query(pad.shape, predicate="dwithin", distance=distance)
            own = {sites[i].point for i in nearby if sites[i].pad.pad_id == pad.pad_id}
            neighbours = {sites[i].point for i in nearby if sites[i].pad.net_id == pad.net_id} - own
            if neighbours:
                by_pad[pad.pad_id] = sorted(neighbours, key=lambda pt: (math.dist(pt, pad.centre), pt))[:8]
        return by_pad

    def signal_exits(self, clear, inside, margin, check):
        board = self.board
        for pad in self.signals.values():
            if check:
                check()
            width = board.rules.drawn(pad.net_id)
            distance = max(2 * width, board.rules.via_diameter + board.rules.clearance)
            centre = pad.shape.representative_point()
            x0, y0, x1, y1 = pad.shape.bounds
            radius = math.hypot(x1 - x0, y1 - y0) + distance
            for direction in range(8):
                angle = direction * math.pi / 4
                dx, dy = math.cos(angle), math.sin(angle)
                far = Point(centre.x + radius * dx, centre.y + radius * dy)
                ray = LineString((centre, far))
                edge = nearest_points(pad.shape.intersection(ray), far)[0]
                end = (edge.x + distance * dx, edge.y + distance * dy)
                strip = LineString((centre, end)).buffer(width / 2, quad_segs=16)
                if not inside.contains(strip) or (margin is not None and strip.difference(pad.shape).intersects(margin)):
                    continue
                for layer in range(len(board.layers)):
                    if pad.on(layer) and board.can_route(pad.net_id, layer) and clear(strip, pad.net_id, layer, board.rules.clearance):
                        self.options.append(Option(pad, layer, "signal_exit", end, strip))

    def choose(self):
        if not self.options:
            return
        # GEOS checks the very shapes later inserted as copper. A via spans all
        # layers; a stub and a signal exit occupy only their own copper layer.
        rules = self.board.rules
        geometry, layers, owners, asks = [], [], [], []
        choices = defaultdict(list)
        for i, opt in enumerate(self.options):
            choices[(opt.pad.pad_id, opt.reason == "signal_exit")].append(i)
            geometry.append(opt.stub)
            layers.append(opt.layer)
            owners.append(i)
            asks.append(rules.clearance)
            if opt.via is not None:
                geometry.append(opt.via)
                layers.append(-1)
                owners.append(i)
                asks.append(opt.via_keep)
        geometry = np.asarray(geometry, dtype=object)
        owners, layers, asks = np.asarray(owners), np.asarray(layers), np.asarray(asks)
        ids = np.array([opt.pad.pad_id for opt in self.options])
        nets = np.array([opt.pad.net_id for opt in self.options])
        signals = np.array([opt.reason == "signal_exit" for opt in self.options])
        left, right = shapely.STRtree(geometry).query(geometry, predicate="dwithin", distance=max(asks.max(), rules.via_drill_pitch))
        a, b = owners[left], owners[right]
        mask = ((a < b) & (ids[a] != ids[b]) & ~(signals[a] & signals[b]) &
                ((layers[left] == -1) | (layers[right] == -1) | (layers[left] == layers[right])))
        left, right, a, b = left[mask], right[mask], a[mask], b[mask]
        separation = shapely.distance(geometry[left], geometry[right])
        blocked = (nets[a] != nets[b]) & (separation < np.maximum(asks[left], asks[right]) - 1e-9)
        via_pair = (layers[left] == -1) & (layers[right] == -1)
        if via_pair.any():
            x, y = a[via_pair], b[via_pair]
            points = np.asarray([opt.point for opt in self.options])
            pitch = np.asarray([opt.drill for opt in self.options])
            radii = np.asarray([opt.radius for opt in self.options])
            allowed = (pitch[x] + pitch[y]) / 2 + rules.via_hole_spacing if rules.via_drill_pitch else radii[x] + radii[y]
            gap = np.linalg.norm(points[x] - points[y], axis=1)
            same_via = (nets[x] == nets[y]) & (gap == 0) & (pitch[x] == pitch[y]) & (radii[x] == radii[y])
            blocked[via_pair] |= (gap < allowed - 1e-9) & ~same_via
        conflicts = sorted(set(zip(a[blocked].tolist(), b[blocked].tolist())))
        sites = {}
        site_ids = []
        for opt in self.options:
            key = (opt.pad.net_id, opt.point, opt.radius, opt.drill)
            site_ids.append(sites.setdefault(key, len(sites) + 1) if opt.via is not None else 0)
        selected = self.select([(p, signal, options) for (p, signal), options in choices.items()], conflicts, site_ids)
        if not selected:
            return
        self.winners = {self.options[i].pad.pad_id: self.options[i] for i in selected if not signals[i]}
        vias = [opt for opt in self.winners.values() if opt.via is not None]
        if vias:
            self.holes = (shapely.STRtree([Point(opt.point) for opt in vias]), vias)
        # Reserve a single choice per neighbour while the ordinary inserter
        # rechecks rules, shares vias, or uses its exhaustive fallback.
        chosen = np.isin(owners, selected)
        self.reserved = (shapely.STRtree(geometry[chosen]), layers[chosen], asks[chosen], owners[chosen], float(asks.max()))

    def blocked_hole(self, point, net, radius, drill):
        if self.holes is None:
            return None
        rules = self.board.rules
        tree, options = self.holes
        for j in tree.query(point, predicate="dwithin", distance=max(rules.via_drill_pitch, rules.via_diameter)):
            opt = options[j]
            if opt.pad.pad_id in self.released:
                continue
            gap = (drill + opt.drill) / 2 + rules.via_hole_spacing if rules.via_drill_pitch else radius + opt.radius
            separation = point.distance(tree.geometries[j])
            if separation == 0 and opt.pad.net_id == net and opt.radius == radius and opt.drill == drill:
                continue  # both checked branches can terminate on this one physical via
            if separation < gap - 1e-9:
                return opt
        return None

    def blocked(self, shape, net, layer, need):
        if self.reserved is None:
            return None
        tree, layers, asks, owners, widest = self.reserved
        for j in tree.query(shape, predicate="dwithin", distance=max(need, widest)):
            opt = self.options[owners[j]]
            if opt.pad.pad_id in self.released or opt.pad.net_id == net or layers[j] not in (-1, layer):
                continue
            if shape.distance(tree.geometries[j]) < max(need, asks[j]) - 1e-9:
                return opt
        return None
