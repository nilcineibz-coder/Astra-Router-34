"""The whole pipeline (design section 10): setup, global selection, regret-order
commit, negotiated rip-up, refinement, realisation with DRC feedback, and via
insertion for connections that no single layer can complete (section 12)."""
import copy
import math
import os
import time
from dataclasses import dataclass, field

from shapely.geometry import Polygon

from weaveengine import parallel
from weaveengine.board import Board, Pad
from weaveengine.plan import candidates as cand_mod
from weaveengine.plan import layer_balance, pressure
from weaveengine.plan.commit import commit_all
from weaveengine.plan.context import Connection, Context, Layer, Options, decompose
from weaveengine.plan.fanout import fanout
from weaveengine.plan.ripup import legalise, negotiate, settle
from weaveengine.plan.select import select
from weaveengine.plan.slide import slide
from weaveengine.realize.relax import copper_length, polyline_length, realize
from weaveengine.realize.smooth import smooth as smooth_corners
from weaveengine.realize.teardrop import teardrops as make_teardrops
from weaveengine.realize.terminals import straighten
from weaveengine.topo.runs import path_from_steps
from weaveengine.topo import planar_map, sites
from weaveengine.topo.costs import CostParams
from weaveengine.topo.planar_map import GATE, PlanarMap
from weaveengine.topo.state import TopoState


@dataclass
class Result:
    board: Board                 # working copy of the input, with the vias added as pads
    layers: list[Layer]
    connections: dict[int, Connection]
    polylines: dict[int, list[tuple[float, float]]]
    wire_net: dict[int, int]
    wire_layer: dict[int, int]
    violations: list
    unrouted: list[int]
    vias: list[Pad] = field(default_factory=list)
    teardrops: dict[int, list] = field(default_factory=dict)
    stats: dict = field(default_factory=dict)
    wire_pads: dict[int, tuple[int, int]] = field(default_factory=dict)  # wire -> the two pads it joins
    kept: dict | None = field(default=None, repr=False)  # the routing itself, to go on from (``route_board(resume=...)``)
    native_proof: object | None = field(default=None, repr=False)

    def summary(self) -> "Result":
        """The same result without the maps and states: small enough to send
        between processes, and all a front end needs to draw and export."""
        open_pairs = {w: self.connections[w] for w in self.unrouted}
        return Result(self.board, [], open_pairs, self.polylines, self.wire_net, self.wire_layer,
                      self.violations, self.unrouted, self.vias, self.teardrops, self.stats,
                      {**{w: (c.src, c.dst) for w, c in self.connections.items() if w in self.polylines}, **self.wire_pads},
                      self.kept, self.native_proof)

    @property
    def complete(self) -> bool:
        if self.native_proof is not None:
            if not getattr(self.native_proof, "complete", False):
                return False
            from weaveengine.execution import verified_connectivity, connection_counts
            try:
                valid, total = connection_counts(verified_connectivity(self))
            except ValueError:
                return False
            return (valid == total and not self.violations and self.stats.get("final_drc_ok", True)
                    and self.stats.get("final_accepted", True))
        if self.stats.get("native_validation_required", False):
            return False
        if self.board.estimated_planes and "plane_islands" in self.stats:
            return (not self.violations and not self.stats.get("plane_left")
                    and self.stats.get("final_drc_ok", True) and self.stats.get("final_accepted", True)
                    and self.stats.get("routed", 0) >= self.stats.get("connections", 0))
        return (not self.unrouted and not self.violations and not self.stats.get("unreachable")
                and not self.stats.get("buried_pads") and not self.stats.get("plane_left")
                and self.stats.get("final_drc_ok", True) and self.stats.get("final_accepted", True)
                and self.stats.get("routed", 0) >= self.stats.get("connections", 0))

    @property
    def pmap(self) -> PlanarMap:
        return self.layers[0].pmap

    @property
    def state(self) -> TopoState:
        return self.layers[0].state


