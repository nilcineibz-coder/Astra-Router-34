"""Running the router for a front end: in its own process, with live events and cancel.

A ``Job`` routes one DSN in a separate process, so the front end stays
responsive and can stop the run. Events arrive through ``Job.poll()`` as dicts:

    {"type": "status", "compiled": bool, "message": str, "warning": str}   compiled-kernel check
    {"type": "note", "text": str}                                           rules in use, planes skipped, ...
    {"type": "board", "design": Design}                                     the board as it will be routed
    {"type": "progress", "pass", "variant", "phase", "done", "total"}       and, for the estimate of the time left
                                                                            (weaveengine.progress): "round", "quiet",
                                                                            "most" with rip-up; "complete" with finished
    {"type": "snapshot", "pass", "variant", "final", "wires", "open", "vias",
     "routed", "total", "overflow", "rounds", "length", "per_layer"}        the routing as it stands
    {"type": "pass", "pass", "open", "connections", "vias"}                 a pass has finished
    {"type": "done", "result": Result summary, "measured": Measured | None, "seconds": float}
    {"type": "error", "text": str}

``variant`` numbers the raced variants of a pass from 0 (the plain one); -1
marks the outcome of a pass. ``wires`` is a list of (layer index, net id,
points); it is rough (gate midpoints) until ``final`` is true.
"""
import multiprocessing
import os
import signal
import sys
import time
import traceback

from weaveengine.settings import Settings


def _read_design(read_dsn, path, settings):
    from weaveengine.io.easyeda_project import NATIVE_SUFFIXES
    if getattr(path, "uid", None) or str(path).lower().endswith(NATIVE_SUFFIXES):
        return read_dsn(path, easyeda_planos=settings.easyeda_planos)
    return read_dsn(path)


def _global_dfm_retry(source, settings, resume):
    from weaveengine.io.easyeda_project import NATIVE_SUFFIXES
    native = bool(getattr(source, "uid", None)) or str(source).lower().endswith(NATIVE_SUFFIXES)
    return settings.fabrication_profile == "jlcpcb" and not settings.require_good_dfm and resume is None and not native


def organization_state(result):
    """Carry the displayed copper separately from the resumable search state."""
    if not result.kept or not result.board.native_easyeda or result.violations:
        raise ValueError("A valid EasyEDA checkpoint is required.")
    visible = result.summary()
    visible.kept = None
    return dict(result.kept, _organize=visible)


def route_design(dsn_path, settings, *, events=None, resume=None, deadline=None, control=None, cancel_event=None):
    """Apply the selected fabrication policy and execute the configured phases."""
    settings.validate()
    from weaveengine.resume import verify_resume
    verify_resume(dsn_path, settings, resume)
    from weaveengine import parallel
    from contextlib import ExitStack
    from pathlib import Path
    from weaveengine import cold

    phased = settings.execution_mode == "phased"
    if resume and "_organize" in resume and not (phased and settings.acabamento and settings.humanizacao
            and settings.optimization_time_limit > 0 and not settings.native_plane_validation):
        raise ValueError("Layout optimization requires phased finishing, a positive time limit and internal validation.")
    native_easyeda = bool(getattr(dsn_path, "uid", None)) or Path(dsn_path).suffix.lower() in (".eprj2", ".epro2", ".eprj")
    event = events or (lambda message: None)
    with ExitStack() as stack:
        folder = stack.enter_context(cold.run_folder()) if native_easyeda and settings.dados_frios_ssd else None
        stack.enter_context(cold.scope(folder))
        if not phased:
            limit = None if deadline is None else time.monotonic() + max(0, deadline - time.time())
            stack.enter_context(parallel.resource_scope(
                deadline=limit, cancel=cancel_event.is_set if cancel_event is not None else None))
        if settings.gpu_compute:
            event({"type": "note", "text": "GPU requested. CUDA handles supported geometry batches. The CPU handles other calculations, final validation and fallback."})
        if phased:
            output = _route_phased(dsn_path, settings, events=events, resume=resume, control=control, cancel_event=cancel_event)
        else:
            output = _route_legacy(dsn_path, settings, events=events, resume=resume, deadline=deadline)
        result = output[0]
        from weaveengine.saved_checkpoint import publisher
        persist = publisher()
        # Intensive edits live in a separate revision. The automatic journal
        # must keep describing the last topology that actually produced it.
        saved_for_gui = (persist and not result.stats.get("manual30")
                         and persist(output[1], result, output[2], final=True))
        if folder:
            if not saved_for_gui:
                cold.detach(result.kept)
            if reference := result.stats.pop("_fanout_details", None):
                details = reference.load()
                for row in result.stats.get("priority_fanout", ()):
                    if row["pad"] in details:
                        row["rejections"] = details[row["pad"]]
            if result.kept and (baseline := result.kept.get("validated_result")) is not None:
                baseline.stats.pop("_fanout_details", None)
        if result.stats.get("memory_safety") and result.stats.get("final_accepted"):
            try:
                result.stats["memory_checkpoint_export"] = _export_memory_checkpoint(dsn_path, *output, settings=settings)
            except (OSError, ValueError) as error:
                result.stats["memory_checkpoint_export_error"] = str(error)
                event(dict(type="note", text=f"Could not export the memory checkpoint. {error}"))
            else:
                event(dict(type="note", text=f"Memory checkpoint exported to {result.stats['memory_checkpoint_export']}."))
        if saved_for_gui:
            # The GUI reacquires this generation on receipt. Its pipe carries
            # verified geometry only, even when the journal has millions of edits.
            result.kept = None
            result._resume_saved = True
        return output


