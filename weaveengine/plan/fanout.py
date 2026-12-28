"""Vias that join pads to their net's plane (design 11.2).

A net with a copper plane (a pour, in KiCad a zone) is not routed as traces:
the plane joins its pads when the CAD tool fills it. A pad the plane does not
reach, because the plane is on another layer (an inner ground plane, the
ground pour on the back of a two-layer board) or does not extend to it, stays
unconnected unless something takes it there. Once the board is routed, each
such pad gets a via beside it where a via may stand among everything else
(pads, keepouts, the traces and vias of other nets, on every layer) and lands
inside a plane of its net, joined to the pad by a short straight trace that
keeps its clearances too; or it shares a via of its net placed close by.
Done after routing, it never takes room a trace needed; a pad with no such
place is left as it was, and named. Fixed copper of the net counts as the
net's: a pad a locked trace already joins to a locked via in the plane needs
nothing, and a locked via in the plane close by is shared like a new one.
"""
import math

import numpy as np
import shapely
import shapely.ops
from shapely.geometry import LineString, Point

from weaveengine.board import Board, Pad, circle_polygon, drawn_width

DIRECTIONS = 24    # rays round a pad a via is tried along
REACH = 2.0        # mm beyond the pad a via is looked for
STEP = 0.1         # mm between the places tried along a ray
SHARE = 1.0        # mm: a via of the net this near the pad is joined to instead of a new one
GAP = 0.05         # mm between a pad and its via
HOLES = 0.25       # mm a via keeps from a through-hole pad or fixed via of its own net (drill to drill: KiCad's default minimum)
FILL = 0.25        # mm: a pour's fill is not narrower than this (KiCad's default zone minimum width)


def covered(board: Board, pad: Pad) -> bool:
    """Whether a plane of the pad's net reaches the pad on a layer it has copper on."""
    centre = Point(pad.centre)
    return any(net == pad.net_id and pad.on(layer) and shape.contains(centre) for net, layer, shape in board.pours)


def copper_layers(board, lines, wire_net, wire_layer, shapes=(), *, pads=None, stats=None):
    rules = board.rules
    keep = rules.apart(rules.via_clearance)
    every = len(board.layers) + len(board.unrouted)
    # Everything a via or a stub must keep clear of, per layer: (shape, net, what it asks; -2 = keepout).
    things: list[list] = [[] for _ in range(every)]
    for p in (board.pads if pads is None else pads):
        for i in range(every):
            if p.on(i):
                things[i].append((p.shape, p.net_id, keep if p.is_via else rules.apart(p.clearance)))
    for o in board.obstacles:
        for i in range(every):
            if o.on(i):
                things[i].append((o.shape, o.net_id if (o.copper or o.net_id >= 0) else -2, rules.apart(o.clearance)))
    for w, line in lines.items():
        if len(line) >= 2 and w in wire_layer:
            net = wire_net[w]
            width = drawn_width(board, net, w, stats or {})
            things[wire_layer[w]].append((LineString(line).buffer(width / 2.0, quad_segs=4), net, rules.clearance))
    for shape, net, layer in shapes:
        things[layer].append((shape, net, rules.clearance))
    return things


class FillGeometry:
    def __init__(self, board, things, trees=None):
        rules = board.rules
        edge = rules.clearance if rules.edge_clearance is None else rules.edge_clearance
        self.inside = board.outline.buffer(-edge)
        self.track_regions = {id(o.shape) for o in board.obstacles if getattr(o,"track_region",False)}
        self.no_pour = getattr(board,"pour_keepouts",())
        self.things = things
        self.trees = trees if trees is not None else [shapely.STRtree([t[0] for t in ts]) if ts else None for ts in things]
        self.widest = max([rules.clearance, rules.apart(rules.via_clearance)] + [t[2] for ts in things for t in ts])
        self.buffered = {}

    def filled(self, shape, net, layer, exclusions=(), *, clip=False):
        tree = self.trees[layer]
        near = tree.query(shape, predicate="dwithin", distance=self.widest).tolist() if tree is not None else []
        held = list(exclusions)
        held.extend(g for at,g in self.no_pour if at==layer and shape.intersects(g))
        for i in near:
            geom, other, asks = self.things[layer][i]
            if other == net or id(geom) in self.track_regions:
                continue
            key = layer, i
            if key not in self.buffered:
                self.buffered[key] = geom.buffer(asks if other != -2 else 0.0, quad_segs=4)
            held.append(self.buffered[key])
        copper = shape.intersection(self.inside)
        if held:
            copper = copper.difference(shapely.union_all(held))
        opened = copper.buffer(-FILL / 2.0).buffer(FILL / 2.0)
        return opened.intersection(copper) if clip else opened


def estimated_fills(board, fill):
    """Fill competing EasyEDA outlines in priority order. Tied foreign pours
    leave disputed copper uncredited when the CAD order is ambiguous."""
    filled = [None] * len(board.pours)
    orders = [p[0] for p in board.pour_order] or [0] * len(filled)
    reserved = []
    clearance = board.rules.clearance
    for i in sorted(range(len(filled)), key=orders.__getitem__):
        net, layer, shape = board.pours[i]
        held = [copper for at, other, copper in reserved
                if at == layer and other != net and copper.intersects(shape)]
        if board.pour_order:
            held += [other_shape.buffer(clearance, quad_segs=4)
                     for j, (other, at, other_shape) in enumerate(board.pours)
                     if orders[j] == orders[i] and layer == at and net != other
                     and shape.distance(other_shape) <= clearance]
        copper = fill.filled(shape, net, layer, held, clip=True)
        filled[i] = (net, layer, copper)
        if not copper.is_empty:
            keepout = copper.buffer(clearance, quad_segs=4)
            shapely.prepare(keepout)
            reserved.append((layer, net, keepout))
    return filled


