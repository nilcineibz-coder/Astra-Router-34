"""What a KiCad board says that its Specctra export does not (design 4.1).

KiCad's DSN export carries the pads, the outline, the zones and the net
classes, and leaves out much the board's own design rules check holds traces
to: text and drawings on copper layers, the local clearances of parts and pads,
the drill of every hole (so the hole clearance), what a rule area forbids
(one that forbids neither tracks nor vias, only parts or pours, is written as
a plain keepout all the same), and the board's own minimums.
(Drawings on the Margin layer, which KiCad's check holds to the edge
clearance, are not taken as edge: boards draw there what is not an edge,
closer to their own pads than that, and taken as edge those pads could not be
reached. Only the vias and traces that join pads to planes keep clear of
them, being optional: ``Board.margin``.) When the board
(``.kicad_pcb``) and project (``.kicad_pro``) of the same name lie beside the
DSN, they are read for these.

Coordinates here are those of KiCad's DSN export: millimetres, y turned over.
"""
import json
import hashlib
import math
import os
import re
from dataclasses import dataclass, field

from shapely import affinity
from shapely.geometry import LineString, Point, Polygon, box
from shapely.ops import unary_union

ARC_STEPS = 16       # segments of a drawn arc or circle
AROUND = 1.0 / math.cos(math.pi / ARC_STEPS)  # a circle's polygon is drawn round it, never inside (a 3.4 mm hole inside: 0.03 mm short)
CHAR = 1.3           # width of a character of KiCad's stroke font, of the font width (its widest, '>', and room about it)
LINE = 1.62          # line spacing, of the font height
NARROWEST = 0.127    # mm: no trace is narrowed below this, whatever the rules allow (5 mil: what board makers make at their standard price)
TALL = 1.8           # height of a line of text as KiCad's own check sees it, of the font height


@dataclass
class KicadPad:
    ref: str
    number: str
    x: float
    y: float
    layers: set[str]                       # copper layers it has copper on (canonical names; "*" = all)
    drill: float = 0.0                     # the smaller side of its hole (0: none)
    plated: bool = True
    size: float = 0.0                      # the smaller side of the pad
    clearance: float = 0.0                 # its local clearance, else its part's (0: none)
    hole: object = None                    # the hole as a shape, if it has one
    outlines: tuple = ()                   # a custom pad's copper, as placed and as placed mirrored (see ``apply``)
    mask: float | None = None              # how far its solder-mask opening reaches past its copper, its own or its part's
                                           # (None: the board's; -1: it has no opening)


@dataclass
class KicadBoard:
    layer_names: dict[str, str] = field(default_factory=dict)        # canonical copper layer name -> the name the DSN uses
    open_areas: list[tuple] = field(default_factory=list)             # bounds of rule areas that let traces through
    pads: list[KicadPad] = field(default_factory=list)
    copper: list[tuple] = field(default_factory=list)                 # (shape, canonical layer, what it is) on copper layers
    rules: dict[str, float] = field(default_factory=dict)             # the project's minimums (``project_rules``)
    mask: float = 0.0                                                 # the board's solder-mask opening past a pad's copper
    margin: list = field(default_factory=list)                        # drawings on the Margin layer (lines, as drawn)
    openings: list[tuple] = field(default_factory=list)               # (shape, canonical copper layer, how far the board's
                                                                      # margin widens it): solder mask left open on purpose
    rounded: list[tuple] = field(default_factory=list)                # (net name, canonical copper layer, outline, radius,
                                                                      # chamfered): zones whose fill has its corners rounded or cut
    fills: list[tuple] = field(default_factory=list)                  # cached (net name, canonical layer, Polygon); not verified
    fill_status: dict = field(default_factory=dict)                  # source hash and explicit coverage/freshness limitations
    net_names: dict[str, str] = field(default_factory=dict)           # legacy numeric net code -> name


def project_rules(path: str) -> dict[str, float]:
    """Board-level minimums from a .kicad_pro file that a DSN does not carry (0: not set)."""
    with open(path, encoding="utf-8") as f:
        rules = json.load(f)["board"]["design_settings"]["rules"]
    get = lambda key: float(rules.get(key) or 0.0)
    return {"edge_clearance": get("min_copper_edge_clearance"), "hole_clearance": get("min_hole_clearance"),
            "min_clearance": get("min_clearance"), "min_track_width": get("min_track_width"),
            "via_annulus": get("min_via_annular_width"), "via_diameter": get("min_via_diameter"),
            "min_drill": get("min_through_hole_diameter")}


