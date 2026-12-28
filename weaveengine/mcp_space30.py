"""Read-only MCP probes. GEOS performs polygon arithmetic. Rust computes
clearance offsets, conflicts and candidate sites. No preview is committed.
"""
from collections import Counter

import shapely as geos

from weaveengine import _core
from weaveengine.board import NATIVE_COPPER_EPS as EPS
from weaveengine.manual30 import ManualEditor
from weaveengine.mcp_inspect30 import _View, _json


def _limit(limit):
    if type(limit) is not int or not 1 <= limit <= 20:
        raise ValueError("Use um limite inteiro de 1 a 20.")


def _axis(item):
    return (item.line if item.line is not None else
            item.centre if item.centre is not None else item.shape)


def _profile(item):
    return item.width / 2 + item.radius, item.clearance, item.keepout


def _zones(view, layer, width):
    for at, shape, low, high, key in view.width_regions:
        if layer == at and not _core.region_width_ok(width, low, high):
            yield shape, dict(type="width_region", id=key, min_width=low, max_width=high)


def _regions(free, limit, pitch):
    pieces = sorted((g for g in geos.get_parts(free) if g.area > 0.),
                    key=lambda g: (-g.area, g.bounds))
    rows = []
    for piece in pieces[:limit]:
        # GEOS returns a line from the interior point to the limiting edge.
        # Radius is extra centreline room, not a new allowed trace width.
        axis = geos.maximum_inscribed_circle(piece, tolerance=max(.001, pitch / 5))
        rows.append(dict(area_mm2=piece.area, bounds=piece.bounds,
                         center=axis.coords[0], radius_mm=axis.length))
    return len(pieces), rows


def analyze_space(checkpoint, *, net=None, layer=None, box=None, limit=10):
    """Conservative room for a trace centre. A crop is a window, not a wall."""
    _limit(limit)
    if box is not None and (not isinstance(box, (list, tuple)) or len(box) != 4
                            or any(type(n) not in (int, float) or not -1e12 < n < 1e12 for n in box)
                            or box[0] >= box[2] or box[1] >= box[3]):
        raise ValueError("Caixa esperada em mm [xmin, ymin, xmax, ymax] com área positiva.")
    view = _View(checkpoint, net=net, layer=layer)
    if view.net == -1:
        raise ValueError("Escolha uma rede com cobre roteável ou omita o filtro.")
    outline = view.board.outline
    window = geos.box(*box) if box is not None else outline
    area = outline.intersection(window).area
    check = ManualEditor(*checkpoint)._check
    rules = view.board.rules
    width = check.rounded(rules.drawn(view.net) if net is not None else rules.trace_width)
    layers = []
    for at in (view.all_layers if layer is None else [layer]):
        # Without a net this is a generic signal. Never claim an exclusive
        # plane or the unassigned copper (-1) as available for that signal.
        allowed = view.board.can_route(-1 if net is None else view.net, at)
        row = dict(layer=at, name=view.layers[at], allowed=allowed,
                   free_area_mm2=0., free_fraction=0., region_count=0, regions=[])
        layers.append(row)
        if not allowed:
            row["reason"] = "layer_policy"
            continue
        if area <= 0.:
            row["reason"] = "outside_board"
            continue
        items = [item for item in check.entries.values()
                 if item.layer == at and (item.keepout or item.net != view.net)]
        regions = [shape for shape, _ in _zones(view, at, width)]
        profiles = [_profile(o) for o in items] + [(0., 0., True)] * len(regions)
        inset, offsets = _core.space30_offsets(width, check.clearance, check.edge, profiles)
        free = outline.buffer(-inset, quad_segs=16).intersection(window)
        if offsets and not free.is_empty:
            axes = [_axis(o) for o in items] + regions
            shields = geos.buffer(axes, offsets, quad_segs=16)
            free = free.difference(geos.union_all(shields[geos.intersects(shields, free)]))
        count, samples = _regions(free, limit, rules.pitch)
        row.update(free_area_mm2=free.area, free_fraction=min(1., free.area / area),
                   region_count=count, regions=samples)
    return _json(dict(units="mm", net=view.net, box=box if box is not None else outline.bounds,
                      area_mm2=area, width_mm=width, clearance_mm=check.clearance,
                      edge_clearance_mm=check.edge, layers=layers,
                      estimated_planes=view.board.estimated_planes,
                      scope="Estimativa para o eixo de trilha. Sem rede, considera sinal genérico. "
                            "Áreas de preenchimento recalculável não são cobre fixo. "
                            "Espaço local não prova conectividade ou viabilidade de via."))


def _object(view, item, refs):
    kind, key = item.key[:2]
    row = dict(type=kind, id=key, **view.net_fields(item.net))
    if kind == "fixed":
        obj = view.board.obstacles[key]
        row["type"] = ("fixed_via" if obj.via else "fixed_copper" if not item.keepout else
                       "track_keepout" if getattr(obj, "track_region", False) else "keepout")
        row["native_id"] = getattr(obj, "native_id", getattr(obj, "region_id", None))
    elif kind in ("trace", "drop"):
        row.update(wire=key, locked=key in view.locked)
    elif kind == "pad":
        row.update(component=refs.get(key), pad_id=key, name=view.pins[key].name)
    return row


