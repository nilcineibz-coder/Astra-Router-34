"""Manual copper transactions. Rust proposes geometry; reuse the editor's
physical oracle and maintain only the touched entries of its spatial index.
Neither preview nor undo mutates the checkpoint that started the session.
"""
from collections import defaultdict
from copy import copy
from dataclasses import dataclass, field, replace

from shapely import STRtree, prepare
from shapely.geometry import Point, LineString
from shapely.ops import polygonize, unary_union

from weaveengine import _core
from weaveengine.board import Pad, NATIVE_COPPER_EPS as EPS, drawn_width, width_violation
from weaveengine.execution import _candidate, fixed_fanout_ids
from weaveengine.realize.local_check import Copper, LocalCheck

Pt = tuple[float, float]


@dataclass(frozen=True)
class Hit:
    kind: str
    wire: int
    segment: int
    point: Pt
    net: int


@dataclass(frozen=True)
class Preview:
    ok: bool
    reason: str = ""
    paths: dict = field(default_factory=dict)
    via: Pad | None = None
    limited: bool = False


@dataclass(frozen=True)
class _Wire:
    wire: int
    net: int
    layer: int
    points: tuple
    widened: float | None = None
    pads: tuple | None = None
    drops: tuple = ()
    pins: tuple = ()


@dataclass(frozen=True)
class _Edit:
    old: tuple = ()
    new: tuple = ()
    add: Pad | None = None
    remove: Pad | None = None
    toggle: int | None = None
    deleted_net: int | None = None
    deleted_many: tuple = ()
    pin_toggle: tuple | None = None