def _router_options(design, settings):
    options = settings.options()
    options.gestao38 = settings.execution_mode == "phased"
    options.gestao39 = options.gestao38 and bool(design.board.native_easyeda)
    options.gestao40 = options.gestao39
    if not design.board.native_easyeda or len(design.board.layers) < 2:
        options.balanceamento_camadas = False
    if design.board.native_easyeda:
        if settings.recuperacao_local and settings.execution_mode == "phased":
            from weaveengine import _core
            if not all(hasattr(_core, name) for name in (
                    "regional_exit_gates", "congested_regions", "regional_via_positions",
                    "regional_crossings", "regional_landing_points", "regional_cut_interval", "regional_retry_vias",
                    "RecoveryManager", "FillSchedule", "reconnect_plan", "adaptive_windows")) or not hasattr(_core.FillSchedule, "bridge_due"):
                raise ValueError("Local recovery requires the updated Rust extension.")
            options.regional_recovery = True
            options.managed_recovery = True
            options.post_commit_review = settings.fanout_prioritario
            options.regional_seconds = 0  # all search operations share the same RunControl
            options.regional_same_rounds = settings.negociacao_mesmo_bloqueio
            options.regional_changed_rounds = settings.negociacao_bloqueios_diferentes
        if (settings.acabamento and settings.humanizacao and settings.execution_mode == "phased"
                and (settings.optimization_time_limit > 0 or
                     os.environ.get("ASTRA34_STAGE") in ("precision", "feedback"))):
            from weaveengine.realize.humanize import available
            options.humanization_geometry = available()
            options.geometry_guidance = options.humanization_geometry and settings.estilo_cantos == "45" and settings.humanizacao_curvas
        if settings.relaxamento_congestionado and not settings.require_good_dfm:
            from weaveengine.plan.local_rules import LocalRules
            options.local_rules = LocalRules.for_board(settings, design.board)
        if settings.estilo_cantos != "arco":
            options.smooth = False
    return options


def _route_legacy(dsn_path, settings, *, events=None, resume=None, deadline=None):
    """Try Bom first; a fresh, bounded retry may use the published minimums.

    Retain the stricter candidate unless the relaxed candidate is verified,
    acceptable, and connects more of the same original board. Never carry
    mutated geometry, margins or resume state between fabrication policies.
    """
    from weaveengine.io.dsn import read_dsn
    from weaveengine.router import route_board
    from weaveengine.fabrication import assess_result, permits_result

    emit = events or (lambda event: None)
    selected = None
    attempts = []
    allow_retry = _global_dfm_retry(dsn_path, settings, resume)
    for relaxed in ([bool(resume.get("relaxed", False))] if resume is not None else ([False, True] if allow_retry else [False])):
        if relaxed and selected is not None and (selected[0].complete or (deadline is not None and time.time() >= deadline)):
            break
        design = _read_design(read_dsn, dsn_path, settings)
        want_clearance, want_edge, notes = settings.apply_rules(design, dsn_path, relaxed=relaxed)
        want = (want_clearance, want_edge)
        if relaxed:
            emit({"type": "note", "text": "Good left open connections. Trying Fair limits with the same electrical rules."})
        for text in notes:
            emit({"type": "note", "text": text})
        emit({"type": "board", "design": design})
        def legacy_checkpoint(key, candidate):
            if candidate.violations:
                return
            if candidate.board.native_easyeda:
                from weaveengine.physical import repair
                candidate.stats["teardrops_in_ses"] = False
                measured, dfm = repair(candidate, lambda item: assess_result(design, item, settings, want),
                                       lambda: deadline is None or time.time() < deadline)
            else:
                measured, dfm = assess_result(design, candidate, settings, want)
            if permits_result(candidate, measured, dfm):
                from weaveengine.bounded import _counts
                valid, total = _counts(candidate)
                from weaveengine.saved_checkpoint import publisher
                if persist := publisher():
                    candidate.stats["bounded_checkpoint"] = True
                    persist(design, candidate, want)
                snapshot = candidate.summary()
                snapshot.kept = None
                emit(dict(type="checkpoint", result=snapshot, valid=valid, total=total, want=want))

        result = route_board(design.board, options=_router_options(design, settings), seed=settings.seed,
                             drc_rounds=settings.drc_rounds, workers=settings.effective_workers(),
                             events=events, resume=resume, deadline=deadline,
                             checkpoint=legacy_checkpoint if events is not None else None,
                             cost_overrides=settings.cost_overrides(
                                 design.board.layers, warn=lambda text: emit({"type": "note", "text": text})))
        if result.board.native_easyeda:
            from weaveengine.physical import repair
            from weaveengine.bounded import _counts
            result.stats["teardrops_in_ses"] = False
            measured, dfm = repair(result, lambda item: assess_result(design, item, settings, want),
                                   lambda: deadline is None or time.time() < deadline)
            _counts(result)
        else:
            measured, dfm = assess_result(design, result, settings, want)
        attempts.append({"relaxed": relaxed, "routed": result.stats.get("routed", 0),
                         "connections": result.stats.get("connections", 0), "drc_ok": measured.ok,
                         "grade": dfm["grade"] if dfm else None})
        acceptable = permits_result(result, measured, dfm)
        if selected is None or (acceptable and (not selected[3] or result.stats.get("routed", 0) > selected[0].stats.get("routed", 0))):
            selected = (result, design, want, acceptable)
            if relaxed:
                result.kept = None  # a future run starts with Bom again, never with mismatched maps
        result.stats["dfm"] = dfm
    result, design, want, accepted = selected
    result.stats['final_accepted'] = accepted
    result.stats["dfm_attempts"] = attempts
    if len(attempts) > 1:
        emit({"type": "note", "text": "Kept the result rated " + ("Fair." if design.fabrication.get("relaxed") else "Good. Relaxation produced no acceptable gain.")})
    if accepted and result.board.native_easyeda:
        from weaveengine.realize.safe_teardrops import decorate
        result, _ = _finish_easyeda(result, design, settings, want, assess_result, permits_result,
                                  lambda: deadline is None or time.time() < deadline)
        result = decorate(result, settings, want, lambda item: assess_result(design, item, settings, want))
    emit({"type": "board", "design": design})
    return result, design, want