def read_kicad(dsn_path: str) -> KicadBoard | None:
    """The board and project beside ``dsn_path`` (same name), or None if there is no board."""
    from weaveengine.io.dsn import parse_sexpr
    stem = os.path.splitext(dsn_path)[0]
    if not os.path.exists(stem + ".kicad_pcb"):
        return None
    try:
        with open(stem + ".kicad_pcb", "rb") as f:
            source = f.read()
        root = parse_sexpr(source.decode("utf-8", errors="replace"))
    except (OSError, ValueError, IndexError):
        return None
    if not root or root[0] != "kicad_pcb":
        return None
    out = KicadBoard()
    version = _child(root, "version")
    out.fill_status = {"status": "no_zones", "verified": False,
                       "source_path": os.path.abspath(stem + ".kicad_pcb"),
                       "source_sha256": hashlib.sha256(source).hexdigest(),
                       "format_version": int(version[1]) if version and len(version) > 1 and version[1].isdigit() else 0,
                       "zones": 0, "fill_polygons": 0, "imported_islands": 0,
                       "unfilled_zones": 0, "skipped_polygons": 0, "issues": []}
    # Bind the native source and its project rules to this imported revision.
    # A file added after routing is a revision change as well as an edited file.
    related = {}
    for suffix in (".kicad_pro", ".kicad_dru"):
        related[suffix] = None
        if os.path.isfile(stem + suffix):
            with open(stem + suffix, "rb") as stream:
                related[suffix] = hashlib.file_digest(stream, "sha256").hexdigest()
    out.fill_status["source_related_sha256"] = related
    out.net_names = {net[1]: net[2] for net in _children(root, "net") if len(net) >= 3}
    if os.path.exists(stem + ".kicad_pro"):
        try:
            out.rules = project_rules(stem + ".kicad_pro")
        except (OSError, ValueError, KeyError, TypeError):
            pass
    for layer in _children(_child(root, "layers"), None):
        if len(layer) >= 3 and isinstance(layer[1], str) and layer[1].endswith(".Cu"):
            out.layer_names[layer[1]] = layer[3] if len(layer) > 3 and isinstance(layer[3], str) else layer[1]
    setup = _child(root, "setup")
    margin = _child(setup, "pad_to_mask_clearance") if setup else None
    out.mask = float(margin[1]) if margin and len(margin) > 1 and _is_number(margin[1]) else 0.0
    for item in root[1:]:
        if not isinstance(item, list):
            continue
        kind = item[0]
        if kind == "zone":
            _rule_area(item, out)
        elif kind == "footprint" or kind == "module":
            _footprint(item, out)
        elif kind in ("gr_text", "gr_text_box"):
            _text(item, _place(0.0, 0.0, 0.0), out, kind)
        elif kind.startswith("gr_"):
            _drawing(item, _place(0.0, 0.0, 0.0), out, kind)
    return out


def _zone(item, out: KicadBoard) -> None:
    """A copper zone whose fill has its corners rounded or cut (``smoothing``): the
    DSN gives only its outline, which reaches further into each corner."""
    _filled_zone(item, out)
    fill = _child(item, "fill")
    smoothing, radius = _child(fill, "smoothing") if fill else None, _child(fill, "radius") if fill else None
    if not smoothing or len(smoothing) < 2 or smoothing[1] == "none" or not radius or not _is_number(radius[1]) or float(radius[1]) <= 0:
        return
    net = _child(item, "net_name") or _child(item, "net")
    name = net[1] if net and len(net) > 1 and isinstance(net[1], str) and not _is_number(net[1]) else ""
    for polygon in _children(item, "polygon"):
        pts = [(float(xy[1]), -float(xy[2])) for xy in _children(_child(polygon, "pts"), "xy")]
        if len(pts) >= 3:
            for layer in _layers(item):
                if layer.endswith(".Cu"):
                    out.rounded.append((name, layer, Polygon(pts).buffer(0), float(radius[1]), smoothing[1] == "chamfer"))


def _filled_geometry(points):
    """Read a KiCad fractured contour without filling its linked holes.

    A hole may be represented by an out-and-back zero-width bridge. Remove
    exactly those paired edges and recover closed rings. Arbitrary crossings
    are refused instead of being silently repaired into different copper.
    """
    import shapely
    from collections import Counter
    points = [p for i, p in enumerate(points) if not i or p != points[i - 1]]
    if points and points[-1] == points[0]:
        points.pop()
    if len(points) < 3 or not all(math.isfinite(v) for point in points for v in point):
        raise ValueError("contorno sem pontos finitos suficientes")
    polygon = Polygon(points)
    if polygon.is_valid and polygon.area > 0:
        return polygon
    edges = Counter(zip(points, points[1:] + points[:1]))
    bridges = 0
    for (start, end), count in list(edges.items()):
        paired = min(edges[start, end], edges[end, start])
        if paired:
            edges[start, end] -= paired
            edges[end, start] -= paired
            bridges += paired
    if not bridges:
        raise ValueError("contorno cruza a si mesmo sem ponte de recorte reconhecida")
    following = {}
    for (start, end), count in edges.items():
        if count:
            if count != 1 or start in following:
                raise ValueError("contorno com ramificação ambígua")
            following[start] = end
    if set(following) != set(following.values()):
        raise ValueError("contorno aberto após separar recortes")
    rings = []
    while following:
        first = next(iter(following))
        ring, here = [], first
        while here in following:
            ring.append(here)
            here = following.pop(here)
        if here != first or len(ring) < 3:
            raise ValueError("recorte não forma anel fechado")
        shape = Polygon(ring)
        if not shape.is_valid or shape.area <= 0:
            raise ValueError("anel de preenchimento inválido")
        rings.append(shape)
    if not rings:
        raise ValueError("preenchimento vazio")
    tree = shapely.STRtree(rings)
    for i, shape in enumerate(rings):
        for j in tree.query(shape, predicate="intersects"):
            if j > i and not (shape.contains(rings[j]) or rings[j].contains(shape)):
                raise ValueError("anéis de preenchimento cruzados ou sobrepostos")
    # Binary symmetric_difference is stable; Shapely's *_all variant is
    # deprecated because it can produce incorrect results for several rings.
    result = rings[0]
    for ring in rings[1:]:
        result = result.symmetric_difference(ring)
    if result.is_empty or not result.is_valid or result.geom_type not in ("Polygon", "MultiPolygon"):
        raise ValueError("geometria de preenchimento não poligonal")
    return result