def _collisions(view, check, layer, points, width, refs):
    """Explain measured conflicts, including those after the first veto."""
    line = geos.LineString([check.xy(point) for point in points])
    radius = width / 2
    gap = line.distance(check.boundary) - radius
    inside = view.board.outline.covers(line)
    if not inside or gap < check.edge - EPS:
        yield dict(type="board_edge", within_outline=inside,
                   gap_mm=gap if inside else None, required_mm=check.edge)
    for shape, region in _zones(view, layer, width):
        if line.distance(shape) <= radius:
            yield region
    objects = [o for o in check.nearby(layer, line, radius + check.max_gap + .001)
               if o.keepout or o.net != view.net]
    if objects:
        distances = geos.distance(line, [_axis(o) for o in objects])
        rows = [(_profile(o), d) for o, d in zip(objects, distances)]
        seen = set()
        for index, gap, required in _core.space30_conflicts(width, check.clearance, rows):
            item = objects[index]
            if item.key[:2] in seen:
                continue
            seen.add(item.key[:2])
            nearest = geos.shortest_line(line, _axis(item))
            yield dict(**_object(view, item, refs), gap_mm=gap, required_mm=required,
                       point=nearest.coords[0])


def _paths(view, editor, src, dst, layers, limit, refs):
    check = editor._check
    width = check.rounded(editor.width(view.net))
    for at in layers:
        seen = set()
        for alternate, free in ((False, False), (True, False), (False, True)):
            trial = editor.draw(view.net, at, src.centre, dst.centre, alternate, free)
            points = next(iter(trial.paths.values()), ())
            if points in seen or len(points) < 2:
                continue
            seen.add(points)
            hits = list(_collisions(view, check, at, points, width, refs))
            yield dict(layer=at, alternate=alternate, free=free, points=points,
                       local_ok=trial.ok, reason=trial.reason,
                       blocker_count=len(hits), blockers=hits[:limit])


def _samples(view, editor, pin, target, at, destinations, limit):
    check = editor._check
    sites, failures = [], Counter()
    for point in _core.space30_sites(pin.centre, target.centre, pin.shape.bounds,
                                     check.via_radius, view.board.rules.pitch):
        # A through via passes through all layers. The editor validates the
        # same barrel for any allowed destination, with the same approach.
        trial = editor.via(view.net, at, destinations[0], point, start=pin.centre)
        if trial.ok:
            sites.append(trial.via.centre)
            if len(sites) >= limit:
                break
        else:
            failures[trial.reason.split(" · ")[0]] += 1
    return dict(pad_id=pin.pad_id, layer=at, to_layers=destinations, sites=sites,
                attempted=len(sites) + failures.total(),
                rejected=failures.total(), reasons=dict(failures.most_common(limit)))


def diagnose(checkpoint, connection: int, *, limit=10):
    """Probe one pending airwire, without modifying its revision or proposal."""
    _limit(limit)
    if type(connection) is not int or connection not in checkpoint[1].unrouted:
        raise ValueError("Informe o ID de uma ligação em pending nesta revisão.")
    conn = checkpoint[1].connections[connection]
    view = _View(checkpoint, net=conn.net_id)
    src, dst = view.pins[conn.src], view.pins[conn.dst]
    refs = {p: comp.reference for comp in view.board.components for p in comp.pads}
    allowed = view.allowed(view.net)
    direct = [at for at in allowed if src.on(at) and dst.on(at)]
    editor = ManualEditor(*checkpoint)

    def endpoint(pad):
        return dict(pad_id=pad.pad_id, component=refs.get(pad.pad_id), name=pad.name,
                    center=pad.centre, layers=view.layers_of(pad),
                    usable_layers=[at for at in allowed if pad.on(at)])

    paths = list(_paths(view, editor, src, dst, direct, limit, refs))
    samples = []
    if len(allowed) > 1:
        for pin, target in ((src, dst), (dst, src)):
            # PTH pads already reach every allowed layer.
            for at in allowed:
                destinations = [other for other in allowed if not pin.on(other)]
                if pin.on(at) and destinations:
                    samples.append(_samples(view, editor, pin, target, at, destinations, limit))
    return _json(dict(connection=connection, units="mm", **view.net_fields(view.net),
                      src=endpoint(src), dst=endpoint(dst), allowed_layers=allowed,
                      width_mm=editor.width(view.net), direct_layers=direct, paths=paths,
                      via_samples=samples, estimated_planes=view.board.estimated_planes,
                      scope="Sondagens locais entre terminais e saídas de via independentes. "
                            "Nenhuma delas comprova impossibilidade de desvio ou ganho elétrico. "
                            "Confirme o conjunto com simular e DRC."))