def route_board(board: Board, params: CostParams | None = None, options: Options | None = None, seed: int = 0,
                drc_rounds: int = 4, drop_violators: bool = True,
                workers: int | None = None, progress=None, events=None, resume: dict | None = None,
                deadline: float | None = None, checkpoint=None, cost_overrides: dict | None = None,
                search_control=None, validate_checkpoint=None, _search_observer=None, _finish_only=False) -> Result:
    """Routes the board.

    ``resume``: the ``kept`` of an earlier result for this board with these
    rules. The routing goes on from there instead of from nothing: what is
    open is negotiated for again, everything is settled and drawn again, and
    the outcome replaces the earlier one only if it is better (fewer open,
    then fewer violations, then less trace); otherwise the earlier one is
    returned as it was. ValueError if the board or its rules are not the ones
    that routing was made for.

    ``workers``: processes to use (None = all cores, 1 = none besides this one);
    the result does not depend on it. ``progress``: optional callable
    (phase, done, total), called as the work advances.
    ``events``: optional callable taking a dict, for live front ends: progress,
    snapshots of the routing as it grows, and the result of the pass, from every
    raced variant (see ``weaveengine.session`` for the event types).

    ``deadline``: a time on the clock (``time.time()``) after which nothing more
    is done to better the routing (``Context.late``): rip-up stops, no further
    heat of variants is started, and the best routing so far is settled, drawn
    and returned. What is left to do then (making it legal, the geometry and its
    check) still takes a while. None: no limit. With one, the result depends on
    how fast the machine is.
    ``checkpoint``: optional callable (key, result), called in this process
    whenever a pass or a raced variant has finished, with how good its routing
    is (``_key``: lower is better) and a ``Result`` of it that ``write_ses``
    can write (traces and vias, without rounded corners, teardrops or the vias
    down to the planes): to keep the best so far, should the run not finish.
    """
    if _finish_only and (resume is None or search_control is not None):
        raise ValueError("A reconstrução geométrica exige um checkpoint sem busca ativa.")
    if search_control is not None:
        from weaveengine.bounded import route_bounded
        return route_bounded(board, search_control, validate_checkpoint, params=params, options=options, seed=seed,
                             drc_rounds=drc_rounds, drop_violators=drop_violators, workers=workers, progress=progress,
                             events=events, resume=resume, cost_overrides=cost_overrides)
    t0 = time.perf_counter()
    options = options or Options()
    if board.native_easyeda and (options.relaxamento_regional or options.proteger_planos or options.balanceamento_camadas
                                 or options.ganho_liquido or options.saidas_alternativas
                                 or options.reconexao_dinamica33):
        board = copy.copy(board)
        board._dynamic33 = options.reconexao_dinamica33
        board._regional_auto = options.relaxamento_regional and options.local_rules is not None
        board._alternate_exits = options.saidas_alternativas
        board._plane_guard = options.proteger_planos and options.campo_congestionamento
        board._balance_layers = (options.balanceamento_camadas and options.vias and len(board.layers) > 1
                                 and layer_balance.balance_quote is not None)
        board._joint_gain = options.ganho_liquido
    if board.native_easyeda and options.local_rules is not None:
        board = copy.copy(board)
        board._local_rules = options.local_rules
    plane_plan = None
    if board.estimated_planes and board.plane_nets and options.easyeda_orfaos:
        from weaveengine.plan.orphans import prepare
        board = copy.copy(board)
        # A saved triangulation must be rebuilt with the same fanout choices.
        board._orphan_fanout = options.fanout_plano_orfaos and board.native_easyeda
        if board._orphan_fanout:
            board._orphan_attempts = {}
        board._joint_fanout = resume is None or resume.get("joint_fanout", False)
        max_vias = params.max_vias if params is not None else (cost_overrides or {}).get("max_vias", CostParams.max_vias)
        local = dict(local_rules=options.local_rules) if board.native_easyeda and options.local_rules else {}
        board, plane_plan = prepare(board, options.fanout_reach, use_fanout=options.fanout and max_vias > 0,
                                    check=getattr(_search_observer, "check", None),
                                    priority=options.fanout_prioritario and board.native_easyeda, **local)
        if board._orphan_fanout and events is not None:
            attempts = board._orphan_attempts
            remaining = {p["id"] for v in plane_plan.before["nets"].values() for p in v["orphan_pads"]}
            resolved = [level for pad, level in attempts.items() if pad not in remaining and isinstance(level, int)]
            from collections import Counter
            reasons = Counter(value if isinstance(value, str) else "sem_espaco"
                              for pad in remaining for value in (attempts.get(pad, "regra"),))
            events(dict(type="plane_fanout", encontrados=len(remaining)+len(resolved),
                        resolvidos=len(resolved), resolvidos_com_relaxamento=sum(level > 0 for level in resolved),
                        nao_resolvidos=dict(reasons)))
    layers = _layers(board, workers, options.core_backend)
    pairs, buried = decompose(board, layers)
    narrowed: dict[int, float] = {}
    if options.narrow and buried:
        board, layers, narrowed = reach(board, layers, buried, workers)
        if narrowed:
            pairs, buried = decompose(board, layers)
    priority_start = len(pairs) + 1
    if plane_plan is not None:
        pairs += plane_plan.pairs(board, layers)
    if params is not None and cost_overrides:
        raise ValueError("Pass either CostParams or cost_overrides, not both")
    run_params = copy.copy(params) if params else CostParams.for_map(layers[0].pmap, **(cost_overrides or {}))
    if run_params.max_vias == 0 and options.fanout:
        options = copy.copy(options)
        options.fanout = False
    ctx = Context(board, layers, pairs, run_params, options, seed, workers,
                  (lambda phase, done=0.0, total=1.0: progress("pass 1: " + phase, done, total)) if progress else None, events)
    ctx.deadline = deadline
    ctx.route_started = t0
    ctx.search_observer = _search_observer
    ctx.plane_plan = plane_plan
    from weaveengine.plan import repulsion
    repulsion.prepare(ctx)
    if getattr(board, "_local_rules", None) is not None:
        from weaveengine.plan.local_rules import ZoneTracker
        audit = plane_plan.audit if plane_plan is not None else ()
        failed = {row["pad"] for row in audit or () if row.get("detail") is not None}
        ctx.zone_tracker = ZoneTracker(board._local_rules, failed)
    if plane_plan is not None and plane_plan.audit is not None:
        ctx.priority_plane_wires = frozenset(range(priority_start, len(pairs) + 1))
    from weaveengine import cold
    if plane_plan is not None and cold.directory():
        plane_plan.park_preparation()
    # (As built: before any via is put into them. With the areas no via may touch, which are not in them.)
    from weaveengine.layer_policy import policy_fingerprint
    maps = [_print(layer.pmap) for layer in layers] + [area.wkt for area in board.no_via]
    if board.layer_constraints:
        maps.append("layer-policy:" + policy_fingerprint(board))
    ctx.resume_maps = maps
    layers = None  # from here on the layers live in ``ctx`` only (a raced pass may park them on disk)
    if resume is not None:
        if resume["maps"] != maps:
            raise ValueError("the board or its rules have changed since that routing was made: it cannot be gone on from (route it from nothing: Restart)")
        if _finish_only:
            from weaveengine.realize.humanize import capture_gates
            _adopt(ctx, resume)
            return capture_gates(ctx.layers)
        if cold.directory():
            ctx.cold_resume = cold.save(resume, "resume-")
        else:
            _adopt(ctx, resume)
    lines, violations, wire_net = _route_portfolio(ctx, drc_rounds, drop_violators, resume is not None, checkpoint)
    better = None
    if resume is not None:
        better = _key(ctx, lines, violations) < resume["key"]
        if not better:  # no gain: the earlier routing, exactly
            _adopt(ctx, resume)
            baseline = resume.get("validated_result")
            physical = (set(baseline.stats.get("fanout_wires", ())) | set(baseline.stats.get("regional_wires", ()))
                        if baseline is not None else set())
            # Older drafts shared the line dictionary between the search state
            # and the board to which fanout and regional copper were appended.
            lines = {w: path for w, path in resume["lines"].items()
                     if w in ctx.conns and w in resume["wire_net"] and w not in physical}
            violations, wire_net = list(resume["violations"]), dict(resume["wire_net"])
            if board.native_easyeda and baseline is not None:
                return _retained_native(ctx, baseline, resume, lines, t0, events)
    routing = _keep(ctx, lines, violations, wire_net, maps)  # (before corners are rounded: that is drawing, and done again)
    work = ctx.board_with_vias()  # the input board is not modified: the vias are pads of a copy
    lines, violations, wire_layer, vias = _drawn(ctx, work, lines, violations)
    if events is not None:
        ctx.variant = -1  # the outcome of the pass, whichever variant it came from
        ctx.emit_snapshot(force=True, lines=lines)
        events({"type": "pass", "pass": 1, "open": len(ctx.unrouted), "connections": len(pairs),
                "vias": sum(1 for p in work.pads if p.is_via)})
    t_route = time.perf_counter()

    smoothed = (0, 0)
    if options.smooth:
        tasks = [({w: lines[w] for w, li in wire_layer.items() if li == layer.index}, layer.index) for layer in ctx.layers]
        for new, rounded, kept in parallel.run(_smooth_task, (work, wire_net), tasks, workers):
            lines.update(new)
            smoothed = (smoothed[0] + rounded, smoothed[1] + kept)
    drops: dict[int, list] = {}
    if options.teardrops and not work.native_easyeda:
        tasks = []
        for layer in ctx.layers:
            on_layer = {w: lines[w] for w, li in wire_layer.items() if li == layer.index}
            ends = {w: (ctx.conns[w].src, ctx.conns[w].dst) for w in on_layer}
            tasks.append((on_layer, ends, layer.index))
        limits = (options.teardrop_max_length, options.teardrop_max_width, options.teardrop_breathing)
        for found in parallel.run(_teardrop_task, (work, wire_net, limits), tasks, workers):
            drops.update(found)
    planed, unplaned = [], []
    fanout_wires = []
    if options.fanout and work.pours and plane_plan is None:  # vias down to the planes, among everything routed (``plan.fanout``)
        shapes = [(Polygon(poly[:5]).buffer(0), wire_net[w], wire_layer[w]) for w, polys in drops.items() if w in wire_layer for poly in polys]
        fanout_board = work
        reserved_wires = []
        if patches := getattr(ctx, "regional_patches", ()):
            from weaveengine.plan.regional import with_vias
            fanout_board = copy.copy(work)
            fanout_board.pads = with_vias(work.pads, patches)
            for patch in patches:
                shapes.extend((item.shape, item.net_id, next(iter(item.layers))) for item in patch.copper)
                reserved_wires.extend(w for w, *_ in patch.tracks)
        planed, traces, unplaned = fanout(fanout_board, lines, wire_net, wire_layer, shapes, reach=options.fanout_reach)
        work.pads = work.pads + planed
        vias = vias + planed
        w = max([*ctx.conns, *lines, *reserved_wires], default=-1) + 1
        for net, layer_index, points in traces:
            fanout_wires.append(w)
            lines[w], wire_net[w], wire_layer[w] = points, net, layer_index
            w += 1

    if cold.directory():
        from weaveengine import memprobe
        ctx.cold_final_memory = memprobe.report(ctx, "finished")
    for layer in ctx.layers:
        assert layer.state.check_invariants(), "topological invariant broken"
    t_end = time.perf_counter()
    routed = sorted(w for w in wire_layer if w in ctx.conns)
    air = sum(ctx.conns[w].air_len for w in routed)
    length = sum(polyline_length(lines[w]) for w in routed)
    # A pad no trace can reach under the rules (packed closer than the clearance
    # allows, outside the board, inside a keepout) leaves its connections open too.
    unreachable = _unreachable(board, buried)
    total = len(pairs) + unreachable
    done = len(pairs) - len(ctx.unrouted)
    stats = {
        "connections": total,
        "routed": done,
        "completion": done / total if total else 1.0,
        "wires": len(routed),
        "vias": len(vias),
        "length": length,
        "copper": sum(copper_length([lines[w] for w in routed if wire_layer[w] == layer.index]) for layer in ctx.layers),  # shared trunks once
        "airwire_length": air,
        "length_ratio": length / air if air else math.nan,
        "ripup_rounds": ctx.rounds,
        "corners_rounded": smoothed[0],
        "corners_left_sharp": smoothed[1],
        "via_sites": len(ctx.layers[0].pmap.sites),
        "buried_pads": buried,
        "narrowed": narrowed,  # net -> the width its traces were narrowed to, to reach its pads (``reach``)
        "fanout": len(planed),  # vias placed to join pads to their net's plane (``plan.fanout``)
        "plane_left": [p.pad_id for p in unplaned],  # pads of a plane net it does not reach, with no room for a via
        "unreachable": unreachable,  # connections of those pads, counted as open
        "wires_per_layer": {l.name: sum(1 for li in wire_layer.values() if li == l.index) for l in ctx.layers},
        "time_route": t_route - t0,
        "time_total": t_end - t0,
        "triangles": sum(l.pmap.num_triangles for l in ctx.layers),
        "edges": sum(l.pmap.num_edges for l in ctx.layers),
        "improved": better,  # None: routed from nothing; else whether going on from the earlier routing gained anything
    }
    result = Result(work, ctx.layers, ctx.conns, lines, wire_net, wire_layer, violations,
                    sorted(ctx.unrouted), vias, drops, stats, kept=routing)
    if cold.directory() or parallel._runtime is not None:
        stats["search_variant"] = getattr(ctx, "variant", None)
    if cold.directory():
        stats["checkpoint_memory"] = ctx.cold_final_memory
    if options.recuperacao_cascata or (work.native_easyeda and options.fluxo_residual):
        stats["algorithm_work"] = dict(ctx.work_metrics)
    if work.native_easyeda and fanout_wires:
        stats["fanout_wires"] = fanout_wires
    if patches := getattr(ctx, "regional_patches", ()):
        from weaveengine.plan.regional import output
        output(result, patches)
    if work.estimated_planes:
        if plane_plan is not None:
            plane_plan.finish(result)
        from weaveengine.execution import verified_connectivity, connection_counts
        valid, total = connection_counts(verified_connectivity(result))
        stats.update(routed=valid, connections=total, completion=valid / total if total else 1.0)
    if getattr(result.board, "_local_rules", None) is not None:
        from weaveengine.plan.local_rules import zone_report
        stats["local_zones"] = zone_report(result.board)
    if options.humanization_geometry:
        from weaveengine.realize.humanize import capture_gates
        stats["_finish_gates"] = capture_gates(ctx.layers)
    return result


