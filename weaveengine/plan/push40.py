"""Bounded geometric shove on a single unresolved electrical pair.

All proposals are disposable. The owning controller must verify the resulting
copper and the old electrical groups before persisting one of them.
"""
from copy import copy
from itertools import product
from math import dist, isclose
from time import monotonic

from shapely import get_parts
from shapely.geometry import LineString, Point, box

from weaveengine import _core
from weaveengine.board import Pad
from weaveengine.manual30 import _Check
from weaveengine.plan.shove29 import _unchanged_outside


class _Overlay(_Check):
    """Mask only the old objects in this trial. Do not copy the board index."""
    replaced = frozenset()
    inserted = ()

    def nearby(self, layer, shape, radius=0.):
        rows = super().nearby(layer, shape, radius)
        return [item for item in rows if item.key not in self.replaced] + [
            item for item in self.inserted if item.layer == layer]


def _trial(editor):
    draft = copy(editor)
    draft._check = _Overlay.__new__(_Overlay)
    draft._check.__dict__.update(vars(editor._check))
    draft._check._windows = {}
    draft._check._window = None
    draft._check._trees = dict(editor._check._trees)
    draft._handles = {}
    return draft


def _mobile(editor, wire):
    stats = editor.result.stats
    if not editor.board.native_easyeda and editor.result.wire_net.get(wire) in editor.board.plane_nets:
        # A DSN carries zone outlines, not an audited refill after a shove.
        return False
    return (editor._movable(wire) and not editor.result.teardrops.get(wire)
            and not any(wire in stats.get(key, ()) for key in
                        ("manual_pins", "regional_wires", "humanization_widths", "fanout_wires", "local_necks")))


def _conflict(editor, net, lines, vias):
    """Return the first obstructed path and the actual object blocking it."""
    lc = editor._check
    for layer, width, path in lines:
        trace = lc.track(("proposal", 0), layer, net, path, width)
        if trace is None or not trace.line.is_simple:
            return None, None, None
        lc.last_blocker = None
        if lc.blocked(trace):
            return lc.last_blocker, trace, None
    for at, site in enumerate(vias):
        pad = Pad.circle(editor._next_pad + at, *site, lc.via_radius, net, is_via=True)
        lc.last_blocker = None
        if editor._via_check(pad):
            return lc.last_blocker, None, pad
    return ()


def _shifts(editor, net, blocker, trace, via, tick):
    """Use only a local window even for a long diagonal spanning the PCB."""
    lc = editor._check
    pitch = editor.rules.pitch
    layer = blocker.layer
    if trace is None:
        centre = Point(via.centre)
        guide = [via.centre, (centre.x + pitch, centre.y)]
        driver = (net, via.centre, via.radius, editor.rules.via_clearance, [layer])
        layers = []
    else:
        from shapely.ops import nearest_points
        centre = nearest_points(trace.line, blocker.line)[0]
        guide = list(trace.line.coords)
        driver = None
        layers = [layer]
    radius = max(10 * pitch, min(24 * pitch, trace.line.length if trace else 0.))
    area = box(centre.x - radius, centre.y - radius, centre.x + radius, centre.y + radius)
    rows, shapes = [], []
    for index, item in enumerate(lc.nearby(layer, area, 4 * pitch + lc.max_gap)):
        if index % 32 == 0:
            tick()
        kind, key = item.key[:2]
        if kind == "trace":
            rows.append((key, item.net, layer, item.width, editor.result.polylines[key], _mobile(editor, key)))
        else:
            for poly in get_parts(item.shape):
                if poly.geom_type == "Polygon" and not poly.is_empty:
                    shapes.append((item.net, layer, item.clearance, list(poly.exterior.coords)))
    tick()
    for _, cost, changes in _core.shove29(rows, shapes, guide, area.bounds, net,
                                         editor.width(net), lc.clearance, pitch, layers,
                                         [blocker.key[1]], driver):
        tick()
        if any(not _mobile(editor, wire) or
               not _unchanged_outside(area, editor.result.polylines[wire], path)
               for wire, path in changes):
            continue
        if editor._validate_move(changes):
            continue
        yield {wire: tuple(path) for wire, path in changes}, {}, cost


