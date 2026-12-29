"""Read-only pad-to-via exits for one electrical recovery job."""
from copy import copy
from math import ceil, dist

from shapely.geometry import LineString, Point

from weaveengine import _core
from weaveengine.board import Pad
from weaveengine.plan.fanout import GAP, STEP, _dogbones
from weaveengine.plan.local_rules import LocalRules


def _edge(pad, centre, site, snap):
    """Start just inside real copper, even for a rotated or non-rectangular pad."""
    segment = LineString((centre, site)).intersection(pad.shape)
    if segment.geom_type == "LineString" and segment.length > .015:
        point = segment.interpolate(segment.length - .015)
        xy = snap((point.x, point.y))
        if pad.shape.contains(Point(xy)):
            return xy
    return centre


def _lateral(rectangle, radius, pitch, reach):
    """One bend beyond a pad edge to avoid an occupied via lane."""
    for a, b in zip(rectangle, rectangle[1:] + rectangle[:1]):
        length = dist(a, b)
        if length < 1e-9:
            continue
        # The rotated rectangle is not guaranteed to be clockwise.
        mid = ((a[0] + b[0]) / 2, (a[1] + b[1]) / 2)
        axis = (mid[0] - (rectangle[0][0] + rectangle[2][0]) / 2,
                mid[1] - (rectangle[0][1] + rectangle[2][1]) / 2)
        normal = dist((0, 0), axis)
        if normal < 1e-9:
            continue
        ux, uy = axis[0] / normal, axis[1] / normal

        def point(d, side):
            return mid[0] + d * ux - side * uy, mid[1] + d * uy + side * ux

        for depth in (radius + pitch, radius + 2 * pitch, radius + 3 * pitch):
            for side in (pitch / 2, -pitch / 2, pitch, -pitch):
                if depth + abs(side) * .414214 > reach:
                    continue
                yield (point(-.015, 0), point(depth - abs(side), 0), point(depth, side))


