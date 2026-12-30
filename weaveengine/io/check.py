"""Independent measurement of a written SES file against the DSN it was routed from.

Nothing here uses the router's own data: the session file is parsed back and
the copper it describes is measured with shapely against the pads (round pads
as true circles), the other traces and the board edge.
"""
import json
import math
import re
from dataclasses import dataclass, field

import shapely
from shapely.geometry import LineString, Point

from weaveengine.board import NATIVE_COPPER_EPS
from weaveengine.io.dsn import UNIT_MM, Design, _child, _children, parse_sexpr


@dataclass
class Measured:
    required_clearance: float
    required_edge: float
    track_to_pad: float = float("inf")      # smallest copper gap, trace to a pad or fixed copper of another net (less what it asks beyond the rule)
    track_to_keepout: float = float("inf")  # smallest gap, trace copper to a keepout (which it may not enter)
    track_to_track: float = float("inf")    # smallest copper gap between traces of different nets on a layer
    track_to_edge: float = float("inf")     # smallest gap, trace copper to the board edge
    widths: dict[str, set] = field(default_factory=dict)  # net name -> widths used
    wrong_width: list[str] = field(default_factory=list)
    crossings: int = 0
    vias_in_keepout: int = 0  # vias whose copper is inside a keepout or an area no via may touch
    traces: int = 0       # includes the short wide traces that make up teardrops
    vias: int = 0
    via_to_copper: float = float("inf")
    via_to_edge: float = float("inf")
    drill_to_drill: float = float("inf")
    required_drill_spacing: float = 0.0
    outside_copper: int = 0
    unknown_layers: list[str] = field(default_factory=list)
    invalid_vias: int = 0
    connectivity_errors: list[str] = field(default_factory=list)
    layer_policy_errors: list[str] = field(default_factory=list)
    issues: list[dict] = field(default_factory=list)
    locations: dict[str, list] = field(default_factory=dict)
    dfm_locations: dict[str, list] = field(default_factory=dict)
    regional_gaps_ok: bool | None = None
    copper_tol: float = 1.1e-3

    @property
    def ok(self) -> bool:
        tol = 1.1e-3  # the router works to one micron
        gaps = self.regional_gaps_ok
        if gaps is None:
            gaps = self.track_to_pad >= self.required_clearance - self.copper_tol and self.track_to_track >= self.required_clearance - self.copper_tol
        return (gaps
                and self.track_to_edge >= self.required_edge - tol and self.track_to_keepout >= -tol
                and self.via_to_copper >= self.required_clearance - self.copper_tol
                and self.via_to_edge >= self.required_edge - tol
                and self.drill_to_drill >= self.required_drill_spacing - 1e-6
                and not self.outside_copper and not self.unknown_layers and not self.invalid_vias
                and not self.wrong_width and not self.crossings and not self.vias_in_keepout
                and not self.connectivity_errors and not self.layer_policy_errors)

    @property
    def additional_problems(self) -> list[str]:
        """Details for checks added by the audit; displayed alongside legacy metrics."""
        problems = []
        if self.copper_tol == NATIVE_COPPER_EPS:
            for problem in self.issues:
                if problem["rule"] in ("track_to_pad", "track_to_track", "via_to_copper"):
                    names = " × ".join(str(it.get("net", "")) for it in problem["items"])
                    problems.append(f"{names} — clearance {problem['measured_mm']:.6f} mm, minimum {problem['minimum_mm']:.6f} mm")
                    if len(problems) >= 3:
                        break
        if self.outside_copper:
            problems.append(f"{self.outside_copper} copper features outside the board outline")
        if self.via_to_copper < self.required_clearance - self.copper_tol:
            problems.append(f"via-to-copper clearance {self.via_to_copper:.4f} mm")
        if self.via_to_edge < self.required_edge - 1.1e-3:
            problems.append(f"via-to-edge clearance {self.via_to_edge:.4f} mm")
        if self.drill_to_drill < self.required_drill_spacing - 1e-6:
            problems.append(f"hole-to-hole clearance {self.drill_to_drill:.4f} mm")
        if self.unknown_layers:
            problems.append("unknown layers — " + ", ".join(sorted(set(self.unknown_layers))))
        if self.invalid_vias:
            problems.append(f"{self.invalid_vias} vias with invalid or unverified padstacks")
        problems.extend(self.connectivity_errors)
        problems.extend(self.layer_policy_errors)
        return problems