def _hinges(editor, blocker, trace, tick):
    """Only a generated, unshared through-via with exactly two movable legs."""
    if trace is None or not editor.settings.slide_vias:
        return
    lc = editor._check
    result = editor.result
    key = blocker.key[1]
    via = editor._pads[key]
    if (via.fanout or key in editor._fixed_vias or key in editor._via_ids
            or key in result.stats.get("regional_vias", ())
            or via.net_id in editor.board.plane_nets or via.layers is not None or via.radius is None
            or via.clearance > editor.rules.via_clearance
            or (via.drill is not None and not isclose(via.drill, editor.rules.via_drill, abs_tol=1e-6))
            or not isclose(lc.via_radius, via.radius, abs_tol=1e-6)):
        return
    incident = {}
    for layer in editor._layers:
        old = lc.entries["via", key, layer]
        for other in lc.nearby(layer, old.shape):
            if (old.key == other.key or old.net != other.net or not old.shape.intersects(other.shape)):
                continue
            kind, wire = other.key[:2]
            if kind != "trace" or not _mobile(editor, wire):
                return
            ends = result.wire_pads.get(wire)
            if not ends or key not in ends:
                return
            index = 0 if ends[0] == key else -1
            if dist(other.line.coords[index], via.centre) > 1e-6:
                return
            incident[wire] = index
    if len(incident) != 2 or len({result.wire_layer[w] for w in incident}) != 2:
        return

    centre = Point(via.centre)
    path = trace.line
    along = path.project(centre)
    foot = path.interpolate(along)
    axis = (centre.x - foot.x, centre.y - foot.y)
    if centre.distance(foot) < 1e-8:
        a, b = path.interpolate(max(0., along - .1)), path.interpolate(min(path.length, along + .1))
        axis = (a.y - b.y, b.x - a.x)
    clearance = max(lc.clearance, blocker.clearance)
    required = via.radius + trace.width / 2 + clearance
    trial = _trial(editor)
    chk = trial._check
    chk.replaced = {("via", key, layer) for layer in editor._layers}
    chk.hidden = frozenset(incident)
    span = required - centre.distance(foot) + .02 * editor.rules.pitch
    for shift in (span, required + .2 * editor.rules.pitch):
        for point in _core.regional_via_positions(via.centre, axis, shift):
            tick()
            point = chk.xy(point)
            if path.distance(Point(point)) < required:
                continue
            next_via = Pad.circle(key, *point, via.radius, via.net_id, is_via=True)
            if trial._via_check(next_via):
                continue
            moves = {}
            for wire, index in incident.items():
                pts = list(result.polylines[wire])
                pts[index] = point
                new = chk.trace(wire, pts)
                if new is None or not new.line.is_simple or chk.blocked(new) or not chk.allows_trace(
                        wire, pts, moved_end=True):
                    break
                moves[wire] = tuple(pts)
            else:
                yield moves, {key: point}, 2 * dist(via.centre, point)


def _plan(editor, net, lines, vias, tick):
    tick()
    if not lines or any(not editor.board.can_route(net, layer) or
                        not isclose(width, editor.width(net), abs_tol=1e-6)
                        for layer, width, _ in lines):
        return
    if vias and (not editor.settings.use_vias or len(vias) > editor.settings.max_vias):
        return
    lc = editor._check
    vias = [lc.xy(point) for point in vias]
    if any(dist(point, other) < editor.rules.via_site_spacing
           for i, point in enumerate(vias) for other in vias[:i]):
        return
    conflict = _conflict(editor, net, lines, vias)
    if not conflict or conflict[0] is None:
        return
    obstacle, trace, via = conflict
    kind, key = obstacle.key[:2]
    if kind == "trace" and _mobile(editor, key):
        changes = _shifts(editor, net, obstacle, trace, via, tick)
    elif kind == "via":
        changes = _hinges(editor, obstacle, trace, tick)
    else:
        return
    for moves, moved_vias, price in changes:
        tick()
        trial = _trial(editor)
        overlay = trial._check
        overlay.hidden = frozenset(moves)
        overlay.replaced = {("via", pid, layer) for pid in moved_vias for layer in editor._layers}
        overlay.inserted = [lc.trace(w, pts) for w, pts in moves.items()]
        if moved_vias:
            # _via_check reads drill centres from the pad table, too.
            trial._pads = dict(editor._pads)
        for pid, point in moved_vias.items():
            pad = Pad.circle(pid, *point, lc.via_radius, editor._pads[pid].net_id, is_via=True)
            trial._pads[pid] = pad
            overlay.inserted.extend(editor._via_item(pad, k) for k in editor._layers)
        if not _conflict(trial, net, lines, vias):
            cost = price + sum(LineString(path).length for _, _, path in lines)
            cost += editor.rules.pitch * (len(moves) + 4 * (len(vias) + len(moved_vias)))
            yield dict(moves=moves, lines=list(lines), vias=vias, moved_vias=moved_vias, cost=cost)


class _EndSlice(Exception):
    pass