def _retained_native(ctx, baseline, resume, lines, started, events):
    """Return the exact audited copper, including material absent from the search graph."""
    from weaveengine import cold
    view = baseline.summary()
    view.kept = None
    result = copy.deepcopy(view)
    result.layers, result.connections = ctx.layers, {**result.connections, **ctx.conns}
    result.kept = dict(resume, lines=lines)
    elapsed = time.perf_counter() - started
    result.stats.update(improved=False, time_route=elapsed, time_total=elapsed)
    if cold.directory():
        from weaveengine import memprobe
        result.stats["checkpoint_memory"] = memprobe.report(ctx, "finished")
    if events is not None:
        ctx.variant = -1
        ctx.emit_snapshot(force=True, lines=lines)
        events({"type": "pass", "pass": 1, "open": len(result.unrouted),
                "connections": result.stats["connections"], "vias": len(result.vias)})
    return result


def _drawn(ctx: Context, work: Board, lines: dict, violations: list, *, terminal_vias=()) -> tuple[dict, list, dict, list[Pad]]:
    """What of a routing is drawn: the traces less those that join nothing
    new (``_redundant``) and pieces of no length, the violations left among
    them, each trace's layer, and the vias a trace ends on. ``work``: the
    board with the vias as pads (``Context.board_with_vias``)."""
    loops = _redundant(ctx, lines, {p.pad_id for p in work.pads if p.is_via}.difference(terminal_vias))
    lines = {w: line for w, line in lines.items() if w not in loops and polyline_length(line) > 1e-9}  # (not a piece of no length)
    violations = [v for v in violations if not loops.intersection(v.wires)]
    wire_layer = {w: c.layer for w, c in ctx.conns.items() if c.layer is not None and w in lines}
    used = {p for w in wire_layer for p in (ctx.conns[w].src, ctx.conns[w].dst)}
    vias = [p for p in work.pads if p.is_via and p.pad_id in used]
    return lines, violations, wire_layer, vias