def _route_phased(dsn_path, settings, *, events=None, resume=None, control=None, cancel_event=None):
    checks, retained = [], None
    try:
        output = _run_phased(dsn_path, settings, events=events, resume=resume, control=control,
                             cancel_event=cancel_event, native_checks=checks)
        retained = output[0].native_proof
        return output
    finally:
        for check in checks:
            check.close(retained)


def effective_config(settings):
    from weaveengine.router import VARIANTS
    from weaveengine._core import repulsion_radius
    radius = repulsion_radius(settings.fanout_reach, settings.repulsao_alcance_mm)
    return dict(type="effective_config", routing_mode=settings.routing_mode,
              astra34_stage=os.environ.get("ASTRA34_STAGE", "full"),
              fanout_reach=settings.fanout_reach, repulsao_isencao_mm=radius,
              gestao38=settings.execution_mode == "phased",
              gestao39=settings.execution_mode == "phased" and settings.core_backend in ("rust", "python"),
              gestao40=settings.execution_mode == "phased" and settings.core_backend in ("rust", "python"),
              negotiation_round_limit=None if settings.execution_mode == "phased" else settings.max_ripup_rounds,
              negotiation_minutes=0 if settings.execution_mode == "phased" else settings.negociacao_adicional_min,
              search_minutes=settings.search_time_limit, optimization_minutes=settings.optimization_time_limit,
              modo_completude=settings.modo_completude, estagnacao_minutos=settings.estagnacao_minutos,
              completude_minutos=settings.completude_minutos,
              workers=settings.workers, backend=settings.core_backend, seed=settings.seed,
              variants=[dict(index=i, pres_growth=p[1]) for i, p in enumerate(VARIANTS[:settings.workers])],
              options={k:v for k,v in vars(settings).items() if type(v) is bool or k.startswith("repulsao_")
                       or k in ("historico_pct","decaimento_pct","amortecimento_rodadas","controle_vias_pct","via_cost_factor","layer_cost")})


def _ensure_finish_gates(result, design, settings, control, emit):
    """Reuse the winning topology only. Old checkpoints may contain just the journal."""
    state = result.kept
    if result.stats.get("_finish_gates") or not state or not control.can_optimize():
        return
    gates = state.get("geometry_gates")
    source = "checkpoint"
    if not gates and state.get("snapshot") and state.get("maps") and state.get("logs"):
        from weaveengine.router import route_board
        source = "journal"
        emit(dict(type="note", text="Rebuilding routing gates for layout refinement."))
        gates = route_board(design.board, options=_router_options(design, settings),
                            seed=settings.seed, workers=1, resume=state,
                            cost_overrides=settings.cost_overrides(design.board.layers),
                            _finish_only=True)
    if gates:
        result.stats["_finish_gates"] = gates
        emit(dict(type="finish_geometry", source=source, layers=len(gates),
                  gates=sum(len(layer) for layer in gates)))