def _collect(editor, net, options, check, limit):
    if limit <= 0 or net < 0:
        return []
    stop = monotonic() + 1.5

    def tick():
        check()
        if monotonic() >= stop:
            raise _EndSlice

    out, known = [], set()
    try:
        tick()
        trial = _trial(editor)
        for lines, vias in options:
            tick()
            for proposal in _plan(trial, net, lines, vias, tick):
                key = (tuple(sorted(proposal["moves"].items())), tuple(lines), tuple(vias))
                if key not in known:
                    out.append(proposal)
                    known.add(key)
                if len(out) >= limit:
                    break
            if len(out) >= limit:
                break
    except _EndSlice:
        pass
    return sorted(out, key=lambda p: p["cost"])


def empurrar(editor, net, lines, vias, check, *, limit=3):
    """Try a nominal-width route suggested by another recovery strategy."""
    lines = [(layer, width, tuple(map(tuple, points))) for layer, width, points in lines]
    return _collect(editor, net, [(lines, list(map(tuple, vias)))], check, limit)


def _guides(start, end, pitch):
    a, b = start, end
    normal = tuple(_core.manual_path(a, b, False))
    yield normal
    alternate = tuple(_core.manual_path(a, b, True))
    if alternate != normal:
        yield alternate
    # Angle both ends equally to open a parallel lane past a fixed obstacle.
    if max(abs(b[0]-a[0]), abs(b[1]-a[1])) > 3 * pitch:
        for factor in (1., -1., 2., -2., .5, -.5):
            offset = pitch * factor
            if abs(b[0]-a[0]) >= abs(b[1]-a[1]):
                left = a[0] + (1 if b[0] > a[0] else -1) * abs(offset), a[1] + offset
                right = b[0] - (1 if b[0] > a[0] else -1) * abs(offset), b[1] + offset
            else:
                left = a[0] + offset, a[1] + (1 if b[1] > a[1] else -1) * abs(offset)
                right = b[0] + offset, b[1] - (1 if b[1] > a[1] else -1) * abs(offset)
            if dist(left, right) < pitch:
                continue
            yield (a, *map(tuple, _core.manual_path(left, right, False)), b)


def _options(editor, src, dst):
    from weaveengine.plan.dogbone40 import _edge
    net = src.net_id
    width = editor.width(net)
    lc = editor._check
    a, b = lc.xy(src.centre), lc.xy(dst.centre)
    if a == b:
        return
    layers = [k for k in editor._layers if editor.board.can_route(net, k)]
    direct = [k for k in layers if src.on(k) and dst.on(k)]
    for path in _guides(a, b, editor.rules.pitch):
        for layer in direct:
            yield [(layer, width, path)], []
    if direct and all(p.shape.geom_type == "Polygon" and not p.shape.is_empty and
                      len(p.shape.exterior.coords) < 4096 for p in (src, dst)):
        for path in _core.surface_paths39(list(src.shape.exterior.coords), list(dst.shape.exterior.coords), width)[:7]:
            if src.shape.contains(Point(path[0])) and dst.shape.contains(Point(path[-1])):
                for layer in direct:
                    yield [(layer, width, tuple(path))], []
    if not editor.settings.use_vias or not editor.settings.max_vias:
        return
    # A via at the desired escape can itself be the driver for a cascade.
    def landing(pad, target, layer):
        if pad.on(layer):
            return [(lc.xy(pad.centre), [])]
        allowed = [k for k in layers if pad.on(k)]
        if not allowed:
            return []
        sites = _core.space30_sites(pad.centre, target.centre, pad.shape.bounds,
                                   lc.via_radius, editor.rules.pitch)
        out = []
        for q in sites:
            end = lc.xy(q)
            if not lc.via_radius <= pad.shape.distance(Point(end)) <= editor.settings.fanout_reach:
                continue
            start = _edge(pad, lc.xy(pad.centre), end, lc.xy)
            out.append((end, [(allowed[0], width, (start, end))]))
        return out

    for layer in layers:
        if src.on(layer) and dst.on(layer):
            continue
        left, right = landing(src, dst, layer), landing(dst, src, layer)
        # With two SMD ends avoid the full Cartesian product of drill sites.
        pairs = zip(left, right) if min(len(left), len(right)) > 1 else product(left, right)
        for (p, start), (q, finish) in pairs:
            if p == q:
                continue
            vias = ([p] if start else []) + ([q] if finish else [])
            for middle in dict.fromkeys(tuple(_core.manual_path(p, q, alt)) for alt in (False, True)):
                yield [*start, (layer, width, middle), *finish], vias


def propostas(editor, src, dst, check, *, limit=5):
    """Probe one pair without changing even the caller's pending mouse edit."""
    if src.net_id != dst.net_id:
        return []
    return _collect(editor, src.net_id, _options(editor, src, dst), check, limit)
