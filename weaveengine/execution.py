"""Budgets and acceptance invariants for the two-phase routing executor."""
import copy
import math
import time
from dataclasses import dataclass, field, replace


@dataclass(frozen=True)
class RunLimits:
    search_seconds: float = 1800.0
    connection_percent: float = 100.0
    optimization_seconds: float = 60.0

    def __post_init__(self):
        for name, value in vars(self).items():
            if type(value) not in (int, float) or not math.isfinite(value) or value < 0:
                raise ValueError(f"{name}: use um número finito não negativo")
        if self.connection_percent > 100:
            raise ValueError("A meta de conexões deve ficar entre 0 e 100%")
        if not self.search_seconds and not self.connection_percent:
            raise ValueError("Habilite pelo menos uma meta de busca: tempo ou percentual")


@dataclass
class RunControl:
    limits: RunLimits
    clock: object = field(default=time.monotonic, repr=False)
    cancelled: object = field(default=None, repr=False)
    stage: str = field(default="search", init=False)
    reason: str = field(default="", init=False)
    history: list = field(default_factory=list, init=False)
    search_started: float = field(init=False)
    optimization_started: float | None = field(default=None, init=False)
    validation_started: float | None = field(default=None, init=False)

    def __post_init__(self):
        if self.cancelled is not None and not callable(self.cancelled):
            raise ValueError("O sinal de cancelamento deve ser uma função")
        self.search_started = self.clock()
        self.history.append({"stage": "search", "at": self.search_started})

    @property
    def deadline(self):
        if self.stage == "search" and self.limits.search_seconds:
            return self.search_started + self.limits.search_seconds
        if self.stage == "optimize":
            return self.optimization_started + self.limits.optimization_seconds
        return None

    def _enter(self, stage, now, reason):
        self.stage = stage
        self.history.append({"stage": stage, "at": now, "reason": reason})
        if stage == "optimize":
            self.optimization_started = now
        elif stage == "validate":
            self.validation_started = now

    def stop_search(self, reason="exhausted", *, now=None):
        if self.stage != "search":
            return
        now = self.clock() if now is None else now
        self.reason = reason
        if self.limits.optimization_seconds:
            self._enter("optimize", now, reason)
        else:
            self._enter("validate", now, "optimization_disabled")

    def refresh(self):
        now = self.clock()
        if self.stage in ("search", "optimize") and self.cancelled is not None and self.cancelled():
            if self.stage == "search":
                self.reason = "cancelled"
            self._enter("validate", now, "cancelled")
            return self.stage
        deadline = self.deadline
        if deadline is not None and now >= deadline:
            if self.stage == "search":
                self.stop_search("search_time", now=now)
            elif self.stage == "optimize":
                self._enter("validate", now, "optimization_time")
        return self.stage

    def can_search(self):
        return self.refresh() == "search"

    def can_optimize(self):
        return self.refresh() == "optimize"

    def admit_search_checkpoint(self, valid_connections, total_connections):
        """After validation: refuse late results and stop on EITHER enabled goal."""
        if type(valid_connections) is not int or type(total_connections) is not int \
                or not 0 <= valid_connections <= total_connections:
            raise ValueError("Contagem de conexões inválida")
        if not self.can_search():
            return False
        percent = 100.0 * valid_connections / total_connections if total_connections else 100.0
        if self.limits.connection_percent and percent >= self.limits.connection_percent:
            self.stop_search("connection_target")
        return True

    def finish_optimization(self, reason="no_improvement"):
        self.refresh()
        if self.stage == "optimize":
            self._enter("validate", self.clock(), reason)

    def finish_validation(self):
        if self.stage != "validate":
            raise ValueError("A validação final só pode encerrar a fase de validação")
        self._enter("complete", self.clock(), "validated")

    def summary(self):
        return {"stage": self.stage, "search_stop_reason": self.reason,
                "cancelled": any(item.get("reason") == "cancelled" for item in self.history),
                "search_seconds": self.limits.search_seconds,
                "connection_percent": self.limits.connection_percent,
                "optimization_seconds": self.limits.optimization_seconds,
                "history": [dict(item, elapsed=item["at"] - self.search_started) for item in self.history]}