def _run_phased(dsn_path, settings, *, events=None, resume=None, control=None, cancel_event=None, native_checks):
    """One search budget across all policies, then geometry-only optimization.

    The parent validates exported copper before admitting search checkpoints.
    The optimization phase freezes terminal partitions and existing via IDs.
    Final validation records its own duration and cannot reopen the search.
    """
    from weaveengine.io.dsn import read_dsn
    from weaveengine.router import route_board
    from weaveengine.fabrication import assess_result, permits_result
    from weaveengine.execution import (RunControl, RunLimits, verified_connectivity,
                                       connection_counts, optimize_geometry)
    from weaveengine.native_session import NativeCheckpoints, saved_native_valid

    emit = events or (lambda event: None)
    control = control or RunControl(RunLimits(60 * settings.search_time_limit,
                                               settings.connection_target,
                                               60 * settings.optimization_time_limit),
                                    cancelled=cancel_event.is_set if cancel_event is not None else None)

    def phase(result=None):
        reason = "cancelled" if any(h.get("reason") == "cancelled" for h in control.history) else control.reason
        event = {"type": "execution", "stage": control.stage, "reason": reason}
        if result is not None:
            event.update(valid=result.stats.get("routed", 0), total=result.stats.get("connections", 0))
        if control.deadline is not None:
            event["remaining_seconds"] = max(0, control.deadline - control.clock())
        emit(event)

    organize = resume is not None and "_organize" in resume
    from weaveengine.completion_source41 import is_dsn, supports_completion
    from weaveengine.saved_checkpoint import publisher
    persist = publisher()
    reply = getattr(events, "reply41", None)
    monitor_completion = bool(not organize and persist and supports_completion(dsn_path, settings)
                              and (settings.modo_completude == "auto" or reply is not None))
    config = dict(effective_config(settings), geometry_only=organize,
                  monitor_completude=monitor_completion)
    if is_dsn(dsn_path):
        # These flags describe management *during* negotiation. The intensive
        # pass after a stall uses the audited copper, independently of them.
        config.update(gestao39=False, gestao40=False, formato="DSN",
                      validacao_completude="SES" if monitor_completion else None)
    emit(config)
    phase()

    def routing_event(event):
        if event.get("type") == "checkpoint":
            if native is not None:
                native.commit(event["result"])
            event = dict(event, want=want)
            phase(event["result"])
            if persist:
                event["result"].kept = None  # this summary travels through the GUI event pipe
        emit(event)

    if persist:
        routing_event.persist = lambda candidate: persist(design, candidate, want)

    selected = None
    attempts = []
    native_failures = []
    saturation = completion = None
    # Only a desktop job owns a local, restorable checkpoint. Batch callers
    # must never wait for someone to answer a dialog.
    if monitor_completion:
        from weaveengine.saturation41 import Saturation41
        saturation = Saturation41(control, emit, settings.modo_completude, settings.completude_minutos,
                                  reply, stall_minutes=settings.estagnacao_minutos)
        control.saturation41 = saturation
    allow_retry = _global_dfm_retry(dsn_path, settings, resume)
    for relaxed in ([bool(resume.get("relaxed", False))] if resume is not None else ([False, True] if allow_retry else [False])):
        if relaxed and selected is not None and (not control.can_search() or selected[0].complete
                                                  or (saturation and saturation.requested)):
            break
        design = _read_design(read_dsn, dsn_path, settings)
        want_clearance, want_edge, notes = settings.apply_rules(design, dsn_path, relaxed=relaxed)
        want = (want_clearance, want_edge)
        try:
            native = NativeCheckpoints.create(design, settings, want, control, emit)
        except (OSError, ValueError) as error:
            if selected is None or not selected[3]:
                raise
            native_failures.append(str(error))
            control.stop_search("native_validation_failed")
            control.finish_optimization("native_validation_failed")
            emit({"type": "note", "text": "Could not start another native check. "
                  "The previous checkpoint was preserved. " + str(error)})
            break
        if native is not None:
            native_checks.append(native)
            native.has_fallback = selected is not None and selected[3]
            notes = [note for note in notes if "Plane nets excluded from trace routing" not in note]
        if relaxed:
            emit({"type": "note", "text": "Good left open connections. Trying Fair within the same search budget and electrical rules."})
        for note in notes:
            emit({"type": "note", "text": note})
        emit({"type": "board", "design": design})

        def validate(candidate):
            stage, deadline = control.stage, control.deadline
            if candidate.board.native_easyeda:
                candidate.teardrops = {}
                candidate.stats["teardrops_in_ses"] = False
            else:
                candidate.stats["teardrops_in_ses"] = settings.teardrops_in_ses
            candidate.stats["native_validation_required"] = native is not None
            if (candidate.board.native_easyeda and stage == "search"
                    and not candidate.stats.get("_regional_trial") and not candidate.stats.get("_fill_trial")):
                from weaveengine.physical import repair
                measured, dfm = repair(candidate, lambda item: assess_result(design, item, settings, want),
                                       control.can_search)
                if rounds := candidate.stats.get("physical_repairs"):
                    emit(dict(type="physical_repair", rounds=rounds, electrical_ok=measured.ok))
            else:
                measured, dfm = assess_result(design, candidate, settings, want)
            candidate.stats["dfm"] = dfm
            physical = permits_result(candidate, measured, dfm)
            if not physical:
                candidate.stats["_refusal"] = "physical_drc" if not measured.ok else "fabrication_policy"
                return False
            if native is not None and not native.validate(candidate, stage, deadline):
                candidate.stats["_refusal"] = "native_validation"
                return False
            return True

        options = _router_options(design, settings)
        costs = settings.cost_overrides(design.board.layers, warn=lambda text: emit({"type":"note","text":text}))
        if (design.board.native_easyeda and settings.narrow_to_reach and settings.recuperacao_local
                and settings.fabrication_profile == "jlcpcb" and native is None and not organize):
            from weaveengine.plan.access import recover
            def access_audit(item):
                measured, dfm = assess_result(design, item, settings, want)
                item.stats["dfm"] = dfm
                return permits_result(item, measured, dfm)
            validate.access = lambda base, groups: recover(base, groups, design, settings, control, access_audit, emit)
        if organize:
            from weaveengine.execution import _candidate
            from weaveengine.realize.humanize import available
            if native is not None or not design.board.native_easyeda or not available():
                raise ValueError("Layout optimization unavailable for this board or extension.")
            state = dict(resume)
            original = state.pop("_organize")
            result = _candidate(original)
            result.stats.update(teardrops_in_ses=False, physical_stage="final_bare")
            result.stats.pop("memory_safety", None)
            if (result.violations or not permits_result(result, *assess_result(design,result,settings,want))
                    or verified_connectivity(result) != verified_connectivity(state["validated_result"])):
                raise ValueError("The starting copper failed validation. Checkpoint preserved.")
            gates = state.get("geometry_gates")
            if not gates:
                emit(dict(type="note", text="Rebuilding gates from the checkpoint journal."))
                gates = route_board(design.board, options=options, seed=settings.seed, workers=1,
                                    resume=state, cost_overrides=costs, _finish_only=True)
                state["geometry_gates"] = gates
            result.stats.update(_finish_gates=gates, bounded_checkpoint=True)
            result.kept = state
        else:
            result = route_board(design.board, options=options, seed=settings.seed,
                                 drc_rounds=settings.drc_rounds, workers=settings.effective_workers(),
                                 events=routing_event if events is not None or native is not None else None, resume=resume,
                                 cost_overrides=costs, search_control=control, validate_checkpoint=validate)
        result.stats["teardrops_in_ses"] = settings.teardrops_in_ses and not result.board.native_easyeda
        result.stats["native_validation_required"] = native is not None
        valid, total = connection_counts(verified_connectivity(result))
        result.stats.update(routed=valid, connections=total, completion=valid / total if total else 1.0)
        acceptable = bool(result.stats.get("bounded_checkpoint")) or (native is None and validate(result))
        acceptable = acceptable and saved_native_valid(result, native is not None)
        attempts.append({"relaxed": relaxed, "routed": valid, "connections": total,
                         "drc_ok": acceptable, "grade": (result.stats.get("dfm") or {}).get("grade")})
        if selected is None or (acceptable and (not selected[3] or valid > selected[0].stats["routed"])):
            selected = (result, design, want, acceptable, native)
            if native is not None:
                native.commit(result)
        phase(result)

    result, design, want, acceptable, native = selected
    if (not organize and acceptable and native is None and result.board.native_easyeda and result.kept
            and not (saturation and saturation.requested)
            and settings.recuperacao_local and not result.stats.get("memory_safety") and control.can_search()):
        from weaveengine.plan.harmonic import sweep
        def audit_bridge(item):
            measured, dfm = assess_result(design, item, settings, want)
            item.stats["dfm"] = dfm
            return permits_result(item, measured, dfm)
        emit(dict(type="note", text="Recovering connections using the harmonic field and gradient."))
        result = sweep(result, _router_options(design, settings), settings.cost_overrides(design.board.layers),
                       control, audit_bridge, routing_event, getattr(routing_event,"persist",None), retry=True)
    if saturation:
        try:
            if (acceptable and native is None and control.can_search()
                    and saturation.exhausted(result) and control.can_search()):
                from weaveengine.completion_run41 import CompletionRun
                completion = CompletionRun(dsn_path, settings, control, emit)
                emit({"type": "board", "design": design})
                result = completion.run(result, design, want)
        finally:
            saturation.dismiss()
            control.saturation41 = None
    control.refresh()
    control.stop_search("geometry_only" if organize else "completion41" if completion else "exhausted")
    if (acceptable and result.board.native_easyeda and settings.acabamento and settings.humanizacao
            and native is None and not result.stats.get("memory_safety")):
        if completion and completion.gained:
            completion.prepare_finish(result, design)
        _ensure_finish_gates(result, design, settings, control, emit)
    resume_state = result.kept
    if resume_state is not None and result.stats.get("_finish_gates"):
        resume_state = dict(resume_state, geometry_gates=result.stats["_finish_gates"])
    if acceptable and getattr(settings, "faixas37", False):
        summary37 = {k: result.stats.get(k) for k in ("routed", "connections", "length", "algorithm_work")}
        summary37.update(vias=len(result.vias), violations=len(result.violations))
        result.stats["baseline37"] = summary37
        emit(dict(type="before_humanization37", **summary37))
    resume_baseline = resume_state["validated_result"].summary() if organize else result.summary()
    resume_baseline.kept = None
    emit({"type": "board", "design": design})
    phase(result)

    last_optimization_audit = None

    def validate_optimized(candidate):
        nonlocal last_optimization_audit
        stage, deadline = control.stage, control.deadline
        if completion and completion.gained and not candidate.board.native_easyeda:
            from weaveengine.manual_session30 import _check_dsn_draft
            try:
                _check_dsn_draft(design, resume_baseline, candidate, settings)
            except ValueError:
                return False
        measured, dfm = assess_result(design, candidate, settings, want)
        last_optimization_audit = measured
        candidate.stats["dfm"] = dfm
        physical = permits_result(candidate, measured, dfm)
        return physical and (native is None or native.validate(candidate, stage, deadline))

    def optimized(candidate):
        if native is not None:
            native.commit(candidate)
        from weaveengine.bounded import _counts
        _counts(candidate)
        phase(candidate)

    humanize = (result.board.native_easyeda and settings.acabamento and settings.humanizacao
                and native is None)
    if humanize:
        from weaveengine.realize.humanize import available
        humanize = available()
        if not humanize:
            emit(dict(type="note", text="The Rust refinement extension is unavailable. Using conventional finishing."))
    if acceptable and humanize and not result.stats.get("memory_safety"):
        from weaveengine.realize.humanize import humanize_result
        # The Rust finish accepts only identical terminal partitions. The
        # progress callback needs the unchanged counts, not a second repour.
        result = humanize_result(result, design, settings, want, control, validate_optimized, phase, emit, reconstruct=True, gestao38=not organize)
    elif acceptable:
        local = None
        if result.board.native_easyeda and settings.acabamento and native is None and control.can_optimize():
            from weaveengine.realize.local_check import LocalCheck
            local = LocalCheck(result, want, design)
        result = optimize_geometry(result, control, validate_optimized,
                                   proposals=lambda current: _optimization_candidates(current, settings, control),
                                   on_accept=optimized, local=local,
                                   assessment=lambda: last_optimization_audit)
    else:
        control.finish_optimization("no_valid_checkpoint")
    phase(result)
    finished_audit = None
    if acceptable and not humanize and result.board.native_easyeda and native is None and not result.stats.get('memory_safety'):
        result, finished_audit = _finish_easyeda(
            result, design, settings, want, assess_result, permits_result,
            lambda: control.cancelled is None or not control.cancelled())
    from weaveengine.bounded import _counts
    _counts(result)  # final lengths and via-to-terminal spans after geometric edits
    if result.board.native_easyeda:
        result.stats["physical_stage"] = "final_bare"
    measured, dfm = finished_audit or assess_result(design, result, settings, want)
    final_accepted = acceptable and permits_result(result, measured, dfm) \
                     and saved_native_valid(result, native is not None)
    result.stats.update(dfm=dfm, dfm_attempts=attempts, final_drc_ok=measured.ok, final_accepted=final_accepted)
    if (final_accepted and result.board.native_easyeda and not result.stats.get('memory_safety')
            and not (control.cancelled and control.cancelled())):
        from weaveengine.realize.safe_teardrops import decorate
        result = decorate(result, settings, want, lambda item: assess_result(design, item, settings, want))
        dfm = result.stats["dfm"]
    if completion and completion.gained:
        result = completion.finalize(result, design, want)
        dfm = result.stats.get("dfm")
        final_accepted = result.stats["final_accepted"]
    if organize:
        if not final_accepted or verified_connectivity(result) != verified_connectivity(resume_baseline):
            raise ValueError("Layout optimization failed final validation. Kept the previous checkpoint.")
        result.stats["geometry_only"] = True
    failures = native_failures + [check.failure for check in native_checks if check.failure]
    if failures:
        result.stats["native_validation_failures"] = failures
    if dfm is not None:
        dfm["routing_complete"] = result.complete
    control.finish_validation()
    result.stats["time_total"] = max(0, control.clock() - control.search_started)
    result.stats["execution"] = control.summary()
    phase(result)
    if resume_state is not None and final_accepted:
        from weaveengine.resume import stamp_resume
        result.kept = stamp_resume(resume_state, resume_baseline, dsn_path, settings)
        result.kept["relaxed"] = bool((design.fabrication or {}).get("relaxed", False))
    _emit_final(result, emit)
    return result, design, want