def escapes(editor, pad, target_xy, check, *, allow_neck=True, limit=8):
    """Return alternative through-vias with pad-first stubs, never a committed edit.

    A consumer must record a narrowed stub as a level-zero access_bom neck,
    then audit the complete assembled route, including the second via.
    """
    check()
    board, settings, rules = editor.board, editor.settings, editor.rules
    net = pad.net_id
    if (limit <= 0 or net < 0 or pad.is_via or not settings.use_vias or
            not settings.max_vias or settings.fanout_reach <= 0 or pad.shape.is_empty):
        return []
    allowed = [k for k in range(len(board.layers)) if board.can_route(net, k)]
    sources = [k for k in allowed if pad.on(k)]
    if not sources or len(sources) == len(allowed):
        return []

    # Share only the indexed copper. Probe reasons and local track-width
    # exceptions belong to this call, including when check() interrupts it.
    probe = copy(editor)
    local = probe._check = copy(editor._check)
    local._trees, local._windows, local._window = {}, {}, None
    local.rules = copy(rules)
    local.rules.net_drawn = dict(rules.net_drawn)
    nominal = rules.drawn(net)
    radius, reach = local.via_radius, settings.fanout_reach
    if radius <= 0 or radius >= reach:
        return []
    # Match the explicit permission gate of fabrication.measure_result.
    policy = None
    if (allow_neck and board.native_easyeda and settings.narrow_to_reach
            and settings.recuperacao_local and settings.fabrication_profile == "jlcpcb"
            and net in rules.escape_widths):
        policy = LocalRules.for_board(settings, board)
    part = next((c for c in board.components if pad.pad_id in c.pads), None)
    centre = pad.centre
    shape = pad.shape
    sites = _core.space30_sites(centre, target_xy, shape.bounds, radius, rules.pitch)
    rectangle = list(shape.minimum_rotated_rectangle.exterior.coords)[:4]
    via_ok = {}
    choices = {}

    def hole(x, y):
        check()
        xy = local.xy((x, y))
        if xy not in via_ok:
            distance = shape.distance(Point(xy))
            via = Pad.circle(probe._next_pad, *xy, radius, net, is_via=True)
            via_ok[xy] = radius <= distance <= reach and not probe._via_check(via)
        return via_ok[xy]

    for layer in sources:
        check()
        floor = nominal
        if policy is not None:
            name = board.net_names.get(net, str(net))
            regions = [low for at, area, low, _, _ in getattr(board, "width_regions", ())
                       if layer == at and area.covers(shape)]
            floor = max(rules.escape_widths[net], policy.minimum_width(name, layer, 0))
            if regions:
                floor = max(floor, _core.escape_floor(nominal, regions))
            floor = min(nominal, ceil(floor * 1000 - 1e-8) / 1000)
        local.rules.net_drawn[net] = floor

        def fits(path, width, contact):
            check()
            item = local.track(("trace", probe._next), layer, net, path, width)
            if item is None or not item.line.is_simple or item.width < floor - 1e-6:
                return False
            if contact:
                offset = shape.distance(Point(item.line.coords[0]))
                if offset > item.width / 2 - .01:
                    return False
                if width < nominal - 1e-6 and (
                        policy is None or item.line.length + offset > policy.neck_reach + 1e-9):
                    return False
            return not local.blocked(item)

        def offer(sections):
            stubs = tuple((width, tuple(map(local.xy, path))) for width, path in sections if path)
            if not stubs or any(not fits(path, width, i == 0)
                                for i, (width, path) in enumerate(stubs)):
                return
            xy = stubs[-1][1][-1]
            if not hole(*xy):
                return
            cost = sum(LineString(path).length * nominal / width
                       + rules.pitch * .25 * (len(path) - 2) for width, path in stubs)
            key = layer, xy
            if key not in choices or cost < choices[key]["cost"]:
                choices[key] = dict(xy=xy, layer=layer, stubs=stubs, cost=cost)

        staggered = _dogbones(pad, part, probe._pads, layer, radius,
                              rules.apart(rules.via_clearance), rules.via_drill_pitch)
        for point in dict.fromkeys((*staggered, *sites)):
            if not hole(*point):
                continue
            xy = local.xy(point)
            edge = _edge(pad, centre, xy, local.xy)
            for start in dict.fromkeys((edge, centre)):
                offer(((nominal, (start, xy)),))
                if (layer, xy) in choices:
                    break
            if floor < nominal - 1e-6 and (layer, xy) not in choices:
                offer(((floor, (edge, xy)),))

        # The Rust planner additionally tries lateral doglegs, maximizes
        # the narrow width and restores nominal copper as early as possible.
        if floor < nominal - 1e-6 and len(choices) < limit * 2:
            for width, narrow, tail in _core.adaptive_escape(
                    rectangle, floor, nominal, min(reach, policy.neck_reach),
                    radius, GAP, STEP, hole, fits):
                offer(((width, narrow), (nominal, tail)))
        if len(choices) < min(3, limit):
            # The adaptive width solver runs only for neck-eligible classes.
            # A laterally displaced via must remain possible at full width.
            for path in _lateral(rectangle, radius, rules.pitch, reach):
                if not hole(*path[-1]):
                    continue
                offer(((nominal, path),))
                if floor < nominal - 1e-6 and (layer, local.xy(path[-1])) not in choices:
                    offer(((floor, path),))

    ranked = sorted(choices.values(), key=lambda row: (
        row["cost"] + dist(row["xy"], target_xy), row["cost"], row["layer"], row["xy"]))
    # Several nearly identical offers should not displace an exit on the
    # opposite side. These are alternatives, not simultaneous drill sites.
    distinct, rest = [], []
    for row in ranked:
        if any(other["layer"] == row["layer"] and dist(row["xy"], other["xy"]) < radius
               for other in distinct):
            rest.append(row)
        else:
            distinct.append(row)
            if len(distinct) == limit:
                break
    return (distinct + rest)[:limit]
