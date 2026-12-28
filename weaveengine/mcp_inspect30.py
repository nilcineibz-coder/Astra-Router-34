"""Consultas locais sobre um checkpoint validado pelo editor do Astra 30.

Coordenadas cartesianas em mm. Filtros espaciais incluem contato entre caixas.
A numeração de segmentos acompanha a ordem dos pontos da trilha, a partir de 0.
"""
import json
import math
from collections import Counter, defaultdict
from numbers import Integral

from shapely import get_num_coordinates

from weaveengine.board import drawn_width
from weaveengine.execution import connection_counts, fixed_fanout_ids
from weaveengine.io.dsn import UNIT_MM
from weaveengine.realize.relax import polyline_length

KINDS = ("nets", "pads", "components", "traces", "vias", "obstacles", "pending", "rules")
MAX_LIMIT = 200
_MAX_POINTS = 1024
_MAX_MEMBERS = 128
_PAGE_BYTES = 96 * 1024


def _json(value, compact=True):
    # Copiar inclusive os valores aninhados. Nenhuma referência ao checkpoint
    # nem campo de configuração, caminho ou estatística livre sai da consulta.
    if type(value) is float:
        return round(value, 9) if math.isfinite(value) else None
    if isinstance(value, dict):
        return {k: _json(v, compact) for k, v in value.items()}
    if isinstance(value, (list, tuple, range)):
        return [_json(v, compact) for v in value]
    if isinstance(value, str):
        return value if not compact or len(value) <= 512 else value[:511] + "…"
    if value is None or isinstance(value, (int, bool)):
        return value
    if isinstance(value, Integral):
        return int(value)
    return round(float(value), 9) if math.isfinite(value) else None


def _intersects(bounds, box):
    return (box is None or (bounds[0] <= box[2] and bounds[2] >= box[0]
                            and bounds[1] <= box[3] and bounds[3] >= box[1]))


def _bounds(points, radius=0.):
    x, y = zip(*points)
    return min(x)-radius, min(y)-radius, max(x)+radius, max(y)+radius


def _pad_bounds(pad):
    return _bounds([pad.centre], pad.radius) if pad.radius else pad.shape.bounds