def _finish_easyeda(result, design, settings, want, assess, permits, ready):
    if not settings.acabamento or result.native_proof is not None or not ready():
        return result, None
    from weaveengine.execution import apply_trace_batch
    from weaveengine.realize.finish import acute_count, finish
    from weaveengine.realize.local_check import LocalCheck

    start = time.perf_counter()
    local = LocalCheck(result, want, design)
    changes, report = finish(result, settings, local, ready=ready)
    assessed = None

    def validate(candidate):
        nonlocal assessed
        candidate.stats["physical_stage"] = "finish"
        assessed = assess(design, candidate, settings, want)
        return permits(candidate, *assessed)

    output, reverted = apply_trace_batch(result, changes, validate, ready,
                                         assessment=lambda: assessed[0] if assessed else None)
    from collections import Counter
    removed_points = added_points = removed_segments = added_segments = accepted = 0
    for wire in changes:
        old = [tuple(p) for p in result.polylines[wire]]
        new = [tuple(p) for p in output.polylines.get(wire, ())]
        if old == new:
            continue
        accepted += 1
        old_points, new_points = Counter(old), Counter(new)
        old_segments, new_segments = Counter(zip(old, old[1:])), Counter(zip(new, new[1:]))
        removed_points += sum((old_points - new_points).values())
        added_points += sum((new_points - old_points).values())
        removed_segments += sum((old_segments - new_segments).values())
        added_segments += sum((new_segments - old_segments).values())
    report.update(acute_before=acute_count(result.polylines), acute_after=acute_count(output.polylines),
                  points_removed=removed_points, points_added=added_points, accepted=accepted,
                  segments_removed=removed_segments, segments_added=added_segments,
                  reverted=reverted, total_seconds=time.perf_counter() - start)
    output.stats["finish"] = report
    return output, assessed if output is not result else None