def copper_connectivity(result, *, exported_copper=None, plane_islands=(), island_contacts=None, via_contacts=None,
                        trace_contacts=None):
    """Partitions of original terminals connected by actual copper.

    Shared trunks and plated interconnects count. Unfilled plane outlines do
    not prove connection. Unreachable terminals stay in the denominator.
    ``exported_copper`` replaces generated tracks/vias with reread SES groups:
    (net ID, {layer index: shape}). Each group is one conductive object, so a
    via can have different copper diameters on its declared layers.
    """
    import shapely
    from shapely.geometry import LineString, Point
    from weaveengine.board import drawn_width
    board = result.board
    terminals = {p.pad_id: p for p in board.pads if p.net_id >= 0 and not p.is_via}
    if len(terminals) != sum(p.net_id >= 0 and not p.is_via for p in board.pads):
        raise ValueError("Identificadores de terminais duplicados no checkpoint")
    via_ids = [p.pad_id for p in result.vias]
    if len(set(via_ids)) != len(via_ids) or set(via_ids) & terminals.keys():
        raise ValueError("Identificadores de vias duplicados ou conflitantes com terminais")
    pads = dict(terminals)
    # Result.board can retain abandoned via sites. Only Result.vias is exported;
    # fixed imported vias are represented as board obstacles.
    if exported_copper is None:
        pads.update({p.pad_id: p for p in result.vias})
    parent, net, terminal_node, via_nodes, trace_nodes = [], [], {}, {}, []
    by_layer = [[] for _ in board.layers + board.unrouted]

    def add_layers(shapes, net_id, terminal=None):
        node = len(parent)
        parent.append(node)
        net.append(net_id)
        for layer, shape in shapes:
            if not 0 <= layer < len(by_layer):
                raise ValueError("Cobre em camada desconhecida")
            by_layer[layer].append((node, shape))
        if terminal is not None:
            terminal_node[terminal] = node
        return node

    def add(shape, net_id, layers, terminal=None):
        return add_layers(((layer, shape) for layer in layers), net_id, terminal)

    def root(node):
        while parent[node] != node:
            parent[node] = parent[parent[node]]
            node = parent[node]
        return node

    def pieces(shape):
        # A native fill can contain disconnected islands in one MultiPolygon.
        # They must not share a union-find node just because CAD grouped them.
        if shape.geom_type in ("MultiPolygon", "GeometryCollection"):
            for part in shape.geoms:
                yield from pieces(part)
        elif not shape.is_empty:
            yield shape

    for pad in pads.values():
        shape = Point(pad.centre).buffer(pad.radius, quad_segs=32) if pad.radius else pad.shape
        node = add(shape, pad.net_id, [i for i in range(len(by_layer)) if pad.on(i)],
                   pad.pad_id if pad.pad_id in terminals else None)
        if via_contacts is not None and pad.is_via:
            via_nodes[("pad", pad.pad_id)] = node
    for index, obstacle in enumerate(board.obstacles):
        # KiCad mask openings and copper drawings get a nearby net solely to
        # avoid blocking its routes. Like Context._locked, do not count those
        # graphics as electrically connected fixed traces/vias.
        if obstacle.net_id < 0 or obstacle.copper:
            continue
        layers = [i for i in range(len(by_layer)) if obstacle.on(i)]
        for shape in pieces(obstacle.shape):
            if obstacle.via:
                node = add(shape, obstacle.net_id, layers)
                if via_contacts is not None and shape is obstacle.shape:
                    via_nodes[("fixed", index)] = node
            else:
                for layer in layers:  # coincident fills on two layers are not a via
                    node = add(shape, obstacle.net_id, [layer])
                    if trace_contacts is not None:
                        trace_nodes.append((layer, shape, node))
    if exported_copper is not None:
        for net_id, shapes in exported_copper:
            add_layers(shapes.items(), net_id)
    for wire, points in (() if exported_copper is not None else result.polylines.items()):
        if len(points) < 2:
            continue
        net_id, layer = result.wire_net[wire], result.wire_layer[wire]
        if not 0 <= layer < len(board.layers):
            raise ValueError("Trilha em camada desconhecida")
        line = LineString(points)
        node = add(line.buffer(drawn_width(board, net_id, wire, result.stats) / 2, quad_segs=16), net_id, [layer])
        if trace_contacts is not None:
            trace_nodes.append((layer, line, node))
        # The SES writer emits the teardrop as tracks, not as the ideal polygon.
        # Include exactly that geometry so clearing stale teardrops cannot hide
        # a lost terminal connection during optimization.
        if result.stats.get("teardrops_in_ses", True) and result.teardrops.get(wire):
            from weaveengine.io.ses import teardrop_tracks
            for polygon in result.teardrops[wire]:
                for width, start, end in teardrop_tracks(polygon, board.rules.drawn(net_id)):
                    add(LineString([start, end]).buffer(width / 2, quad_segs=16), net_id, [layer])
    island_nodes = []
    for net_id, layer, shape in plane_islands:
        island_nodes.append(len(parent))
        add(shape, net_id, [layer])
    for entries in by_layer:
        if not entries:
            continue
        indices, shapes = zip(*entries)
        tree = shapely.STRtree(shapes)
        for local, shape in enumerate(shapes):
            a = indices[local]
            for other in tree.query(shape, predicate="intersects"):
                b = indices[other]
                if b > a and net[a] >= 0 and net[a] == net[b]:
                    parent[root(a)] = root(b)
    groups = {}
    for pad_id, node in terminal_node.items():
        groups.setdefault(net[node], {}).setdefault(root(node), set()).add(pad_id)
    if island_contacts is not None:
        island_contacts.extend(groups.get(net[node], {}).get(root(node), set()) for node in island_nodes)
    if via_contacts is not None:
        via_contacts.update((key, groups.get(net[node], {}).get(root(node), set()))
                            for key, node in via_nodes.items())
    if trace_contacts is not None:
        trace_contacts.extend((layer, shape, contacts) for layer, shape, node in trace_nodes
                              if (contacts := groups.get(net[node], {}).get(root(node))))
    return {n: frozenset(frozenset(pads) for pads in parts.values()) for n, parts in groups.items()}