def fanout(board: Board, lines: dict, wire_net: dict, wire_layer: dict, shapes=(), *, check=None, reach=REACH,
           priority=False, audit=None, local_rules=None, only_pads=None, stats=None) -> tuple[list[Pad], list[tuple[int, int, list]], list[Pad]]:
    """For the routed ``board`` (its vias among its pads), its traces and other
    copper ``shapes`` (shape, net, layer: teardrops): the vias to add, the
    traces to add as (net, layer, points), and the pads that were left with no
    place for one."""
    priority = (priority or local_rules is not None) and board.native_easyeda and board.estimated_planes
    local_rules = local_rules if priority else None
    reach = reach if board.estimated_planes else REACH
    if local_rules is not None:
        reach = min(reach, REACH)
    share = min(reach, SHARE)
    rules = board.rules
    lonely = _lonely(board) if not board.estimated_planes else []
    if (not board.estimated_planes and not lonely) or not board.plane_nets:
        return [], [], []
    r = rules.via_diameter / 2.0
    keep = rules.apart(rules.via_clearance)  # what a via keeps from foreign copper
    edge = (rules.clearance if rules.edge_clearance is None else rules.edge_clearance)
    inside_via = board.outline.buffer(-(edge + r))
    margin_parts = [m.buffer(edge) for m in board.margin]
    margin = shapely.union_all(margin_parts) if margin_parts else None  # (KiCad holds copper off these too)
    no_via = shapely.union_all(board.no_via) if board.no_via else None  # (areas no via may touch)
    nlayers = len(board.layers)
    every = nlayers + len(board.unrouted)  # (a via goes through the layers left out of the routing too, and lands in their planes)
    things = copper_layers(board, lines, wire_net, wire_layer, shapes, stats=stats)
    through = {p.shape for p in board.pads if not p.is_via and (p.layers is None or len(p.layers) == nlayers > 1)}
    through |= {o.shape for o in board.obstacles if o.via}
    if priority:
        through |= {p.shape for p in board.pads if p.is_via}
    obstacle_names, obstacle_positions = {}, {}
    if priority and audit is not None:
        obstacle_names.update((id(p.shape), ("via" if p.is_via else "pad", p.name or str(p.pad_id))) for p in board.pads)
        obstacle_names.update((id(o.shape), ("via" if o.via else "obstacle", getattr(o, "native_id", None) or str(i)))
                              for i, o in enumerate(board.obstacles))
        obstacle_names.update((id(shape), ("edge_keepout", str(i))) for i, shape in enumerate(margin_parts))
        obstacle_names.update((id(shape), ("via_keepout", str(i))) for i, shape in enumerate(board.no_via))
    drill_gap = rules.via_hole_spacing if priority and rules.via_hole_spacing > 0 else HOLES
    trees = [shapely.STRtree([t[0] for t in ts]) if ts else None for ts in things]
    widest = max([keep, rules.clearance] + [t[2] for ts in things for t in ts])
    fill = FillGeometry(board, things, trees)
    if board.estimated_planes:
        effective = estimated_fills(board, fill)
        lonely = _lonely(board, effective)
    else:
        wanted = {p.net_id for p in lonely}
        effective = ((net, at, fill.filled(shape, net, at) if net in wanted else None)
                     for net, at, shape in board.pours)
    live_pads = []
    if board.estimated_planes and getattr(board, "_alternate_exits", False):
        isolated = {p.pad_id for p in lonely}
        live_pads = [p for p in board.pads if p.pad_id not in isolated and not p.is_via
                     and p.net_id in board.plane_nets]
    if only_pads is not None:
        lonely = [pad for pad in lonely if pad.pad_id in only_pads]
    pours: dict[int, list] = {}
    wanted = {p.net_id for p in lonely}
    for (net, at, shape), (_, _, copper) in zip(board.pours, effective):
        if net in wanted:
            landing = shape.buffer(-r)
            if board.estimated_planes:
                landing = landing.intersection(copper)
            pours.setdefault(net, []).append((at, copper, landing))

    preventive = local_rules is not None and getattr(board, "_regional_auto", False) and only_pads is None
    strict_orphan = False
    regional = local_rules is not None and (preventive or bool(getattr(board, "_local_zones", ())))
    joint = None
    if priority and only_pads is None and getattr(board, "_joint_fanout", True):
        try:
            from weaveengine._core import choose_fanout
        except ImportError:
            pass  # Pure Python installations use the existing sequential fanout.
        else:
            from weaveengine.plan.fanout_assignment import JointFanout, Option
            joint = JointFanout(board, lonely, reach, choose_fanout)
    if regional:
        from weaveengine.plan.local_rules import copper_clearance
        own_gaps = {p.shape: p.clearance for p in board.pads if not p.is_via}
        own_gaps.update((o.shape, o.clearance) for o in board.obstacles if not o.via)
        via_shapes = {p.shape for p in board.pads if p.is_via} | {o.shape for o in board.obstacles if o.via}

    def clear(shape, net: int, layer: int, need: float, drilled: bool = False, *, drill=None, reject=None) -> bool:
        """Whether ``shape`` (copper of ``net``) keeps ``need`` from everything foreign on ``layer``,
        and, if ``drilled`` (a via), ``HOLES`` from every through-hole pad and fixed via."""
        if joint is not None and (held := joint.blocked(shape, net, layer, need)) is not None:
            if reject is not None:
                rule = "signal_exit_reserved" if held.reason == "signal_exit" else "neighbour_fanout_reserved"
                reject(rule, layer, held.pad.shape, held.pad.net_id)
            return False
        tree = trees[layer]
        if tree is None:
            return True
        for i in tree.query(shape, predicate="dwithin", distance=max(widest + need, drill_gap)).tolist():
            other, other_net, asks = things[layer][i]
            if drill is not None and other in through and drill.distance(other) < drill_gap - 1e-9:
                if reject is not None:
                    reject("drill_to_drill", layer, other, other_net, drill.distance(other), drill_gap)
                return False
            if other_net == net:
                if drilled and drill is None and other in through and shape.distance(other) < HOLES - 1e-9:
                    if reject is not None:
                        reject("drill_to_drill", layer, other, other_net, shape.distance(other), HOLES)
                    return False  # (drill to drill, even within the net)
                continue
            if drilled and id(other) in fill.track_regions:
                continue
            if other_net == -2:
                if shape.intersects(other):
                    if reject is not None:
                        reject("keepout", layer, other, other_net)
                    return False
            else:
                gap = shape.distance(other)
                required = max(need, asks)
                if regional and not strict_orphan and not drilled and other not in via_shapes and gap < required - 1e-9:
                    own = own_gaps.get(other, 0.0)
                    required = max(copper_clearance(board, layer, shape, other, need),
                                   own + rules.margin if own > 0 else 0.0)
                if gap < required - 1e-9:
                    if reject is not None:
                        reject("copper_clearance", layer, other, other_net, gap, required)
                    return False
        return True

    fixed: dict[int, list] = {}  # net -> the centres of its fixed vias
    for o in board.obstacles:
        if o.via and o.net_id in wanted:
            fixed.setdefault(o.net_id, []).append((o.shape.centroid.x, o.shape.centroid.y))
    vias: list[Pad] = []
    traces: list[tuple[int, int, list]] = []
    left: list[Pad] = []
    next_id = max((p.pad_id for p in board.pads), default=-1) + 1
    landing_cache = {}
    buckets = {}
    drill_pitch = rules.via_drill_pitch
    cell = max(2 * r + keep, drill_pitch)
    def bucket(x, y):
        return math.floor(x / cell), math.floor(y / cell)

    if drill_pitch:
        for via in (p for p in board.pads if p.is_via):
            buckets.setdefault(bucket(*via.centre), []).append(via)

    pad_map = {p.pad_id: p for p in board.pads} if priority else {}
    owners = {pad_id: part for part in board.components for pad_id in part.pads} if priority else {}

    def record(pad, reason, *, via=None, stub=None, detail=None, rejections=(), neck=None):
        if audit is not None:
            row = dict(pad=pad.pad_id, name=pad.name, net=board.net_names.get(pad.net_id, str(pad.net_id)),
                       at=pad.centre, reason=reason)
            if via is not None:
                row["via"] = via
            if stub is not None:
                row["stub"] = stub
            if detail is not None:
                row["detail"] = detail
            if neck is not None:
                row["neck"] = neck
            if rejections:
                row["rejections"] = rejections
            elif priority and detail == "clearance_or_keepout":
                row["search_status"] = "no_sample_in_landing"
            audit.append(row)

    layer_names = [*board.layers, *board.unrouted]
    shared_candidates = {}
    def visits():
        if joint is not None and joint.planes:
            for pad in lonely:
                if pad.pad_id in joint.planes:
                    yield pad, "own"
            shared_candidates.update(joint.shared_sites(lonely, share + r))
            for pad in lonely:
                if pad.pad_id in shared_candidates:
                    yield pad, "shared"
            joint.signal_exits(clear, fill.inside, margin, check)
            joint.choose()
        for pad in lonely:
            if joint is not None:
                joint.released.add(pad.pad_id)
            yield pad, None

    for pad, sampling in visits():
        if check is not None:
            check()
        layer = next((i for i in range(nlayers) if pad.on(i) and board.can_route(pad.net_id, i)), None)
        if layer is None:
            if sampling:
                continue
            left.append(pad)
            record(pad, "unresolved", detail="layer_policy",
                   rejections=[dict(rule="layer_policy", allowed=[
                       layer_names[i] for i in range(nlayers) if board.can_route(pad.net_id, i)],
                       pad_layers=[layer_names[i] for i in range(every) if pad.on(i)])] if priority else ())
            continue
        rejections = [] if priority and audit is not None and not sampling else None

        def rejection(kind, point, anchor=None):
            if rejections is None:
                return None

            def record_rule(rule, layer=None, obj=None, other=None, actual=None, required=None):
                row = dict(at=point, item=kind, rule=rule)
                if anchor is not None:
                    row["anchor"] = anchor
                if layer is not None:
                    row["layer"] = layer_names[layer]
                if obj is not None:
                    key = id(obj)
                    category, name = obstacle_names.get(key, ("copper", None))
                    if key not in obstacle_positions:
                        obstacle_positions[key] = tuple(obj.centroid.coords[0])
                    row.update(object_type=category, object=name, object_at=obstacle_positions[key])
                    if other is not None:
                        row["net"] = board.net_names.get(other, str(other))
                if actual is not None:
                    row.update(actual_mm=actual, required_mm=required)
                rejections.append(row)

            return record_rule

        half = rules.drawn(pad.net_id) / 2.0
        allow_neck = False
        zone_level = 0
        if local_rules is not None and getattr(board, "_local_zones", ()):
            from weaveengine.plan.local_rules import level_inside
            zone_level = level_inside(board._local_zones, layer, pad.shape)
        local_radius, local_drill = r, rules.via_drill
        if zone_level:
            limit = local_rules.levels[zone_level]
            if limit.via_diameter <= 2 * r and limit.via_drill <= rules.via_drill:
                local_radius, local_drill = limit.via_diameter / 2, limit.via_drill

        def via_size(x, y):
            if strict_orphan or isinstance(getattr(board, "_orphan_attempts", {}).get(pad.pad_id), int):
                return local_radius, local_drill
            if local_radius != r or local_drill != rules.via_drill:
                full_size = circle_polygon(x, y, r)
                if level_inside(board._local_zones, layer, full_size) >= zone_level:
                    return local_radius, local_drill
            return r, rules.via_drill

        start = pad.centre
        landing = None
        if board.estimated_planes:
            key = pad.net_id, pad.layers
            if key not in landing_cache:
                domain = shapely.union_all([shape for at, _, shape in pours.get(pad.net_id, ()) if not pad.on(at)])
                domain = domain.intersection(inside_via)
                shapely.prepare(domain)
                landing_cache[key] = domain
            landing = landing_cache[key]

        pad_boundary = pad.shape.boundary if priority else None
        inset = pad.shape.buffer(-min(half / 2, 0.025)) if priority else None
        if priority and inset.is_empty:
            inset = pad.shape

        def stub_fits(points, width, reject, *, adaptive=False):
            stub = LineString(points).buffer(width / 2, quad_segs=64 if adaptive else (16 if priority else 4))
            from weaveengine.board import width_violation
            if width_violation(board,layer,stub,width):
                if reject is not None:
                    reject("region_width", layer)
                return False
            if not fill.inside.contains(stub):
                if reject is not None:
                    reject("edge_clearance", layer, actual=stub.distance(board.outline.boundary), required=edge)
                return False
            if margin is not None and stub.difference(pad.shape).intersects(margin):
                if reject is not None:
                    reject("edge_keepout", layer, next((part for part in margin_parts if stub.difference(pad.shape).intersects(part)), margin))
                return False
            return clear(stub, pad.net_id, layer, rules.clearance, reject=reject)

        alternate = None
        adapted = None
        def stub_anchor(x, y):
            point = (x, y)
            if adapted is not None:
                return adapted.narrow[0], adapted
            if alternate is not None:
                if point == alternate[-1] and stub_fits(alternate, 2 * half, rejection("stub", point, start)):
                    return start, None
                return None
            if local_rules is not None and pad.shape.distance(Point(point)) > reach:
                return None
            for anchor in _anchors(start, point, pad_boundary, inset) if priority else (start,):
                reject = rejection("stub", point, anchor)
                if not allow_neck:
                    if stub_fits((anchor, point), 2 * half, reject):
                        return anchor, None
                    continue
                from weaveengine.plan.local_rules import neck_down
                net = board.net_names.get(pad.net_id, str(pad.net_id))
                width = max(local_rules.minimum_width(net, layer, zone_level), rules.escape_widths.get(pad.net_id, 0.))
                neck = neck_down(pad.shape, (anchor, point), full_width=2 * half, minimum=width,
                                 maximum=local_rules.neck_reach, via=True,
                                 fits=lambda pts, w: stub_fits(pts, w, reject))
                if neck is not None and zone_level:
                    area = LineString(neck.narrow).buffer(neck.width / 2)
                    if level_inside(board._local_zones, layer, area) < zone_level:
                        continue
                if neck is not None:
                    return anchor, neck
            return None

        def stub_ok(x, y):
            return stub_anchor(x, y) is not None

        def add_stub(point, reason, via=None):
            a, neck = stub_anchor(*point)
            first = len(traces)
            if neck is None:
                sections = [(2 * half, alternate or [a, point])]
                details = None
            else:
                sections = [(neck.width, list(neck.narrow))]
                if neck.full:
                    sections.append((2 * half, list(neck.full)))
                rejected = next((row for row in rejections or () if row["item"] == "stub"
                                 and row["rule"] == "copper_clearance" and row.get("object")), None)
                details = dict(width_mm=neck.width, length_mm=LineString(neck.narrow).length,
                               layer=layer, at=neck.narrow[0], level=zone_level, blocker=rejected)
            for width, points in sections:
                traces.append((pad.net_id, layer, points))
                shape = LineString(points).buffer(width / 2, quad_segs=16 if priority else 4)
                things[layer].append((shape, pad.net_id, rules.clearance))
                if rejections is not None:
                    obstacle_names[id(shape)] = ("stub", pad.name or str(pad.pad_id))
            record(pad, reason, via=via, stub=first, neck=details)

        def lands(x: float, y: float) -> bool:
            """Whether a via there is inside a plane of the pad's net on a layer the pad has no copper on
            (a via into its own layer's plane joins nothing)."""
            if landing is not None:
                return shapely.contains_xy(landing, x, y)
            return any(not pad.on(at) and s.contains(Point(x, y)) for at, _, s in pours.get(pad.net_id, ()))

        # A via of its net close by, placed for another pad or fixed (a locked one that lands in the plane), is shared.
        near = [v.centre for v in vias if v.net_id == pad.net_id and pad.shape.distance(Point(v.centre)) - r <= share]
        near += [c for c in fixed.get(pad.net_id, ()) if pad.shape.distance(Point(c)) - r <= share and lands(*c)]
        shared = next((c for c in sorted(near, key=lambda c: math.dist(c, start)) if stub_ok(*c)), None)
        if shared is not None and not sampling:
            via_id = next((v.pad_id for v in vias if v.net_id == pad.net_id and v.centre == shared), None)
            add_stub(shared, "shared", via_id)
            trees[layer] = shapely.STRtree([t[0] for t in things[layer]])
            continue

        viable = {}
        def legal(x: float, y: float, *, hole_only=False) -> bool:
            reject = rejection("via", (x, y))
            point = Point(x, y)
            if not inside_via.contains(point):
                if reject is not None:
                    reject("edge_clearance", actual=point.distance(board.outline.boundary) - r, required=edge)
                return False
            if not lands(x, y):
                if reject is not None:
                    reject("plane_landing")
                return False
            radius, drill_size = via_size(x, y)
            reserved = joint.blocked_hole(point, pad.net_id, radius, drill_size) if joint is not None else None
            if reserved is not None:
                if reject is not None:
                    reject("neighbour_fanout_reserved", layer, reserved.pad.shape, reserved.pad.net_id)
                return False
            disc = circle_polygon(x, y, radius)
            if margin is not None and disc.intersects(margin):
                if reject is not None:
                    reject("edge_keepout", obj=next((part for part in margin_parts if disc.intersects(part)), margin))
                return False
            if no_via is not None and disc.intersects(no_via):
                if reject is not None:
                    reject("via_keepout", obj=next((part for part in board.no_via if disc.intersects(part)), no_via))
                return False
            neighbours = vias
            if landing is not None or drill_pitch:
                col, row = bucket(x, y)
                neighbours = (v for i in range(col - 1, col + 2) for j in range(row - 1, row + 2)
                              for v in buckets.get((i, j), ()))
            for v in neighbours:
                gap = math.dist((x, y), v.centre)
                other_radius = (v.radius or r) if regional else r
                between_drills = drill_pitch
                if regional and drill_pitch:
                    between_drills = (drill_size + (v.drill or rules.via_drill)) / 2 + drill_gap
                if v.net_id == pad.net_id:
                    copper_pitch = 0.0 if priority and drill_pitch else radius + other_radius
                else:
                    copper_pitch = radius + other_radius + keep
                if gap < max(between_drills, copper_pitch) - 1e-9:
                    if reject is not None:
                        is_drill = gap < between_drills - 1e-9
                        size = ((between_drills - drill_gap if regional else rules.via_drill) if is_drill
                                else radius + other_radius)
                        reject("drill_to_drill" if is_drill else "via_to_via_copper", obj=v.shape,
                               other=v.net_id, actual=gap - size,
                               required=(between_drills if is_drill else copper_pitch) - size)
                    return False
            if landing is not None and not priority:
                return stub_ok(x, y) and all(clear(disc, pad.net_id, i, keep, drilled=True) for i in range(every))
            # The hole of a fixed via or plated pad is contained in its
            # footprint. Use that conservative envelope, but the new via's
            # actual drill diameter and the active project/profile spacing.
            drill = circle_polygon(x, y, drill_size / 2) if priority and rules.via_hole_spacing > 0 else None
            via_keep = keep if drill_size == rules.via_drill and radius == r else max(
                keep, rules.apart(rules.electrical_hole_clearance - (radius - drill_size / 2)))
            if not all(clear(disc, pad.net_id, i, via_keep, drilled=True, drill=drill, reject=reject)
                       for i in range(every)):
                return False
            if hole_only:
                return True
            if not sampling and alternate is None and getattr(board, "_alternate_exits", False):
                viable[x, y] = None
            return stub_ok(x, y)

        def adaptive_options():
            if (local_rules is None or audit is None or pad.net_id not in rules.escape_widths
                    or rules.via_drill + 1e-6 < rules.electrical_via_drill
                    or rules.via_diameter + 1e-6 < rules.electrical_via_diameter):
                return
            from weaveengine._core import adaptive_escape
            from weaveengine.plan.local_rules import Neck, level_inside
            net = board.net_names.get(pad.net_id, str(pad.net_id))
            floor = max(local_rules.minimum_width(net, layer, zone_level), rules.escape_widths[pad.net_id])
            # Regional minima applying at the pad exit also constrain the search.
            from weaveengine._core import escape_floor
            floor = max(floor, escape_floor(floor, [
                low for at, region, low, _, _ in getattr(board, "width_regions", ())
                if at == layer and region.covers(pad.shape)]))
            def accept_path(points, width, contact):
                stroke = LineString(points).buffer(width / 2, quad_segs=16)
                if contact and not pad.shape.intersects(stroke.buffer(-.01)):
                    return False
                if zone_level and level_inside(board._local_zones, layer, stroke) < zone_level:
                    return False
                return stub_fits(points, width, None, adaptive=True)
            def accept_site(x, y):
                if check is not None:
                    check()
                return (pad.shape.distance(Point(x, y)) >= r + GAP - 1e-9
                        and legal(x, y, hole_only=True))
            rect = list(pad.shape.minimum_rotated_rectangle.exterior.coords)[:4]
            for width, narrow, full in adaptive_escape(
                    rect, floor, 2 * half, min(reach, local_rules.neck_reach), r,
                    GAP, STEP / 2, accept_site, accept_path):
                yield Neck(width, tuple(narrow), tuple(full))

        # A plane of its net on its own layer that stops short of it: a short trace into the plane, no via.
        def direct_stub(limit):
            for at, shape, _ in pours.get(pad.net_id, ()):
                if at == layer and pad.shape.distance(shape) <= limit:
                    inner = shape.buffer(-(half + GAP))
                    if not inner.is_empty:
                        q = shapely.ops.nearest_points(inner, Point(start))[0]
                        if pad.shape.distance(q) <= limit and stub_ok(q.x, q.y):
                            return q.x, q.y
            return None

        into = direct_stub(reach) if sampling != "shared" else None
        if sampling:
            def offer(point, reason, via):
                anchor, _ = stub_anchor(*point)
                stub = LineString((anchor, point)).buffer(half, quad_segs=16)
                if via:
                    radius, size = via_size(*point)
                    disc = circle_polygon(*point, radius)
                    space = max(keep, rules.apart(rules.electrical_hole_clearance - (radius - size / 2)))
                    joint.options.append(Option(pad, layer, reason, point, stub, disc, radius, size, space))
                else:
                    joint.options.append(Option(pad, layer, reason, point, stub))

            if sampling == "shared":
                for point in shared_candidates[pad.pad_id]:
                    if legal(*point):
                        offer(point, "fixed_via", True)
                continue
            if shared is not None:
                offer(shared, "shared", False)
            if into is not None:
                offer(into, "direct_stub", False)
            chosen = []
            separation = max(r + keep, drill_pitch / 2)
            def distinct(point):
                return all(math.dist(point, existing) >= separation for existing in chosen)
            for point in _dogbones(pad, owners.get(pad.pad_id), pad_map, layer, r, keep, drill_pitch):
                if (r + GAP - 1e-9 <= pad.shape.distance(Point(point)) <= reach + r
                        and distinct(point) and legal(*point)):
                    chosen.append(point)
                    offer(point, "dogbone", True)
            if len(chosen) < 5 and not landing.is_empty:
                samples = _fill_samples(pad, r, landing, reach, directions=16, step=max(r / 2, STEP))
                # Keep the near choices, then include candidates across the entire reach.
                indices = list(range(min(len(samples), 16)))
                if len(samples) > 16:
                    indices.extend(np.linspace(16, len(samples) - 1, min(len(samples) - 16, 64), dtype=int))
                for index in indices:
                    point = samples[index][2:]
                    if distinct(point) and legal(*point):
                        chosen.append(point)
                        offer(point, "fixed_via", True)
                        if len(chosen) == 5:
                            break
            if not chosen and shared is None and into is None:
                for neck in adaptive_options():
                    point = (neck.full or neck.narrow)[-1]
                    stub = LineString(neck.narrow).buffer(neck.width / 2, quad_segs=16)
                    if neck.full:
                        stub = stub.union(LineString(neck.full).buffer(half, quad_segs=16))
                    radius, size = via_size(*point)
                    space = max(keep, rules.apart(rules.electrical_hole_clearance - (radius - size / 2)))
                    joint.options.append(Option(pad, layer, "adaptive", point, stub,
                        circle_polygon(*point, radius), radius, size, space, neck))
            continue
        selected = joint.winners.get(pad.pad_id) if joint is not None else None
        if selected is not None and selected.neck is not None:
            neck = selected.neck
            if (stub_fits(neck.narrow, neck.width, None, adaptive=True)
                    and (not neck.full or stub_fits(neck.full, 2 * half, None, adaptive=True))):
                adapted = neck
            else:
                selected = None
        spot = (selected.point if selected is not None and selected.via is not None
                and legal(*selected.point) else None)
        if spot is None:
            adapted = None
        if into is not None and spot is None:
            add_stub(into, "direct_stub")
            trees[layer] = shapely.STRtree([t[0] for t in things[layer]])
            continue
        dogbone = bool(spot is not None and selected.reason == "dogbone")
        if priority and spot is None:
            part = owners.get(pad.pad_id)
            alternatives = _dogbones(pad, part, pad_map, layer, r, keep, drill_pitch)
            spot = None
            ranges = ((0, reach),) if local_rules is not None else ((0, reach), (reach, 2 * reach))
            for minimum, limit in ranges:
                spot = next((xy for xy in alternatives if r + max(GAP - 1e-9, minimum) <= pad.shape.distance(Point(xy)) <= limit + r
                             and legal(*xy)), None)
                dogbone = spot is not None
                if spot is None and not getattr(board, "_access_bom", False):
                    spot = _spot_in_fill(pad, r, landing, legal, limit, directions=48, step=STEP / 2,
                                         minimum=minimum)
                if spot is not None:
                    break
            if (spot is None and getattr(board, "_dynamic33", False)
                    and not getattr(board, "_access_bom", False) and not landing.is_empty):
                from weaveengine._core import escape_rings33
                # Use the ordinary full-width stub and via validators before any
                # authorised narrowing. Local reach limits still apply in stub_anchor.
                probes = escape_rings33(start, list(pad.shape.convex_hull.exterior.coords),
                                        reach / 4 if local_rules is not None else reach, r,
                                        rules.pitch, 2 * half, rules.trace_width)
                for probe in probes:
                    if check is not None:
                        check()
                    if pad.shape.distance(Point(probe)) >= r + GAP and legal(*probe):
                        spot = probe
                        dogbone = False
                        break
            if spot is None and local_rules is not None:
                adapted = next(adaptive_options(), None)
                if adapted is not None:
                    spot = (adapted.full or adapted.narrow)[-1]
            if spot is None and getattr(board, "_access_bom", False):
                continue
            if spot is None and local_rules is not None:
                allow_neck = True
                shared = next((c for c in sorted(near, key=lambda c: math.dist(c, start)) if stub_ok(*c)), None)
                if shared is not None:
                    via_id = next((v.pad_id for v in vias if v.net_id == pad.net_id and v.centre == shared), None)
                    add_stub(shared, "shared", via_id)
                    trees[layer] = shapely.STRtree([t[0] for t in things[layer]])
                    continue
                spot = next((xy for xy in alternatives if GAP + r - 1e-9 <= pad.shape.distance(Point(xy)) <= reach
                             and legal(*xy)), None)
                dogbone = spot is not None
                if spot is None:
                    spot = _spot_in_fill(pad, r, landing, legal, reach, directions=48, step=STEP / 2)
        elif not priority:
            spot = _spot(pad, r, legal) if landing is None else _spot_in_fill(pad, r, landing, legal, reach)
        if spot is None and landing is not None and getattr(board, "_alternate_exits", False):
            from weaveengine._core import escape_paths
            targets = list(near)
            for other in live_pads:
                if other.net_id == pad.net_id and other.on(layer) and other.shape.distance(Point(start)) <= reach:
                    q = shapely.ops.nearest_points(other.shape, Point(start))[0]
                    targets.append((q.x, q.y))
            for at, shape, _ in pours.get(pad.net_id, ()):
                if at == layer and pad.shape.distance(shape) <= reach:
                    inner = shape.buffer(-(half + GAP))
                    if not inner.is_empty:
                        q = shapely.ops.nearest_points(inner, Point(start))[0]
                        targets.append((q.x, q.y))
            for owner, at, points in traces:
                if owner == pad.net_id and at == layer:
                    q = shapely.ops.nearest_points(LineString(points), Point(start))[0]
                    targets.append((q.x, q.y))
            for alternate in escape_paths(start, targets, reach, True):
                if stub_ok(*alternate[-1]):
                    add_stub(alternate[-1], "direct_stub")
                    trees[layer] = shapely.STRtree([t[0] for t in things[layer]])
                    break
            else:
                alternate = None
            if alternate is not None:
                continue
            if not priority:
                viable = {tuple(row[2:]): None for row in _fill_samples(
                    pad, r, landing, reach, directions=24, step=STEP)}
            for alternate in escape_paths(start, list(viable), reach, not priority):
                if legal(*alternate[-1]):
                    spot = alternate[-1]
                    break
            else:
                alternate = None
        if spot is None and not sampling and getattr(board, "_orphan_fanout", False):
            from weaveengine._core import plane_fanout_search
            internal = shapely.union_all([s for at, _, s in pours.get(pad.net_id, ())
                                         if not pad.on(at) and layer_names[at] not in ("TopLayer", "BottomLayer")])
            attempts = board._orphan_attempts
            attempts[pad.pad_id] = "fora_do_plano"
            if not internal.is_empty and internal.distance(Point(start)) <= min(2.0, reach):
                strict_orphan = True
                previous_radius, previous_drill = local_radius, local_drill
                previous_rejections = rejections
                rejections = None

                def check_neck(path, level):
                    nonlocal alternate, local_radius, local_drill
                    alternate = path
                    if local_rules:
                        limits = local_rules.levels[level]
                        local_radius, local_drill = limits.via_diameter / 2, limits.via_drill
                    return not pad.shape.intersects(Point(path[-1])) and legal(*path[-1])

                try:
                    proposal, reason = plane_fanout_search(start, min(2.0, reach), .1,
                        local_rules.maximum if local_rules else 0,
                        lambda point: internal.contains(Point(point)), check_neck)
                    if proposal:
                        alternate, level = proposal
                        spot = alternate[-1]
                        attempts[pad.pad_id] = level
                    else:
                        alternate = None
                        attempts[pad.pad_id] = reason
                        local_radius, local_drill = previous_radius, previous_drill
                finally:
                    rejections = previous_rejections
                    strict_orphan = False
        if spot is None and preventive and not zone_level and local_rules.maximum and landing is not None:
            from weaveengine.plan.local_rules import Zone, ZONE_MARGIN, level_inside
            previous = getattr(board, "_local_zones", ())
            area = pad.shape.buffer(local_rules.neck_reach + ZONE_MARGIN)
            board._local_zones = [*previous, Zone(layer, area, 1, f"pad:{pad.pad_id}")]
            zone_level = 1
            limit = local_rules.levels[1]
            if limit.via_diameter <= 2 * r and limit.via_drill <= rules.via_drill:
                local_radius, local_drill = limit.via_diameter / 2, limit.via_drill
            allow_neck = True
            try:
                spot = _spot_in_fill(pad, r, landing, legal, reach, directions=16, step=max(r / 2, STEP))
            finally:
                if spot is None:
                    board._local_zones = previous
                    zone_level, local_radius, local_drill = 0, r, rules.via_drill
        if spot is None:
            into = direct_stub(2 * reach) if priority and local_rules is None else None
            if into is not None:
                add_stub(into, "direct_stub")
                trees[layer] = shapely.STRtree([t[0] for t in things[layer]])
                continue
            left.append(pad)
            maximum = (2 if priority and local_rules is None else 1) * reach
            detail = ("no_plane_landing" if landing is not None and landing.is_empty else
                      "beyond_reach" if landing is not None and pad.shape.distance(landing) > maximum + r
                      else "clearance_or_keepout")
            record(pad, "unresolved", detail=detail, rejections=rejections)
            continue
        radius, drill_size = via_size(*spot)
        via = Pad.circle(next_id, spot[0], spot[1], radius, pad.net_id, name=f"via{next_id}", is_via=True)
        if (radius, drill_size) != (r, rules.via_drill):
            via.drill = drill_size
            via.clearance = max(rules.via_clearance, rules.electrical_hole_clearance - (radius - drill_size / 2))
        via.fanout = True
        next_id += 1
        vias.append(via)
        if rejections is not None:
            obstacle_names[id(via.shape)] = ("via", via.name)
        if landing is not None or drill_pitch:
            buckets.setdefault(bucket(*spot), []).append(via)
        add_stub(spot, "adaptive" if adapted else ("dogbone" if dogbone else "fixed_via"), via.pad_id)
        # Later vias and stubs keep clear of this one and its stub.
        for i in range(every):
            things[i].append((via.shape, pad.net_id, max(keep, rules.apart(via.clearance))))
        trees = [shapely.STRtree([t[0] for t in ts]) if ts else None for ts in things]
    if audit is not None:
        selected = {row["pad"] for row in audit}
        for p in board.pads:
            if p.net_id in board.plane_nets and not p.is_via and p.pad_id not in selected:
                record(p, "already_connected")
    return vias, traces, left