class _Check(LocalCheck):
    """A trial batch sees the stationary copper, never stale copies of itself."""

    hidden = frozenset()

    def __init__(self, *args):
        self._trees = {}
        self._window = None
        self._windows = {}
        super().__init__(*args)

    def put(self, item):
        self._windows.clear()
        self._trees.pop(item.layer, None)
        super().put(item)

    def remove(self, key):
        self._windows.clear()
        if key in self.entries:
            self._trees.pop(self.entries[key].layer, None)
        super().remove(key)

    def _tree(self, layer):
        # Query the exact axes/centres used by the clearance check. Inflate
        # the query by the widest copper in each group, never approximate a
        # round pad or a track by an inscribed polygon when pruning.
        if layer not in self._trees:
            groups = defaultdict(list)
            for v in self.entries.values():
                if v.layer == layer:
                    size = v.width / 2 + v.radius
                    groups[0 if not size else 1 if size <= .5 else 2].append(v)
            trees = []
            for rows in groups.values():
                limit = max(v.width / 2 + v.radius for v in rows)
                axes = [v.line if v.line is not None else v.centre if v.centre is not None
                        else v.shape for v in rows]
                trees.append((STRtree(axes), rows, limit))
            self._trees[layer] = trees
        return self._trees[layer]

    def _long(self, layer, shape, radius):
        return [rows[i] for tree, rows, limit in self._tree(layer)
                for i in tree.query(shape, predicate="dwithin", distance=radius+limit+1e-6)]

    def focus(self, old):
        # Reuse the same conservative neighborhood across bisection steps
        # while each query is provably inside it. Larger motions fall through
        # to a fresh query. No clearance decision is cached.
        self._window = None
        x0, y0, x1, y1 = old.line.bounds
        if (x1 - x0) * (y1 - y0) < 40.:
            return
        if old.key not in self._windows:
            if len(self._windows) >= 5:
                self._windows.clear()
            reach = old.width / 2 + self.max_gap + .002
            area = old.line.buffer(old.width / 2 + .45, quad_segs=4)
            prepare(area)
            self._windows[old.key] = (old.layer, area, reach, self._long(old.layer, area, reach))
        self._window = self._windows[old.key]

    def nearby(self, layer, shape, radius=0.):
        # For long diagonal traces the bounding box of the old grid covers
        # most of a board. Use GEOS to cull distant objects for all bisections.
        x0, y0, x1, y1 = shape.bounds
        window = self._window
        if window and layer == window[0] and radius <= window[2] and window[1].covers(shape):
            neighbors = window[3]
        elif (x1 - x0 + 2 * radius) * (y1 - y0 + 2 * radius) > 40.:
            neighbors = self._long(layer, shape, radius)
        else:
            neighbors = super().nearby(layer, shape, radius)
        if not self.hidden:
            return neighbors
        return [v for v in neighbors
                if v.key[0] not in ("trace", "drop") or v.key[1] not in self.hidden]

    def label(self, item):
        self.last_blocker = item
        kind, key = item.key[:2]
        if kind == "pad":
            return f"pad {self.board.pad(key).name or key}"
        if kind == "fixed":
            obj = self.board.obstacles[key]
            kind = "via fixa" if obj.via else "área restrita" if item.keepout else "cobre fixo"
            return f"{kind} {getattr(obj, 'native_id', key)}"
        return f"{'via' if kind == 'via' else 'trilha'} {key}"

    def blocked(self, item, swept=None):
        # LocalCheck also enforces width regions, electrical floors, class and
        # layer rules. During mouse edits use strict edge and keepout bounds,
        # including the entire swept area between successive cursor positions.
        line = item.line
        body = swept if swept is not None else (line if line is not None else item.centre)
        radius = item.width / 2 if line is not None else item.radius
        if not self.outline.covers(body) or body.distance(self.boundary) - radius < self.edge - EPS:
            return f"Borda da placa · mínimo {self.edge:.4f} mm"
        if swept is not None and width_violation(self.board, item.layer, body, item.width, radius):
            return "O deslocamento atravessaria uma região de largura restrita"
        nearby = self.nearby(item.layer, body, radius + self.max_gap + .001)
        for other in nearby:
            if other.key == item.key:
                continue
            if other.keepout:
                if line is None and getattr(self.board.obstacles[other.key[1]], 'track_region', False):
                    continue
                if body.distance(other.shape) < radius - EPS:
                    return f"Bloqueado por {self.label(other)}"
            elif other.net != item.net:
                dest = (other.line if other.line is not None else
                        other.centre if other.centre is not None else other.shape)
                gap = body.distance(dest) - radius - other.width / 2 - other.radius
                floor = max(self.clearance, item.clearance, other.clearance)
                if gap < floor - EPS:
                    return f"Folga até {self.label(other)} · {gap:.4f} mm · mínimo {floor:.4f} mm"
        if swept is None and not self.allows_copper(item, nearby):
            return "Fora das regras de largura, camada ou afastamento"
        return ""