def _draft(ctx: Context, lines: dict, violations: list, wire_net: dict) -> Result:
    """A routing as a ``Result`` that ``write_ses`` can write, as it comes out
    of a pass: no corners rounded, no teardrops, no vias down to the planes
    (those come after the race). For ``route_board``'s ``checkpoint``."""
    work = ctx.board_with_vias()
    lines, violations, wire_layer, vias = _drawn(ctx, work, lines, violations)
    total = sum(1 for c in ctx.conns.values() if c.parent is None)
    length = sum(polyline_length(points) for points in lines.values())
    air = sum(ctx.conns[w].air_len for w in wire_layer)
    elapsed = max(0.0, time.perf_counter() - getattr(ctx, "route_started", time.perf_counter()))
    stats = {"connections": total, "routed": total - len(ctx.unrouted), "vias": len(vias),
             "wires": len(lines), "length": length, "airwire_length": air,
             "length_ratio": length / air if air else math.nan, "ripup_rounds": ctx.rounds,
             "wires_per_layer": {layer.name: sum(li == layer.index for li in wire_layer.values()) for layer in ctx.layers},
             "time_route": elapsed, "time_total": elapsed,
             "algorithm_work": dict(getattr(ctx, "work_metrics", {}))}
    if getattr(ctx, "exchange_epoch", 0):
        stats["exchange_epoch"] = ctx.exchange_epoch
    from weaveengine import gpu_geometry
    stats["gpu_compute"] = dict(gpu_geometry.status(), requested=getattr(getattr(ctx, "options", None), "gpu_compute", False))
    if not stats["gpu_compute"]["requested"]:
        stats["gpu_compute"]["backend"] = "CPU"
    from weaveengine import cold
    if cold.directory() or parallel._runtime is not None:
        stats["search_variant"] = getattr(ctx, "variant", None)
    result = Result(work, [], dict(ctx.conns), lines, {w: wire_net[w] for w in lines if w in wire_net}, wire_layer, violations,
                  sorted(ctx.unrouted), vias, stats=stats,
                  wire_pads={w: (c.src, c.dst) for w, c in ctx.conns.items() if w in lines},
                  kept=_keep(ctx, lines, violations, wire_net, ctx.resume_maps) if getattr(ctx, "resume_maps", None) is not None else None)
    plane_plan = getattr(ctx, "plane_plan", None)
    if patches := getattr(ctx, "regional_patches", ()):
        from weaveengine.plan.regional import output
        output(result, patches)
    if plane_plan is not None:
        plane_plan.finish(result)
    if getattr(result.board, "_local_rules", None) is not None:
        from weaveengine.plan.local_rules import rescue_fanout, zone_report
        if ctx.options.fanout and getattr(ctx, "zone_tracker", None) is not None:
            rescue_fanout(result, ctx.zone_tracker, reach=ctx.options.fanout_reach,
                          check=getattr(ctx.search_observer, "check", None))
        result.stats["local_zones"] = zone_report(result.board)
    if getattr(getattr(ctx, "options", None), "humanization_geometry", False):
        from weaveengine.realize.humanize import capture_gates
        result.stats["_finish_gates"] = capture_gates(ctx.layers)
    return result


def _layers(board: Board, workers: int | None, core_backend=None) -> list[Layer]:
    maps = parallel.run(_build_task, board, [(i, core_backend) for i in range(len(board.layers))], workers)
    return [Layer(i,name,pmap) for i,(name,pmap) in enumerate(zip(board.layers,maps))]