def read_session(path: str) -> tuple[list[tuple[str, str, float, list[tuple[float, float]]]], list[tuple[str, float, float]]]:
    """(wires, vias) of a SES file in mm: wires are (net, layer, width, points), vias (net, x, y)."""
    with open(path, encoding="utf-8") as stream:
        return _session_data(parse_sexpr(stream.read()))


def _session_data(root):
    routes = _child(root, "routes")
    res = _child(routes, "resolution")
    scale = UNIT_MM[res[1].lower()] / float(res[2])
    wires, vias = [], []
    for net in _children(_child(routes, "network_out"), "net"):
        for wire in _children(net, "wire"):
            p = _child(wire, "path")
            nums = [float(v) * scale for v in p[3:]]
            wires.append((net[1], p[1], float(p[2]) * scale, list(zip(nums[0::2], nums[1::2]))))
        for via in _children(net, "via"):
            vias.append((net[1], float(via[2]) * scale, float(via[3]) * scale))
    return wires, vias


def via_sizes(root, base_drill):
    """Read the diameter from copper and the local drill from the padstack ID."""
    routes = _child(root, "routes")
    stacks = {}
    for stack in _children(_child(routes, "library_out") or [], "padstack"):
        circles = [shape[1] for shape in _children(stack, "shape") if len(shape) > 1]
        if circles and all(c[0] == "circle" for c in circles):
            res = _child(routes, "resolution")
            scale = UNIT_MM[res[1].lower()] / float(res[2])
            diameter = max(float(c[2]) * scale for c in circles)
            drill = base_drill
            if stack[1].startswith("WeaveLocalVia_"):
                match = re.fullmatch(r"WeaveLocalVia_([0-9.]+):([0-9.]+)_um", stack[1])
                drill = float(match[2]) / 1000 if match else math.nan
            stacks[stack[1]] = diameter, drill
    return [stacks.get(v[1], (math.nan, math.nan))
            for net in _children(_child(routes, "network_out"), "net") for v in _children(net, "via")]


def read_session_via_sizes(path, base_drill):
    with open(path, encoding="utf-8") as stream:
        return via_sizes(parse_sexpr(stream.read()), base_drill)