class ManualEditor:
    """State owned by one manual editor. All distances are in mm."""

    def __init__(self, design, result, settings, want):
        self.design, self.settings = design, settings
        self.result = draft = _candidate(result)
        draft.teardrops = dict(result.teardrops)
        for name in ("wire_net", "wire_layer", "wire_pads", "connections"):
            setattr(draft, name, dict(getattr(result, name)))
        draft.unrouted = list(result.unrouted)
        draft.violations = list(result.violations)
        draft.layers = []
        self.board = draft.board
        self.rules = self.board.rules
        draft.stats["humanization_widths"] = dict(result.stats.get("humanization_widths", {}))
        draft.stats["manual_pins"] = {int(w): tuple(map(tuple, pts))
                                      for w, pts in result.stats.get("manual_pins", {}).items()}
        self._handles = {}
        self._check = _Check(draft, want, design)
        self._check.edge = max(self._check.edge, self.rules.electrical_edge)
        self._layers = range(len(self.board.layers) + len(self.board.unrouted))
        self.diameter = 2 * self._check.via_radius
        self._pads = {p.pad_id: p for p in (*draft.board.pads, *draft.vias)}
        self._via_ids = set(draft.stats.get("manual_vias", ()))
        self._fixed = fixed_fanout_ids(result, "stub")
        self._fixed.update(result.stats.get("fanout_wires", ()))
        self._fixed.update(result.stats.get("local_necks", {}))
        self._fixed_vias = fixed_fanout_ids(result, "via")
        self._locks = set(draft.stats.get("manual_locks", ()))
        self._drop_items = defaultdict(list)
        for v in self._check.entries.values():
            if v.key[0] == "drop":
                self._drop_items[v.key[1]].append(v)
        self._next = max([0, *draft.connections, *draft.wire_net, *draft.polylines]) + 1
        self._next_pad = max(self._pads, default=-1) + 1
        self._undo, self._redo = [], []
        self.revision = 0
        self._pending = None
        self._rows = {}
        # Only interactive sessions require a mouse origin. MCP transactions
        # may rebuild intermediate segments under their own whole-batch audit.
        self.origins = None

    def prepare_origins(self, groups=None):
        from weaveengine.manual_session30 import _partitions, ensure_references
        b = self.board
        self._centres = {p.pad_id: p.centre for p in b.pads if not p.is_via}
        self.origins = _core.ManualOrigins(
            sorted(b.plane_nets) if b.estimated_planes else [],
            [(n, layer) for n, layer, _ in b.pours])
        if groups is None:
            groups = _partitions(self.result)
        ensure_references(self.result, groups)
        for net, parts in groups.items():
            self._set_net_origins(int(net), parts)

    def _set_net_origins(self, net, parts):
        from weaveengine.manual_session30 import preferred_pairs
        pairs = preferred_pairs(self.result, net, parts, self._centres)
        self.origins.refresh(net, [(a, b) for a, b, _ in pairs])

    def refresh_signals(self):
        from weaveengine.plan.islands import copper_access
        for net in self.origins.dirty_signals():
            access = copper_access(self.result, net, lambda: None)
            self._set_net_origins(net, access["groups"].get(net, ()))

    @property
    def dirty(self):
        return bool(self._undo)

    @property
    def locks(self):
        return frozenset(self._locks | self._fixed)

    @property
    def fixed_wires(self):
        return frozenset(self._fixed)

    @property
    def can_undo(self):
        return bool(self._undo)

    @property
    def can_redo(self):
        return bool(self._redo)

    def width(self, net):
        return self.rules.drawn(net)

    def pick(self, layer, point, tolerance, net=None, *, traces_only=False):
        """Snap in the active layer to an anchor or a projected trace point."""
        pos = Point(point)
        choices = []
        for item in self._check.nearby(layer, pos, tolerance):
            kind, key = item.key[:2]
            if item.net < 0 or (net is not None and item.net != net):
                continue
            if kind == "drop" or (traces_only and kind != "trace"):
                continue
            distance = pos.distance(item.shape)
            if distance > tolerance:
                continue
            segment = -1
            if kind == "trace":
                segment, snap, centre_dist = _core.manual_nearest(self.result.polylines[key], point)
                priority = 1
            elif kind in ("via", "pad"):
                snap = self._pads[key].centre
                centre_dist = pos.distance(Point(snap))
                priority = 0
            elif kind == "fixed" and item.shape.covers(pos):
                snap, centre_dist, priority = point, 0., 2
            else:
                continue
            choices.append(((distance, priority, centre_dist, key),
                            Hit(kind, key, segment, tuple(snap), item.net)))
        return min(choices, key=lambda row: row[0])[1] if choices else None

    def _wire(self, wire):
        result = self.result
        return _Wire(wire, result.wire_net[wire], result.wire_layer[wire],
                     tuple(result.polylines[wire]), result.stats["humanization_widths"].get(wire),
                     result.wire_pads.get(wire), tuple(result.teardrops.get(wire, ())),
                     result.stats["manual_pins"].get(wire, ()))

    def _propose(self, edit, reason="", *, aligned=False):
        preview = Preview(True, reason, {row.wire: row.points for row in edit.new},
                          copy(edit.add), bool(reason) and not aligned)
        self._pending = preview, edit
        return preview

    def _denied(self, why, path=(), via=None):
        self._pending = None
        return Preview(False, why, {self._next: tuple(path)} if path else {}, via)

    def _connected(self, net, layer, point):
        pos = Point(point)
        return any(v.net == net and v.key[0] != "drop" and v.shape.covers(pos)
                   for v in self._check.nearby(layer, pos))

    def _line(self, net, layer, start, end, alternate, free):
        if net < 0 or net not in self.design.net_names or not self.board.can_route(net, layer):
            return None, "Camada ou rede indisponível"
        a, b = self._check.xy(start), self._check.xy(end)
        if a == b:
            return None, "Escolha um ponto diferente da origem"
        path = (a, b) if free else tuple(_core.manual_path(a, b, alternate))
        if len(path) < 2:
            return None, "Não foi possível formar o segmento"
        wire = _Wire(self._next, net, layer, path)
        if not self._connected(net, layer, a):
            return wire, "Comece em um pad, via ou trilha da própria rede"
        item = self._check.track(("trace", wire.wire), layer, net, path, self.width(net))
        if item is None or not item.line.is_simple:
            return wire, "Traçado inválido"
        return wire, self._check.blocked(item)

    def draw(self, net, layer, start, end, alternate=False, free=False):
        row, why = self._line(net, layer, start, end, alternate, free)
        if why:
            return self._denied(why, row.points if row else (start, end))
        return self._propose(_Edit(new=(row,)))

    def _via_check(self, pad):
        centre = Point(pad.centre)
        drill = self.rules.via_drill
        holes = []
        reach = self.diameter + self.rules.via_hole_spacing + self._check.max_gap
        for layer in self._layers:
            for item in self._check.nearby(layer, centre, reach):
                kind, key = item.key[:2]
                if kind == "via":
                    other = self._pads[key]
                    holes.append((centre.distance(Point(other.centre)), other.drill or drill))
                elif kind == "pad":
                    if centre.distance(item.shape) < pad.radius - EPS:
                        return f"Via sobre {self._check.label(item)}"
                    if self._pads[key].layers is None:
                        holes.append((centre.distance(item.shape), 0.))
                elif kind == "fixed" and self.board.obstacles[key].via:
                    holes.append((centre.distance(item.shape), 0.))
            if why := self._check.blocked(self._via_item(pad, layer)):
                return why
        if not _core.manual_drill_ok(drill, self.diameter, self.rules.electrical_via_drill,
                                     self.rules.electrical_via_diameter, self.rules.electrical_via_annulus,
                                     self.rules.via_hole_spacing, holes):
            return "Diâmetro, anel ou distância entre furos insuficiente"
        if any(centre.distance(area) < pad.radius - EPS for area in self.board.no_via):
            return "Área reservada contra vias"
        if not self._check.allows_via(pad):
            return "Furo, camada ou afastamento da via incompatível"
        return ""

    def _via_item(self, pad, layer):
        centre = Point(pad.centre)
        return Copper(("via", pad.pad_id, layer), layer, pad.net_id, centre.buffer(pad.radius, quad_segs=32),
                      clearance=self.rules.via_clearance, centre=centre, radius=pad.radius)

    def via(self, net, layer, target_layer, point, start=None, alternate=False, free=False):
        if (layer == target_layer or net < 0 or net not in self.design.net_names or
                not self.board.can_route(net, layer) or not self.board.can_route(net, target_layer)):
            return self._denied("A troca exige duas camadas permitidas para esta rede")
        end = self._check.xy(point)
        pad = Pad.circle(self._next_pad, *end, self.diameter / 2, net, is_via=True)
        pending = ()
        if start is not None and self._check.xy(start) != end:
            row, why = self._line(net, layer, start, end, alternate, free)
            if why:
                return self._denied(why, row.points if row else (start, end), pad)
            pending = (row,)
        elif not self._connected(net, layer, end):
            return self._denied("A via precisa tocar a própria ligação", via=pad)
        if why := self._via_check(pad):
            return self._denied(why, pending[0].points if pending else (), pad)
        return self._propose(_Edit(new=pending, add=pad))

    def _validate_move(self, batch):
        check = self._check
        for wire, path in batch:
            if not self._movable(wire):
                return "Trilha protegida"
            before = self.result.polylines[wire]
            pins = [p for p, flag in zip(before, self.handle_states(wire)) if flag]
            if not _core.manual_pinned(before, path, pins):
                return "Ponto fixo ou contato elétrico protegido"
        old = {w: check.entries[("trace", w)] for w, _ in batch}
        candidate = {w: check.trace(w, path) for w, path in batch}
        check.hidden = frozenset(old)
        try:
            for wire, path in batch:
                prev, new = old[wire], candidate[wire]
                check.focus(prev)
                if new is None or not new.line.is_simple:
                    return "Segmento inválido"
                if why := check.blocked(new):
                    return why
                # Check the swept region too, so jumping the cursor over a
                # keepout or a narrow piece of copper cannot bypass its DRC.
                loop = LineString([*prev.line.coords, *reversed(new.line.coords), prev.line.coords[0]])
                sweep = unary_union(list(polygonize(unary_union(loop))))
                if not sweep.is_empty:
                    if why := check.blocked(new, sweep):
                        return why
                if not check.allows_trace(wire, path):
                    return "Contato ou terminal da trilha protegido"
                for drop in self._drop_items.get(wire, ()):
                    for other in check.nearby(drop.layer, drop.shape):
                        if (other.net == drop.net and drop.shape.intersects(other.shape)
                                and not new.shape.intersects(other.shape)):
                            return "Contato da gota de cobre protegido"
                # All final positions are tested together. The previous
                # positions of neighboring moving traces do not block the push.
                if not check.allows_copper(new, candidate.values()):
                    return "Sem folga entre as trilhas empurradas"
                for other, before in old.items():
                    if other != wire and before.net == prev.net:
                        if prev.shape.intersects(before.shape) != new.shape.intersects(candidate[other].shape):
                            return "Junção entre trilhas protegida"
            return ""
        finally:
            check.hidden = frozenset()
            check._window = None

    def _movable(self, wire):
        return wire in self.result.polylines and wire not in self._locks and wire not in self._fixed

    def _layer_rows(self, layer):
        if layer not in self._rows:
            self._rows[layer] = [(w, self.result.wire_net[w],
                                  drawn_width(self.board, self.result.wire_net[w], w, self.result.stats),
                                  pts, not self._movable(w))
                                 for w, pts in self.result.polylines.items()
                                 if self.result.wire_layer[w] == layer and len(pts) > 1]
        return self._rows[layer]

    def move(self, wire, segment, target, limit=5):
        if not self._movable(wire):
            return self._denied("Trilha protegida")
        if not 0 <= segment < len(self.result.polylines[wire]) - 1:
            return self._denied("Segmento inexistente")
        layer = self.result.wire_layer[wire]
        self._layer_rows(layer)
        changes, reason = _core.manual_drag(self._rows[layer], wire, segment, target,
                                             self._check.clearance, max(1, min(limit, 5)),
                                             self._validate_move, 1. / self._check.factor)
        if not changes:
            return self._denied(reason or "Sem deslocamento disponível")
        old = tuple(self._wire(w) for w, _ in changes)
        new = tuple(replace(o, points=tuple(path), drops=()) for o, (_, path) in zip(old, changes))
        return self._propose(_Edit(old, new), reason)

    def handle_states(self, wire):
        if wire not in self._handles:
            row = self._wire(wire)
            contacts = []
            trace = self._check.entries[("trace", wire)]
            nearby = self._check.nearby(row.layer, trace.shape)
            anchors = [v.shape for v in nearby if v.net == row.net and
                       (v.key[0] in ("pad", "via", "fixed") or
                        (v.key[0] == "trace" and v.key[1] != wire))]
            for i, point in enumerate(row.points[1:-1], 1):
                if any(shape.covers(Point(point)) for shape in anchors):
                    contacts.append(i)
            self._handles[wire] = _core.manual_handles(row.points, row.pins, contacts)
        return self._handles[wire]

    def pin(self, wire, index):
        if not self._movable(wire) or self.handle_states(wire)[index] == 2:
            return self._denied("Terminal ou contato protegido")
        return self._propose(_Edit(pin_toggle=(wire, self.result.polylines[wire][index])))

    def in_box(self, layer, a, b):
        return set(_core.edit307_box(self._layer_rows(layer), a, b))

    def _checked_paths(self, choices, why):
        rejected = {}
        obstacle = None
        for batch, note in choices:
            if not batch or any(len(pts) < 2 for _, pts in batch):
                continue
            self._check.last_blocker = None
            problem = self._validate_move(batch)
            if not problem:
                old = tuple(self._wire(w) for w, _ in batch)
                new = tuple(replace(o, points=tuple(pts), drops=())
                            for o, (_, pts) in zip(old, batch))
                return self._propose(_Edit(old, new), note, aligned=True)
            if not rejected:
                rejected, why, obstacle = dict(batch), problem, self._check.last_blocker
        self._check.last_blocker = obstacle
        return replace(self._denied(why), paths=rejected)

    def adjust(self, layer, selected, delta, mode, snap):
        locks = []
        for wire in sorted({w for w, _, _ in selected}):
            if not self._movable(wire) or self.result.wire_layer[wire] != layer:
                return self._denied("A seleção contém cobre protegido ou de outra camada")
            locks.extend((wire, i) for i, flag in enumerate(self.handle_states(wire)) if flag)
        choices = _core.edit307_candidates(self._layer_rows(layer), selected, locks, delta, mode,
                                           self._check.clearance, snap, 1. / self._check.factor)
        return self._checked_paths(choices, "Sem movimento válido entre os pontos fixos")

    def vertex(self, wire, index, mode, target=None):
        if not self._movable(wire):
            return self._denied("Trilha protegida")
        src = self.result.polylines[wire]
        if target is None:
            if self.handle_states(wire)[index]:
                return self._denied("Ponto fixo ou terminal protegido")
            path = _core.edit307_remove(src, index, mode)
        else:
            path = _core.edit307_insert(src, index, target, 1. / self._check.factor)
        return self._checked_paths([([(wire, path)], "")], "Não há ajuste válido neste ponto e modo")

    def rebuild(self, wire, segment):
        if not self._movable(wire):
            return self._denied("Trilha protegida")
        row = self._wire(wire)
        span = _core.manual_span(self.handle_states(wire), segment)
        if not span:
            return self._denied("Selecione o trecho entre dois pontos fixos")
        first, last = span
        check = self._check
        trace = check.entries[("trace", wire)]
        window = LineString(row.points[first:last+1])
        bounds = [v.shape.bounds for v in check.nearby(row.layer, window, 3. + check.max_gap)
                  if v.keepout or v.net != row.net]
        paths = _core.manual_rebuild(row.points, first, last, trace.width,
                                     max(check.clearance, trace.clearance), bounds, 1. / check.factor)
        return self._checked_paths((([(wire, path)], "") for path in paths),
                                   "Nenhuma melhoria válida entre esses pontos fixos")

    def lock(self, wire):
        if wire in self._fixed or wire not in self.result.polylines:
            return self._denied("Cobre fixo ou protegido pelo fanout")
        return self._propose(_Edit(toggle=wire))

    def delete(self, wire, segment):
        return self.delete_many([(wire, segment)])

    def delete_many(self, selection):
        cuts = defaultdict(list)
        for wire, segment in sorted(selection):
            if not self._movable(wire):
                return self._denied("Trilha protegida")
            if not 0 <= segment < len(self.result.polylines[wire]) - 1:
                return self._denied("Segmento inexistente")
            cuts[wire].append(segment)
        if not cuts:
            return self._denied("Seleção vazia")
        old, keep, fresh = [], [], self._next
        for wire, segments in cuts.items():
            src = self._wire(wire)
            old.append(src)
            for i, points in enumerate(_core.manual_cut_many(src.points, segments)):
                keep.append(replace(src, wire=fresh if i else wire, points=tuple(points),
                                    pads=None, drops=(), pins=tuple(p for p in src.pins if p in points)))
                if i:
                    fresh += 1
        return self._propose(_Edit(tuple(old), tuple(keep), deleted_many=tuple(sorted({o.net for o in old}))))

    def delete_via(self, pad_id):
        if pad_id not in self._via_ids or pad_id in self._fixed_vias:
            return self._denied("Somente vias manuais podem ser excluídas")
        pad = self._pads[pad_id]
        for layer in self._layers:
            item = self._check.entries[("via", pad_id, layer)]
            for other in self._check.nearby(layer, item.shape):
                if other.key[0] in ("trace", "drop") and item.shape.intersects(other.shape):
                    return self._denied("Remova antes os segmentos ligados à via")
        return self._propose(_Edit(remove=pad, deleted_net=pad.net_id))

    @property
    def deleted_nets(self):
        return ({e.deleted_net for e in self._undo if e.deleted_net is not None}
                | {net for e in self._undo for net in e.deleted_many})

    def _install(self, edit, reverse=False):
        self.revision += 1
        self._handles.clear()
        if edit.pin_toggle is not None:
            wire, point = edit.pin_toggle
            saved = self.result.stats["manual_pins"]
            pins = set(saved.get(wire, ()))
            pins.symmetric_difference_update((point,))
            if pins:
                saved[wire] = tuple(sorted(pins))
            else:
                saved.pop(wire, None)
            return
        if self.origins is not None:
            self.origins.invalidate([(row.net, row.layer) for row in (*edit.old, *edit.new)],
                                    [v.net_id for v in (edit.add, edit.remove) if v is not None])
        r = self.result
        remove, add = (edit.new, edit.old) if reverse else (edit.old, edit.new)
        widths = r.stats["humanization_widths"]
        for row in remove:
            self._check.remove(("trace", row.wire))
            for item in self._drop_items.get(row.wire, ()):
                self._check.remove(item.key)
            for mapping in (r.polylines, r.wire_net, r.wire_layer, r.wire_pads, r.teardrops, widths,
                            r.stats["manual_pins"]):
                mapping.pop(row.wire, None)
        for row in add:
            w = row.wire
            if row.pins:
                r.stats["manual_pins"][w] = row.pins
            r.polylines[w], r.wire_net[w], r.wire_layer[w] = list(row.points), row.net, row.layer
            if row.widened is not None:
                widths[w] = row.widened
            if row.pads is not None:
                r.wire_pads[w] = row.pads
            if row.drops:
                r.teardrops[w] = list(row.drops)
                for item in self._drop_items[w]:
                    self._check.put(item)
            self._check.update_trace(w, row.points)
            self._next = max(self._next, w + 1)
        via_out, via_in = (edit.add, edit.remove) if reverse else (edit.remove, edit.add)
        if via_out:
            key = via_out.pad_id
            self._pads.pop(key)
            self._via_ids.remove(key)
            r.vias[:] = [p for p in r.vias if p.pad_id != key]
            self.board.pads[:] = [p for p in self.board.pads if p.pad_id != key]
            for layer in self._layers:
                self._check.remove(("via", key, layer))
        if via_in:
            key = via_in.pad_id
            self._pads[key] = via_in
            self._via_ids.add(key)
            self._next_pad = max(self._next_pad, key + 1)
            r.vias.append(via_in)
            self.board.pads.append(via_in)
            for layer in self._layers:
                self._check.put(self._via_item(via_in, layer))
        if edit.toggle is not None:
            self._locks.symmetric_difference_update((edit.toggle,))
        r.stats["manual_locks"] = sorted(self._locks)
        r.stats["manual_vias"] = sorted(self._via_ids)
        self._rows.clear()

    def commit(self, preview):
        # Only the most recent preview from this instance may be applied.
        # The operation owns its geometry independently of the display data.
        if self._pending is None or self._pending[0] is not preview:
            return False
        _, edit = self._pending
        self._pending = None
        self._install(edit)
        self._undo.append(edit)
        self._redo.clear()
        return True

    def undo(self):
        if not self._undo:
            return False
        self._pending = None
        edit = self._undo.pop()
        self._install(edit, reverse=True)
        self._redo.append(edit)
        return True

    def redo(self):
        if not self._redo:
            return False
        self._pending = None
        edit = self._redo.pop()
        self._install(edit)
        self._undo.append(edit)
        return True
