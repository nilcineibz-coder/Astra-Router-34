"""Design-rule check (design section 13.2). shapely in batch, via STRtree."""
from dataclasses import dataclass

import shapely
from shapely.geometry import LineString

from weaveengine.board import Board, NATIVE_COPPER_EPS

TOL = 1e-3  # mm. Traces are simplified to within half a micron, so allow one micron


@dataclass
class Violation:
    kind: str                  # "clearance", "outline", "spacing" or "crossing"
    wires: tuple[int, ...]
    distance: float
    required: float
    at: tuple[float, float]
    layer: int = 0


def check(board: Board, polylines: dict[int, list[tuple[float, float]]], wire_net: dict[int, int], layer: int = 0) -> list[Violation]:
    """Checks the traces of one layer against that layer's copper, the board edge and each other."""
    rules = board.rules
    copper_tol = NATIVE_COPPER_EPS if board.native_easyeda else TOL
    out: list[Violation] = []
    ids = [w for w, line in polylines.items() if len(line) >= 2]
    if not ids:
        return out
    lines = [LineString(polylines[w]) for w in ids]
    half = [rules.width(wire_net.get(w, -1)) / 2.0 for w in ids]
    regional = bool(getattr(board, "_local_zones", ()))
    if regional:
        from weaveengine.plan.local_rules import copper_clearance
        shapes = [line.buffer(radius) for line, radius in zip(lines, half)]
    widest = max(half)
    zones = [(g,low,high) for at,g,low,high,_ in getattr(board,"width_regions",()) if at==layer]
    if zones:
        from weaveengine._core import region_width_ok
        tree = shapely.STRtree([g for g,_,_ in zones])
        widths = [rules.drawn(wire_net.get(w,-1)) for w in ids]
        rows, cols = tree.query(lines,predicate="dwithin",distance=max(widths)/2)
        for i,j in zip(rows.tolist(),cols.tolist()):
            zone,low,high = zones[j]
            w = widths[i]
            if not region_width_ok(w,low,high) and lines[i].distance(zone) <= w/2:
                out.append(Violation("region_width",(ids[i],),w,low if w<low else high,
                                     _closest(lines[i],zone),layer))
    edge = rules.outline_inset - rules.base_width / 2.0

    # Trace centreline to foreign copper and keepouts: at least s + t/2.
    copper = [(p.shape, p.net_id, rules.apart(p.clearance)) for p in board.pads_on(layer)]
    copper += [(o.shape, o.net_id, rules.apart(o.clearance)) for o in board.obstacles_on(layer)]
    if regional:
        asks = [p.clearance for p in board.pads_on(layer)] + [o.clearance for o in board.obstacles_on(layer)]
    if copper:
        tree = shapely.STRtree([c[0] for c in copper])
        li, ci = tree.query(lines, predicate="dwithin", distance=max(c[2] for c in copper) + widest - copper_tol)
        for i, c in zip(li.tolist(), ci.tolist()):
            net = copper[c][1]
            if net >= 0 and net == wire_net.get(ids[i], -1):
                continue
            need = copper[c][2] + half[i]
            dist = lines[i].distance(copper[c][0])
            if regional and net >= -1 and dist < need - copper_tol:
                required = copper_clearance(board, layer, shapes[i], copper[c][0], rules.clearance)
                need = max(required, asks[c] + rules.margin if asks[c] > 0 else 0) + half[i]
            if dist < need - copper_tol:
                out.append(Violation("clearance", (ids[i],), dist, need, _closest(lines[i], copper[c][0]), layer))

    # Trace to board edge.
    boundary = board.outline.boundary  # the edge and its cutouts
    for i, line in enumerate(lines):
        need = edge + half[i]
        dist = line.distance(boundary)
        if dist < need - TOL or not board.outline.contains(line):
            out.append(Violation("outline", (ids[i],), dist, need, _closest(line, boundary), layer))

    # Wire to wire: independent crossing oracle (17.1) for every pair, and
    # copper-to-copper spacing s between different nets.
    threshold = rules.clearance + 2 * widest - copper_tol
    for i, j in _wire_pairs(lines, [polylines[w] for w in ids], threshold):
        if i >= j:
            continue
        pair = (ids[i], ids[j])
        need = rules.clearance + half[i] + half[j]
        if wire_net.get(pair[0], -1) == wire_net.get(pair[1], -2):
            continue  # one net: its traces may touch, overlap and share a trunk
        if lines[i].crosses(lines[j]):
            pt = lines[i].intersection(lines[j]).representative_point()
            out.append(Violation("crossing", pair, 0.0, need, (pt.x, pt.y), layer))
        else:
            dist = lines[i].distance(lines[j])
            if regional and dist < need - copper_tol:
                need = copper_clearance(board, layer, shapes[i], shapes[j], rules.clearance) + half[i] + half[j]
            if dist < need - copper_tol:
                out.append(Violation("spacing", pair, dist, need, _closest(lines[i], lines[j]), layer))
    return out


def _wire_pairs(lines, points, threshold):
    """Bound host scratch too: never build a whole-board quadratic bbox array."""
    from weaveengine import gpu_geometry
    tree = shapely.STRtree(lines)
    use_gpu = (gpu_geometry.enabled() and gpu_geometry.status()['fallback_reason'] is None
               and len(lines) >= gpu_geometry.MIN_PAIRS and threshold >= 0)
    bounds = shapely.bounds(lines) if use_gpu else None
    padding = max(0., threshold) + (1e-7 * (1 + abs(bounds).max(initial=0)) if use_gpu else 0.)
    # At most ~64K broad-phase pairs per query, including large boards.
    batch = max(1, min(128, 65536 // max(1, len(lines))))
    for start in range(0, len(lines), batch):
        candidates = None
        if use_gpu:
            box = bounds[start:start+batch]
            query = shapely.box(box[:, 0] - padding, box[:, 1] - padding,
                                box[:, 2] + padding, box[:, 3] + padding)
            ai, bi = tree.query(query)
            ai += start
            unique = ai < bi
            candidates = gpu_geometry.filter_pairs(points, ai[unique], bi[unique], threshold)
            if gpu_geometry.status()['fallback_reason'] is not None:
                use_gpu = False
        if candidates is None:
            ai, bi = tree.query(lines[start:start+batch], predicate="dwithin", distance=threshold)
            ai += start
        else:
            ai, bi = candidates
        for i, j in zip(ai.tolist(), bi.tolist()):
            if i < j:
                yield i, j


def _closest(a, b) -> tuple[float, float]:
    p = shapely.shortest_line(a, b).interpolate(0.5, normalized=True)
    return (p.x, p.y)