def _filled_zone(item, out: KicadBoard):
    """Import cached polygons only; a saved fill is never proof of freshness."""
    status = out.fill_status
    status["zones"] += 1
    status["status"] = "requires_refill"
    tag = _child(item, "uuid") or _child(item, "tstamp") or ["zone", str(status["zones"])]
    prefix = f"Zona {tag[1]}: "
    polygons = _children(item, "filled_polygon")
    status["fill_polygons"] += len(polygons)
    if _child(item, "fill_segments") is not None:
        status["issues"].append(prefix + "preenchimento legado por segmentos exige recálculo no KiCad")
    fill = _child(item, "fill")
    if not polygons or fill is None or "yes" not in fill:
        status["unfilled_zones"] += 1
        status["skipped_polygons"] += len(polygons)
        return
    thickness = _child(item, "filled_areas_thickness")
    # KiCad's own v10 parser uses this version boundary for legacy stroked
    # fills. Require a native refill instead of guessing their extra outline.
    if status["format_version"] < 20250210 and thickness != ["filled_areas_thickness", "no"]:
        status["issues"].append(prefix + "preenchimento legado com espessura de contorno exige recálculo")
        status["skipped_polygons"] += len(polygons)
        return
    named = _child(item, "net_name")
    net = _child(item, "net")
    name = named[1] if named and len(named) > 1 else out.net_names.get(net[1], net[1]) if net and len(net) > 1 else ""
    if not name or (not named and name.isdigit() and name not in out.net_names.values()):
        status["issues"].append(prefix + "rede ausente ou código de rede não resolvido")
        status["skipped_polygons"] += len(polygons)
        return
    declared = set(_layers(item))
    for polygon in polygons:
        try:
            layer = _child(polygon, "layer")
            if layer is None or len(layer) != 2 or layer[1] not in out.layer_names:
                raise ValueError("camada explícita ausente ou desconhecida")
            layer = layer[1]
            if layer not in declared and "*.Cu" not in declared and not (layer in ("F.Cu", "B.Cu") and "F&B.Cu" in declared):
                raise ValueError("preenchimento fora das camadas declaradas pela zona")
            pts = _child(polygon, "pts")
            if pts is None or any(not isinstance(xy, list) or len(xy) != 3 or xy[0] != "xy" for xy in pts[1:]):
                raise ValueError("pontos ou arcos de preenchimento não suportados")
            shape = _filled_geometry([(float(xy[1]), -float(xy[2])) for xy in pts[1:]])
            parts = list(shape.geoms) if shape.geom_type == "MultiPolygon" else [shape]
            out.fills.extend((name, layer, part) for part in parts)
            status["imported_islands"] += len(parts)
        except (ValueError, TypeError, IndexError) as error:
            status["skipped_polygons"] += 1
            status["issues"].append(prefix + str(error))


def _smoothed(shape, radius: float, chamfer: bool):
    """``shape`` with each corner rounded to ``radius`` (or cut back by it), as
    KiCad smooths a zone's fill: never by more than half of either side, so a
    small zone is rounded less, not lost."""
    def ring(coords):
        pts, out = list(coords)[:-1], []
        for i, c in enumerate(pts):
            p, q = pts[i - 1], pts[(i + 1) % len(pts)]
            ax, ay, bx, by = p[0] - c[0], p[1] - c[1], q[0] - c[0], q[1] - c[1]
            la, lb = math.hypot(ax, ay), math.hypot(bx, by)
            cos = (ax * bx + ay * by) / (la * lb) if la > 1e-9 and lb > 1e-9 else -1.0
            if cos <= -1.0 + 1e-9:  # (no corner)
                out.append(c)
                continue
            ax, ay, bx, by = ax / la, ay / la, bx / lb, by / lb
            if chamfer:
                d = min(radius, la / 2.0, lb / 2.0)
                out += [(c[0] + ax * d, c[1] + ay * d), (c[0] + bx * d, c[1] + by * d)]
                continue
            half = math.acos(max(-1.0, min(1.0, cos))) / 2.0
            r = min(radius, 0.5 * la * math.tan(half), 0.5 * lb * math.tan(half))
            d, h = r / math.tan(half), r / math.sin(half)  # vertex to where the arc starts, and to its centre
            ux, uy = ax + bx, ay + by
            lu = math.hypot(ux, uy)
            o = (c[0] + ux / lu * h, c[1] + uy / lu * h)
            start = math.atan2(c[1] + ay * d - o[1], c[0] + ax * d - o[0])
            sweep = (math.atan2(c[1] + by * d - o[1], c[0] + bx * d - o[0]) - start + math.pi) % (2.0 * math.pi) - math.pi
            steps = max(2, math.ceil(abs(sweep) / (math.pi / 16.0)))
            out += [(o[0] + r * math.cos(start + sweep * k / steps), o[1] + r * math.sin(start + sweep * k / steps)) for k in range(steps + 1)]
        return out
    parts = getattr(shape, "geoms", [shape])
    return unary_union([Polygon(ring(g.exterior.coords), [ring(h.coords) for h in g.interiors]).buffer(0) for g in parts])