def _anchors(centre, destination, boundary, inside):
    """Short stubs can enter an elongated or custom pad from its free edge."""
    edge = shapely.ops.nearest_points(boundary, Point(destination))[0]
    near = shapely.ops.nearest_points(inside, edge)[0]
    yield near.x, near.y
    # Small offsets allow the endpoint to move along a flat contact edge.
    for fraction in (-0.10, 0.10, -0.22, 0.22):
        if boundary.geom_type == "LineString":
            at = boundary.project(edge, normalized=True)
            q = boundary.interpolate((at + fraction) % 1, normalized=True)
            q = shapely.ops.nearest_points(inside, q)[0]
            yield q.x, q.y
    yield centre


def _dogbones(pad, part, pads, layer, radius, clearance, drill_pitch):
    if part is None:
        return ()
    cx, cy = pad.centre
    others = [pads[i] for i in part.pads if i in pads and i != pad.pad_id and pads[i].on(layer)]
    if not others:
        return ()
    nearest = min(others, key=lambda p: (math.dist(p.centre, pad.centre), p.pad_id))
    pitch = math.dist(pad.centre, nearest.centre)
    spacing = max(2 * radius + clearance, drill_pitch)
    if not 1e-9 < pitch < spacing:
        return ()
    ux, uy = ((nearest.centre[0] - cx) / pitch, (nearest.centre[1] - cy) / pitch)
    if ux < -1e-9 or (abs(ux) <= 1e-9 and uy < 0):
        ux, uy = -ux, -uy
    nx, ny = -uy, ux
    row = sorted((p.centre[0] * ux + p.centre[1] * uy, p.pad_id) for p in [pad, *others]
                 if abs((p.centre[0] - cx) * nx + (p.centre[1] - cy) * ny) < pitch * 0.15)
    parity = next(i for i, (_, key) in enumerate(row) if key == pad.pad_id) % 2
    if (cx - part.x) * nx + (cy - part.y) * ny < 0:
        nx, ny = -nx, -ny
    bounds = pad.shape.bounds
    offset = max((x - cx) * nx + (y - cy) * ny for x in (bounds[0], bounds[2])
                 for y in (bounds[1], bounds[3])) + radius + GAP
    stagger = math.sqrt(max(0., spacing ** 2 - pitch ** 2)) + STEP
    return tuple((cx + sign * nx * (offset + distance), cy + sign * ny * (offset + distance))
                 for sign in (1, -1) for distance in (parity * stagger, (1 - parity) * stagger))