def reach(board: Board, layers: list[Layer], buried: list[int], workers: int | None) -> tuple[Board, list[Layer], dict[int, float]]:
    """Narrower traces for the nets of pads no trace reaches at the net's width
    (design 4.1): a fine-pitch part whose pins are closer than its class's
    width and clearance allow, which a designer routes by hand with thinner
    traces. Such a net is narrowed halfway down to the narrowest trace the
    board's rules allow (``Rules.min_width``; 0, not known: nothing is
    narrowed) if that reaches all its pads, else down to it, else routed at
    that less half the safety margin and drawn at it (where the pins leave
    exactly the clearance, the margin is all that is in the way). A net none
    of that helps keeps its width. Returns the board (a copy with rules of its
    own, if any net was narrowed), its layers and the nets narrowed, with the
    width they are drawn at."""
    rules = board.rules
    floor = rules.min_width
    if not floor:
        return board, layers, {}
    net_of = {p.pad_id: p.net_id for p in board.pads}
    left = {net_of[p] for p in buried if net_of[p] >= 0}
    if rules.protect_class_widths:
        left -= rules.net_width.keys()
    steps = [lambda n: ((rules.width(n) + floor) / 2.0, None), lambda n: (floor, None),
             lambda n: (floor - rules.margin, floor)]
    if rules.protect_class_widths:
        steps = steps[:2]  # do not route artificial copper narrower than the fabrication floor
    trial = copy.copy(board)
    trial.rules = copy.copy(rules)
    trial.rules.net_width, trial.rules.net_drawn = dict(rules.net_width), dict(rules.net_drawn)
    done: dict[int, tuple[float, float | None]] = {}
    built = None
    for step in steps:
        tried = {n: step(n) for n in left if step(n)[0] < rules.width(n) - 1e-9 and step(n)[0] > 0}
        if not tried:
            continue
        for n, (width, drawn) in tried.items():
            trial.rules.net_width[n] = width
            if drawn is not None:
                trial.rules.net_drawn[n] = drawn
        built = _layers(trial, workers, layers[0].pmap.core_backend)
        still = {net_of[p] for p in decompose(trial, built)[1]}
        done.update({n: w for n, w in tried.items() if n not in still})
        left -= set(done)
        if not left:
            break
    if not done:
        return board, layers, {}
    if left:  # narrowed in vain: as they were, and the maps again without them
        for n in left:
            trial.rules.net_width.pop(n, None)
            trial.rules.net_drawn.pop(n, None)
            if n in rules.net_width:
                trial.rules.net_width[n] = rules.net_width[n]
            if n in rules.net_drawn:
                trial.rules.net_drawn[n] = rules.net_drawn[n]
        built = _layers(trial, workers, layers[0].pmap.core_backend)
    return trial, built, {n: trial.rules.drawn(n) for n in done}


def _unreachable(board: Board, buried: list[int]) -> int:
    """How many of the connections a net needs (one fewer than its pads) are
    lost with the pads ``buried``: those can be made only among the others."""
    lost = set(buried)
    count = 0
    for pads in board.nets().values():
        gone = sum(1 for p in pads if p in lost)
        if gone:
            count += (len(pads) - 1) - max(len(pads) - gone - 1, 0)
    return count


def _redundant(ctx: Context, lines: dict, vias: set[int]) -> set[int]:
    """Wires that join nothing their net's other wires do not join already (section 11).

    A connection may go through pads and vias its net has, and beside its
    net's copper it costs next to nothing, so a piece of it can run from pad
    to pad beside a wire that joins those two already, or a whole connection
    can join two pads other connections have joined. In the state each is a
    wire of its own (nothing depends on anything); on the board it is a
    second trace. Per net, the shortest wires that join its pads are kept (a
    spanning forest of pads and vias, wires by drawn length); the rest, and
    wires to a via nothing else uses, are redundant."""
    by_net: dict[int, list[int]] = {}
    for w, c in ctx.conns.items():
        if c.layer is not None and w in lines:
            by_net.setdefault(c.net_id, []).append(w)
    out: set[int] = set()
    for wires in by_net.values():
        parent: dict[int, int] = {}

        def root(p: int) -> int:
            while parent.setdefault(p, p) != p:
                parent[p] = p = parent[parent[p]]
            return p

        kept = []
        for w in sorted(wires, key=lambda w: (polyline_length(lines[w]), w)):
            a, b = root(ctx.conns[w].src), root(ctx.conns[w].dst)
            if a == b:
                out.add(w)
            else:
                parent[a] = b
                kept.append(w)
        while True:  # a via one wire ends on is that wire's dead end
            ends: dict[int, list[int]] = {}
            for w in kept:
                for p in (ctx.conns[w].src, ctx.conns[w].dst):
                    ends.setdefault(p, []).append(w)
            stubs = {ws[0] for p, ws in ends.items() if p in vias and len(ws) == 1}
            if not stubs:
                break
            out |= stubs
            kept = [w for w in kept if w not in stubs]
    return out


def _print(pmap: PlanarMap) -> str:
    """Names a map as it was built: a routing can only be gone on from on the same one."""
    import hashlib
    digest = hashlib.sha1()
    for table in (pmap.vx, pmap.vy, pmap.tri_v, pmap.edge_kind):
        digest.update(table.tobytes())
    return digest.hexdigest()


def _key(ctx: Context, lines: dict, violations: list) -> tuple:
    """How good a routing is, least best: connections open, violations, copper (a shared trunk once)."""
    regional = getattr(ctx, "regional_patches", ())
    copper = sum(copper_length([line for w, line in lines.items() if ctx.conns[w].layer == layer.index]
                               + [points for patch in regional for _, _, li, points, _ in patch.tracks
                                  if li == layer.index])
                 for layer in ctx.layers)
    if getattr(ctx.board, "_dynamic33", False):
        from weaveengine._core import quality33
        from weaveengine.plan.ripup import via_worth
        traces = list(lines.values()) + [points for patch in regional for _, _, _, points, _ in patch.tracks]
        count = sum(s.active for s in ctx.layers[0].pmap.sites.values()) + sum(len(p.vias) for p in regional)
        copper, _ = quality33(traces, ctx.board.rules.pitch, copper, count, via_worth(ctx))
    return (len(ctx.unrouted), len(violations), round(copper, 3))