def session_connectivity(design: Design, result, path: str):
    """Terminal partitions of the copper actually written in the SES.

    Uses original fixed geometry and reread track coordinates/widths, including
    exported teardrop tracks. Via copper is layer-specific; a missing padstack
    layer cannot silently become a through connection. Unsupported padstacks
    fail explicitly instead of assuming the requested routing geometry.
    """
    import copy
    from shapely import affinity
    from weaveengine.execution import copper_connectivity
    with open(path, encoding="utf-8") as stream:
        root = parse_sexpr(stream.read())
    routes = _child(root, "routes")
    if not routes:
        raise ValueError("SES file has no routing section")
    resolution = _child(routes, "resolution")
    scale = UNIT_MM[resolution[1].lower()] / float(resolution[2])
    if not math.isfinite(scale) or scale <= 0:
        raise ValueError("Cannot verify connectivity with this invalid SES resolution")
    layers = {name: i for i, name in enumerate(design.board.layers + design.board.unrouted)}
    stacks = {}
    for stack in _children(_child(routes, "library_out") or [], "padstack"):
        shapes = {}
        for entry in _children(stack, "shape"):
            shape = entry[1] if len(entry) == 2 and isinstance(entry[1], list) else []
            if len(shape) < 3 or shape[0] != "circle":
                raise ValueError(f"Cannot check connectivity for unsupported SES padstack {stack[1]}")
            layer = layers.get(shape[1])
            if layer is None:
                raise ValueError(f"Unknown padstack layer {shape[1]}")
            diameter = float(shape[2]) * scale
            x, y = (float(shape[3]) * scale, float(shape[4]) * scale) if len(shape) >= 5 else (0.0, 0.0)
            if not all(math.isfinite(v) for v in (diameter, x, y)) or diameter <= 0:
                raise ValueError(f"Invalid dimensions for SES padstack {stack[1]}")
            copper = Point(x, y).buffer(diameter / 2, quad_segs=32)
            if not copper.covers(Point(0, 0)):
                raise ValueError(f"Copper on padstack {stack[1]} misses the drill. Connectivity is unverified")
            shapes.setdefault(layer, []).append(copper)
        if not shapes or stack[1] in stacks:
            raise ValueError(f"Empty or duplicate SES padstack {stack[1]}")
        stacks[stack[1]] = {layer: shapely.union_all(parts) for layer, parts in shapes.items()}

    copper = []
    wires, _ = _session_data(root)
    for name, layer, width, points in wires:
        if name not in design.net_ids or layer not in layers:
            raise ValueError(f"Unknown SES trace net or layer — {name}, {layer}")
        if not math.isfinite(width) or width <= 0 or len(points) < 2 \
                or not all(math.isfinite(v) for point in points for v in point):
            raise ValueError("Invalid SES trace geometry prevents connectivity verification")
        copper.append((design.net_ids[name], {layers[layer]: LineString(points).buffer(width / 2, quad_segs=16)}))
    for net in _children(_child(routes, "network_out") or [], "net"):
        if net[1] not in design.net_ids:
            raise ValueError(f"Unknown SES net {net[1]}")
        for via in _children(net, "via"):
            if via[1] not in stacks:
                raise ValueError(f"SES file is missing via padstack {via[1]}")
            x, y = float(via[2]) * scale, float(via[3]) * scale
            if not math.isfinite(x) or not math.isfinite(y):
                raise ValueError("Invalid SES via position")
            copper.append((design.net_ids[net[1]],
                           {layer: affinity.translate(shape, x, y) for layer, shape in stacks[via[1]].items()}))
    original = copy.copy(result)
    original.board = design.board
    original.vias = []
    return copper_connectivity(original, exported_copper=copper)