# -- the s-expression ----------------------------------------------------------

def _child(node, name):
    for x in node[1:] if isinstance(node, list) else ():
        if isinstance(x, list) and x and x[0] == name:
            return x
    return None


def _children(node, name):
    return [x for x in (node[1:] if isinstance(node, list) else ()) if isinstance(x, list) and x and (name is None or x[0] == name)]


def _numbers(node, n: int):
    return [float(v) for v in node[1:1 + n]] if node else []


def _layers(item) -> list[str]:
    one = _child(item, "layer")
    if one:
        return [one[1]]
    many = _child(item, "layers")
    return [x for x in many[1:] if isinstance(x, str)] if many else []


# -- placing a part's own coordinates on the board -------------------------------

def _place(x: float, y: float, angle: float):
    """A function from a footprint's own coordinates (KiCad's, y down) to the
    DSN's (y up): turned by ``angle`` degrees and moved to x y. A part on the
    back is stored in the file already turned over."""
    a = math.radians(angle)
    c, s = math.cos(a), math.sin(a)
    return lambda u, v: (x + u * c + v * s, -(y - u * s + v * c))


def _footprint(item, out: KicadBoard) -> None:
    at = _numbers(_child(item, "at"), 3)
    fx, fy, angle = (at + [0.0, 0.0, 0.0])[:3]
    place = _place(fx, fy, angle)
    ref = ""
    for prop in _children(item, "property"):
        if len(prop) > 2 and prop[1] == "Reference":
            ref = prop[2]
    for text in _children(item, "fp_text"):
        if len(text) > 2 and text[1] == "reference":
            ref = text[2]
    own = _local_clearance(item)
    mask = _mask_margin(item)
    for pad in _children(item, "pad"):
        _pad(pad, place, angle, ref, own, out)
        out.pads[-1].mask = -1.0 if not any(l.endswith(".Mask") for l in _layers(pad)) else \
            next((m for m in (_mask_margin(pad), mask) if m is not None), None)
    for x in item[1:]:
        if not isinstance(x, list):
            continue
        if x[0] == "zone" and _child(x, "keepout") is None and _child(x, "placement") is None:
            out.fill_status["status"] = "requires_refill"
            out.fill_status["issues"].append(f"Zona interna do footprint {ref}: preenchimento local não importado")
            out.fill_status["skipped_polygons"] += len(_children(x, "filled_polygon"))
        if x[0] in ("fp_text", "fp_text_box") or (x[0] == "property" and _child(x, "layer")):
            _text(x, place, out, x[0], angle, ref)
        elif x[0].startswith("fp_"):
            _drawing(x, place, out, x[0], ref)


def _mask_margin(item) -> float | None:
    node = _child(item, "solder_mask_margin")
    return float(node[1]) if node and len(node) > 1 and _is_number(node[1]) else None


def _local_clearance(item) -> float:
    for name in ("clearance", "local_clearance"):
        node = _child(item, name)
        if node and len(node) > 1:
            return float(node[1])
    return 0.0