def _emit_final(result, emit):
    """Final picture uses validated copper, including isolated plane terminals."""
    from weaveengine.execution import verified_connectivity
    pads = {p.pad_id: p for p in result.board.pads if not p.is_via}
    pending = []
    for groups in verified_connectivity(result).values():
        representatives = sorted(min(group) for group in groups)
        if representatives:
            origin = pads[representatives[0]].centre
            pending.extend((origin, pads[other].centre) for other in representatives[1:])
    valid, total = result.stats["routed"], result.stats["connections"]
    emit({"type": "snapshot", "pass": 1, "variant": -1, "final": True,
          "wires": [(result.wire_layer[w], result.wire_net[w], points) for w, points in result.polylines.items()],
          "open": pending, "vias": [p.centre for p in result.vias], "routed": valid, "total": total,
          "overflow": len(result.violations), "rounds": result.stats.get("ripup_rounds", 0),
          "length": result.stats.get("length", 0),
          "per_layer": {name: sum(li == i for li in result.wire_layer.values()) for i, name in enumerate(result.board.layers)}})
    emit({"type": "pass", "pass": 1, "open": total - valid, "connections": total, "vias": len(result.vias)})


def _optimization_candidates(result, settings, control):
    """Decorate each private proposal before its connectivity and DRC checks."""
    from weaveengine.execution import geometry_candidates
    from weaveengine.realize.teardrop import teardrops
    for candidate in geometry_candidates(result):
        if not control.can_optimize():
            return
        if settings.teardrops and not candidate.board.native_easyeda:
            # Abandoned router via sites are absent from the exported board.
            import copy
            board = copy.copy(candidate.board)
            board.pads = [p for p in board.pads if not p.is_via] + candidate.vias
            ends = dict(candidate.wire_pads)
            ends.update({w: (c.src, c.dst) for w, c in candidate.connections.items()})
            for layer in range(len(board.layers)):
                if not control.can_optimize():
                    return
                lines = {w: pts for w, pts in candidate.polylines.items()
                         if candidate.wire_layer[w] == layer and w in ends}
                candidate.teardrops.update(teardrops(board, lines, candidate.wire_net, ends, layer,
                                                       settings.teardrop_max_length, settings.teardrop_max_width,
                                                       settings.teardrop_breathing))
        yield candidate