def _lonely(board: Board, pours=None) -> list[Pad]:
    """The pads of plane nets no plane reaches, by itself or through copper of
    its net it touches: other pads (an exposed pad's own holes, say) and fixed
    wiring (a locked trace to a locked via in the plane). Not other copper the
    KiCad board gives a net (text, an opening in the solder mask): KiCad does
    not count it as joining anything."""
    by_net: dict[int, list[Pad]] = {}
    for p in board.pads:
        if p.net_id in board.plane_nets and not p.is_via:
            by_net.setdefault(p.net_id, []).append(p)
    fixed: dict[int, list] = {}
    for o in board.obstacles:
        if o.net_id in by_net and not o.copper:
            fixed.setdefault(o.net_id, []).append(o)
    out = []
    for net in sorted(by_net):
        pads = by_net[net]
        # (shape, layers, whether a plane reaches it) of each pad of the net, then of each piece of its fixed copper
        items = [(p.shape, p.layers, covered(board, p) if pours is None else any(
            n == net and p.on(at) and shape.intersects(p.shape) for n, at, shape in pours)) for p in pads]
        items += [(o.shape, o.layers, any(n == net and o.on(at) and shape.intersects(o.shape) for n, at, shape in (board.pours if pours is None else pours)))
                  for o in fixed.get(net, ())]
        tree = shapely.STRtree([shape for shape, _, _ in items])
        todo = [i for i, (_, _, reached) in enumerate(items) if reached]
        reached = set(todo)
        while todo:
            shape, layers, _ = items[todo.pop()]
            for j in tree.query(shape, predicate="intersects").tolist():
                other = items[j][1]
                if j not in reached and (layers is None or other is None or layers & other):
                    reached.add(j)
                    todo.append(j)
        out += [p for k, p in enumerate(pads) if k not in reached]
    return out