def connection_counts(partitions):
    total = sum(max(0, sum(map(len, groups)) - 1) for groups in partitions.values())
    valid = sum(sum(len(group) - 1 for group in groups) for groups in partitions.values())
    return valid, total


def verified_connectivity(result):
    """Use native connectivity only when its proof belongs to this exact result."""
    proof = result.native_proof
    if proof is None:
        if result.board.estimated_planes:
            from weaveengine.plan.islands import analyze
            groups, report = analyze(result)
            result.stats["plane_islands"] = report
            if before := result.stats.get("plane_before_recovery"):
                result.stats["plane_recovered"] = report["plane_valid"] - before["plane_valid"]
            result.stats["plane_left"] = [pad["id"] for row in report["nets"].values()
                                          if row["plane_net"] for pad in row["orphan_pads"]]
            return groups
        return copper_connectivity(result)
    if not proof.admissible or not proof.matches_result(result):
        raise ValueError("A prova nativa não corresponde à geometria atual ou contém impedimentos físicos")
    expected = {}
    for pad in result.board.pads:
        if not pad.is_via and pad.net_id >= 0:
            expected.setdefault(pad.net_id, set()).add(pad.pad_id)
    partitions = proof.partitions
    if set(partitions) != set(expected):
        raise ValueError("A prova nativa não inclui as mesmas redes do projeto")
    normalized = {}
    for net, groups in partitions.items():
        flat = [pad for group in groups for pad in group]
        if any(not group for group in groups) or len(flat) != len(expected[net]) or set(flat) != expected[net]:
            raise ValueError("A prova nativa perdeu ou duplicou terminais do projeto")
        normalized[net] = frozenset(frozenset(group) for group in groups)
    return normalized


