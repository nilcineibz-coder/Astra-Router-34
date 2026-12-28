"""Prepare fanout and contract the resulting electrical components for C2."""
from collections import defaultdict
from copy import copy
from dataclasses import dataclass, field
from types import SimpleNamespace

from shapely.geometry import LineString, Point
from shapely.ops import nearest_points

from weaveengine.board import Board, Obstacle, Pad
from weaveengine.plan.fanout import fanout
from weaveengine.plan.islands import analyze
from weaveengine.plan.mst import spanning_pairs


@dataclass
class PlaneConnections:
    original: Board
    vias: list[Pad]
    stubs: list
    before: dict
    groups: dict
    real: dict = field(default_factory=lambda: defaultdict(list))
    edges: dict = field(default_factory=lambda: defaultdict(list))
    routing_only: set = field(default_factory=set)
    audit: list | None = None
    priority: bool = False
    preparation: object = None
    audit_details: object = None
    necks: dict = field(default_factory=dict)
    balance_islands: tuple = ()

    def park_preparation(self):
        from weaveengine import cold
        light = None
        if self.audit is not None:
            details = {row["pad"]: row["rejections"] for row in self.audit if "rejections" in row}
            self.audit_details = cold.save(details, "rejections-")
            light = [{key: value for key, value in row.items() if key != "rejections"} for row in self.audit]
        self.preparation = cold.save((self.before, light), "fanout-")
        self.before, self.audit = {}, None
        self.groups.clear()
        self.real.clear()
        self.edges.clear()

    def pairs(self, board, layers):
        reachable = {pad for layer in layers for pad in layer.pmap.pad_edges}
        centre = {p.pad_id: p.centre for p in board.pads if p.pad_id in reachable}
        pairs = []
        recovery = {}
        realized = {row["pad"]: row["via"] for row in (self.audit or ()) if self.priority and "via" in row and "stub" in row}
        for net, groups in sorted(self.groups.items()):
            ids, joined = [], []
            for group in sorted(groups, key=min):
                root = min(group)
                members = (set(group) | set(self.real[root])) & reachable
                members -= {pad for pad in group if realized.get(pad) in members}
                if not members:
                    members = set(self.edges[root]) & reachable
                if members:
                    if self.priority:
                        recovery.update((pad, members) for pad in group)
                    start = len(ids)
                    ids.extend(sorted(members))
                    joined.extend((start, start + i) for i in range(1, len(members)))
            pairs.extend((net, a, b) for a, b, _ in spanning_pairs(ids, centre, joined))
        if self.audit is not None:
            routed_pads = {pad for _, a, b in pairs for pad in (a, b)}
            for row in self.audit:
                if row["reason"] != "unresolved":
                    continue
                pad = row["pad"]
                representative = sorted(recovery.get(pad, ()) & routed_pads) if pad in recovery else []
                if pad in routed_pads or representative:
                    row["reason"] = "priority_trace"
                    if self.priority:
                        row["recovery_terminals"] = representative or [pad]
                elif self.priority:
                    row["recovery_unavailable"] = (
                        "no_reachable_terminal" if pad not in recovery else "no_reachable_peer_component")
        return pairs

    def finish(self, result):
        # Stubs and generated vias were fixed during search. Export them as new
        # copper, and drop temporary terminals and clearance obstacles.
        result.board = copy(result.board)
        result.board.__dict__.pop("_bridges", None)
        result.board.__dict__.pop("_balance_bridges", None)
        result.board.obstacles = self.original.obstacles
        result.board.pads = [p for p in result.board.pads if p.pad_id not in self.routing_only]
        vias = {p.pad_id: p for p in self.vias}
        vias.update((p.pad_id, p) for p in result.vias if p.pad_id not in self.routing_only)
        result.vias = list(vias.values())
        wire = max([*result.connections, *result.polylines], default=0) + 1
        first_stub = wire
        for net, layer, points in self.stubs:
            result.polylines[wire], result.wire_net[wire], result.wire_layer[wire] = points, net, layer
            wire += 1
        result.stats["fanout_wires"] = list(range(first_stub, wire))
        if self.necks:
            result.stats["local_necks"] = {first_stub + index: spec for index, spec in self.necks.items()}
        before, audit = self.preparation.load() if self.preparation is not None else (self.before, self.audit)
        if audit is not None:
            rows = [dict(row) for row in audit]
            for row in rows:
                if "stub" in row:
                    row["stub"] += first_stub
            result.stats["priority_fanout"] = rows
            if self.audit_details is not None:
                result.stats["_fanout_details"] = self.audit_details
        result.stats.update(fanout=len(self.vias), plane_before_recovery=before,
                            wires=len(result.polylines), vias=len(result.vias))


