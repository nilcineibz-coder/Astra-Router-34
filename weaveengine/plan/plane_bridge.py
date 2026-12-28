"""Adapt a local window of measured copper contacts to the native plane planner."""
from math import dist

from shapely.geometry import LineString, Point
from shapely.ops import nearest_points

from weaveengine.board import Obstacle, Pad, circle_polygon
from weaveengine.execution import _candidate
from weaveengine.plan.islands import net_access


def proposals(ctx, base, target, area, first_pin, check, *, focus_pair=None, access=None):
    from weaveengine import _core
    from weaveengine.plan.regional import Patch, _approach_obstacles, _route_window, output

    if focus_pair is None:
        conn = ctx.conns[target]
        focus_pair = conn.net_id, conn.src, conn.dst
    net, src, dst = focus_pair
    board = base.board
    if not (board.native_easyeda and board.estimated_planes and net in board.plane_nets):
        return
    if access is None:
        access = net_access(base, net, check)
    parts = access["groups"].get(net, ())
    group = {pid: min(part) for part in parts for pid in part}
    for (kind, idx), part in access["vias"].items():
        if kind == "pad" and part:
            group[idx] = min(part)
    focus = {group[pid] for pid in (src, dst) if pid in group}
    live = {min(part) for _, _, _, part in access["islands"]}
    if not focus or not live or len(parts) < 2:
        return
    groups = [(min(part), len(part), min(part) in live) for part in sorted(parts, key=min)]
    half = board.rules.drawn(net) / 2
    inset = circle_polygon(0, 0, half).bounds[2] + 1e-8
    inside = area.buffer(-max(inset, board.rules.clearance + inset))
    sources = [(p, group[p.pad_id]) for p in (*board.pads, *base.vias) if p.net_id == net and p.pad_id in group
               and inside.covers(p.shape)]
    shapes = [(layer, island.intersection(inside).buffer(-inset), min(part), "island")
              for _, layer, island, part in access["islands"] if island.intersects(inside)]
    shapes += [(layer, shape, min(part), "trace") for layer, shape, part in access["traces"]
               if shape.intersects(inside)]
    for (kind, key), part in access["vias"].items():
        if kind == "fixed" and part:
            obs = access["fixed"][key]
            if inside.covers(obs.shape):
                shapes.extend((layer, obs.shape.representative_point(), min(part), "via")
                              for layer in range(len(board.layers)) if obs.on(layer))
    surfaces = [(layer, shape.intersection(inside), owner, kind) for layer, shape, owner, kind in shapes
                if board.can_route(net, layer) and shape.intersects(inside)]
    endpoints, links, guards, pins = [], [], {}, {}
    fill = access["fill_geometry"]

    def connect(source, owner, terminal, other, layer, kind):
        if source.pad_id == terminal.pad_id or owner == other:
            return
        if layer not in guards:
            guards[layer] = _approach_obstacles(fill, net, layer, area, half)
        length = dist(source.centre, terminal.centre)
        line = LineString((source.centre, terminal.centre))
        blocked = (not source.on(layer) or not fill.inside.covers(line)
                   or (guards[layer] is not None and guards[layer].intersects(line)))
        links.append((owner, other, length, blocked))
        endpoints.append((source, terminal, kind))

    for i, (source, owner) in enumerate(sources):
        check()
        for destination, other in sources[i+1:]:
            if owner == other or not (owner in focus or other in focus or owner in live or other in live):
                continue
            allowed = [layer for layer in range(len(board.layers)) if destination.on(layer) and board.can_route(net, layer)]
            if allowed:
                layer = next((layer for layer in allowed if source.on(layer)), allowed[0])
                connect(source, owner, destination, other, layer, "pad" if not destination.is_via else "via")
        for layer, surface, other, kind in surfaces:
            if other == owner or not (owner in focus or other in focus or other in live):
                continue
            point, _ = nearest_points(surface, Point(source.centre))
            key = layer, point.x, point.y
            if key not in pins:
                pins[key] = Pad.circle(first_pin + len(pins), point.x, point.y, half, net, layers=frozenset({layer}))
            connect(source, owner, pins[key], other, layer, kind)
    check()
    part_by_id = {min(part): part for part in parts}
    for trial in _core.regional_plane_bridges(groups, sorted(focus), links, 8):
        check()
        pairs = [(net, endpoints[i][0].pad_id, endpoints[i][1].pad_id) for i in trial]
        extras = {p.pad_id: p for i in trial for p in endpoints[i][:2] if p.pad_id >= first_pin}
        raw = _route_window(ctx, base, area, pairs, list(extras.values()), frozenset(), (), 0, check,
                            max(ctx.next_pad, first_pin + len(pins)))
        if raw is None:
            continue
        lines, vias, zones, triangles, _ = raw
        local = ctx.options.local_rules
        name = board.net_names.get(net, "")
        if local and local.amps.get(name.strip().casefold(), 0) > 0:
            # The project specifies a net load but no plated-barrel current rating.
            # Route a shared supply branch at full rated width on a single layer.
            if (vias or any(endpoints[i][2] == "via" or endpoints[i][0].is_via for i in trial)
                    or len({layer for _, layer, _, _ in lines}) > 1
                    or any(2 * half + 1e-9 < local.minimum_width(name, layer, 0)
                           for _, layer, _, _ in lines)):
                continue
        ids = sorted({g for i in trial for g in links[i][:2]})
        # Claim only pending MST edges whose actual endpoints are in the joined components.
        # The main process checks all witnesses after its independent repour/DRC.
        roots = frozenset(w for w in base.unrouted if (c := ctx.conns.get(w)) and c.net_id == net
                          and group.get(c.src) in ids and group.get(c.dst) in ids and group[c.src] != group[c.dst])
        first = max(ctx.next_wire, max(base.polylines, default=0) + 1)
        tracks = tuple((w, *line) for w, line in enumerate(lines, first))
        copper = tuple(Obstacle(LineString(pts).buffer(half), net, frozenset({layer})) for _, _, layer, pts, _ in tracks)
        witnesses = sorted(p for g in ids for p in part_by_id[g])
        details = dict(plane_bridge=True, net=net, witnesses=witnesses, groups=ids,
                       anchors=[endpoints[i][2] for i in trial], bounds=area.bounds, roots=sorted(roots),
                       level="Bom", tracks=len(tracks), vias=len(vias), triangles=triangles)
        patch = Patch(roots, tracks, vias, zones, copper, details)
        candidate = _candidate(base)
        for key in ("wire_net", "wire_layer", "wire_pads"):
            setattr(candidate, key, dict(getattr(base, key)))
        yield patch, output(candidate, (patch,))