@dataclass(frozen=True)
class FrozenRouting:
    partitions: dict
    vias: dict
    rules: object
    layers: tuple
    fixed_geometry: tuple
    context_sha256: str | None = None
    native_complete: bool = False

    @staticmethod
    def _fixed(result):
        board = result.board
        pads = tuple(sorted((p.pad_id, p.net_id, None if p.layers is None else tuple(sorted(p.layers)), p.shape.wkb,
                             p.radius, p.anchor, p.clearance, p.fanout, tuple(sorted(p.mask_layers)), p.mask_expansion)
                            for p in board.pads if not p.is_via))
        obstacles = tuple((o.net_id, None if o.layers is None else tuple(sorted(o.layers)), o.shape.wkb,
                           o.clearance, o.copper, o.via)
                          for o in board.obstacles)
        pours = tuple((net, layer, shape.wkb) for net, layer, shape in board.pours)
        openings = tuple((shape.wkb, layer, name) for shape, layer, name in board.mask_openings)
        fills = tuple((net, layer, shape.wkb) for net, layer, shape in board.native_fills)
        return (board.outline.wkb, pads, obstacles, tuple(a.wkb for a in board.no_via),
                tuple(a.wkb for a in board.margin), frozenset(board.plane_nets), pours, openings,
                tuple(sorted(board.layer_constraints.items())), fills, copy.deepcopy(board.native_fill_status))

    @staticmethod
    def _vias(result):
        from shapely import affinity
        pads = {p.pad_id: p for p in result.vias}
        return {i: ((p.net_id, p.radius, p.layers, p.clearance, p.fanout, p.is_via,
                     p.mask_layers, p.mask_expansion),
                    affinity.translate(p.shape, -p.centre[0], -p.centre[1])) for i, p in pads.items()}

    @classmethod
    def capture(cls, result):
        if len({p.pad_id for p in result.vias}) != len(result.vias):
            raise ValueError("Identificadores de vias duplicados no checkpoint")
        context = None
        if result.native_proof is not None:
            context = getattr(result.native_proof, "context_sha256", None)
            if not isinstance(context, str) or not context:
                raise ValueError("A prova nativa não possui identidade do contexto para congelamento")
        return cls(verified_connectivity(result), cls._vias(result), copy.deepcopy(result.board.rules),
                   (tuple(result.board.layers), tuple(result.board.unrouted)), cls._fixed(result),
                   context, bool(getattr(result.native_proof, "complete", False)))

    def accepts(self, candidate, validate):
        """Validation is mandatory. Count-only comparisons cannot preserve nets."""
        if candidate.violations or candidate.board.rules != self.rules \
                or (tuple(candidate.board.layers), tuple(candidate.board.unrouted)) != self.layers \
                or self._fixed(candidate) != self.fixed_geometry \
                or len({p.pad_id for p in candidate.vias}) != len(candidate.vias):
            return False
        current = self._vias(candidate)
        if any(i not in self.vias or value[0] != self.vias[i][0]
               or not value[1].equals_exact(self.vias[i][1], 1e-8) for i, value in current.items()):
            return False
        if self.context_sha256 is not None:
            candidate.native_proof = None
            if not validate(candidate) or candidate.native_proof is None:
                return False
            if getattr(candidate.native_proof, "context_sha256", None) != self.context_sha256:
                return False  # identical partitions cannot authorize a different native source/rules/region context
            if self.native_complete and not getattr(candidate.native_proof, "complete", False):
                return False  # native pending items can exist outside the terminal partition
            try:
                return verified_connectivity(candidate) == self.partitions
            except ValueError:
                return False
        if copper_connectivity(candidate) != self.partitions:
            return False
        return bool(validate(candidate))


def _candidate(result):
    out = copy.copy(result)
    out.polylines = dict(result.polylines)
    out.vias = list(result.vias)
    out.board = copy.copy(result.board)
    out.board.pads = list(result.board.pads)
    out.stats = dict(result.stats)
    out.teardrops = {}  # junction geometry must be rebuilt after an accepted edit
    out.kept = None  # a geometric edit invalidates the old topological resume state
    out.native_proof = None
    return out


def _length(result):
    return sum(math.dist(a, b) for points in result.polylines.values() for a, b in zip(points, points[1:]))


def fixed_fanout_ids(result, kind):
    regional = "regional_wires" if kind == "stub" else "regional_vias"
    return {row[kind] for row in result.stats.get("priority_fanout", ()) if kind in row} | set(result.stats.get(regional, ()))


