"""Bridge the Rust finish to the existing EasyEDA audit and export."""
from dataclasses import replace
from time import perf_counter

import numpy as np
from shapely import affinity

from weaveengine.board import drawn_width
from weaveengine.execution import _candidate, copper_connectivity, fixed_fanout_ids, verified_connectivity
from weaveengine.io.dsn import UNIT_MM
from weaveengine.realize.local_check import LocalCheck


PHASES = ("respiro", "curvas", "barramentos", "pads", "vias", "alimentacao", "restricoes", "coletivo", "eixos")
METRICS = ("vias", "curvas_media", "curvas_maximo", "comprimento_0_45_90_pct",
           "angulos_agudos", "desvio_folga_mm", "entradas_fora_eixo", "entradas", "comprimento_mm",
           "curvas_p95", "desvio_folga_ponderado_mm", "comprimento_paralelo_pares_mm", "curvas_mediana")


def available():
    try:
        from weaveengine import _core
    except ImportError:
        return False
    humanize = getattr(_core, "humanize", None)
    return "organize" in (getattr(humanize, "__text_signature__", "") or "") and hasattr(_core, "congested_regions")


def capture_gates(layers):
    gates = []
    for layer in layers:
        pmap = layer.pmap
        # Slots parked by removable vias have no adjacent triangle.
        active = pmap.edge_t[:pmap.num_edges, 0] >= 0
        edges = pmap.edge_v[:pmap.num_edges][active]
        gates.append(np.stack((pmap.vx[edges], pmap.vy[edges]), axis=-1))
    return tuple(gates)


def _inputs(result, settings):
    board = result.board
    pads = {p.pad_id: p for p in board.pads if not p.is_via}
    locked = fixed_fanout_ids(result, "stub") | set(result.stats.get("fanout_wires", ()))
    info = {identifier: (pad.centre, list(pad.shape.minimum_rotated_rectangle.exterior.coords))
            for identifier, pad in pads.items()}
    currents = {name.strip().casefold() for name in settings.relaxamento_correntes}
    traces = []
    for wire, path in result.polylines.items():
        net = result.wire_net[wire]
        ends = result.wire_pads.get(wire)
        pads_at_end = tuple(info.get(p) for p in ends) if ends else (None, None)
        traces.append((wire, result.wire_layer[wire], net, drawn_width(board, net, wire, result.stats),
                       wire in locked, net in board.plane_nets or board.net_names.get(net, "").casefold() in currents,
                       path, pads_at_end, ends))
    fixed = fixed_fanout_ids(result, "via")
    vias = [(p.pad_id, p.net_id, p.centre, p.radius or board.rules.via_diameter / 2,
             p.fanout or p.pad_id in fixed) for p in result.vias]
    return traces, vias


def _moved_via(pad, at):
    dx, dy = at[0] - pad.centre[0], at[1] - pad.centre[1]
    shape = affinity.translate(pad.shape, dx, dy)
    return replace(pad, shape=shape, anchor=at if pad.anchor is not None else None)


def _fixed_copper(result, want):
    board = result.board
    layers = range(len(board.layers))
    movable = {via.pad_id for via in result.vias}
    copper = []
    for item in (*board.pads, *board.obstacles):
        if getattr(item, "pad_id", None) in movable or item.shape.is_empty:
            continue
        x0, y0, x1, y1 = item.shape.bounds
        extra = max(0., item.clearance - want[0])
        copper.append((tuple(i for i in layers if item.on(i)), (x0-extra, y0-extra, x1+extra, y1+extra)))
    # The local estimate uses conservative bounding boxes. The actual board
    # outline, copper shapes and fabrication rules are checked before commit.
    extra_edge = max(0., want[1] - want[0])
    for ring in (board.outline.exterior, *board.outline.interiors):
        points = list(ring.coords)
        for (ax, ay), (bx, by) in zip(points, points[1:]):
            copper.append((tuple(layers), (min(ax, bx)-extra_edge, min(ay, by)-extra_edge,
                                           max(ax, bx)+extra_edge, max(ay, by)+extra_edge)))
    return copper


def _audit_stages38(settings, vias, model25):
    """Stages that may still need a whole-board audit after the base sweep."""
    if not model25 or not settings.humanizacao_curvas:
        return ()
    buses = settings.humanizacao_barramentos
    rows = settings.humanizacao_vias and any(not v[4] for v in vias)
    return tuple(stage for stage, active in (
        (1, buses and settings.repulsao_peso > 0 and settings.repulsao_alcance_mm > 0),
        (2, settings.humanizacao_restricoes),
        (3, buses or rows),
        (4, buses), (5, buses), (6, rows),
        (7, True),  # axes and regional shortening
    ) if active)