def _keep(ctx: Context, lines: dict, violations: list, wire_net: dict, maps: list | None = None) -> dict:
    """The routing as it stands, to be taken up again on another copy of the
    maps (``_adopt``): by the parent of a raced variant, or by a later run."""
    from weaveengine import cold
    compact = bool(cold.directory())
    snapshot = ctx.snapshot(portable=True, compact=compact)
    caps, hists = zip(*snapshot["caps"])
    return {"key": _key(ctx, lines, violations), "snapshot": snapshot,
            "joint_fanout": getattr(ctx.board, "_joint_fanout", False),
            **({"region_history": dict(ctx.zone_tracker.regions)}
               if getattr(ctx.board, "_regional_auto", False) else {}),
            "caps": list(caps), "hists": list(hists),
            "pres": ctx.params.pres_fac, "flags": {w: (c.fails, c.dead) for w, c in ctx.conns.items()}, "rounds": ctx.rounds,
            "lines": dict(lines), "violations": list(violations), "wire_net": dict(wire_net),
            "logs": [sites.forward_log(layer.pmap) if compact else list(sites.log(layer.pmap)) for layer in ctx.layers],
            "maps": maps, **({"local_zones": ctx.board._local_zones} if getattr(ctx.board, "_local_zones", ()) else {})}


def _adopt(ctx: Context, kept: dict) -> None:
    """Takes up a routing kept by ``_keep``: its via sites are made again on this copy of the maps."""
    ctx.restore(kept["snapshot"], kept["logs"])
    if getattr(ctx.options, "repulsao_modelo03", False):
        from weaveengine.plan.repulsion import refresh
        refresh(ctx)
    for layer, cap, hist in zip(ctx.layers, kept["caps"], kept["hists"]):
        layer.state.cap, layer.state.hist = cap.copy(), hist.copy()
    ctx.params.pres_fac = kept["pres"]
    ctx.rounds = kept["rounds"]
    if "region_history" in kept:
        ctx.zone_tracker.regions = dict(kept["region_history"])
    if "local_zones" in kept:
        ctx.board._local_zones = kept["local_zones"]
        if tracker := getattr(ctx, "zone_tracker", None):
            tracker.progress.level = (min((v[0] for v in tracker.regions.values()), default=0)
                                      if getattr(ctx.board, "_regional_auto", False)
                                      else max(zone.level for zone in ctx.board._local_zones))
            tracker.update_free_space(ctx)
    for w, (fails, dead) in kept["flags"].items():
        if w in ctx.conns:
            ctx.conns[w].fails, ctx.conns[w].dead = fails, dead


# Settings of the raced variants: (search weighting, growth of the price of an over-full gate per round).
# Variant 0 is the plain configuration. No two are alike: the seed by itself changes nothing
# (measured, 22), so a variant that repeats another's settings repeats its routing.
VARIANTS = ((1.0, 1.5), (1.5, 1.5), (1.25, 1.5), (1.75, 1.5), (1.0, 1.8), (2.0, 1.5), (1.5, 1.8), (1.25, 1.8))
HEAT = 4
SETTLE_AGAIN = 3  # times the routing is settled after repair before it is left as repair had it


def _route_portfolio(ctx: Context, drc_rounds: int, drop_violators: bool, resumed: bool = False, checkpoint=None):
    """One routing pass, raced over several variants (section 22).

    How a pass ends depends strongly on small differences early on, so the
    spare cores each run the whole pass with a different search weighting
    and price growth. The first variant, in their fixed order, that connects
    everything is taken (the plain configuration is first, so nothing is lost
    when it succeeds); if none does, the best is kept: fewest open connections,
    then shortest. The choice does not depend on which finishes first.
    Past the time limit (``Context.late``) no further heat is started.
    ``checkpoint``: as ``route_board``'s, called as each variant finishes.
    """
    from weaveengine import cold
    count = ctx.options.portfolio
    if count <= 0:
        workers = parallel.cpu_count() if ctx.workers is None else ctx.workers
        count = max(1, min(len(VARIANTS), workers))
    if parallel._runtime is not None:
        count = min(count, ctx.workers or parallel.cpu_count(), 6)
    if count == 1 or parallel._inside:
        if parallel._runtime is not None and not parallel._inside:
            parallel._runtime.begin(ctx.variant, os.getpid())
            parallel._runtime.updates.append(dict(type="variant_memory", action="opened", variant=ctx.variant,
                                                  at=time.time(), pid=os.getpid(), active=1))
            parallel._runtime.commands["ready"] = True
        _start_cold_map(ctx)
        lines, violations, wire_net = _route_once(ctx, drc_rounds, drop_violators, resumed)
        if checkpoint is not None:
            checkpoint(_key(ctx, lines, violations), _draft(ctx, lines, violations, wire_net))
        return lines, violations, wire_net
    given = ctx
    parked = None
    if parallel._runtime is not None or cold.directory() or not parallel.can_fork():
        # Each variant gets a copy (``parallel.first_accepted``): of what reports
        # progress, only what writes to a pipe still reaches anyone from there.
        given = copy.copy(ctx)
        given.progress = None
        given.events = ctx.events if parallel.travels(ctx.events) else None
        if cold.directory() or getattr(ctx.options, "park_parent", False):
            # The maps and states (the bulk of it, and plain data) go to a file:
            # each worker loads its own copy, and this process lets go of them
            # while the variants work and takes them back after. (Not the whole
            # context: it holds events and locks, shared only as a worker starts.)
            parked = parallel.park(ctx.layers)
            given.layers = parked
            ctx.layers = None
    # Raced in heats of four: more at once than that only slows each other
    # down (shared caches, efficiency cores), and the plain variant is in the
    # first heat, so an easy board is not held up by the rest.
    complete = lambda outcome: outcome[0][0] == 0 and outcome[0][1] == 0
    outcomes: list = []
    # Each variant's outcome is handed to ``checkpoint`` here, as it finishes, whichever finishes first.
    arrived = (lambda outcome: outcome is not None and checkpoint(outcome[0], outcome[2])) if checkpoint is not None else None
    heat_size = count if parallel._runtime is not None else max(1, min(HEAT, ctx.workers or parallel.cpu_count()))
    fill_seed = fill_layers = None
    try:
        if getattr(parallel._runtime, "regional", None) is not None:
            # The auxiliary search restores a validated checkpoint on isolated
            # layers. Its seed only contains prepared metadata and the disk
            # reference to the already parked layers, never a second live map.
            seed = copy.copy(given)
            seed.events = seed.progress = seed.stop = seed.search_observer = None
            if parked is None:
                fill_layers = seed.layers = parallel.park(ctx.layers)
            fill_seed = given.fill_seed = parallel.park(seed)
        _race_heats(ctx, given, count, heat_size, drc_rounds, drop_violators, resumed, checkpoint, complete, arrived, outcomes)
    except BaseException:
        if parked is not None:
            parked.remove()
        raise
    finally:
        if fill_seed is not None:
            fill_seed.remove()
        if fill_layers is not None:
            fill_layers.remove()
    if parked is not None:
        ctx.layers = parked.load()
        parked.remove()
    if not outcomes:
        raise parallel.Stopped()
    best = len(outcomes) - 1 if outcomes[-1][0][:2] == (0, 0) else min(range(len(outcomes)), key=lambda i: (outcomes[i][0], i))
    kept = outcomes[best][1]
    if cold.directory():
        cold.bind(ctx.layers)
    _adopt(ctx, kept)
    ctx.report("variant %d of %d kept" % (best + 1, count), 1.0, 1.0)
    return kept["lines"], kept["violations"], kept["wire_net"]