def geometry_candidates(result, *, local=None):
    """Reduce existing copper; native proofs may authorize whole-wire removal."""
    fixed_wires = fixed_fanout_ids(result, "stub")
    if local is not None:
        from shapely.geometry import LineString
        for wire, points in result.polylines.items():
            if wire not in fixed_wires and len(points) > 2:
                chord = [points[0], points[-1]]
                yield wire, chord
                smaller = list(LineString(points).simplify(.02).coords)
                if 2 < len(smaller) < len(points):
                    yield wire, smaller
        return
    from shapely import affinity
    from shapely.geometry import LineString, Point
    fixed_vias = fixed_fanout_ids(result, "via")
    movable_vias = [via for via in result.vias if via.pad_id not in fixed_vias]
    # Removing an unused/redundant via is useful even without a shorter trace.
    for via in movable_vias:
        candidate = _candidate(result)
        candidate.vias = [p for p in candidate.vias if p.pad_id != via.pad_id]
        candidate.board.pads = [p for p in candidate.board.pads if p.pad_id != via.pad_id]
        yield candidate
    if result.native_proof is not None:
        # A freshly refilled plane may replace a generated wire entirely.
        # Length is only proposal order: FrozenRouting still requires a new
        # proof with exactly the frozen terminal partition and native context.
        ranked = sorted(((-sum(math.dist(a, b) for a, b in zip(points, points[1:])), wire)
                         for wire, points in result.polylines.items() if wire not in fixed_wires))
        for _, wire in ranked:
            candidate = _candidate(result)
            del candidate.polylines[wire]
            candidate.wire_net = {w: net for w, net in result.wire_net.items() if w != wire}
            candidate.wire_layer = {w: layer for w, layer in result.wire_layer.items() if w != wire}
            candidate.wire_pads = {w: pads for w, pads in result.wire_pads.items() if w != wire}
            # These are logical connection records, including pending parents
            # with routed pieces. Removing copper must not erase their identity.
            candidate.connections = dict(result.connections)
            candidate.unrouted = list(result.unrouted)
            yield candidate
    shortcuts = []
    for wire, points in result.polylines.items():
        if wire in fixed_wires:
            continue
        for i in range(1, len(points) - 1):
            gain = math.dist(points[i - 1], points[i]) + math.dist(points[i], points[i + 1]) - math.dist(points[i - 1], points[i + 1])
            if gain > 1e-6:
                shortcuts.append((gain, wire, i))
    for _, wire, index in sorted(shortcuts, reverse=True):
        candidate = _candidate(result)
        points = result.polylines[wire]
        candidate.polylines[wire] = points[:index] + points[index + 1:]
        yield candidate
    endpoint_index = {}
    bucket_size = 1e-6
    for wire, points in result.polylines.items():
        if len(points) < 2:
            continue
        for index, neighbor in ((0, points[1]), (-1, points[-2])):
            x, y = points[index]
            key = (result.wire_net[wire], math.floor(x / bucket_size), math.floor(y / bucket_size))
            endpoint_index.setdefault(key, []).append((wire, index, neighbor))
    for via in movable_vias:
        here = via.centre
        anchors = []
        bx, by = (math.floor(v / bucket_size) for v in here)
        for x in (bx - 1, bx, bx + 1):
            for y in (by - 1, by, by + 1):
                for entry in endpoint_index.get((via.net_id, x, y), ()):
                    wire, index, _ = entry
                    if math.dist(result.polylines[wire][index], here) < 1e-7:
                        anchors.append(entry)
        if len(anchors) != 2 or any(wire in fixed_wires for wire, _, _ in anchors) \
                or math.dist(anchors[0][2], anchors[1][2]) < 1e-9:
            continue
        line = LineString([anchors[0][2], anchors[1][2]])
        wanted = line.interpolate(line.project(Point(here)))
        dx, dy = wanted.x - here[0], wanted.y - here[1]
        if math.hypot(dx, dy) < .001:
            continue
        for fraction in (1.0, .5, .25):
            candidate = _candidate(result)
            moved = copy.copy(via)
            moved.shape = affinity.translate(via.shape, dx * fraction, dy * fraction)
            if via.anchor is not None:
                moved.anchor = (via.anchor[0] + dx * fraction, via.anchor[1] + dy * fraction)
            candidate.vias = [moved if p.pad_id == via.pad_id else p for p in candidate.vias]
            candidate.board.pads = [moved if p.pad_id == via.pad_id else p for p in candidate.board.pads]
            for wire, index, _ in anchors:
                points = list(candidate.polylines[wire])
                points[index] = moved.centre
                candidate.polylines[wire] = points
            yield candidate