def _spot_in_fill(pad, r, landing, legal, reach=REACH, *, directions=DIRECTIONS, step=STEP, minimum=0):
    """Sample the same rays in batches, discarding points outside the fill."""
    tries = _fill_samples(pad, r, landing, reach, directions=directions, step=step, minimum=minimum)
    return next(((x, y) for _, _, x, y in tries if legal(x, y)), None)


def _fill_samples(pad, r, landing, reach, *, directions, step, minimum=0):
    if landing.is_empty or pad.shape.distance(landing) > reach + r:
        return []
    cx, cy = pad.centre
    x0, y0, x1, y1 = pad.shape.bounds
    radius = math.hypot(max(abs(x0 - cx), abs(x1 - cx)), max(abs(y0 - cy), abs(y1 - cy)))
    t = np.arange(0, radius + reach + r + step, step / 2)
    angles = np.arange(directions) * (2 * math.pi / directions)
    xs = cx + np.cos(angles)[:, None] * t
    ys = cy + np.sin(angles)[:, None] * t
    distance = shapely.distance(pad.shape, shapely.points(xs, ys))
    inside = shapely.contains_xy(landing, xs, ys)
    tries = []
    for k, row in enumerate(distance):
        indices = np.flatnonzero(row >= r + GAP)
        if len(indices):
            for j in range(indices[0], len(t), 2):
                gap = row[j] - r
                if gap > reach:
                    break
                if gap >= minimum and inside[k, j]:
                    tries.append((gap, k, float(xs[k, j]), float(ys[k, j])))
    return sorted(tries)


def _spot(pad: Pad, r: float, legal) -> tuple[float, float] | None:
    """The nearest place beside ``pad`` a via of its net may stand, or None."""
    cx, cy = pad.centre
    tries = []
    for k in range(DIRECTIONS):
        dx, dy = math.cos(2 * math.pi * k / DIRECTIONS), math.sin(2 * math.pi * k / DIRECTIONS)
        t = 0.0
        while t < 20.0 and pad.shape.distance(Point(cx + t * dx, cy + t * dy)) < r + GAP:  # out of the pad
            t += STEP / 2
        while t < 20.0:
            gap = pad.shape.distance(Point(cx + t * dx, cy + t * dy)) - r
            if gap > REACH:
                break
            tries.append((gap, k, cx + t * dx, cy + t * dy))
            t += STEP
    for _, _, x, y in sorted(tries):
        if legal(x, y):
            return (x, y)
    return None