def _pad(item, place, fp_angle: float, ref: str, own: float, out: KicadBoard) -> None:
    number = item[1] if len(item) > 1 and isinstance(item[1], str) else ""
    kind = item[2] if len(item) > 2 else ""
    at = _numbers(_child(item, "at"), 3)
    px, py = (at + [0.0, 0.0])[:2]
    x, y = place(px, py)
    size = _numbers(_child(item, "size"), 2)
    layers = set()
    for name in _layers(item):
        if name in ("*.Cu", "F&B.Cu"):
            layers.add("*")
        elif name.endswith(".Cu"):
            layers.add(name)
    pad = KicadPad(ref, number, x, y, layers, plated=kind != "np_thru_hole", size=min(size) if size else 0.0,
                   clearance=_local_clearance(item) or own)
    bared = [MASKED[l] for l in _layers(item) if l in MASKED] or \
        [c for m, c in MASKED.items() if "*.Mask" in _layers(item) or "F&B.Mask" in _layers(item)]
    if not layers and bared and len(size) == 2:  # a pad of mask only: copper bared where there is no pad
        w, h = size
        shape = (item[3] if len(item) > 3 else "rect")
        turn = at[2] if len(at) > 2 else 0.0
        if shape in ("circle",) or (shape == "oval" and abs(w - h) < 1e-9):
            opening = Point(x, y).buffer(w / 2.0 * AROUND, quad_segs=ARC_STEPS // 4)
        else:
            c, s = math.cos(math.radians(turn)), math.sin(math.radians(turn))
            corner = lambda u, v: (x + u * c + v * s, y + u * s - v * c)
            opening = Polygon([corner(-w / 2, -h / 2), corner(w / 2, -h / 2), corner(w / 2, h / 2), corner(-w / 2, h / 2)])
        margin = _mask_margin(item)
        opening = opening.buffer(margin) if margin else opening
        out.openings += [(opening, layer, margin is None) for layer in bared]
    if len(item) > 3 and item[3] == "custom":
        pad.outlines = tuple(o for o in (_custom(item, x, y, at[2] if len(at) > 2 else 0.0, size, mirrored) for mirrored in (False, True))
                             if o is not None)
    drill = _child(item, "drill")
    if drill and kind in ("thru_hole", "np_thru_hole"):
        values = [float(v) for v in drill[1:] if isinstance(v, str) and _is_number(v)]
        oval = "oval" in drill[1:]
        if values:
            w, h = (values[0], values[1]) if oval and len(values) > 1 else (values[0], values[0])
            pad.drill = min(w, h)
            offset = _numbers(_child(drill, "offset"), 2)
            hx, hy = place(px + (offset[0] if offset else 0.0), py + (offset[1] if offset else 0.0))
            # An oval hole is a slot (a stadium: a line with round ends), not an ellipse, which falls inside it.
            run = (abs(w - h) / 2.0, 0.0) if w >= h else (0.0, abs(w - h) / 2.0)
            hole = LineString([(-run[0], -run[1]), run]).buffer(min(w, h) / 2.0 * AROUND, quad_segs=ARC_STEPS // 4) \
                if oval and abs(w - h) > 1e-9 else Point(0, 0).buffer(w / 2.0 * AROUND, quad_segs=ARC_STEPS // 4)
            turn = (at[2] if len(at) > 2 else 0.0)  # the pad's angle in the file includes its part's
            pad.hole = affinity.translate(affinity.rotate(hole, turn), hx, hy)
    out.pads.append(pad)


def _custom(item, x: float, y: float, turn: float, size: list, mirrored: bool):
    """A custom pad's copper: its anchor and its primitives, turned by the pad's
    angle (which includes its part's) and put at (x, y) in the board's
    coordinates (y up); ``mirrored``, the same flipped about the pad's axis.
    None if it is not one piece."""
    c, s = math.cos(math.radians(turn)), math.sin(math.radians(turn))
    flip = 1.0 if mirrored else -1.0  # the file's y is down
    place = lambda u, v: (x + u * c - flip * v * s, y + u * s + flip * v * c)
    options = _child(item, "options")
    anchor = _child(options, "anchor") if options else None
    w, h = (size + [0.0, 0.0])[:2]
    if anchor and len(anchor) > 1 and anchor[1] == "rect":
        parts = [Polygon([place(-w / 2, -h / 2), place(w / 2, -h / 2), place(w / 2, h / 2), place(-w / 2, h / 2)])]
    else:
        parts = [Point(x, y).buffer(w / 2.0 * AROUND, quad_segs=ARC_STEPS // 4)] if w > 0 else []
    for prim in (_child(item, "primitives") or [])[1:]:
        if isinstance(prim, list) and prim[0].startswith("gr_"):
            shape = _shape(prim, place, prim[0])
            if shape is not None:
                parts.append(shape)
    shape = unary_union(parts) if parts else None
    return shape if isinstance(shape, Polygon) and not shape.is_empty else None


def _is_number(text: str) -> bool:
    try:
        float(text)
        return True
    except ValueError:
        return False


# -- what is drawn and written on copper ---------------------------------------

def _width(item) -> float:
    stroke = _child(item, "stroke")
    node = _child(stroke, "width") if stroke else _child(item, "width")
    return float(node[1]) if node and len(node) > 1 else 0.0


def _filled(item) -> bool:
    fill = _child(item, "fill")
    return bool(fill) and len(fill) > 1 and fill[1] in ("solid", "yes", "true")


def _arc(start, mid, end) -> list[tuple[float, float]]:
    """Points along the circle through three points, from start to end through mid."""
    (ax, ay), (bx, by), (cx, cy) = start, mid, end
    d = 2.0 * (ax * (by - cy) + bx * (cy - ay) + cx * (ay - by))
    if abs(d) < 1e-12:
        return [start, end]
    ux = ((ax * ax + ay * ay) * (by - cy) + (bx * bx + by * by) * (cy - ay) + (cx * cx + cy * cy) * (ay - by)) / d
    uy = ((ax * ax + ay * ay) * (cx - bx) + (bx * bx + by * by) * (ax - cx) + (cx * cx + cy * cy) * (bx - ax)) / d
    r = math.hypot(ax - ux, ay - uy)
    t0, t1, tm = (math.atan2(p[1] - uy, p[0] - ux) for p in (start, end, mid))
    span = (t1 - t0) % (2 * math.pi)
    if (tm - t0) % (2 * math.pi) > span:  # mid is the other way round
        span -= 2 * math.pi
    return [(ux + r * math.cos(t0 + span * i / ARC_STEPS), uy + r * math.sin(t0 + span * i / ARC_STEPS)) for i in range(ARC_STEPS + 1)]


MASKED = {"F.Mask": "F.Cu", "B.Mask": "B.Cu"}  # a solder-mask layer and the copper it covers


def _drawing(item, place, out: KicadBoard, kind: str, ref: str = "") -> None:
    names = _layers(item)
    layers = [l for l in names if l.endswith(".Cu")]
    bared = [MASKED[l] for l in names if l in MASKED]
    if "Margin" in names:
        shape = _shape(item, place, kind)
        if shape is not None:
            out.margin.append(shape.boundary if shape.geom_type == "Polygon" else shape)
    if not layers and not bared:
        return
    shape = _shape(item, place, kind)
    if shape is None:
        return
    out.openings += [(shape, layer, False) for layer in bared]
    what = f"a drawing of {ref}" if ref else "a drawing"
    for layer in layers:
        out.copper.append((shape, layer, what))


def _shape(item, place, kind: str):
    """The copper of a drawn line, rectangle, circle, arc or polygon (``fp_``,
    ``gr_``, or a custom pad's primitive), placed by ``place``; None if empty."""
    pt = lambda node: place(*_numbers(node, 2)) if node else None
    width = _width(item)
    shape, solid = None, _filled(item)
    name = kind[3:]
    if name == "line":
        shape = LineString([pt(_child(item, "start")), pt(_child(item, "end"))])
    elif name == "rect":  # (its corners placed one by one: a turned part turns it)
        (x0, y0), (x1, y1) = _numbers(_child(item, "start"), 2), _numbers(_child(item, "end"), 2)
        shape = Polygon([place(x0, y0), place(x1, y0), place(x1, y1), place(x0, y1)]).buffer(0)
    elif name == "circle":
        c, e = pt(_child(item, "center")), pt(_child(item, "end"))
        shape = Point(c).buffer(math.dist(c, e) * AROUND, quad_segs=ARC_STEPS // 4)
    elif name == "arc":
        start, mid, end = (pt(_child(item, k)) for k in ("start", "mid", "end"))
        if start and mid and end:
            shape = LineString(_arc(start, mid, end))
    elif name in ("poly", "curve"):
        pts = []
        for node in (_child(item, "pts") or [])[1:]:
            if isinstance(node, list) and node[0] == "xy":
                pts.append(pt(node))
            elif isinstance(node, list) and node[0] == "arc":
                pts += _arc(*(pt(_child(node, k)) for k in ("start", "mid", "end")))
        if len(pts) >= 3 and name == "poly":
            shape = Polygon(pts).buffer(0)
            solid = solid or not _child(item, "fill")  # a polygon on copper is filled unless it says not
        elif len(pts) >= 2:
            shape = LineString(pts)
    if shape is None or shape.is_empty:
        return None
    if isinstance(shape, Polygon) and not solid:
        shape = shape.exterior
    return shape.buffer(max(width, 1e-3) / 2.0, quad_segs=4) if not (isinstance(shape, Polygon) and width <= 0) else shape


def _text(item, place, out: KicadBoard, kind: str, fp_angle: float = 0.0, ref: str = "") -> None:
    """Text on a copper layer, as the box it fills (KiCad's stroke font is not
    modelled: a box a little larger than the letters)."""
    layers = [l for l in _layers(item) if l.endswith(".Cu")]
    if not layers or _child(item, "hide") or "hide" in item[1:]:
        return
    effects = _child(item, "effects")
    if effects and ("hide" in effects[1:] or _child(effects, "hide")):
        return
    text = next((x for x in item[1:] if isinstance(x, str) and x not in ("reference", "value", "user", "Reference", "Value")
                 and not _is_number(x)), "")
    if kind in ("property", "fp_text"):  # (fp_text reference "R1"): its kind first
        text = item[2] if len(item) > 2 and isinstance(item[2], str) else ""
    elif kind in ("gr_text", "gr_text_box", "fp_text_box"):  # its text first, which may be a number ("4")
        text = item[1] if len(item) > 1 and isinstance(item[1], str) else ""
    if not text.strip():
        return
    font = _child(effects, "font") if effects else None
    size = _numbers(_child(font, "size"), 2) if font else []
    height, width = (size + [1.0, 1.0])[:2]
    thick = float(_child(font, "thickness")[1]) if font and _child(font, "thickness") else 0.15 * height
    lines = text.split("\\n") if "\\n" in text else text.split("\n")
    w = max(len(line) for line in lines) * CHAR * width + 2.0 * thick
    h = (len(lines) - 1) * LINE * height + TALL * height + 2.0 * thick
    justify = _child(effects, "justify") if effects else None
    flags = set(justify[1:]) if justify else set()
    left = -w / 2.0 if not flags & {"left", "right"} else (0.0 if "left" in flags else -w)
    if "mirror" in flags:
        left = -w - left
    bottom = -h / 2.0 if not flags & {"top", "bottom"} else (-h if "top" in flags else 0.0)
    at = _numbers(_child(item, "at"), 3)
    tx, ty = (at + [0.0, 0.0])[:2]
    angle = at[2] if len(at) > 2 else 0.0
    shape = box(left, bottom, left + w, bottom + h)               # around the anchor, y up
    shape = affinity.rotate(shape, angle, origin=(0, 0))          # (the angle in the file includes a part's)
    x, y = place(tx, ty)
    shape = affinity.translate(shape, x, y)
    what = f"text '{text[:20]}'" + (f" of {ref}" if ref else "")
    for layer in layers:
        out.copper.append((shape, layer, what))


def _rule_area(item, out: KicadBoard) -> None:
    if _child(item, "placement") is not None:
        return  # a placement/rule area is not conductive copper
    keepout = _child(item, "keepout")
    if keepout is None:
        _zone(item, out)
        return  # a copper zone, not a rule area
    if any(len(rule) > 1 and rule[1] == "not_allowed" for rule in _children(keepout, "tracks")):
        return  # it does keep traces out
    for polygon in _children(item, "polygon"):
        pts = [(float(xy[1]), -float(xy[2])) for xy in _children(_child(polygon, "pts"), "xy")]
        if pts:
            xs, ys = [x for x, _ in pts], [y for _, y in pts]
            out.open_areas.append((min(xs), min(ys), max(xs), max(ys)))


def apply(design, kicad: KicadBoard) -> str:
    """Puts into ``design`` (as ``read_dsn`` made it) what ``kicad`` adds:
    the board's minimum clearance, vias as large as its minimum ring and drill,
    the hole clearance (from vias, from pads whose ring is narrow, and from holes
    on layers their pad has no copper on), local clearances, text and drawings
    on copper. Returns a line saying what
    was taken, or "" if nothing was."""
    import shapely
    from weaveengine.board import Obstacle
    board, rules, r = design.board, design.board.rules, kicad.rules
    said = []
    index = {name: i for i, name in enumerate(board.layers + board.unrouted)}  # (the layers left out too: vias keep clear there)
    on = lambda canonical: index.get(kicad.layer_names.get(canonical, canonical))
    board.native_fills = []
    board.native_fill_status = dict(kicad.fill_status)
    board.native_fill_status["issues"] = list(kicad.fill_status.get("issues", []))
    for name, canonical, shape in kicad.fills:
        net, layer = design.net_ids.get(name), on(canonical)
        if net is None or layer is None:
            board.native_fill_status["issues"].append(f"Preenchimento não associado ao DSN: rede {name}, camada {canonical}")
            continue
        board.native_fills.append((net, layer, shape))
    board.native_fill_status["mapped_islands"] = len(board.native_fills)
    if kicad.fill_status.get("status") == "requires_refill":
        said.append(f"{len(board.native_fills)} ilhas de cobre nativo em cache; recálculo e DRC no KiCad pendentes")
    rules.min_width = max(r.get("min_track_width", 0.0), NARROWEST)
    rules.electrical_min_width = r.get("min_track_width", 0.0)
    rules.electrical_clearance = max(rules.electrical_clearance, r.get("min_clearance", 0.0))
    rules.electrical_edge = r.get("edge_clearance", 0.0)
    rules.electrical_via_drill = r.get("min_drill", 0.0)
    rules.electrical_via_diameter = r.get("via_diameter", 0.0)
    rules.electrical_via_annulus = r.get("via_annulus", 0.0)
    rules.electrical_hole_clearance = r.get("hole_clearance", 0.0)
    if r.get("min_clearance", 0.0) > rules.clearance + 1e-9:
        rules.clearance = r["min_clearance"]
        said.append(f"the board's minimum clearance, {rules.clearance:g} mm")
    drill = max(rules.via_drill, r.get("min_drill", 0.0))
    diameter = max(rules.via_diameter + drill - rules.via_drill, drill + 2.0 * r.get("via_annulus", 0.0), r.get("via_diameter", 0.0))
    if diameter > rules.via_diameter + 1e-9 or drill > rules.via_drill + 1e-9:
        rules.via_diameter, rules.via_drill = diameter, drill
        design.via_shapes = []
        design.via_padstack = f"Via[0-{len(board.layers) + len(board.unrouted) - 1}]_{round(diameter * 1000)}:{round(drill * 1000)}_um"
        said.append(f"vias of {diameter:g}/{drill:g} mm, the board's minimum ring and drill")
    hole = r.get("hole_clearance", 0.0)
    if hole > (rules.via_diameter - rules.via_drill) / 2.0 + 1e-9:
        rules.via_clearance = hole - (rules.via_diameter - rules.via_drill) / 2.0
    # Custom pads: their own copper. A DSN gives only its convex hull, which can
    # cover another pad (a reversible part's jumpers, bent round each other's pins).
    customs: dict[tuple[str, str], list[KicadPad]] = {}
    for kp in kicad.pads:
        if kp.outlines:
            customs.setdefault((kp.ref, kp.number), []).append(kp)
    shaped = 0
    for pad in board.pads if customs else ():
        ref, _, number = pad.name.split("@")[0].rpartition("-")
        best = None
        for kp in customs.get((ref, number), ()):
            for outline in kp.outlines:  # (as placed and mirrored: the one whose hull is the DSN's)
                off = outline.convex_hull.symmetric_difference(pad.shape).area / max(pad.shape.area, 1e-9)
                if off < 0.05 and (best is None or off < best[0]):
                    best = (off, outline, kp)
        if best and best[1].area < pad.shape.area * 0.98:
            pad.shape, pad.anchor = best[1], (best[2].x, best[2].y)
            shaped += 1
    if shaped:
        said.append(f"the shapes of {shaped} custom pads (a DSN has only their outline's hull)")
    # Pads: their local clearance, and what the hole clearance asks where the ring is narrow.
    found: dict[tuple[str, str], list[KicadPad]] = {}
    for pad in kicad.pads:
        found.setdefault((pad.ref, pad.number), []).append(pad)
    local = narrow = masked = 0
    for pad in board.pads:
        ref, _, number = pad.name.split("@")[0].rpartition("-")
        mine = found.get((ref, number))
        if not mine:
            continue
        cx, cy = pad.centre
        kp = min(mine, key=lambda p: (p.x - cx) ** 2 + (p.y - cy) ** 2)
        if (kp.x - cx) ** 2 + (kp.y - cy) ** 2 > 4.0:
            continue
        need = kp.clearance
        local += kp.clearance > rules.clearance + 1e-9
        # Foreign copper inside a pad's solder-mask opening is bared beside it: KiCad's "solder mask bridge".
        opening = kicad.mask if kp.mask is None else kp.mask
        if opening != -1:
            outer = frozenset(i for canonical in ("F.Cu", "B.Cu")
                              if (i := on(canonical)) is not None and pad.on(i)
                              and ("*" in kp.layers or canonical in kp.layers))
            pad.mask_layers = outer
            pad.mask_expansion = opening
            aperture = pad.shape.buffer(opening) if opening else pad.shape
            if not aperture.is_empty:
                board.mask_openings.extend((aperture, i, pad.name) for i in outer)
        if opening > rules.clearance - rules.margin + 1e-9:
            masked += 1
            need = max(need, opening)
        if kp.drill and kp.plated and hole > (kp.size - kp.drill) / 2.0 + 1e-9:
            narrow += hole - (kp.size - kp.drill) / 2.0 > rules.clearance + 1e-9
            need = max(need, hole - (kp.size - kp.drill) / 2.0)
        pad.clearance = max(pad.clearance, need)
    if local:
        said.append(f"local clearances on {local} pads")
    if masked:
        said.append(f"solder-mask openings wider than the clearance on {masked} pads")
    # Holes where no copper of their pad is: on every layer for one without plating, else on the layers it lacks.
    holes = 0
    every = frozenset(range(len(board.layers) + len(board.unrouted)))
    for kp in kicad.pads:
        if kp.hole is None:
            continue
        has = every if "*" in kp.layers else frozenset(i for i in (on(l) for l in kp.layers) if i is not None)
        bare = every if not kp.plated else every - has
        if bare:
            # (a local clearance of the pad holds its hole too: a mounting hole's 1.55 mm, against the board's 0.15)
            board.obstacles.append(Obstacle(kp.hole, layers=None if bare == every else bare, clearance=max(hole, kp.clearance), copper=True))
            holes += 1
    kept = [x for x in ("vias" if rules.via_clearance else "", f"{narrow} pads with a narrow ring" if narrow else "",
                        f"{holes} holes" if holes else "") if x]
    if kept and hole > 0:
        said.append(f"the hole clearance, {hole:g} mm, kept from " + ", ".join(kept))
    elif holes:
        said.append(f"{holes} holes kept clear")
    # Copper that is not a pad: its net is that of the pads it touches. One that joins two nets is a net tie, of no
    # net to KiCad: every trace keeps clear of the part of it outside those pads.
    pads = [p for p in board.pads]
    tree = shapely.STRtree([p.shape for p in pads]) if pads else None
    drawn = 0
    for shape, layer, _ in kicad.copper:
        i = on(layer)
        if i is None:
            continue
        touched = [pads[j] for j in tree.query(shape, predicate="intersects").tolist() if pads[j].layers is None or i in pads[j].layers] if tree else []
        nets = {p.net_id for p in touched}
        if len(nets) > 1:
            shape = shape.difference(shapely.union_all([p.shape for p in touched]))
            if shape.is_empty:
                continue
        net = next(iter(nets)) if len(nets) == 1 else -1
        board.obstacles.append(Obstacle(shape, net, frozenset({i}), copper=True))
        drawn += 1
    if drawn:
        said.append(f"{drawn} texts and drawings on copper")
    # Solder mask left open on purpose (drawn on a mask layer, or a pad of mask only): a trace of another net there
    # would be bared beside what is there (KiCad's "solder mask bridge"). Copper of the one net it already bares may.
    opened = 0
    for shape, layer, widened in kicad.openings:
        i = on(layer)
        if i is None or shape.is_empty:
            continue
        if widened and kicad.mask > 0:
            shape = shape.buffer(kicad.mask)
        nets = {pads[j].net_id for j in tree.query(shape, predicate="intersects").tolist() if pads[j].layers is None or i in pads[j].layers} if tree else set()
        if len(nets) > 1:
            continue
        net = next(iter(nets)) if nets else -1
        board.obstacles.append(Obstacle(shape, net, frozenset({i}), copper=net >= 0))
        opened += 1
    if opened:
        said.append(f"{opened} openings in the solder mask")
    board.margin = list(kicad.margin)
    # A pour whose fill has rounded corners has no copper in the corners of its outline (``plan.fanout``).
    for k, (net, at, shape) in enumerate(board.pours):
        for name, layer, outline, radius, chamfer in kicad.rounded:
            if on(layer) == at and design.net_ids.get(name) == net and outline.symmetric_difference(shape).area < 0.01 * shape.area:
                smooth = _smoothed(shape, radius, chamfer)
                if not smooth.is_empty:
                    board.pours[k] = (net, at, smooth)
                break
    return ", ".join(said)