def measure(design: Design, ses_path: str, clearance: float | None = None, edge: float | None = None, *,
            sources=None, advisory=None, necks=None) -> Measured:
    """Measures the session against ``clearance`` and ``edge`` (default: the board's rules)."""
    board, rules = design.board, design.board.rules
    if clearance is None:
        clearance = rules.clearance
    if edge is None:
        edge = rules.clearance if rules.edge_clearance is None else rules.edge_clearance
    native = board.native_easyeda
    if native:
        clearance = max(clearance, rules.electrical_clearance)
    out = Measured(clearance, edge, required_drill_spacing=rules.via_hole_spacing,
                   copper_tol=NATIVE_COPPER_EPS if native else 1.1e-3)
    with open(ses_path, encoding="utf-8") as stream:
        root = parse_sexpr(stream.read())
    wires, vias = _session_data(root)
    out.traces, out.vias = len(wires), len(vias)
    wire_sources = (sources or {}).get("wires", ())
    via_sources = (sources or {}).get("vias", ())
    advisory = advisory or {}
    dfm_groups = {}
    regional = bool(getattr(board, "_local_zones", ()))
    if regional:
        from weaveengine.plan.local_rules import copper_clearance
        out.regional_gaps_ok = True

    def item(key, net, layer, point):
        kind, identifier, part = key
        return dict(kind=kind, id=identifier, part=part, net=net, layer=layer, at=tuple(point))

    def track_item(index, point=None):
        net, layer, _, pts = wires[index]
        key = wire_sources[index] if wire_sources else ("trace", index, None)
        return item(key, net, layer, pts[0] if point is None else point)

    def via_item(index):
        net, x, y = vias[index]
        key = via_sources[index] if via_sources else ("via", index, None)
        return item(key, net, "todas", (x, y))

    def flag(rule, refs, actual=None, minimum=None):
        if sources is not None:
            out.issues.append(dict(rule=rule, items=refs(), measured_mm=actual, minimum_mm=minimum))

    def note(metric, actual, refs):
        if metric in advisory:
            floor, target = advisory[metric]
            if actual < target - 1e-9:
                items = refs()
                ids = tuple((item["kind"], item["id"], item["part"]) for item in items)
                groups = dfm_groups.setdefault(metric, {})
                if ids not in groups or actual < groups[ids]["measured_mm"]:
                    groups[ids] = dict(items=items, measured_mm=actual, minimum_mm=floor, target_mm=target,
                                      grade="bad" if actual < floor - 1e-9 else "reasonable")

    def observe(metric, actual, minimum, refs, tolerance=1.1e-3):
        if actual < getattr(out, metric):
            setattr(out, metric, actual)
            if sources is not None:
                out.locations[metric] = refs()
        if actual < minimum - tolerance:
            if regional and metric in ("track_to_track", "track_to_pad"):
                out.regional_gaps_ok = False
            flag(metric, refs, actual, minimum)
        note(metric, actual, refs)

    outline = board.outline.boundary  # the edge and its cutouts
    layer_index = {name: i for i, name in enumerate(board.layers + board.unrouted)}
    for obstacle in board.obstacles:
        if obstacle.net_id >= 0 and not obstacle.copper and not obstacle.via:
            for name, layer in layer_index.items():
                constraint = board.layer_constraints.get(layer)
                if obstacle.on(layer) and constraint is not None and not constraint.permits(obstacle.net_id):
                    out.layer_policy_errors.append(f"Fixed copper on net {design.net_names.get(obstacle.net_id, obstacle.net_id)} violates the layer policy for {name}.")
    # Read actual exported padstack sizes, not just the requested rule. An
    # unsupported stack must never silently receive a clean DRC result.
    dimensions = via_sizes(root, rules.via_drill)
    bad = [not math.isfinite(d) or d <= 0 or (drill != rules.via_drill and not 0 < drill < d)
           for d, drill in dimensions]
    policy = getattr(board, "_local_rules", None)
    if policy is not None:
        from weaveengine.board import circle_polygon
        zones = getattr(board, "_local_zones", ())
        for i, ((_, x, y), (diameter, drill)) in enumerate(zip(vias, dimensions)):
            if bad[i] or (diameter >= rules.via_diameter - 1.1e-3 and drill >= rules.via_drill - 1.1e-3):
                continue
            full = circle_polygon(x, y, rules.via_diameter / 2)
            level = max((z.level for z in zones if z.area.buffer(1.1e-3).covers(full)), default=0)
            minimum = policy.levels[level]
            bad[i] = (level == 0 or diameter < minimum.via_diameter - 1.1e-3 or
                      drill < minimum.via_drill - 1e-6 or
                      (diameter - drill) / 2 < minimum.via_annulus - 0.55e-3)
    out.invalid_vias = sum(bad)
    if out.invalid_vias and sources is not None:
        for i, invalid in enumerate(bad):
            if invalid:
                flag("invalid_via", lambda: [via_item(i)])
    diameters = [rules.via_diameter if invalid else d for (d, _), invalid in zip(dimensions, bad)]
    drills = [rules.via_drill if invalid else d for (_, d), invalid in zip(dimensions, bad)]
    # Pads and fixed copper (each with its layers), then the session's vias (on every layer). A
    # keepout is held to what the CAD tool asks of it: no copper inside (KiCad writes a hole
    # without copper as a keepout that includes the hole clearance already). The router keeps
    # the clearance from keepouts as well, except where a pad of the design meets one.
    # Copper of no net (text, a logo) is held to the clearance like a pad. What an item
    # asks beyond the rule (a local clearance, a hole's) counts against the gap to it.
    pads = [(Point(p.centre).buffer(p.radius, quad_segs=32) if p.radius else p.shape, p) for p in board.pads]
    pads += [(o.shape, o) for o in board.obstacles if o.net_id >= 0 or o.copper]
    keepouts = [o for o in board.obstacles if o.net_id < 0 and not o.copper]
    pad_net = [design.net_names.get(p.net_id, "") if p.net_id >= 0 else None for _, p in pads]
    beyond = [max(0.0, p.clearance - clearance) for _, p in pads]
    original_pads = len(pads)
    # Buffers remain useful for the spatial index. Their inscribed chords
    # overestimate the free gap at oblique angles. Measure against true discs.
    faces = [(Point(p.centre), p.radius) if native and getattr(p, "radius", None)
              else (shape, 0.) for shape, p in pads]
    via_shapes = [Point(x, y).buffer(d / 2.0, quad_segs=32) for (_, x, y), d in zip(vias, diameters)]
    pads += [(shape, None) for shape in via_shapes]
    faces.extend((Point(x, y), d / 2) if native else (shape, 0.)
                 for (_, x, y), d, shape in zip(vias, diameters, via_shapes))
    pad_net += [net for net, _, _ in vias]
    extras = [max(0.0, rules.via_clearance - clearance,
                  rules.electrical_hole_clearance - (d - drill) / 2 - clearance if regional else 0)
              for d, drill in zip(diameters, drills)]
    beyond += extras
    # A via goes through every layer, so a keepout on any layer, or an area no via may touch,
    # forbids its copper.
    forbidden = [o.shape for o in keepouts if not getattr(o,"track_region",False)] + list(board.no_via)
    board_with_tolerance = board.outline.buffer(1e-6)
    shapely.prepare(board_with_tolerance)
    for k, shape in enumerate(via_shapes):
        if any(shape.intersects(area) for area in forbidden):
            out.vias_in_keepout += 1
            flag("via_keepout", lambda: [via_item(k)])
        if not board_with_tolerance.covers(shape):
            out.outside_copper += 1
            flag("outside_copper", lambda: [via_item(k)])
        observe("via_to_edge", shape.distance(outline), edge, lambda: [via_item(k)])
    tree = shapely.STRtree([g for g, _ in pads])
    extra = max(beyond, default=0.0)
    via_extra = max(extras, default=0.0)

    def copper_item(i, layer):
        if i >= original_pads:
            return via_item(i - original_pads)
        shape, pad = pads[i]
        identifier = getattr(pad, "name", None) or getattr(pad, "native_id", None) or i
        return item(("original", identifier, None), pad_net[i], layer, shape.centroid.coords[0])

    def nearest(a, b):
        from shapely.ops import nearest_points
        return nearest_points(a, b)[0].coords[0]

    for k, (shape, (net, _, _)) in enumerate(zip(via_shapes, vias)):
        for i in tree.query(shape, predicate="dwithin", distance=clearance + extra + via_extra + 1.0).tolist():
            if i != original_pads + k and pad_net[i] != net:
                a, ra = faces[original_pads + k]
                b, rb = faces[i]
                observe("via_to_copper", a.distance(b) - ra - rb - max(beyond[i], extras[k]), clearance,
                        lambda: [via_item(k), copper_item(i, None)], tolerance=out.copper_tol)
    if rules.via_drill_pitch and len(vias) > 1:
        points = [Point(x, y) for _, x, y in vias]
        distance = max(drills) + max(.30, rules.via_hole_spacing)
        a, b = shapely.STRtree(points).query(points, predicate="dwithin", distance=distance)
        for i, j in zip(a, b):
            if i < j:
                observe("drill_to_drill", points[i].distance(points[j]) - (drills[i] + drills[j]) / 2,
                        rules.via_hole_spacing, lambda: [via_item(i), via_item(j)], tolerance=1e-6)
    by_layer: dict[str, list] = {}
    smallest_width = math.inf
    for wire, (net, layer, width, pts) in enumerate(wires):
        if layer in layer_index and not board.can_route(design.net_ids.get(net, -1), layer_index[layer]):
            out.layer_policy_errors.append(f"Exported trace on net {net} uses prohibited layer {layer}.")
            flag("layer_policy", lambda: [track_item(wire)])
        out.widths.setdefault(net, set()).add(round(width, 6))
        if sources is not None and width < smallest_width:
            smallest_width = width
            out.locations["width"] = [track_item(wire)]
        note("width", width, lambda: [track_item(wire)])
        want = min(rules.width(design.net_ids.get(net, -1)), rules.min_width or math.inf)  # narrowed to reach its pads: down to the rules' least
        if rules.protect_class_widths:
            want = rules.drawn(design.net_ids.get(net, -1))
        line = LineString(pts)
        from weaveengine.board import width_violation
        if issue := width_violation(board,layer_index.get(layer,-1),line,width,width/2):
            key, low, high = issue
            out.layer_policy_errors.append(f"Trace {net} on {layer} in region {key} is {width:g} mm wide, outside the permitted range of {low:g} to {high:g} mm.")
            flag("trace_width", lambda: [track_item(wire)], width, low if width < low else high)
        if necks and wire_sources and wire_sources[wire][0] == "stub":
            special = necks.get(wire_sources[wire][1])
            if (special is not None and layer == special["layer_name"] and net == special["net"]
                    and line.hausdorff_distance(special["path"]) <= 1e-3
                    and line.length <= special["maximum_mm"] + 1e-3):
                want = max(rules.electrical_min_width, special["width_mm"])
        if width < want - 1e-6:  # wider is fine: teardrops are written as short, wide traces
            out.wrong_width.append(net)
            flag("trace_width", lambda: [track_item(wire)], width, want)
        if layer not in layer_index:
            out.unknown_layers.append(layer)
            flag("unknown_layer", lambda: [track_item(wire)])
        if not board_with_tolerance.covers(line.buffer(width / 2.0)):
            out.outside_copper += 1
            flag("outside_copper", lambda: [track_item(wire)])
        by_layer.setdefault(layer, []).append((net, width, line, wire))
        observe("track_to_edge", line.distance(outline) - width / 2.0, edge,
                lambda: [track_item(wire, nearest(line, outline))])
        for o in keepouts:
            if o.on(layer_index.get(layer, 0)):
                observe("track_to_keepout", line.distance(o.shape) - width / 2.0, 0,
                        lambda: [track_item(wire, nearest(line, o.shape))])
        for i in tree.query(line, predicate="dwithin", distance=clearance + width / 2.0 + extra + 1.0).tolist():
            pad = pads[i][1]
            if pad_net[i] != net and (pad is None or pad.on(layer_index.get(layer, 0))):
                face, radius = faces[i]
                gap = line.distance(face) - radius - width / 2.0 - beyond[i]
                minimum = clearance
                if regional and pad is not None and gap < clearance - out.copper_tol:
                    reduced = copper_clearance(board, layer_index.get(layer, 0), line.buffer(width / 2), pads[i][0], clearance)
                    minimum = max(reduced, pad.clearance) - beyond[i]
                observe("track_to_pad", gap, minimum,
                        lambda: [track_item(wire, nearest(line, pads[i][0])), copper_item(i, layer)], tolerance=out.copper_tol)
    for layer, items in by_layer.items():
        lines = [line for _, _, line, _ in items]
        t = shapely.STRtree(lines)
        a, b = t.query(lines, predicate="dwithin", distance=clearance + max(w for _, w, _, _ in items) + 1.0)
        for i, j in zip(a.tolist(), b.tolist()):
            if i < j and items[i][0] != items[j][0]:
                if lines[i].crosses(lines[j]):
                    out.crossings += 1
                gap = lines[i].distance(lines[j]) - (items[i][1] + items[j][1]) / 2.0
                minimum = clearance
                if regional and gap < clearance - out.copper_tol:
                    minimum = copper_clearance(board, layer_index.get(layer, 0),
                                               lines[i].buffer(items[i][1] / 2), lines[j].buffer(items[j][1] / 2), clearance)
                observe("track_to_track", gap, minimum, lambda: [track_item(items[i][3], nearest(lines[i], lines[j])),
                                            track_item(items[j][3], nearest(lines[j], lines[i]))], tolerance=out.copper_tol)
    out.dfm_locations = {name: list(groups.values()) for name, groups in dfm_groups.items()}
    return out


def kicad_project_rules(path: str) -> dict[str, float]:
    """Board-level minimums from a .kicad_pro file that a DSN does not carry."""
    rules = json.load(open(path, encoding="utf-8"))["board"]["design_settings"]["rules"]
    return {"edge_clearance": float(rules.get("min_copper_edge_clearance", 0.0)),
            "hole_clearance": float(rules.get("min_hole_clearance", 0.0)),
            "min_clearance": float(rules.get("min_clearance", 0.0)),
            "min_track_width": float(rules.get("min_track_width", 0.0))}