class _View:
    def __init__(self, checkpoint, *, net=None, layer=None, box=None, offset=0, limit=None, geometry=False):
        self.design, self.result, _, self.want = checkpoint
        self.board = b = self.result.board
        self.stats = s = self.result.stats
        if "checkpoint_pad_groups" not in s:
            raise ValueError("Valide a conectividade da placa antes de consultar.")
        self.groups = s["checkpoint_pad_groups"]
        self.names = {**b.net_names, **self.design.net_names}
        self.layers = b.layers + b.unrouted
        self.all_layers = range(len(self.layers))
        self.pins = {p.pad_id: p for p in b.pads if not p.is_via}
        self.fixed = fixed_fanout_ids(self.result, "stub")
        self.fixed.update(s.get("fanout_wires", ()))
        self.fixed.update(s.get("local_necks", {}))
        self.locked = self.fixed | set(s.get("manual_locks", ()))
        self.manual_vias = set(s.get("manual_vias", ()))
        self.fixed_vias = fixed_fanout_ids(self.result, "via")
        self.width_regions = getattr(b, "width_regions", ())
        self.pour_keepouts = getattr(b, "pour_keepouts", ())
        if layer is not None and (type(layer) is not int or layer not in self.all_layers):
            raise ValueError("ID de camada inválido.")
        self.net, self.layer, self.box = self.resolve(net), layer, box
        self.offset, self.limit, self.geometry = offset, limit, geometry
        self.compact = limit is not None
        self.total = 0

    def shape(self, row, shape):
        # Nunca apresentar uma aproximação ou um polígono aberto como cobre real.
        if self.compact and (size := int(get_num_coordinates(shape))) > _MAX_POINTS:
            row.update(geometry_omitted=True, vertices=size)
        else:
            row["geometry"] = shape.__geo_interface__

    def rows(self, kind):
        if type(kind) is not str or kind not in KINDS:
            raise ValueError("Consulta desconhecida.")
        if type(self.geometry) is not bool:
            raise ValueError("include_geometry deve ser booleano.")
        for row in getattr(self, kind)():  # somente os nomes permitidos em KINDS
            yield _json(row, self.compact)

    def limits(self):
        r = self.board.rules
        scale = UNIT_MM[self.design.unit.lower()]
        factor = self.design.resolution / scale
        diameter = max((float(s[2])*scale for s in self.design.via_shapes if s[0] == "circle"),
                       default=r.via_diameter)
        return dict(clearance=max(self.want[0], r.electrical_clearance),
                    edge_clearance=max(self.want[1], r.electrical_edge),
                    default_width=r.trace_width, min_width=max(r.min_width, r.electrical_min_width),
                    protect_class_widths=r.protect_class_widths, grid=1/factor,
                    via_diameter=round(diameter*factor)/factor, via_drill=r.via_drill,
                    via_clearance=r.via_clearance, via_hole_spacing=r.via_hole_spacing,
                    min_via_drill=r.electrical_via_drill, min_via_diameter=r.electrical_via_diameter,
                    min_via_annulus=r.electrical_via_annulus, hole_clearance=r.electrical_hole_clearance)

    def resolve(self, net):
        if net is None:
            return None
        if type(net) is int and (net == -1 or net in self.names):
            return net
        if isinstance(net, str):
            matches = [i for i, name in self.names.items() if name == net]
            if len(matches) == 1:
                return matches[0]
        raise ValueError("Informe o ID ou o nome exato de uma rede da placa.")

    def net_fields(self, net):
        return dict(net=net, net_name=self.names.get(net))

    def layers_of(self, item):
        return self.all_layers if item.layers is None else sorted(item.layers)

    def take(self, net=None, layers=None, bounds=None):
        # Computar o total filtrado, materializando detalhes somente na página.
        if self.net is not None and net is not None and net != self.net:
            return False
        if self.layer is not None and layers is not None and self.layer not in layers:
            return False
        if bounds is not None and not _intersects(bounds, self.box):
            return False
        self.total += 1
        return not self.compact or self.offset < self.total <= self.offset + self.limit

    def allowed(self, net):
        return [i for i in self.all_layers if self.board.can_route(net, i)]

    def wire_geometry(self, w):
        r = self.result
        width = drawn_width(self.board, r.wire_net[w], w, self.stats)
        points = r.polylines[w]
        drops = r.teardrops.get(w, ())
        if drops:
            points = [*points, *(p for drop in drops for p in drop[:5])]
        return width, _bounds(points, width / 2)

    def nets(self):
        # A camada e a caixa devem corresponder ao mesmo objeto. Os totais e
        # os grupos de contato permanecem os da rede completa.
        counts, layers, visible = defaultdict(Counter), defaultdict(set), set()

        def add(net, kind, indices, bounds):
            counts[net][kind] += 1
            layers[net].update(indices)
            if (self.layer is None or self.layer in indices) and _intersects(bounds, self.box):
                visible.add(net)

        for p in (*self.pins.values(), *self.result.vias):
            add(p.net_id, "vias" if p.is_via else "pads", self.layers_of(p), _pad_bounds(p) if self.box else None)
        for o in self.board.obstacles:
            add(o.net_id, "vias" if o.via else "fixed_copper", self.layers_of(o), o.shape.bounds if self.box else None)
        for n, layer, shape in self.board.pours:
            add(n, "pours", [layer], shape.bounds if self.box else None)
        for w in self.result.polylines:
            add(self.result.wire_net[w], "traces", [self.result.wire_layer[w]],
                self.wire_geometry(w)[1] if self.box else None)

        for n in sorted(self.names):
            if (self.layer is not None or self.box is not None) and n not in visible:
                continue
            if not self.take(n):
                continue
            gs = self.groups.get(n, ())
            routed, total = connection_counts({n: gs})
            row = dict(id=n, name=self.names[n], layers=sorted(layers[n]), allowed_layers=self.allowed(n),
                       width=self.board.rules.drawn(n), plane=n in self.board.plane_nets,
                       **{k: counts[n][k] for k in ("pads", "traces", "vias", "fixed_copper", "pours")},
                       routed=routed, connections=total, pending=total-routed, group_count=len(gs))
            if not self.compact or sum(map(len, gs)) <= _MAX_MEMBERS:
                row["groups"] = gs
            else:
                row["groups_omitted"] = True  # consultar pads por rede, agrupando pelo campo group
            yield row

    def pads(self):
        refs = {i: c.reference for c in self.board.components for i in c.pads}
        # A validação já ordenou os terminais de cada grupo por ID.
        group = {i: g[0] for gs in self.groups.values() for g in gs for i in g}
        for i, p in sorted(self.pins.items()):
            layers = self.layers_of(p)
            bounds = _pad_bounds(p) if self.box else None
            if self.take(p.net_id, layers, bounds):
                center = p.centre
                if bounds is None:
                    bounds = _bounds([center], p.radius) if p.radius else p.shape.bounds
                row = dict(id=i, pad_id=i, name=p.name, component=refs.get(i), group=group.get(i),
                           **self.net_fields(p.net_id), layers=layers, center=center, bounds=bounds,
                           radius=p.radius, clearance=p.clearance, locked=True)
                if self.geometry and not p.radius:
                    self.shape(row, p.shape)
                yield row

    def components(self):
        owners = getattr(self.design, "native_owners", ())
        for i, c in enumerate(self.board.components):
            pads = [self.pins[key] for key in c.pads if key in self.pins]
            selected = [p for p in pads if self.net is None or self.net == p.net_id]
            if self.net is not None and not selected:
                continue
            layers = sorted({k for p in selected for k in self.layers_of(p)})
            if not pads:
                layers = [len(self.board.layers)-1 if c.side == "back" else 0]
            if self.layer is not None and self.layer not in layers:
                continue
            extents = [_pad_bounds(p) for p in pads]
            if outline := c.bounds():
                extents.append(outline)
            bounds = _bounds([(c.x, c.y), *(xy for box in extents for xy in (box[:2], box[2:]))])
            if not self.take(bounds=bounds):
                continue
            row = dict(id=i, reference=c.reference, value=c.value, footprint=c.footprint, side=c.side,
                       native_id=owners[i] if i < len(owners) else None, center=[c.x, c.y], rotation=c.rotation,
                       bounds=bounds, layers=sorted({k for p in pads for k in self.layers_of(p)}) or layers,
                       pad_count=len(c.pads), pads=c.pads, locked=True)
            if self.compact and len(c.pads) > _MAX_MEMBERS:
                row["pads"] = c.pads[:_MAX_MEMBERS]
                row["pads_truncated"] = True
            if self.geometry:
                if not self.compact or sum(map(len, c.outlines)) <= _MAX_POINTS:
                    row["outlines"] = c.outlines
                else:
                    row["geometry_omitted"] = True
            yield row

    def traces(self):
        r = self.result
        for w, points in sorted(r.polylines.items()):
            layer, net = r.wire_layer[w], r.wire_net[w]
            width, bounds = self.wire_geometry(w)
            if self.take(net, [layer], bounds):
                row = dict(id=w, wire=w, **self.net_fields(net), layer=layer, layer_name=self.layers[layer],
                           start=points[0], end=points[-1], segments=len(points)-1, width=width, bounds=bounds,
                           length_mm=polyline_length(points), pads=r.wire_pads.get(w),
                           locked=w in self.locked, fixed=w in self.fixed, teardrops=len(r.teardrops.get(w, ())))
                if self.geometry:
                    row["points"] = points
                    if self.compact and len(points) > _MAX_POINTS:
                        row["points"] = points[:_MAX_POINTS]
                        row["points_truncated"] = True
                    if row["teardrops"]:
                        row["teardrop_outlines"] = [poly[:5] for poly in r.teardrops[w]]
                yield row

    def vias(self):
        r = self.board.rules
        diameter = self.limits()["via_diameter"]
        for p in sorted(self.result.vias, key=lambda item: item.pad_id):
            key, layers = p.pad_id, self.layers_of(p)
            size = 2*p.radius if p.drill is not None else diameter
            bounds = _bounds([p.centre], size/2)
            if self.take(p.net_id, layers, bounds):
                manual = key in self.manual_vias
                yield dict(id=key, pad_id=key, center=p.centre, layers=layers, **self.net_fields(p.net_id),
                           diameter=size, drill=p.drill or r.via_drill, bounds=bounds, manual=manual,
                           fixed=key in self.fixed_vias, locked=not manual or key in self.fixed_vias)
        for i, o in enumerate(self.board.obstacles):
            if o.via and self.take(o.net_id, self.layers_of(o), o.shape.bounds):
                x0, y0, x1, y1 = o.shape.bounds
                yield dict(id=f"fixed:{i}", obstacle=i, native_id=getattr(o, "native_id", None),
                           **self.net_fields(o.net_id), center=[(x0+x1)/2, (y0+y1)/2],
                           diameter=max(x1-x0, y1-y0), drill=None, bounds=o.shape.bounds,
                           layers=self.layers_of(o), manual=False, fixed=True, locked=True)

    def areas(self):
        for i, o in enumerate(self.board.obstacles):
            kind = ("fixed_via" if o.via else "fixed_copper" if o.copper or o.net_id >= 0 else
                    "track_keepout" if getattr(o, "track_region", False) else "keepout")
            native = getattr(o, "native_id", getattr(o, "region_id", None))
            yield i, kind, o.net_id, self.layers_of(o), o.shape, dict(clearance=o.clearance, native_id=native)
        for i, shape in enumerate(self.board.no_via):
            yield f"no_via:{i}", "via_keepout", -1, self.all_layers, shape, {}
        for i, (layer, shape) in enumerate(self.pour_keepouts):
            yield f"no_pour:{i}", "pour_keepout", -1, [layer], shape, {}
        for i, (net, layer, shape) in enumerate(self.board.pours):
            native = self.board.pour_order[i][1] if i < len(self.board.pour_order) else None
            yield f"pour:{i}", "pour_outline", net, [layer], shape, dict(native_id=native)

    def obstacles(self):
        for key, kind, net, layers, shape, fields in self.areas():
            if self.take(net, layers, shape.bounds if self.box else None):
                row = dict(id=key, type=kind, **self.net_fields(net), layers=layers,
                           bounds=shape.bounds, locked=True, fixed=True, **fields)
                if self.geometry:
                    self.shape(row, shape)
                yield row

    def pending(self):
        def endpoint(p):
            return dict(pad_id=p.pad_id, name=p.name, center=p.centre, layers=self.layers_of(p))

        for key in sorted(self.result.unrouted):
            c = self.result.connections[key]
            a, b = self.pins[c.src], self.pins[c.dst]
            layers = sorted(set(self.layers_of(a)) | set(self.layers_of(b)))
            bounds = _bounds([a.centre, b.centre])
            if self.take(c.net_id, layers, bounds):
                yield dict(id=key, **self.net_fields(c.net_id), src=endpoint(a), dst=endpoint(b),
                           length_mm=c.air_len, bounds=bounds, allowed_layers=self.allowed(c.net_id))

    def rules(self):
        b = self.board
        bounds = b.outline.bounds
        if self.take(bounds=bounds):
            row = dict(id="board", type="board", bounds=bounds, **self.limits())
            if self.geometry:
                self.shape(row, b.outline)
            yield row
        for i, (layer, shape, low, high, native) in enumerate(self.width_regions):
            if self.take(layers=[layer], bounds=shape.bounds):
                row = dict(id=f"region:{i}", type="width_region", native_id=native,
                           layer=layer, bounds=shape.bounds, min_width=low, max_width=high)
                if self.geometry:
                    self.shape(row, shape)
                yield row
        for n in sorted(self.names):
            if self.take(n, bounds=bounds):
                row = dict(id=n, type="net", **self.net_fields(n), width=b.rules.drawn(n),
                           allowed_layers=self.allowed(n))
                if self.layer is not None:
                    row.update(layer=self.layer, allowed=b.can_route(n, self.layer))
                yield row