def _export_memory_checkpoint(source, result, design, want, *, settings):
    """Persist the validated fallback in a fresh directory beside the source."""
    import pickle
    import tempfile
    from pathlib import Path

    path = Path(source)
    try:
        folder = Path(tempfile.mkdtemp(prefix="weave-memoria-", dir=path.resolve().parent))
    except OSError:
        folder = Path(tempfile.mkdtemp(prefix="weave-memoria-"))
    with (folder / "checkpoint.pkl").open("wb") as stream:
        summary = result.summary()
        from weaveengine import cold
        if summary.kept and any(isinstance(log, cold.ForwardLog) for log in summary.kept["logs"]):
            from weaveengine.saved_checkpoint import freeze_logs
            summary.kept = dict(summary.kept, logs=freeze_logs(summary.kept["logs"], folder))
        pickle.dump(summary, stream, protocol=5)
    if result.board.native_easyeda:
        from weaveengine.io.easyeda_output import save_routing
        if not getattr(source, "uid", None):
            from weaveengine.io.easyeda_project import read_project
            from weaveengine.io.easyeda_routing import ProjectBoard
            revision, boards = read_project(path)
            source = ProjectBoard.select(path, boards[0].uid, revision)
        output = folder / (path.stem + ".parcial" + path.suffix)
        save_routing(source, output, (design, result, settings, want))
    else:
        from weaveengine.fabrication import export_checked
        output = folder / (path.stem + ".parcial.ses")
        measured, _ = export_checked(design, result, str(output), settings, want)
        if not measured.ok:
            raise ValueError(f"Emergency export failed validation. Checkpoint saved in {folder}.")
    return str(output)


