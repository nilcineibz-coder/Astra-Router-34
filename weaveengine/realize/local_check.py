"""Incremental physical checks for edits to EasyEDA copper."""
from collections import defaultdict
from dataclasses import dataclass
from math import floor

import shapely
from shapely.geometry import LineString, Point
from shapely.ops import polygonize, unary_union

from weaveengine.board import NATIVE_COPPER_EPS, drawn_width
from weaveengine.io.dsn import UNIT_MM
from weaveengine.io.ses import teardrop_tracks

TOL = 1e-3  # slightly inside the SES audit's 1.1 micron allowance


@dataclass(frozen=True)
class Copper:
    key: tuple
    layer: int
    net: int
    shape: object
    line: object = None
    width: float = 0.0
    clearance: float = 0.0
    keepout: bool = False
    centre: object = None
    radius: float = 0.0


class LocalCheck:
    """Uniform grid; updates replace just the entries of the edited trace."""
    cell = 2.0

    def __init__(self, result, want=None, design=None):
        from weaveengine.execution import fixed_fanout_ids

        self.fixed_stubs = fixed_fanout_ids(result, "stub")
        self.result = result
        self.board = result.board
        self.regional = bool(getattr(self.board, "_local_zones", ()))
        self.rules = self.board.rules
        self.clearance, self.edge = want or (
            self.rules.clearance, self.rules.edge_clearance if self.rules.edge_clearance is not None else self.rules.clearance)
        self.copper_tol = NATIVE_COPPER_EPS if self.board.native_easyeda else TOL
        if self.board.native_easyeda:
            self.clearance = max(self.clearance, self.rules.electrical_clearance)
        self.factor = design.resolution / UNIT_MM[design.unit.lower()] if design is not None else None
        self.outline = self.board.outline.buffer(1e-6)
        shapely.prepare(self.outline)
        self.boundary = self.board.outline.boundary
        self.grid = defaultdict(dict)
        self.entries = {}
        self.max_gap = self.clearance
        diameters = [float(shape[2]) * UNIT_MM[design.unit.lower()] for shape in design.via_shapes
                     if shape[0] == "circle"] if design is not None else []
        self.via_radius = self.rounded(max(diameters, default=self.rules.via_diameter)) / 2
        layers = range(len(self.board.layers) + len(self.board.unrouted))
        for pad in [*(p for p in self.board.pads if not p.is_via), *result.vias]:
            point = self.xy(pad.centre) if pad.is_via else pad.centre
            radius = (self.rounded(2 * pad.radius) / 2 if pad.is_via and pad.drill is not None else
                      self.via_radius if pad.is_via else pad.radius)
            shape = Point(point).buffer(radius, quad_segs=32) if radius else pad.shape
            for layer in layers:
                if pad.on(layer):
                    self.put(Copper(("via" if pad.is_via else "pad", pad.pad_id, layer), layer, pad.net_id,
                                    shape, centre=Point(point) if self.board.native_easyeda and radius else None,
                                    radius=radius if self.board.native_easyeda and radius else 0.,
                                    clearance=(max(pad.clearance, self.rules.via_clearance)
                                                      if pad.is_via and pad.drill is not None else
                                                      self.rules.via_clearance if pad.is_via else pad.clearance)))
        for i, item in enumerate(self.board.obstacles):
            for layer in layers:
                if item.on(layer):
                    self.put(Copper(("fixed", i, layer), layer, item.net_id, item.shape, clearance=item.clearance,
                                    keepout=item.net_id < 0 and not item.copper))
        for wire, points in result.polylines.items():
            trace = self.trace(wire, points)
            if trace is not None:
                self.put(trace)
            for i, poly in enumerate(result.teardrops.get(wire, ())):
                for j, (width, a, b) in enumerate(teardrop_tracks(poly, self.rules.drawn(result.wire_net[wire]))):
                    drop = self.track(("drop", wire, i, j), result.wire_layer[wire], result.wire_net[wire], [a, b], width)
                    if drop is not None:
                        self.put(drop)

    def rounded(self, n):
        return round(n * self.factor) / self.factor if self.factor else n

    def xy(self, point):
        return tuple(map(self.rounded, point))

    def track(self, key, layer, net, points, width):
        points = [self.xy(p) for p in points]
        if len(set(points)) < 2:
            return None
        width = self.rounded(width)
        line = LineString(points)
        return Copper(key, layer, net, line.buffer(width / 2, quad_segs=16), line, width)

    def trace(self, wire, points, width=None):
        net = self.result.wire_net[wire]
        if width is None:
            width = drawn_width(self.board, net, wire, getattr(self.result, "stats", {}))
        return self.track(("trace", wire), self.result.wire_layer[wire], net, points, width)

    def cells(self, layer, shape, radius=0.0):
        x0, y0, x1, y1 = shape.bounds
        for i in range(floor((x0 - radius) / self.cell), floor((x1 + radius) / self.cell) + 1):
            for j in range(floor((y0 - radius) / self.cell), floor((y1 + radius) / self.cell) + 1):
                yield layer, i, j

    def put(self, item):
        self.remove(item.key)
        self.entries[item.key] = item
        self.max_gap = max(self.max_gap, item.clearance)
        for cell in self.cells(item.layer, item.shape):
            self.grid[cell][item.key] = item

    def remove(self, key):
        item = self.entries.pop(key, None)
        if item is not None:
            for cell in self.cells(item.layer, item.shape):
                del self.grid[cell][key]
                if not self.grid[cell]:
                    del self.grid[cell]

    def nearby(self, layer, shape, radius=0.0):
        items = {}
        for cell in self.cells(layer, shape, radius):
            items.update(self.grid.get(cell, {}))
        return items.values()

    def allows_copper(self, item, neighbors=None):
        if not self.outline.covers(item.shape):
            return False
        if item.line is not None:
            minimum = (self.rules.drawn(item.net) if self.rules.protect_class_widths else
                       min(self.rules.width(item.net), self.rules.min_width or float("inf")))
            if item.width < minimum - 1e-6 or not self.board.can_route(item.net, item.layer):
                return False
            if item.line.distance(self.boundary) - item.width / 2 < self.edge - TOL:
                return False
        elif item.shape.distance(self.boundary) < self.edge - TOL:
            return False
        from weaveengine.board import width_violation
        if item.line is not None and width_violation(self.board,item.layer,item.line,item.width,item.width/2):
            return False
        if neighbors is None:
            neighbors = self.nearby(item.layer, item.shape, max(self.max_gap, item.clearance))
        for other in neighbors:
            if item.key == other.key:
                continue
            if other.keepout:
                if (item.key[0]=="via" and other.key[0]=="fixed"
                        and getattr(self.board.obstacles[other.key[1]],"track_region",False)):
                    continue
                if (item.shape.intersects(other.shape) if item.line is None else
                        item.line.distance(other.shape) - item.width / 2 < -TOL):
                    return False
            elif other.net != item.net:
                a = item.line if item.line is not None else item.centre if item.centre is not None else item.shape
                b = other.line if other.line is not None else other.centre if other.centre is not None else other.shape
                gap = a.distance(b) - (item.width + other.width) / 2 - item.radius - other.radius
                base = self.clearance
                if self.regional and item.line is not None and other.key[0] != "via" and gap < base - self.copper_tol:
                    from weaveengine.plan.local_rules import copper_clearance
                    base = copper_clearance(self.board, item.layer, item.shape, other.shape, base)
                if gap < max(base, other.clearance, item.clearance) - self.copper_tol:
                    return False
        return True

    def allows_via(self, pad):
        """Check a through via against copper and the other generated drills."""
        x, y = self.xy(pad.centre)
        radius = self.via_radius
        shape = Point(x, y).buffer(radius, quad_segs=32)
        if any(shape.intersects(area) for area in self.board.no_via):
            return False
        pitch = self.rules.via_drill_pitch
        for layer in range(len(self.board.layers) + len(self.board.unrouted)):
            item = Copper(("via", pad.pad_id, layer), layer, pad.net_id, shape, clearance=self.rules.via_clearance,
                          centre=Point(x, y) if self.board.native_easyeda else None,
                          radius=radius if self.board.native_easyeda else 0.)
            neighbors = list(self.nearby(layer, shape, max(self.max_gap, pitch)))
            if not self.allows_copper(item, neighbors):
                return False
            if pitch and any(other.key[0] == "via" and other.key != item.key
                             and Point(x, y).distance(other.shape.centroid) < pitch - 1e-6 for other in neighbors):
                return False
        return True

    def allows_trace(self, wire, points, *, moved_end=False, width=None):
        if wire in self.fixed_stubs:
            return False
        old = self.entries.get(("trace", wire))
        new = self.trace(wire, points, width)
        if new is None or old is None or not self.allows_copper(new):
            return False
        if not moved_end and (old.line.coords[0] != new.line.coords[0] or old.line.coords[-1] != new.line.coords[-1]):
            return False
        a, b = list(old.line.coords), list(new.line.coords)
        first, last = 0, 0
        while min(len(a), len(b)) - first > 2 and a[first:first + 2] == b[first:first + 2]:
            first += 1
        while min(len(a), len(b)) - first - last > 2 and a[-2-last:len(a)-last] == b[-2-last:len(b)-last]:
            last += 1
        a, b = a[first:len(a)-last], b[first:len(b)-last]
        border = LineString([*a, *reversed(b), a[0]])
        sweep = unary_union(list(polygonize(unary_union(border))))
        if not sweep.is_empty and any(o.key != old.key and o.net != old.net and sweep.intersects(o.shape)
                                      for o in self.nearby(old.layer, sweep)):
            return False
        changed = old.shape.symmetric_difference(new.shape)
        for other in self.nearby(old.layer, changed) if not changed.is_empty else ():
            if other.key != old.key and other.net == old.net and changed.intersects(other.shape):
                if old.shape.intersects(other.shape) != new.shape.intersects(other.shape):
                    return False
        return True

    def update_trace(self, wire, points, width=None):
        item = self.trace(wire, points, width)
        if item is not None:
            self.put(item)

    def redundant(self, wire):
        if wire in self.fixed_stubs:
            return False
        old = self.entries.get(("trace", wire))
        if old is None:
            return False
        neighbors = [o for o in self.nearby(old.layer, old.shape) if o.key != old.key and o.net == old.net
                     and old.shape.intersects(o.shape)]
        joined = unary_union([o.shape for o in neighbors])
        if joined.covers(old.shape):
            return True
        return old.net not in self.board.plane_nets and (not neighbors or joined.geom_type == "Polygon")
