"""Geometry cleanup for an accepted EasyEDA checkpoint."""
from math import atan2, degrees, dist
import time

from shapely.geometry import LineString, Point


def angle(a, b, c):
    ux, uy = a[0] - b[0], a[1] - b[1]
    vx, vy = c[0] - b[0], c[1] - b[1]
    return abs(degrees(atan2(ux * vy - uy * vx, ux * vx + uy * vy)))


def acute_count(lines):
    return sum(1 for pts in lines.values() for a, b, c in zip(pts, pts[1:], pts[2:])
               if a != b and b != c and angle(a, b, c) < 90 - 1e-7)


def clean(points, tolerance):
    out = [points[0]]
    for b, c in zip(points[1:-1], points[2:]):
        inside = angle(out[-1], b, c)
        if dist(out[-1], b) >= .02 and dist(b, c) >= .02 and tolerance <= inside <= 180 - tolerance:
            out.append(b)
    out.append(points[-1])
    return out


def octilinear(a, b):
    x, y = b[0] - a[0], b[1] - a[1]
    d = min(abs(x), abs(y))
    if d <= 1e-9 or abs(abs(x) - abs(y)) <= 1e-9:
        return []
    dx = d if x > 0 else -d
    dy = d if y > 0 else -d
    return [(a[0] + dx, a[1] + dy), (b[0] - dx, b[1] - dy)]


def _chamfer(a, b, c):
    if not 1e-7 < angle(a, b, c) < 90 - 1e-7:
        return None
    left, right = dist(a, b), dist(b, c)
    step = min(.02, left / 3, right / 3)
    if step <= .001:
        return None
    return [tuple(v + (u - v) * step / length for u, v in zip(endpoint, b))
            for endpoint, length in ((a, left), (c, right))]


def _junction(wire, points, index, check):
    trace = check.entries["trace", wire]
    a, b = points[index], points[1 if index == 0 else -2]
    point = Point(a)
    attached = [o for o in check.nearby(trace.layer, point, check.rules.width(trace.net))
                if o.key != trace.key and o.net == trace.net and o.shape.covers(point)]
    if any(o.key[0] != "trace" for o in attached):
        return None  # pad, via and fixed contacts stay at the original place
    for other in attached:
        for start, end in zip(other.line.coords, list(other.line.coords)[1:]):
            line = LineString([start, end])
            if line.length < .002 or line.distance(point) > 1e-6:
                continue
            here = line.project(point)
            there = line.project(Point(b))
            if .001 < here < line.length - .001 and .001 < there < line.length - .001 and abs(there - here) > .001:
                return tuple(line.interpolate(there).coords[0])
    return None


def finish(result, settings, check, *, ready=lambda: True):
    """Propose a batch while checking edits against the already updated index."""
    start = time.perf_counter()
    changes = {}
    attempted = 0
    for wire in result.polylines:
        if not ready():
            break
        if check.redundant(wire):
            changes[wire] = None
            check.remove(("trace", wire))
            attempted += 1
    for wire, original in result.polylines.items():
        if not ready():
            break
        if ("trace", wire) not in check.entries:
            continue
        points = list(original)
        cleaned = clean(points, settings.acabamento_alinhamento_graus)
        if cleaned != points:
            attempted += 1
            if check.allows_trace(wire, cleaned):
                points = cleaned
                check.update_trace(wire, points)
        if settings.remover_angulos_agudos:
            chamfered = [points[0]]
            for a, b, c in zip(points, points[1:], points[2:]):
                chamfered.extend(_chamfer(a, b, c) or [b])
            chamfered.append(points[-1])
            if chamfered != points:
                attempted += 1
                if check.allows_trace(wire, chamfered):
                    points = chamfered
                    check.update_trace(wire, points)
            for i in (0, -1):
                target = _junction(wire, points, i, check)
                if target is not None:
                    moved = list(points)
                    moved[i] = target
                    attempted += 1
                    if check.allows_trace(wire, moved, moved_end=True):
                        points = moved
                        check.update_trace(wire, points)
        if settings.estilo_cantos == "45":
            i = 0
            while i < len(points) - 1 and ready():
                for corner in octilinear(points[i], points[i + 1]):
                    changed = [*points[:i+1], corner, *points[i+1:]]
                    attempted += 1
                    if settings.remover_angulos_agudos:
                        first, stop = max(i - 1, 0), i + 3
                        before = acute_count({wire: points[first:stop]})
                        after = acute_count({wire: changed[first:stop + 1]})
                        if after > before:
                            continue
                    if check.allows_trace(wire, changed):
                        points = changed
                        check.update_trace(wire, points)
                        i += 1
                        break
                i += 1
        if points != list(original):
            changes[wire] = points
    return changes, dict(attempted=attempted, seconds=time.perf_counter() - start)