def prepare(board, reach, *, use_fanout, check=None, priority=False, diagnostic=False, local_rules=None):
    priority = priority and board.native_easyeda
    audit = [] if priority or diagnostic or local_rules is not None else None
    local = dict(local_rules=local_rules) if local_rules is not None else {}
    vias, stubs, _ = fanout(board, {}, {}, {}, check=check, reach=reach, priority=priority, audit=audit,
                            **local) if use_fanout else ([], [], [])
    necks = {row["stub"]: dict(row["neck"], pad=row["pad"], name=row["name"], net=row["net"])
             for row in audit or () if "neck" in row}
    seed = SimpleNamespace(board=board, vias=vias, teardrops={}, stats={}, polylines={}, wire_net={}, wire_layer={})
    scratch = copy(board)
    scratch.pads = [*board.pads, *vias]
    for wire, (net, layer, points) in enumerate(stubs):
        seed.polylines[wire], seed.wire_net[wire], seed.wire_layer[wire] = points, net, layer
    if necks:
        seed.stats["local_necks"] = necks
    if check:
        check()
    access = {}
    _, report = analyze(seed, access=access)
    if getattr(board, "_plane_guard", False) or getattr(board, "_balance_layers", False):
        from weaveengine._core import plane_bridges
        rules = board.rules
        bridges = plane_bridges(
            [(net, li, shape, len(group)) for net, li, shape, group in access["islands"]],
            rules.clearance + max(rules.base_width, rules.via_diameter) / 2)
        if getattr(board, "_plane_guard", False):
            scratch._bridges = bridges
        else:
            scratch._balance_bridges = bridges
    groups = {net: parts for net, parts in access["groups"].items()
              if net in board.plane_nets and len(parts) > 1}
    plan = PlaneConnections(board, vias, stubs, report, groups, audit=audit, priority=priority, necks=necks)
    if getattr(board, "_balance_layers", False):
        # Only live copper used by the per-probe guard, never the audit or
        # the fill index. Keep this off Board and checkpoint summaries.
        plan.balance_islands = tuple((net, li, shape) for net, li, shape, _ in access["islands"])
    if audit is not None and not use_fanout:
        for row in report["nets"].values():
            for pad in row["orphan_pads"]:
                p = next(item for item in board.pads if item.pad_id == pad["id"])
                audit.append(dict(pad=p.pad_id, name=p.name, net=board.net_names.get(p.net_id, str(p.net_id)),
                                  at=p.centre, reason="unresolved", detail="fanout_disabled"))
    terminals = {p.pad_id: p for p in scratch.pads}
    next_id = max(terminals, default=-1) + 1
    replacements = set()
    for (kind, key), group in access["vias"].items():
        if not group:
            continue
        if kind == "fixed":
            obstacle = board.obstacles[key]
            if obstacle.net_id not in groups:
                continue
            pad = Pad(next_id, obstacle.net_id, obstacle.shape, layers=obstacle.layers,
                      is_via=True, clearance=obstacle.clearance)
            scratch.pads.append(pad)
            plan.routing_only.add(next_id)
            replacements.add(key)
            key = next_id
            next_id += 1
        plan.real[min(group)].append(key)
    scratch.obstacles = [item for i, item in enumerate(board.obstacles) if i not in replacements]
    from weaveengine.board import drawn_width
    for wire, (net, layer, points) in enumerate(stubs):
        if len(set(points)) > 1:
            shape = LineString(points).buffer(drawn_width(board, net, wire, seed.stats) / 2, quad_segs=16)
            scratch.obstacles.append(Obstacle(shape, net, frozenset({layer})))

    # A component without an accessible pad/via can be approached at an
    # actual filled island on its own layer. Vias along that approach are
    # subject to the same normal legal placement as any other connection.
    for net, layer, island, group in access["islands"]:
        if net not in groups or not board.can_route(net, layer):
            continue
        half = board.rules.drawn(net) / 2
        inside = island.buffer(-half)
        if inside.is_empty:
            continue
        anchor = min((Point(terminals[pad].centre) for other in groups[net] if other != group
                      for pad in sorted(other)), key=inside.distance)
        point, _ = nearest_points(inside, anchor)
        scratch.pads.append(Pad.circle(next_id, point.x, point.y, half, net, layers=frozenset({layer})))
        plan.routing_only.add(next_id)
        plan.edges[min(group)].append(next_id)
        next_id += 1
    return scratch, plan