def humanize_result(result, design, settings, want, control, audit, on_accept, emit, *,
                    reconstruct=False, collective_only=False, model25=27, gestao38=False):
    from weaveengine import _core

    gates = result.stats.pop("_finish_gates", ())
    if not control.can_optimize() or not gates:
        control.finish_optimization("humanization_no_geometry" if not gates else "optimization_disabled")
        return result

    gestao38 = bool(gestao38 and settings.execution_mode == "phased" and reconstruct
                    and not collective_only and control.reason != "geometry_only")
    start = perf_counter()
    deadline = control.deadline
    source = result
    groups, copper = verified_connectivity(source), copper_connectivity(source)
    local = LocalCheck(source, want, design)
    submitted = {}
    checks = []
    provisional = set()
    recent_audits = []
    batch_count = 0
    audit_seconds = 0.
    reserved = False
    scope = {}
    by_layer = {}

    seconds = max(0., deadline - control.clock())
    if not reconstruct or settings.estilo_cantos != "45" or collective_only:
        model25 = 0
    stage = 0
    schedule = []
    handoff = False
    sweep_started = control.clock() if gestao38 else None
    upcoming = ()

    def ready():
        nonlocal reserved, handoff
        if not control.can_optimize() or reserved or handoff:
            return False
        if not recent_audits and (gestao38 or not model25):
            return True
        remaining = deadline - control.clock()
        audit_cost = max(recent_audits, default=0.)
        if recent_audits and remaining <= max(audit_cost, 0.1 * seconds if reconstruct and not gestao38 else 0.):
            reserved = True
            return False
        if gestao38:
            # Enter the master dispatcher even when projection must yield.
            # It owns the transitions to folds, rows and regional axes.
            if stage == 4 and scope.get("phase") != "eixos":
                return True
            # Leave one observed validation opportunity per enabled later
            # block. This restriction vanishes as soon as its stage starts.
            if upcoming and audit_cost and remaining <= audit_cost * (1 + len(upcoming)):
                handoff = True
                schedule[-1]["handoff"] = "pending_audits"
                return False
            return True
        return not model25 or _core.budget25(stage, seconds, remaining, audit_cost)

    best_result = source
    history = []
    groups_tested = []
    rebuilt = []
    roads = []
    collective = []
    master_passes = []
    summary27 = {}
    road_stats = {}

    def progress(kind, *record):
        nonlocal best_result, result, local, stage, handoff, sweep_started, upcoming
        if kind == "schedule25":
            stage, label = record
            now = control.clock()
            if gestao38:
                handoff = False
                upcoming = tuple(i for i in audit_stages if i > stage)
                if stage == 0:
                    sweep_started = now
                # A handoff can interrupt a batch between preview and commit.
                # No provisional trace may enter the next stage's index.
                for wire in provisional:
                    local.update_trace(wire, result.polylines[wire])
                provisional.clear()
            schedule.append(dict(stage=stage, label=label, elapsed=seconds - deadline + now))
            emit(dict(type=kind,**schedule[-1]))
            return
        if kind == "report27":
            summary27.update(zip(("mode","peak","veto","evaluated","frontier","field_before","field_after"),record))
            emit(dict(type=kind,**summary27))
            return
        if kind == "master":
            row = dict(zip(("sweep","scale","groups","accepted","parallel","aligned","energy"),record))
            master_passes.append(row)
            emit(dict(type="master", **row))
            return
        if kind == "collective":
            phase, tried, accepted, old, new = record
            collective.append(dict(phase=PHASES[phase], groups=tried, accepted=accepted,
                                   aligned_before=old, aligned_after=new))
            emit(dict(type="collective", **collective[-1]))
            return
        if kind == "road_before":
            layer, metrics = record
            road_stats.setdefault("before", {})[result.board.layers[layer]] = dict(zip(METRICS, metrics))
            return
        if kind == "road":
            layer, wires, shift, gain = record
            roads.append(dict(layer=result.board.layers[layer], wires=wires, offset_mm=shift, gain=gain))
            return
        if kind == "road_stats":
            road_stats.update(zip(("segments", "attempts", "groups", "gain"), record))
            emit(dict(type="road_summary", **road_stats, moves=roads))
            return
        if kind == "crossings":
            rebuilt.extend(record[0])
            return
        if kind == "rank":
            sweep, old, score, improved = record
            history.append(dict(sweep=sweep, previous=old, score=score, retained=improved))
            if improved:
                best_result = result
                if gestao38 and upcoming:
                    now = control.clock()
                    elapsed = now - sweep_started
                    sweep_started = now
                    history[-1]["seconds"] = elapsed
                    if not handoff and deadline - now <= elapsed + len(upcoming) * max(recent_audits, default=0.):
                        handoff = True
                        schedule[-1]["handoff"] = "next_sweep"
            else:
                restore = not gestao38 or result is not best_result or bool(provisional)
                result = best_result
                # Post-sweep edits must see the same copper as the accepted checkpoint.
                if restore:
                    local = LocalCheck(result, want, design)
                provisional.clear()
            return
        if kind == "organizer":
            phase, attempts, lines, holes, better = record
            groups_tested.append(dict(phase=PHASES[phase], attempts=attempts, traces=lines, vias=holes, improved=better))
            return
        if kind == "region":
            sweep, phase, region = record
            scope.update(sweep=sweep, phase=PHASES[phase], region=region)
        elif kind == "layer":
            layer, before, after, axes_before, axes_after = record
            by_layer[result.board.layers[layer]] = dict(before=dict(zip(METRICS, before)),
                                                       after=dict(zip(METRICS, after)))
            for key, item, axes in (("before", source, axes_before), ("after", result, axes_after)):
                metrics = by_layer[result.board.layers[layer]][key]
                metrics["vias"] = sum(p.on(layer) for p in item.vias)
                metrics["comprimento_por_direcao_mm"] = dict(zip(("0", "45", "90", "135", "outras"), axes))

    enabled = (settings.humanizacao_respiro, settings.humanizacao_curvas, settings.humanizacao_barramentos,
               settings.humanizacao_pads, settings.humanizacao_vias, settings.humanizacao_alimentacao)
    traces, vias = _inputs(result, settings)
    audit_stages = _audit_stages38(settings, vias, model25) if gestao38 else ()
    emit(dict(type="humanization_before", polylines=source.polylines, layers=source.wire_layer,
              widths={item[0]: item[3] for item in traces}, vias=[p.centre for p in source.vias]))

    def preview(wire, points, width, move, retain, via=False):
        if via:
            pad = next(p for p in result.vias if p.pad_id == wire)
            return local.allows_via(_moved_via(pad, points))
        if not local.allows_trace(wire, points, moved_end=move, width=width):
            return False
        if retain:
            local.update_trace(wire, points, width)
            provisional.add(wire)
        return True

    # Bridge Rust's temporary groups into the existing spatial index. Rust
    # requests a reset before any whole-board audit, including on exceptions.
    pending = []
    def master(lines=None, holes=None):
        if lines is None:
            for item in reversed(pending):
                local.put(item)
            pending.clear()
            return
        original = []
        ok = False
        try:
            moved = dict(holes)
            pads = [_moved_via(p,moved[p.pad_id]) for p in result.vias if p.pad_id in moved] if holes else []
            fresh = [local.trace(w,p,width) for w,p,width in lines]
            if any(t is None or not t.line.is_simple for t in fresh):
                return False
            for pad in pads:
                for layer in range(len(local.board.layers)+len(local.board.unrouted)):
                    old = local.entries.get(("via",pad.pad_id,layer))
                    if old is not None:
                        x,y = local.xy(pad.centre)
                        a = old.shape.centroid
                        fresh.append(replace(old,shape=affinity.translate(old.shape,x-a.x,y-a.y)))
            for item in fresh:
                original.append(local.entries[item.key])
                local.put(item)
            ok = all(local.allows_copper(t) for t in fresh) and all(local.allows_via(p) for p in pads)
            return ok
        finally:
            if ok:
                pending.extend(original)
            else:
                for item in reversed(original):
                    local.put(item)

    def commit(phase, edits, via_edits, widths):
        nonlocal result, local, batch_count, audit_seconds
        candidate = _candidate(result)
        candidate.polylines.update(edits)
        candidate.stats["humanization_widths"] = dict(result.stats.get("humanization_widths", {}))
        candidate.stats["humanization_widths"].update(widths)
        locations = dict(via_edits)
        candidate.vias = [p if p.pad_id not in locations else _moved_via(p, locations[p.pad_id])
                          for p in result.vias if locations.get(p.pad_id, p.centre) is not None]
        by_id = {p.pad_id: p for p in candidate.vias}
        candidate.board.pads = [by_id.get(p.pad_id, p) for p in result.board.pads if p.pad_id not in locations or p.pad_id in by_id]
        candidate.stats["physical_stage"] = "humanization"
        submitted[phase] = submitted.get(phase, 0) + len(edits) + len(via_edits) + len(widths)
        if PHASES[phase] == "eixos" or (model25 in (4,5,26,27,71,72,73) and via_edits and all(at is not None for _, at in via_edits)):
            try:
                via_ok = master([(wire,p,dict(widths).get(wire)) for wire,p in edits],via_edits)
            finally:
                master()
        else:
            via_ok = all(local.allows_via(by_id[identifier]) for identifier, at in via_edits if at is not None)
        started = control.clock()
        elapsed_drc = 0.
        accepted = False
        reason = "via_local"
        if via_ok:
            reason = "tempo"
            if ready():
                reason = "cobre" if copper_connectivity(candidate) != copper else (
                    "planos" if verified_connectivity(candidate) != groups else "auditoria")
        if gestao38 and reason == "auditoria" and not control.can_optimize():
            reason = "tempo"
        if reason == "auditoria":
            drc_started = control.clock()
            passed = audit(candidate)
            accepted = passed and control.can_optimize()
            if gestao38 and passed and not accepted:
                reason = "tempo"
            elapsed_drc = control.clock() - drc_started
            recent_audits.append(control.clock() - started)
            del recent_audits[:-3]
        reason = "aceito" if accepted else reason
        checks.append(dict(phase=PHASES[phase], vias=len(via_edits), traces=len(edits), reason=reason))
        batch_count += 1
        audit_seconds += elapsed_drc
        via_centres = [(p.pad_id, p.centre) for p in result.vias if p.pad_id in locations]
        emit(dict(type="humanization_batch", **scope, edits=len(edits), widths=len(widths), vias=len(via_edits),
                  via_centres=via_centres, accepted=bool(accepted), decision=reason, global_drc_seconds=elapsed_drc,
                  check_seconds=control.clock() - started))
        if accepted:
            result = candidate
            on_accept(result)
        if accepted and via_edits:
            local = LocalCheck(result, want, design)
        else:
            local.result = result
            for wire in provisional.union(w for w, _ in (*edits, *widths)):
                local.update_trace(wire, result.polylines[wire])
        provisional.clear()
        return accepted

    quantum = UNIT_MM[design.unit.lower()] / design.resolution
    before, after, phases, corridors = _core.humanize(
        traces, vias, _fixed_copper(result, want), gates, enabled, settings.estilo_cantos == "arco", want[0],
        settings.respiro_folga_alvo_mm, quantum, ready, preview, commit, progress,
        settings.estilo_cantos == "45" and settings.humanizacao_curvas, reconstruct, seconds,
        (settings.repulsao_alcance_mm, settings.fanout_reach, settings.repulsao_peso, settings.repulsao_paralelismo)
        if reconstruct else None, constrained=reconstruct and settings.humanizacao_restricoes,
        collective=reconstruct, collective_only=collective_only, master=master, model25=model25,
        faixas37=bool(model25 == 27 and getattr(settings, "faixas37", False)
                      and settings.humanizacao_barramentos and settings.humanizacao_curvas),
        **({"gestao38": True} if gestao38 else {}))
    control.finish_optimization("optimization_audit_reserve" if reserved else "no_improvement")
    reason = control.history[-1]["reason"]
    result.stats["humanization"] = dict(before=dict(zip(METRICS, before)), after=dict(zip(METRICS, after)),
        phases={PHASES[index]: dict(attempted=attempted, submitted=submitted.get(index, 0),
                                  accepted=accepted, seconds=seconds)
                for index, attempted, accepted, seconds in phases},
        via_corridors=[dict(via=identifier, layers=[result.board.layers[i] for i in layers],
                            usable_probes_before=before_count, usable_probes_after=after_count,
                            usable_width_before_mm=before_width, usable_width_after_mm=after_width)
                       for identifier, layers, before_count, after_count, before_width, after_width in corridors],
        roads=roads, road_stats=road_stats, selection=("energy09" if reconstruct else "directions_parallel_spacing_rows_pads_turns_length") if history else "legacy",
        collective=collective, report27=summary27, model25=model25, schedule25=schedule, master_passes=master_passes, batch_checks=checks, organization=groups_tested, quality_history=history, gate_order_preserved=not rebuilt,
        rebuilt_corridors=len(rebuilt), seconds=perf_counter() - start, by_layer=by_layer,
        sweeps=scope.get("sweep", 0), batches=batch_count, global_drc_seconds=audit_seconds, stop_reason=reason)
    if gestao38:
        result.stats["humanization"]["gestao38"] = True
    # Separate display geometry from the immutable negotiation snapshot.
    result.stats["geometric_crossings"] = rebuilt
    result.stats.update(optimization_attempted=sum(row[1] for row in phases),
                        optimization_accepted=sum(row[2] for row in phases))
    return result