def overview(checkpoint) -> dict:
    """Resumo da placa, métricas físicas e parâmetros de edição em milímetros."""
    v = _View(checkpoint)
    b, r, s = v.board, v.result, v.stats
    native = getattr(v.design, "native_layers", {})
    by_layer = Counter(r.wire_layer[w] for w in r.polylines)
    layers = [dict(id=i, name=name, native_id=native.get(name), routing_layer=i < len(b.layers),
                   traces=by_layer[i]) for i, name in enumerate(v.layers)]
    fixed_vias = sum(o.via for o in b.obstacles)
    counts = dict(nets=len(v.names), pads=len(v.pins), components=len(b.components),
                  traces=len(r.polylines), locked_traces=len(v.locked.intersection(r.polylines)),
                  fixed_traces=len(v.fixed.intersection(r.polylines)), vias=len(r.vias)+fixed_vias,
                  fixed_vias=fixed_vias, pending=len(r.unrouted), rules=1+len(v.names)+len(v.width_regions),
                  obstacles=len(b.obstacles)+len(b.no_via)+len(v.pour_keepouts)+len(b.pours))
    routed, total = connection_counts(v.groups)
    length = s.get("length")
    if length is None:
        length = sum(map(polyline_length, r.polylines.values()))
    metrics = dict(routed=routed, connections=total, pending=total-routed,
                   completion=routed/total if total else 1., length_mm=length, copper_mm=s.get("copper"),
                   final_drc_ok=bool(s.get("final_drc_ok")) and not r.violations,
                   estimated_planes=b.estimated_planes)
    return _json(dict(units="mm", bounds=b.outline.bounds, layers=layers, counts=counts,
                      metrics=metrics, rules=v.limits()))