def _race_heats(ctx, given, count, heat_size, drc_rounds, drop_violators, resumed, checkpoint, complete, arrived, outcomes):
    from weaveengine import cold
    for start in range(0, count, heat_size):
        if outcomes and ctx.late():
            break  # the time limit is up: the best of the variants that have run
        heat = range(start, min(count, start + heat_size))
        ctx.report("racing variants %d-%d of %d" % (heat[0] + 1, heat[-1] + 1, count))
        stop = parallel.stop_flag()
        found = parallel.first_accepted(_variant_task, (given, drc_rounds, drop_violators, stop, resumed, checkpoint is not None, cold.directory()), heat,
                                        lambda outcome: outcome is not None and complete(outcome), len(heat), stop, arrived)
        outcomes += [o for o in found if o is not None]
        if outcomes and complete(outcomes[-1]):
            break


def _variant_task(shared, index: int):
    from weaveengine import cold

    directory = shared[6] if len(shared) > 6 else None
    if directory and not cold.directory():
        with cold.scope(directory):
            return _run_variant(shared[:6], index)
    return _run_variant(shared[:6], index)


def _start_cold_map(ctx):
    from weaveengine import cold

    if cold.directory():
        cold.bind(ctx.layers)
        if resume := ctx.__dict__.pop("cold_resume", None):
            _adopt(ctx, resume.load())


def _run_variant(shared, index: int):
    ctx, drc_rounds, drop_violators, stop, resumed, draft = shared
    if not parallel._inside:
        # Serial heats (including a dead-worker fallback) must start from the
        # same snapshot, just as isolated worker processes do. Queue methods
        # and progress callbacks are communication endpoints, not routing state.
        ctx = copy.deepcopy(ctx, {id(ctx.events): ctx.events, id(ctx.progress): ctx.progress,
                                  id(ctx.stop): ctx.stop, id(ctx.search_observer): ctx.search_observer})
    if isinstance(ctx.layers, parallel.Parked):
        ctx.layers = ctx.layers.load()  # its own copy of the maps and states, from the file
    _start_cold_map(ctx)
    ctx.stop = stop
    ctx.seed += index
    ctx.variant = index
    ctx.params.h_weight, ctx.params.pres_growth = VARIANTS[index % len(VARIANTS)]
    if index:
        ctx.progress = None  # the console bar follows the plain variant; live events come from all of them
    try:
        lines, violations, wire_net = _route_once(ctx, drc_rounds, drop_violators, resumed)
    except parallel.Stopped:
        return None  # an earlier variant already connected everything
    kept = _keep(ctx, lines, violations, wire_net)
    return (kept["key"], kept, _draft(ctx, lines, violations, wire_net) if draft else None)


def _route_once(ctx: Context, drc_rounds: int, drop_violators: bool, resumed: bool = False):
    """Phases 1 - 4 and realisation on a fixed set of pads and connections.
    ``resumed``: the context holds a routing already (``_adopt``); Phases 1
    and 2 are not run, and everything from Phase 3 on goes on from it."""
    opts = ctx.options
    from weaveengine.plan import residual
    ctx._flow = None
    forecast = ctx.board.native_easyeda and opts.fluxo_residual
    price_exits = pressure.enabled(ctx) or layer_balance.enabled(ctx)
    if price_exits:
        from weaveengine.plan.escape import prepare
        prepare(ctx)
    if not resumed:
        # Phase 1: candidates for every connection on the empty map, one chosen per connection.
        cands: dict[int, list] = {}
        selection: dict[int, int] = {}
        ctx.report("candidates")
        if opts.global_selection:
            # The native planner prices future occupancy over distinct paths.
            # Suppress legacy forecast additions only while building this set.
            from weaveengine.plan.coordinator37 import enabled as use_groups
            ctx._pricing37 = use_groups(ctx)
            try:
                cands = cand_mod.generate_all(ctx)
            finally:
                del ctx._pricing37
        if forecast:
            residual.prepare(ctx, cands if opts.global_selection else None)
        if opts.global_selection:
            ctx.report("global selection")
            selection = select(ctx, cands)
        # Phase 2: commit in regret order.
        if ctx.board.native_easyeda and opts.regional_recovery and not price_exits:
            from weaveengine.plan.escape import prepare
            prepare(ctx)
        ctx.probe_cands = cands  # (only for measuring memory: ``memprobe``)
        try:
            commit_all(ctx, cands, selection)
        finally:
            # Keep group IDs for negotiation, release all candidate and conflict tables.
            if hasattr(ctx, "_coordinator37"):
                del ctx._coordinator37
        if hasattr(ctx, "_buses28"):
            from weaveengine.plan.buses28 import finish
            finish(ctx)
        # The candidates are not used after the commit; held as locals they would
        # stay in memory through negotiation, settling and geometry.
        ctx.probe_cands = None
        del cands, selection
    else:
        for conn in ctx.conns.values():  # what could not be done then may be possible now: try everything again
            conn.fails, conn.dead = 0, False
    if resumed and forecast:
        residual.prepare(ctx, None)
    # Phase 3: negotiated rip-up and reroute. (Going on from a routing: as many rounds again, at the most.)
    if opts.ripup:
        negotiate(ctx, ctx.rounds + ctx.params.max_rounds if resumed and not opts.gestao38 else None)
    # Phase 4: topology refinement, what still fits, and vias where a trace would do.
    settle(ctx, vias=True)

    # Realisation, with DRC feedback into Phase 3 (13.2).
    ctx.report("geometry")
    lines, violations, wire_net = _realize(ctx)
    ctx.emit_snapshot(force=True, lines=lines)
    disturbed = False  # whether anything has moved since the routing was settled
    for fix in range(drc_rounds):
        if not violations or ctx.late():  # (past the time limit what violates is dropped, below, without repair)
            break
        if not _penalise(ctx, violations):
            break
        ctx.report("design-rule repair", fix, drc_rounds)
        disturbed = True
        if opts.ripup and not ctx.late():
            negotiate(ctx, max_rounds=None if opts.gestao38 else ctx.rounds + 5)
        legalise(ctx)
        lines, violations, wire_net = _realize(ctx)
    # Whatever still violates is not a routed connection: drop it.
    while violations and drop_violators:
        if opts.saneamento_ponderado:
            from weaveengine.plan.ripup import weighted_retirements
            dropped = weighted_retirements(ctx, violations)
            if not dropped:
                break
        else:
            dropped = set()
            for v in violations:
                if not dropped.intersection(v.wires):
                    dropped.add(max(v.wires))
        for w in dropped:
            if w in ctx.conns:  # not a piece of a connection ripped up a moment ago
                ctx.rip(w)
        disturbed = True
        lines, violations, wire_net = _realize(ctx)
    if opts.refine and disturbed and not ctx.late():
        # Repair has moved things since the routing was settled: it may have
        # left room for a connection that is open, or a via where a trace
        # would now do. Settle once more, and keep that if the check agrees.
        before, hold = ctx.snapshot(), set()
        for _ in range(SETTLE_AGAIN):
            settle(ctx, hold, vias=True)
            again = _realize(ctx)
            if len(again[1]) <= len(violations):
                lines, violations, wire_net = again
                break
            # The check objects: once more from where it stood, leaving alone
            # the connections whose traces it names.
            hold |= {ctx.conns[w].parent or w for v in again[1] for w in v.wires if w in ctx.conns}
            ctx.restore(before)
    if opts.vias and opts.slide and not ctx.late():
        ctx.report("straightening vias")
        lines, violations, wire_net = slide(ctx, lines, violations, wire_net, _realize)
    ctx.emit_snapshot(force=True, lines=lines)
    ctx.report("finished", complete=not ctx.unrouted and not violations)
    return lines, violations, wire_net