def _work(dsn_path: str, settings: Settings, events, resume=None, cancel_event=None, checkpoint_owner=None,
          reply41=None) -> None:
    """Body of the routing process. ``resume``: the ``kept`` of an earlier result to go on from."""
    try:
        if hasattr(os, "setsid"):
            os.setsid()  # own process group: cancelling takes the worker processes too
    except OSError:
        pass
    try:
        from weaveengine import accel

        start = time.time()
        deadline = start + 60.0 * settings.time_limit if settings.execution_mode == "legacy" and settings.time_limit > 0 else None
        status = accel.check()
        events.put({"type": "status", "compiled": status.compiled, "message": status.message, "warning": status.warning})
        from weaveengine.saved_checkpoint import capture
        import csv
        import json
        from pathlib import Path
        folder = Path(dsn_path).parent / "WeaveEngine_execucoes" / f"{time.strftime('%Y%m%d-%H%M%S')}-{os.getpid()}"
        folder.mkdir(parents=True)
        with (folder / "eventos.jsonl").open("w", encoding="utf8") as log, (folder / "rodadas.csv").open("w", newline="", encoding="utf-8-sig") as rounds, capture(dsn_path, settings, checkpoint_owner, events.put):
            writer = csv.writer(rounds, delimiter=";")
            writer.writerow("tempo_s trabalhador variante rodada portoes_estourados excesso_total ligacoes_validas_total validas_sinal validas_plano pres_fac incremento_hist estagnacao ram_mb frac_comprimento_estradas repulsao_media".split())
            def publish(event):
                if event["type"] in ("effective_config", "plane_fanout", "negotiation_round", "variant_memory", "repulsion_field", "harmonic",
                                      "corridors28", "corridors_commit28", "shove29", "regional_recovery", "drc_feedback34",
                                      "checkpoint_sanitation", "negotiation_rebound", "physical_repair", "finish_geometry",
                                      "coordination37", "management38", "replan38", "conflicts39", "review39", "before_humanization37", "master", "schedule25",
                                      "humanization_batch", "worker_error", "execution", "search_operation", "completion41"):
                    log.write(json.dumps(event, default=str, ensure_ascii=False) + "\n")
                    log.flush()
                if event["type"] == "negotiation_round":
                    writer.writerow((round(time.time()-start,3), event["trabalhador"], event["variant"], event["round"],
                                     event["overflowed_after"], event["excesso_total"], "", "", "", event["pres_fac"],
                                     event["incremento_hist"], int(event["stagnant"]), event["ram_mb"],
                                     event.get("frac_comprimento_estradas", ""), event.get("repulsao_media", "")))
                    rounds.flush()
                events.put(event)
            publish.reply41 = reply41
            result, design, want = route_design(dsn_path, settings, events=publish, resume=resume,
                                               deadline=deadline, cancel_event=cancel_event)
        summary = result.summary()
        events.put({"type": "done", "result": summary, "design": design, "seconds": time.time() - start,
                    "want": want, "settings": settings, "resume_saved": getattr(result, "_resume_saved", False)})
    except BaseException as error:  # report, never die silently
        if isinstance(error, KeyboardInterrupt):
            return
        events.put({"type": "error", "text": f"{type(error).__name__}: {error}", "trace": traceback.format_exc()})


class Job:
    """One routing run in a background process."""

    def __init__(self, dsn_path: str, settings: Settings | None = None, resume: dict | None = None):
        self.dsn_path = dsn_path
        self.settings = settings or Settings()
        self.resume = resume  # ``Result.kept`` of an earlier run of this board with these rules: go on from it
        self.checkpoint_owner = None
        # A fresh interpreter, not a fork: the front end may be a GUI with threads.
        # (Inside it, the router forks its own workers where the platform allows.)
        self._ctx = multiprocessing.get_context("spawn")
        # A SimpleQueue writes straight to its pipe. (A Queue hands writes to a
        # helper thread, and events from the router's forked workers get lost.)
        self._events = self._ctx.SimpleQueue()
        self._cancel_requested = self._ctx.Event()
        self._reply41 = None
        self._process = None
        self.finished = False

    def enable_questions(self):
        if self.settings.modo_completude == "ask":
            self._reply41 = self._ctx.Value("i", 0)

    def answer_completion(self, token, accepted):
        if self._reply41 is not None and not self.finished and not self._cancel_requested.is_set():
            with self._reply41.get_lock():
                self._reply41.value = token if accepted else -token

    def start(self) -> None:
        self._process = self._ctx.Process(target=_work, args=(self.dsn_path, self.settings, self._events, self.resume,
                                                             self._cancel_requested, self.checkpoint_owner,
                                                             self._reply41), daemon=False)
        self._process.start()

    def poll(self, limit: int = 200) -> list[dict]:
        """Events that have arrived since the last call (never blocks)."""
        out = []
        for _ in range(limit):
            if self._events.empty():
                break
            event = self._events.get()
            if event["type"] == "done" and event.pop("resume_saved", False):
                from weaveengine import saved_checkpoint
                try:
                    saved = saved_checkpoint.load(self.dsn_path, owner=self.checkpoint_owner)
                    if saved is not None:
                        event["result"].kept = saved[1].kept
                        if saved[1].native_proof is not None:
                            event["result"].native_proof = saved[1].native_proof
                except Exception as error:
                    out.append(dict(type="note", text=f"The last result is available. Could not reopen the saved routing. {error}"))
            if event["type"] in ("done", "error"):
                self.finished = True
            out.append(event)
        if not out and not self.finished and self._process is not None and not self._process.is_alive():
            self.finished = True
            out.append({"type": "error", "text": f"the routing process stopped unexpectedly (exit code {self._process.exitcode})"})
        return out

    def running(self) -> bool:
        return self._process is not None and self._process.is_alive() and not self.finished

    def request_stop(self) -> None:
        """Finish a phased run with its last validated copper checkpoint."""
        if self.settings.execution_mode == "phased":
            self._cancel_requested.set()
        else:
            self.cancel()

    def cancel(self) -> None:
        """Stops the run and its worker processes."""
        self.finished = True
        process = self._process
        if process is None or not process.is_alive():
            return
        try:
            if hasattr(os, "killpg"):
                os.killpg(process.pid, signal.SIGTERM)  # the routing process leads its own group
            else:
                process.terminate()
        except (OSError, ProcessLookupError):
            process.terminate()
        process.join(timeout=3)
        if process.is_alive():
            process.kill()

    def wait(self, timeout: float | None = None, on_event=None) -> dict | None:
        """Blocks until the run ends; returns the final ("done" or "error") event."""
        end = None if timeout is None else time.time() + timeout
        while True:
            for event in self.poll():
                if on_event:
                    on_event(event)
                if event["type"] in ("done", "error"):
                    return event
            if end is not None and time.time() > end:
                return None
            time.sleep(0.05)