def iter_rows(checkpoint, kind, *, include_geometry=True):
    """Exportação local integral, sem cortes por página, vértices, grupos ou texto."""
    yield from _View(checkpoint, geometry=include_geometry).rows(kind)


def query(checkpoint, kind, *, net=None, layer=None, box=None, offset=0, limit=50, include_geometry=False) -> dict:
    """Página estável. Siga next_offset até null, inclusive para geometrias grandes."""
    if type(offset) is not int or not 0 <= offset <= 2**31-1:
        raise ValueError("Offset inválido.")
    if type(limit) is not int or not 1 <= limit <= MAX_LIMIT:
        raise ValueError(f"Limite de página entre 1 e {MAX_LIMIT}.")
    if box is not None and (not isinstance(box, (list, tuple)) or len(box) != 4
                            or any(type(x) not in (int, float) or not -1e12 < x < 1e12 for x in box)
                            or box[0] > box[2] or box[1] > box[3]):
        raise ValueError("Caixa esperada em mm [xmin, ymin, xmax, ymax].")
    v = _View(checkpoint, net=net, layer=layer, box=box, offset=offset, limit=limit, geometry=include_geometry)
    items, remaining = [], _PAGE_BYTES
    for item in v.rows(kind):
        size = len(json.dumps(item, ensure_ascii=False, allow_nan=False, separators=(",", ":")).encode("utf8"))
        if items and size > remaining:
            v.limit = len(items)  # segue contando os demais sem expandir a geometria
            continue
        items.append(item)
        remaining -= size
    end = offset + len(items)
    return dict(kind=kind, units="mm", total=v.total, offset=offset, limit=limit,
                next_offset=end if end < v.total else None, items=items)