def apply_trace_batch(result, changes, audit, can_continue, *, assessment=None):
    """Retain previous copper for edits implicated by the independent SES audit."""
    from weaveengine.physical import _culprits
    fixed = fixed_fanout_ids(result, "stub")
    pending = {wire: points for wire, points in changes.items() if wire not in fixed}
    if not pending or not can_continue():
        return result, []
    groups = verified_connectivity(result)
    copper = copper_connectivity(result)
    reverted = []
    for _ in range(4):
        if not pending or not can_continue():
            break
        candidate = _candidate(result)
        candidate.wire_net = dict(result.wire_net)
        candidate.wire_layer = dict(result.wire_layer)
        candidate.wire_pads = dict(result.wire_pads)
        candidate.teardrops = dict(result.teardrops)
        for wire, points in pending.items():
            if points is None:
                for mapping in (candidate.polylines, candidate.wire_net, candidate.wire_layer, candidate.wire_pads):
                    mapping.pop(wire, None)
            else:
                candidate.polylines[wire] = points
            candidate.teardrops.pop(wire, None)
        candidate.stats["fanout_wires"] = [w for w in result.stats.get("fanout_wires", ()) if w in candidate.polylines]
        if audit(candidate) and can_continue():
            if verified_connectivity(candidate) == groups and copper_connectivity(candidate) == copper:
                return candidate, reverted
            break
        measured = assessment() if assessment is not None else None
        if not measured:
            break
        # Exclude unchanged items from the repair policy's choices. Restoring a
        # changed item is sufficient in a conflict with previously valid copper.
        issues = [dict(items=[item for item in issue["items"] if item["kind"] in ("trace", "stub")
                             and item["id"] in pending]) for issue in measured.issues]
        rejected = [item["id"] for item in _culprits(issues)]
        if not rejected:
            break
        for wire in rejected:
            del pending[wire]
        reverted.extend(rejected)
    return result, reverted


def _optimize_local(result, control, validate, local, assessment, on_accept):
    start = time.perf_counter()
    changes = {}
    attempted = 0
    if control.can_optimize():
        for wire, points in geometry_candidates(result, local=local):
            if not control.can_optimize():
                break
            attempted += 1
            if wire not in changes and local.allows_trace(wire, points):
                changes[wire] = points
                local.update_trace(wire, points)
    best, reverted = apply_trace_batch(result, changes, validate, control.can_optimize, assessment=assessment)
    if best is not result and on_accept is not None:
        on_accept(best)
    control.finish_optimization()
    out = copy.copy(best)
    out.stats = dict(best.stats, optimization_attempted=attempted,
                     optimization_accepted=len(changes) - len(reverted) if best is not result else 0,
                     optimization_reverted=reverted, optimization_seconds=time.perf_counter() - start,
                     execution=control.summary())
    return out


def optimize_geometry(result, control, validate, *, proposals=geometry_candidates, on_accept=None,
                      local=None, assessment=None):
    """Bounded optimization with rollback-by-selection and mandatory validation.

    Candidates are private; the last accepted result survives failed DRC,
    late computation and early convergence. The caller owns final export.
    """
    if control.stage == "search":
        raise ValueError("Encerre a busca antes de iniciar a otimização")
    if local is not None and result.native_proof is None:
        return _optimize_local(result, control, validate, local, assessment, on_accept)
    # With optimization disabled/expired, even building the connectivity graph
    # can cost seconds on a large board and serves no purpose.
    active = control.can_optimize()
    frozen = FrozenRouting.capture(result) if active else None
    best = result
    accepted = attempted = 0
    score = (len(result.vias), _length(result)) if active else None
    while control.can_optimize():
        improved = False
        for candidate in proposals(best):
            if not control.can_optimize():
                break
            attempted += 1
            candidate_score = (len(candidate.vias), _length(candidate))
            if candidate_score >= score:
                continue
            valid = frozen.accepts(candidate, validate)
            if not control.can_optimize():
                break  # validation finished after the budget: retain best
            if valid:
                best, score = candidate, candidate_score
                if frozen.context_sha256 is not None and not frozen.native_complete \
                        and getattr(best.native_proof, "complete", False):
                    frozen = replace(frozen, native_complete=True)
                accepted += 1
                improved = True
                if on_accept is not None:
                    on_accept(best)
                break  # regenerate proposals from the latest accepted geometry
        if not improved:
            break
    control.finish_optimization()
    # Proposal providers may rebuild teardrops before mandatory validation.
    # Retain that accepted geometry instead of clearing it a second time.
    out = copy.copy(best)
    out.stats = dict(best.stats, optimization_attempted=attempted, optimization_accepted=accepted,
                     execution=control.summary())
    if best is not result:
        from weaveengine.realize.relax import copper_length
        out.stats["length"] = _length(out)
        out.stats["vias"] = len(out.vias)
        air = out.stats.get("airwire_length", 0)
        out.stats["length_ratio"] = out.stats["length"] / air if air else 0.0
        out.stats["copper"] = sum(copper_length([pts for w, pts in out.polylines.items() if out.wire_layer[w] == layer])
                                  for layer in range(len(out.board.layers)))
    return out