def _realize(ctx: Context):
    """Geometry of every layer. Layers are independent, so each gets a worker."""
    from collections import Counter
    lines, violations, wire_net = {}, [], {}
    repairs = Counter()
    for layer, (changed, snap, l, v, n, metrics) in zip(ctx.layers, parallel.run(_realize_task, ctx, range(len(ctx.layers)), ctx.workers)):
        repairs.update(metrics)
        if snap is not None:  # computed in a worker: bring its straightened wire ends over
            layer.state.restore(snap)
        for w in changed:
            layer.paths[w] = path_from_steps(layer.pmap, layer.state.path_array(w))
        lines.update(l)
        violations += v
        wire_net.update(n)
    if getattr(ctx, "_repair34", False):
        ctx._local34_stats = dict(repairs)
    return lines, violations, wire_net


def _realize_task(ctx: Context, index: int):
    layer = ctx.layers[index]
    board = (ctx.board_with_vias(reserve_regional=True) if getattr(ctx, "regional_patches", ())
             else ctx.board_with_vias())
    # Let each trace leave its pad through the edge it is heading for (M8).
    changed = straighten(layer.state, board)
    if getattr(ctx, "_repair34", False):
        board._local34_stats = {}
    from weaveengine import gpu_geometry
    with gpu_geometry.scope(ctx.options.gpu_compute):
        lines, violations, wire_net = realize(layer.state, board)
    snap = layer.state.export() if changed and parallel._inside else None
    return changed, snap, lines, violations, wire_net, getattr(board, "_local34_stats", {})


def _build_task(board: Board, index: int) -> PlanarMap:
    layer, backend = index if isinstance(index, tuple) else (index, None)
    return planar_map.build(board, layer, core_backend=backend)


def _smooth_task(shared, task):
    """Round the corners of one layer; keep the original if the check finds anything wrong with the result."""
    from weaveengine.realize import drc
    board, wire_net = shared
    on_layer, index = task
    new, rounded, kept = smooth_corners(board, on_layer, wire_net, index)
    if drc.check(board, new, wire_net, index):
        return on_layer, 0, rounded + kept
    return new, rounded, kept


def _teardrop_task(shared, task):
    board, wire_net, limits = shared
    on_layer, ends, index = task
    return make_teardrops(board, on_layer, wire_net, ends, index, *limits)


def _penalise(ctx: Context, violations) -> bool:
    """Capacity was only an estimate: lower it on the gate nearest each
    violation and add history, so Phase 3 moves a wire away. Returns False if
    there was nothing to adjust."""
    changed = False
    for v in violations:
        layer = ctx.layers[v.layer]
        pmap, state = layer.pmap, layer.state
        paths = [layer.paths[w] for w in v.wires if w in layer.paths]
        if not paths:
            continue
        shared = set(paths[0].gates).intersection(*[p.gates for p in paths[1:]]) if len(paths) > 1 else set()
        pool = shared or {g for p in paths for g in p.gates}
        pool = [g for g in pool if pmap.edge_kind_list[g] == GATE and state.usage(g) > 0]
        if not pool:
            continue
        g = min(pool, key=lambda e: _dist_to_edge(pmap, e, v.at))
        state.cap[g] = min(state.cap[g], state.load[g] - 1.0)
        state.hist[g] += ctx.params.hist_inc
        changed = True
    return changed


def _dist_to_edge(pmap: PlanarMap, e: int, p) -> float:
    (ax, ay), (bx, by) = (pmap.vxy[v] for v in pmap.edge_v_list[e])
    dx, dy = bx - ax, by - ay
    t = ((p[0] - ax) * dx + (p[1] - ay) * dy) / (dx * dx + dy * dy)
    t = min(1.0, max(0.0, t))
    return math.hypot(p[0] - ax - t * dx, p[1] - ay - t * dy)
