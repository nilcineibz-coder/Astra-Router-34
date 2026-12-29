"""Phase 3: negotiated rip-up and reroute, and Phase 4 refinement (section 10)."""
import math
import os
import time
from collections import Counter
from contextvars import ContextVar

from weaveengine.plan.candidates import route_batch
from weaveengine.plan.comp_star import ordered
from weaveengine.plan.context import Context
from weaveengine.resources import process_bytes
from weaveengine.plan.path import find, place
from weaveengine.topo.search import growing_area, route
from weaveengine.topo.state import TopoState

STALL_LIMIT = 8
QUIET_STALL_LIMIT = 3
DETOUR = 1.25      # a connection this many times longer than it would be alone on the board is in a detour (``untangle``)
round_probe = ContextVar("negotiation_round_probe", default=None)

MOST_MOVED = 12    # wires moved out of the way of one detour, at most


def repair_congested(ctx: Context, limit: int = 4) -> None:
    """Bounded first-pass repairs, accepted only if overflow decreases.

    Unlike a full negotiation round this does not retry every open connection.
    Failed or deferred trials restore the exact topology and leave no lost route.
    """
    from collections import Counter
    from weaveengine.topo.effort import SearchDeferred, search_effort
    weights = Counter()
    for layer in ctx.layers:
        for gate in layer.state.overflowed_gates():
            for wire in layer.state.gate_order[gate]:
                conn = ctx.conns[wire]
                weights[conn.parent if conn.parent is not None else wire] += 1
    for wire in ordered(ctx, weights, key=lambda w: (-weights[w], w))[:limit]:
        if ctx.search_observer is not None:
            ctx.search_observer.check()
        if ctx.late():
            break
        before, snapshot = ctx.violations(), ctx.snapshot()
        ctx.work_metrics["early_repair_attempts"] += 1
        improved = False
        try:
            ctx.rip(wire)
            ctx.rebuild_barrier()
            with search_effort(ctx.options.search_expansions):
                path = find(ctx, ctx.conns[wire], hard_cap=True)
                improved = path is not None and ctx.commit(ctx.conns[wire], path) and ctx.violations() < before
        except SearchDeferred:
            ctx.work_metrics["deferred_searches"] += 1
        finally:
            if not improved:
                ctx.restore(snapshot)
            else:
                ctx.work_metrics["early_repair_improvements"] += 1
    ctx.rebuild_barrier()


def _passage_owners(ctx, wire, relaxed):
    conn = ctx.conns[wire]
    blockers = set(relaxed.blocking)
    for route in relaxed.routes:
        state = ctx.layers[route.layer].state
        for gate in route.gates:
            if not state.fits(gate, conn.weight):
                blockers.update(state.gate_order[gate])
    owners = ordered(ctx, {ctx.conns[w].parent if ctx.conns[w].parent is not None else w
                     for w in blockers if w in ctx.conns})
    return owners


def open_passage(ctx, wire, relaxed):
    """Try one small exchange inside negotiation; keep all displaced routes."""
    return _exchange(ctx, [wire], _passage_owners(ctx, wire, relaxed))


def _exchange(ctx, targets, owners, *, joint=False):
    from weaveengine.topo.effort import search_effort, SearchDeferred
    if not owners or len(owners) > 3 or set(targets).intersection(owners):
        return False
    before = set(ctx.unrouted)
    if joint and (not set(targets) <= before or before.intersection(owners)):
        return False
    cost = ctx.violations()
    snapshot = ctx.snapshot()
    flags = {w: (ctx.conns[w].fails, ctx.conns[w].dead, ctx.conns[w].search_deferred,
                 ctx.conns[w].ordering_failed) for w in [*targets, *owners]} if joint else {}
    accepted = False
    try:
        for w in owners:
            ctx.rip(w)
        ctx.rebuild_barrier()
        with search_effort(ctx.options.search_expansions):
            for w in [*targets, *owners]:
                if ctx.late():
                    return False
                if ctx.search_observer is not None:
                    ctx.search_observer.check()
                c = ctx.conns[w]
                if not place(ctx, c, find(ctx, c, hard_cap=True), hard_cap=True):
                    return False
        accepted = ctx.unrouted == before - set(targets) and ctx.violations() < cost
        if joint and accepted:
            accepted = not ctx.late()
            if accepted:
                ctx.exchange_epoch = getattr(ctx, "exchange_epoch", 0) + 1
                ctx.work_metrics["exchange_provisional"] = ctx.work_metrics.get("exchange_provisional", 0) + len(targets)
        return accepted
    except SearchDeferred:
        return False
    finally:
        if not accepted:
            ctx.restore(snapshot)
            for w, saved in flags.items():
                c = ctx.conns[w]
                c.fails, c.dead, c.search_deferred, c.ordering_failed = saved
        ctx.rebuild_barrier()


def _root(ctx, wire):
    parent = ctx.conns[wire].parent
    return wire if parent is None else parent


def _selective_rip(ctx, over):
    """Remove roots until the remaining gate load fits, accounting for shared copper."""
    affected = Counter()
    gates = []
    for layer, edge in over:
        row = [(w, _root(ctx, w)) for w in layer.state.gate_order[edge]]
        affected.update({root for _, root in row})
        gates.append((layer, edge, row))

    def priority(root):
        conn = ctx.conns[root]
        history, priced_length = 0.0, 0.0
        used = set()
        for piece in conn.pieces or (root,):
            layer = ctx.layers[ctx.conns[piece].layer]
            used.add(layer.index)
            history += sum(layer.state.hist[e] for e in layer.paths[piece].gates)
            priced_length += ctx.wire_copper(layer, piece) * layer.pmap.length_cost * ctx.board.layer_factor(conn.net_id, layer.index)
        alternative = any(conn.air_len * ctx.layers[li].pmap.length_cost * ctx.board.layer_factor(conn.net_id, li)
                          <= priced_length for li in conn.layers if li not in used)
        return affected[root], history, alternative, root

    priorities = {root: priority(root) for root in affected}
    rip = set()
    for layer, edge, row in gates:
        state = layer.state
        candidates = sorted({root for _, root in row}, key=priorities.__getitem__, reverse=True)
        for root in candidates:
            kept = [wire for wire, owner in row if owner not in rip]
            if len(kept) <= 1 and layer.pmap.edge_kind_list[edge] == 2:
                break  # one connection always fits at its own terminal
            if state.tally(edge, kept) <= state.cap[edge] + 1e-9:
                break
            rip.add(root)
    return rip


def negotiate(ctx: Context, max_rounds: int | None = None) -> None:
    """Apply experimental negotiation policies only to native EasyEDA boards."""
    native = ctx.board.native_easyeda
    opts = ctx.options
    runtime = getattr(ctx.search_observer, "runtime", None)
    budget = getattr(runtime, "regional", None)
    if native and opts.regional_recovery and budget is not None and not hasattr(ctx, "_regional_stalls"):
        from weaveengine.plan.regional_policy import Stalls
        ctx._regional_stalls = Stalls()
        ctx._regional_hints = {}
    original_price = ctx.params.via_cost
    area = growing_area.set(native and opts.busca_area_crescente)
    try:
        _negotiate(ctx, max_rounds, native and opts.arrancar_seletivo)
    finally:
        if getattr(opts, "gestao39", False):
            from weaveengine.plan.conflicts39 import clear
            clear(ctx)
        if budget is not None:
            budget.worker(os.getpid(), False)
        ctx.params.via_cost = original_price
        growing_area.reset(area)


def _gate_versions(ctx, gates):
    rows = []
    for li, gate in gates:
        layer = ctx.layers[li]
        state = layer.state
        if 0 <= gate < layer.pmap.num_edges:
            rows.append(((li, gate), layer.pmap.edge_mid_list[gate], state.load[gate],
                         state.cap[gate], state.hist[gate], list(state.gate_order[gate])))
    return rows


def _remember_path(memory, ctx, conn, route):
    hint = getattr(ctx, "_regional_hints", {}).get(conn.wire_id)
    points = [ctx.pad_centre(conn.src), ctx.pad_centre(conn.dst)]
    gates = {}
    if hint is not None:
        points.append(hint.point)
        if hint.gate is not None:
            gates[hint.layer, hint.gate] = None
    if route is not None:
        for leg in route.routes:
            for gate in leg.gates:
                gates[leg.layer, gate] = None
    if not gates:
        for li, ids in conn.demand_gates.items():
            for gate in sorted(ids):
                gates[li, gate] = None
    memory.remember(conn.wire_id, _gate_versions(ctx, gates), points)


def _gate_points(layer, gate):
    m = layer.pmap
    a, b = m.edge_v_list[gate]
    return m.vx[a], m.vy[a], m.vx[b], m.vy[b]


def _rebound(ctx, snapshot):
    import numpy as np
    from weaveengine._core import carry_history
    prices = [[(int(i), _gate_points(l, i), l.state.hist[i])
               for i in np.flatnonzero(l.state.hist[:l.pmap.num_edges] > 0)]
              for l in ctx.layers]
    present, pricing = ctx.params.pres_fac, ctx.pricing_state
    ctx.restore(snapshot)
    ctx.params.pres_fac, ctx.pricing_state = present, pricing
    for layer, rows in zip(ctx.layers, prices):
        carry_history(layer.state.hist, [(i, old, _gate_points(layer, i), price)
                      for i, old, price in rows if i < layer.pmap.num_edges])
    for w in ctx.unrouted:
        ctx.conns[w].dead = False


def _via_pool(ctx):
    return len({s for c in ctx.conns.values() if c.parent is None for s in c.sites})


def _negotiate(ctx, max_rounds, selective):
    """Preserve the best topology. Supervised searches have no round ceiling.
    The controller owns electrical acceptance and the single search deadline."""
    from weaveengine import cold

    params = ctx.params
    managed = getattr(ctx.options, "gestao38", False)
    conflicts = None
    if managed and getattr(ctx.options, "gestao39", False):
        from weaveengine._core import ConflictHistory39
        from weaveengine.plan import conflicts39
        conflicts = ConflictHistory39()
    if managed:
        from weaveengine._core import Management38
        from weaveengine.plan.checkpoint_fill import recover38
        supervisor = Management38()
        max_rounds = None
    elif max_rounds is None:
        max_rounds = params.max_rounds
    best_key, best_snap, stall = None, None, 0
    first_violations = max(1, ctx.violations())
    policy = None
    opts = ctx.options
    adaptive = ctx.board.native_easyeda and getattr(opts, "historico_pct", 0)
    damping = ctx.board.native_easyeda and getattr(opts, "amortecimento_rodadas", 0)
    dual = ctx.board.native_easyeda and getattr(opts, "controle_vias_pct", 0)
    if adaptive or damping or dual:
        from weaveengine._core import Negotiation18
        target = _via_pool(ctx)
        policy = Negotiation18(target, params.via_cost, adaptive / 100., 1 - opts.decaimento_pct / 100.,
                               int(damping), dual / 100.)
    legacy_prices = opts.agenda_precos_adaptativa and not adaptive
    memory = None
    if ctx.board.native_easyeda and getattr(ctx.options, "memoria_bloqueios", False):
        try:
            from weaveengine._core import RetryMemory
        except ImportError:
            pass  # A Python-only installation still runs exhaustive rounds.
        else:
            memory = RetryMemory()
    tracker = getattr(ctx, "zone_tracker", None)
    stalls = getattr(ctx, "_regional_stalls", None)
    runtime = getattr(ctx.search_observer, "runtime", None)
    budget = getattr(runtime, "regional", None) if stalls is not None else None
    pid = os.getpid()
    if tracker is not None and tracker.progress.best is None:
        tracker.progress.best = (tracker.validated(ctx), -sum(len(layer.state.overflowed_gates()) for layer in ctx.layers))

    while True:
        key = (ctx.violations(), ctx.estimated_length())
        improved = best_key is None or key < best_key
        if improved:
            if cold.directory():
                previous = best_snap
                best_snap = cold.save(ctx.snapshot(portable=True, compact=True), "negotiation-")
                if previous is not None:
                    previous.remove()
            else:
                best_snap = ctx.snapshot(portable=True, compact=True) if damping else ctx.snapshot()
            best_key, stall = key, 0
        else:
            stall += 1
        if (damping and not ctx.late() and (max_rounds is None or ctx.rounds < max_rounds) and
                policy.rollback_due(key[0], best_key[0], improved)):
            _rebound(ctx, best_snap.load() if isinstance(best_snap, cold.Stored) else best_snap)
            if memory is not None:
                memory.clear()
            ctx.work_metrics["restarts18"] = ctx.work_metrics.get("restarts18", 0) + 1
            if ctx.events is not None:
                ctx.events(dict(type="negotiation_rebound", round=ctx.rounds, variant=ctx.variant,
                                before=key[0], after=ctx.violations()))
        over = [(layer, e) for layer in ctx.layers for e in layer.state.overflowed_gates()]
        open_conns = [w for w in ctx.unrouted if not ctx.conns[w].dead]
        # Once nothing is over-full, a round only changes which connections
        # are the open ones: if that has stopped helping, it will not start again.
        # (And when the time limit is up: the best routing so far is restored below.)
        can_escalate = tracker is not None and bool(ctx.unrouted) and tracker.progress.level < tracker.progress.maximum
        if tracker is not None and getattr(ctx.board, "_regional_auto", False):
            can_escalate = bool(ctx.unrouted or over or tracker.failed_pads - tracker.connected) and (
                tracker.progress.level < tracker.progress.maximum)
        stalled = (not over and not open_conns) or stall >= (STALL_LIMIT if over else QUIET_STALL_LIMIT)
        awaiting_local = stalls is not None and bool(ctx.unrouted) and (
            stalls.rounds < ctx.options.regional_changed_rounds or bool(stalls.due(ctx.options)))
        if ctx.late() or (max_rounds is not None and ctx.rounds >= max_rounds):
            break
        exhausted = stalled and not can_escalate and not awaiting_local
        replan = False
        if managed:
            if ctx.search_observer is not None:
                ctx.search_observer.check()
            validated = runtime.commands.get("validated38", 0) if runtime is not None else 0
            replan, review, repeated, idle = supervisor.observe(
                validated, ctx.violations(), list(ctx.unrouted),
                [(layer.index, e, list(layer.state.gate_order[e])) for layer, e in over],
                ctx.__dict__.pop("_recurring38", False), ctx.options.regional_same_rounds)
            # A changing frontier can still yield new solutions even when the
            # aggregate violation count is unchanged. Only leave after cycling
            # or running out of actionable wires. In target-only mode keep the
            # legacy stagnation exit as protection against endless churn.
            timed = getattr(ctx.search_observer, "deadline", None) is not None
            exhausted = exhausted and (repeated or not (over or open_conns) or not timed)
            if review or exhausted:
                gained, pending = recover38(ctx)
                # At a terminal plateau, visit remaining pages of the incumbent
                # before giving up this worker. Resume routing on a real gain.
                while exhausted and pending and (not gained or not (over or open_conns)) and not ctx.late():
                    gained, pending = recover38(ctx)
                if gained and (over or open_conns):
                    stall = 0
                    exhausted = False
            if ctx.events is not None:
                ctx.events(dict(type="management38", variant=ctx.variant, round=ctx.rounds,
                                validated=validated, idle=idle, repeated=repeated, review=review,
                                replan=replan, exhausted=exhausted))
            if ctx.late():
                break
        elif budget is not None and ctx.options.regional_seconds and budget.seconds() >= ctx.options.regional_seconds:
            break
        if exhausted:
            break
        probe = round_probe.get()
        if probe is not None:
            probe(ctx, "start", 0)
        round_started = time.monotonic()
        ctx.rounds += 1
        if getattr(ctx, "_flow", None) is not None:
            from weaveengine.plan.residual import refresh as refresh_flow
            refresh_flow(ctx, probe=True)
        if getattr(ctx.options, "repulsao_modelo03", False):
            from weaveengine.plan.repulsion import refresh
            refresh(ctx)
        # For the estimate of the time left: the rounds still to run, this one
        # included, if none of them improves on the best; and at most.
        most = None if managed else max_rounds - ctx.rounds + 1
        quiet = max(1, (STALL_LIMIT if over else QUIET_STALL_LIMIT) - stall)
        patches = getattr(ctx, "regional_patches", ())
        ctx.report("rip-up", first_violations - min(first_violations, best_key[0]), first_violations, round=ctx.rounds,
                   quiet=quiet if managed else min(quiet, most), most=most)
        if getattr(ctx, "regional_patches", ()) is not patches:
            if memory is not None:
                memory.clear()
            # The newly validated region is part of the baseline from now on.
            if isinstance(best_snap, cold.Stored):
                best_snap.remove()
            best_key, best_snap, stall = None, None, 0
            continue

        if budget is not None:
            budget.worker(pid, True)
            from weaveengine.plan.escape import prepare
            prepare(ctx)

        # 1. Raise prices, up to the cap.
        if dual:
            params.via_cost = policy.price(_via_pool(ctx))
        increment = params.hist_inc
        if adaptive:
            params.pres_fac = min(params.pres_cap, params.pres_fac * params.pres_growth)
            increment = policy.step(params.pres_fac, params.hist_inc)
            for l in ctx.layers:
                policy.history(l.index, l.state.hist,
                               [(e, l.state.overflow(e)) for owner, e in over if owner is l], increment)
        elif legacy_prices:
            from weaveengine._core import update_prices
            gates = [((layer.index, edge), layer.state.overflow(edge)) for layer, edge in over]
            params.pres_fac, (ctx.pricing_state, increments, stagnant) = update_prices(
                params.pres_fac, params.pres_growth, params.pres_cap * ctx.options.multiplicador_teto_precos,
                params.hist_inc, ctx.options.rodadas_estagnacao, gates, ctx.pricing_state)
            for (index, edge), delta in increments:
                ctx.layers[index].state.hist[edge] += delta
        else:
            params.pres_fac = min(params.pres_cap, params.pres_fac * params.pres_growth)
            for layer, e in over:
                layer.state.hist[e] += params.hist_inc * layer.state.overflow(e)

        sleeping = set()
        if memory is not None:
            vias = [(site.pad, site.centre) for site in ctx.layers[0].pmap.sites.values() if site.active]
            full = memory.begin(ctx.rounds, ctx.unrouted, vias, ctx.board.rules.via_site_spacing, False)
            sleeping = set(memory.sleeping(_gate_versions(ctx, memory.watched())))
            open_conns = [w for w in ctx.unrouted if w not in sleeping]
            for w in open_conns:
                ctx.conns[w].dead = False
            metrics = ctx.work_metrics
            metrics["blocked_skips"] = metrics.get("blocked_skips", 0) + len(sleeping)
            metrics["full_reviews"] = metrics.get("full_reviews", 0) + int(full)

        # 2. Rip-up set: wires on over-capacity gates, plus the blocking set
        #    of the cheapest relaxed path of each unrouted connection (8.5).
        if selective:
            rip = _selective_rip(ctx, over)
        else:
            rip = set()
            for layer, e in over:
                rip.update(layer.state.gate_order[e])
        local_trials = 0
        joint = getattr(ctx.board, "_joint_gain", False)
        exchanges = []
        probed = []
        for w in ordered(ctx, open_conns, key=lambda w: (-ctx.conns[w].fails, w)):
            conn = ctx.conns[w]
            r = find(ctx, conn, mode="relaxed")
            if conflicts is not None and not conn.search_deferred:
                probed.append(w)
            if memory is not None and not conn.search_deferred:
                _remember_path(memory, ctx, conn, r)
            if r is None:
                # Failing this particular pair is not proof that a different
                # bridge will fail after the topology changes in step 4.
                conn.dead = not conn.search_deferred and not (
                    conn.net_id in getattr(ctx, "_roots33", {}) and ctx.options.reconexao_dinamica33)
                if conn.search_deferred:
                    conn.fails += 1
            else:
                if joint and conn.fails >= 2:
                    exchanges.append((w, _passage_owners(ctx, w, r)))
                elif conn.fails >= 2 and local_trials < 2:
                    local_trials += 1
                    if open_passage(ctx, w, r):
                        # Earlier blocking sets refer to the previous topology.
                        rip.clear()
                        break
                rip |= r.blocking
        if exchanges:
            from weaveengine._core import exchange_batches
            for targets, owners in exchange_batches(exchanges):
                if ctx.late():
                    break
                ctx.work_metrics["exchange_trials"] = ctx.work_metrics.get("exchange_trials", 0) + 1
                if _exchange(ctx, targets, ordered(ctx, owners), joint=True):
                    rip.clear()
                    break
        rip = {ctx.conns[w].parent if ctx.conns[w].parent is not None else w for w in rip}  # a connection through vias goes as a whole
        if getattr(opts, "gestao39", False):
            from weaveengine.plan.dependencies39 import protect_batch
            rip = protect_batch(ctx, rip, over)
        if conflicts is not None:
            replan = conflicts39.observe(ctx, conflicts, probed, over) or replan
        for w in sorted(rip):
            ctx.rip(w)

        # 3. Barrier is append-only: rebuild from what is left.
        ctx.rebuild_barrier()

        # 4. Reroute: connections that were stuck go first, then the ripped ones.
        todo = ordered(ctx, (w for w in ctx.unrouted if w not in sleeping and not ctx.conns[w].dead),
                      key=lambda w: (w in rip, -ctx.conns[w].fails, ctx.conns[w].air_len))
        if getattr(ctx, "_groups37", None):
            from weaveengine.plan.coordinator37 import retry_order
            retry_order(ctx, todo, rip)
        if replan and todo and opts.coordenacao37 and not ctx.late():
            from weaveengine.plan.replan38 import replan38
            todo = replan38(ctx, todo)
            if ctx.events is not None:
                ctx.events(dict(type="replan38", variant=ctx.variant, round=ctx.rounds,
                                totals={k: v for k, v in ctx.work_metrics.items() if k.startswith("replan_")}))
        routes = route_batch(ctx, todo)
        for w, r in routes:
            conn = ctx.conns[w]
            if not place(ctx, conn, r):
                conn.fails += 1
            if ctx.late():
                break  # the round is left half done; if it is worse than the best, the best is put back
        from weaveengine.plan import incremental
        if incremental.enabled(ctx) and incremental.run(ctx) and memory is not None:
            memory.clear()
        if ctx.events is not None:
            from weaveengine.plan.repulsion import round_metrics
            ctx.events(dict(type="negotiation_round", variant=ctx.variant, round=ctx.rounds,
                            trabalhador=os.getpid(), incremento_hist=ctx.pricing_state[0] if legacy_prices else increment,
                            amortecimentos=ctx.work_metrics.get("restarts18", 0), via_price=params.via_cost,
                            via_target=target if dual else None, movable_vias=_via_pool(ctx) if dual else None,
                            excesso_total=sum(l.state.overflow(e) for l in ctx.layers for e in l.state.overflowed_gates()),
                            ram_mb=process_bytes() / 1048576,
                            seconds=time.monotonic() - round_started, pres_fac=params.pres_fac,
                            stagnant=stagnant if legacy_prices else False,
                            incremental_trials=ctx.work_metrics.get("incremental_trials", 0),
                            incremental_accepted=ctx.work_metrics.get("incremental_accepted", 0),
                            overflowed_before=len(over),
                            safeguards39=ctx.work_metrics.get("negotiation_spared39", 0),
                            overflowed_after=sum(len(layer.state.overflowed_gates()) for layer in ctx.layers),
                            **round_metrics(ctx)))
        if probe is not None:
            probe(ctx, "end", len(rip))
        if tracker is not None and not ctx.late() and tracker.round_finished(ctx):
            if memory is not None:
                memory.clear()
            if isinstance(best_snap, cold.Stored):
                best_snap.remove()
            best_key, best_snap, stall = None, None, 0
        if budget is not None:
            budget.worker(pid, False)
            stalls.step(ctx, set(runtime.commands.get(("regional_validated", ctx.variant), ())))

    if best_snap is not None:
        stored = isinstance(best_snap, cold.Stored)
        try:
            if (ctx.violations(), ctx.estimated_length()) > best_key:
                ctx.restore(best_snap.load() if stored else best_snap)
        finally:
            if stored:
                best_snap.remove()


def _retirement_inputs(ctx, roots):
    from weaveengine.plan.regional import locked_roots
    costs = {root: (1.0, ctx.conns[root].air_len) for root in roots}
    from weaveengine._core import protected_parents
    bridges = {patch.details["net"] for patch in getattr(ctx, "regional_patches", ())
               if patch.details.get("signal_contact") or patch.details.get("plane_bridge")}
    return costs, protected_parents(set(locked_roots(ctx)), bridges,
                                    [(root, ctx.conns[root].net_id) for root in roots])


def weighted_retirements(ctx, violations, *, trials33=None, generation33=0, lines39=None, audit39=None):
    from weaveengine._core import choose_retirements
    conflicts = [{_root(ctx, wire) for wire in violation.wires
                  if wire in ctx.conns and ctx.conns[wire].routed} for violation in violations]
    roots = set().union(*conflicts)
    costs, protected = _retirement_inputs(ctx, roots)
    dynamic = getattr(ctx.options, "reconexao_dinamica33", False)
    managed = getattr(ctx.options, "gestao39", False)
    if not dynamic and not managed:
        return choose_retirements(conflicts, costs, protected)
    from weaveengine.plan import rescue33
    from weaveengine.plan.regional import locked_roots
    repeats = {}
    if dynamic:
        costs, repeats = rescue33.risk(ctx, violations, conflicts, generation33)
    if managed:
        from weaveengine.plan.dependencies39 import assess
        protected = set(protected)
        supports = assess(ctx, roots, costs, protected, lines=lines39, audit=audit39, collective=True)
    # A root owned by an installed regional patch cannot be ripped
    # independently. A locked-only conflict makes this draft inadmissible.
    locked = locked_roots(ctx)
    retired = choose_retirements([group - locked for group in conflicts], costs, protected)
    if managed and audit39 is not None:
        audit39["support_evictions39"] = audit39.get("support_evictions39", 0) + len(supports.intersection(retired))
    if trials33 is not None:
        trials33.update({wire: (*costs[wire], repeats.get(wire, 1)) for wire in retired})
    return retired


class UnresolvedOverflow(RuntimeError):
    """The candidate has no consistent parent to withdraw for a loaded gate."""


def evict_overflow(ctx, *, audit39=None):
    """Refresh shared runs and via sites after every complete parent removal."""
    from weaveengine._core import choose_overflow_evictions
    removed = []
    risk33 = None
    managed = getattr(ctx.options, "gestao39", False)
    cache39 = {}
    while True:
        gates = []
        roots = set()
        for layer_id, layer in enumerate(ctx.layers):
            state = layer.state
            for edge in state.overflowed_gates():
                row = state.gate_order[edge]
                if not row:
                    raise UnresolvedOverflow(
                        f"empty gate with load: layer={layer_id} edge={edge} "
                        f"capacity={state.cap[edge]} load={state.load[edge]} count={state.count[edge]}")
                owners = {wire: _root(ctx, wire) for wire in row}
                remaining = {parent: state.tally(
                    edge, [wire for wire in row if owners[wire] != parent])
                    for parent in set(owners.values())}
                roots.update(remaining)
                gates.append((state.cap[edge], state.load[edge], remaining))
        if not gates:
            ctx.rebuild_barrier()
            return removed
        costs, protected = _retirement_inputs(ctx, roots)
        if getattr(ctx.options, "reconexao_dinamica33", False):
            from weaveengine.plan import rescue33
            from weaveengine.plan.regional import locked_roots
            # Recompute exact loads after every eviction as before. Only
            # the root risk estimate is shared within this sanitation pass.
            if risk33 is None:
                risk33, _ = rescue33.risk(ctx)
            costs = {wire: risk33[wire] for wire in roots}
            locked = locked_roots(ctx)
            if locked:
                for _, _, after in gates:
                    for wire in locked:
                        after.pop(wire, None)
        if managed:
            from weaveengine.plan.dependencies39 import assess
            protected = set(protected)
            # A withdrawal can invalidate the entire net's support chain.
            # Reuse only unaffected scalar scores within this one batch.
            if len(roots) > 2048:
                cache39.clear()
                if audit39 is not None:
                    audit39["dependency_skips39"] = audit39.get("dependency_skips39", 0) + 1
                fresh = set()
            else:
                if len(roots | cache39.keys()) > 2048:
                    cache39.clear()
                fresh = roots.difference(cache39)
            if fresh:
                supports = assess(ctx, fresh, costs, protected, audit=audit39)
                for w in fresh:
                    cache39[w] = (costs[w], w in protected, w in supports)
            for w in roots.intersection(cache39):
                costs[w], guard, _ = cache39[w]
                if guard:
                    protected.add(w)
                else:
                    protected.discard(w)
        parent = choose_overflow_evictions(gates, costs, protected)
        if parent is None or parent in removed:
            raise UnresolvedOverflow(f"no progress: gates={len(gates)} roots={len(roots)} "
                                     f"parent={parent} evicted={len(removed)}")
        if managed:
            if audit39 is not None and parent in cache39 and cache39[parent][2]:
                audit39["support_evictions39"] = audit39.get("support_evictions39", 0) + 1
            net = ctx.conns[parent].net_id
            cache39 = {w: item for w, item in cache39.items() if ctx.conns[w].net_id != net}
        ctx.rip(parent)
        removed.append(parent)


def legalise(ctx: Context) -> None:
    """Final guarantee: no gate over capacity. Rips the worst offenders, then
    places whatever is unrouted that fits without creating overflow."""
    if ctx.options.saneamento_ponderado:
        evict_overflow(ctx)
        fill(ctx)
        return
    while True:
        count: dict[int, int] = {}
        for layer in ctx.layers:
            for e in layer.state.overflowed_gates():
                for w in layer.state.gate_order[e]:
                    w = ctx.conns[w].parent or w
                    count[w] = count.get(w, 0) + 1
        if not count:
            break
        ctx.rip(max(count, key=lambda w: (count[w], w)))
    ctx.rebuild_barrier()
    fill(ctx)


def fill(ctx: Context, hold=frozenset()) -> int:
    """Places every open connection that fits with no gate over capacity,
    shortest first, until a pass places none (one placed can be what another
    was waiting for: its vias are new places to change layer; past the time
    limit, one pass only). Nothing is ripped up, so this only ever adds.
    Returns the number placed.

    Negotiation does not do this: there an over-full gate is cheaper than a
    via (9), so that it settles which connections share a layer, and an open
    connection that could go round by vias keeps asking for the gate instead."""
    placed = 0
    while True:
        before = len(ctx.unrouted)
        for w in ordered(ctx, ctx.unrouted.difference(hold), key=lambda w: (ctx.conns[w].air_len, w)):
            if ctx.search_observer is not None and ctx.native_search_expired():
                return placed + before - len(ctx.unrouted)
            place(ctx, ctx.conns[w], find(ctx, ctx.conns[w], hard_cap=True), hard_cap=True)
        if len(ctx.unrouted) == before:
            return placed
        placed += before - len(ctx.unrouted)
        if ctx.late():
            return placed  # past the time limit: one pass


def _settle_step(ctx, operation, *args, **kwargs):
    if ctx.events is None or not ctx.board.native_easyeda:
        return operation(ctx, *args, **kwargs)
    started, pending = time.monotonic(), len(ctx.unrouted)
    event = dict(type="search_operation", operation=operation.__name__, variant=ctx.variant, round=ctx.rounds)
    ctx.events(dict(event, action="started", open_topological=pending))
    completed = False
    try:
        value = operation(ctx, *args, **kwargs)
        completed = True
        return value
    finally:
        ctx.events(dict(event, action="finished" if completed else "interrupted",
                        open_topological=len(ctx.unrouted), seconds=time.monotonic() - started))


def settle(ctx: Context, hold=frozenset(), vias: bool = False) -> None:
    """From whatever negotiation left to a legal routing with nothing more to
    add: no gate over capacity, routes shortened (Phase 4), and every open
    connection that fits placed. Shorter routes leave room, so filling and
    shortening alternate while filling places anything. With ``vias``, each
    connection through vias is then planned again, the others being in their
    final places. The connections in ``hold`` are left exactly as they are."""
    if ctx.search_observer is not None and ctx.native_search_expired():
        return
    _settle_step(ctx, legalise)
    directed = ctx.board.native_easyeda and getattr(ctx.options, "pendencias_dirigidas", False)
    if (ctx.options.recuperacao_cascata or directed) and ctx.unrouted and not ctx.late():
        from weaveengine.plan.cascade import recover
        from weaveengine.plan.repulsion import inactive
        with inactive():
            _settle_step(ctx, recover, hold)
    if ctx.late():  # past the time limit: only what makes the routing legal, and what fits as it stands
        fill(ctx, hold)
        return
    if ctx.options.refine:
        ctx.report("refinement")
        _settle_step(ctx, refine, hold=hold)
        while not ctx.native_search_expired() and _settle_step(ctx, fill, hold):
            _settle_step(ctx, refine, hold=hold)
        # Detours before vias: undoing one moves wires and puts them back where they
        # now fit, through a via if need be, and what it frees lets others place.
        # Planned last, the vias see the routing as it will stay.
        if not ctx.native_search_expired() and ctx.options.untangle and _settle_step(ctx, untangle, hold):
            _settle_step(ctx, refine, hold=hold)
            _settle_step(ctx, fill, hold)
        for _ in range(3 if vias else 0):  # (what is filled after may go through vias again)
            if ctx.native_search_expired() or not _settle_step(ctx, replan, hold=hold):
                break
            _settle_step(ctx, refine, hold=hold)
            _settle_step(ctx, fill, hold)


def alone(ctx: Context) -> dict[int, float]:
    """What each connection's route would be on the board with nothing else on
    it: its length through the middles of its gates on an empty state, the
    least over the layers it can use (a connection that must change layer:
    infinite). Worked out once per run; the board does not change."""
    kept = ctx.__dict__.get("_alone")
    if kept is None:
        empty = [TopoState(layer.pmap) for layer in ctx.layers]
        kept = {}
        for w, c in ctx.conns.items():
            if ctx.native_search_expired():
                return kept
            if c.parent is None:
                found = [route(ctx.layers[li].pmap, empty[li], c.src, c.dst, ctx.params, congestion=False, weight=c.weight, net=c.net_id,
                               length_factor=ctx.board.layer_factor(c.net_id, li))
                         for li in c.layers if ctx.board.can_route(c.net_id, li)]
                kept[w] = min((r.length for r in found if r is not None), default=math.inf)
        ctx.__dict__["_alone"] = kept
    return kept


def untangle(ctx: Context, hold=frozenset(), sweeps: int = 3) -> int:
    """Detours undone by moving what is in the way (design 11a).

    Most of the copper a routing has beyond what its connections would take
    alone on the board is in a few long detours, and what forces each of them
    is a handful of other wires: crossing its short way, or filling a gate on
    it. Refinement moves one connection at a time, with everything else where
    it is, so it never finds these. Here, longest detour first: the cheapest way
    for the connection with crossings allowed and capacity ignored names what is
    in the way; those wires are taken out with it, it is put in by its short way,
    and they are put back wherever they now fit (``fill``). The result is kept
    if nothing is left open that was not, no gate is over-full, and the copper
    (vias at their worth, as ``replan`` counts them) is less by a pitch;
    otherwise the board is restored exactly. Returns the number kept."""
    pitch, worth = ctx.layers[0].pmap.pitch, via_worth(ctx)
    lone = alone(ctx)

    def total(nets: set[int]) -> float:
        """The copper of these nets (a trace's copper depends only on its own net's
        wires beside it), and every via at its worth."""
        copper = sum(ctx.wire_copper(layer, w) for layer in ctx.layers for net in nets for w in layer.state.by_net.get(net, ()))
        return copper + worth * sum(1 for s in ctx.layers[0].pmap.sites.values() if s.active)

    def over() -> dict:
        """Over-full gates, and by how much (repair after the check can leave some for rip-up)."""
        return {(layer.index, e): layer.state.overflow(e) for layer in ctx.layers for e in layer.state.overflowed_gates()}

    kept, failed = 0, set()
    for _ in range(sweeps):
        if ctx.native_search_expired():
            break
        was = ctx.copper()
        detours = ordered(ctx, (w for w, cu in was.items() if w not in hold and cu > DETOUR * lone.get(w, math.inf) + 2.0 * pitch),
                         key=lambda w: lone[w] - was[w])
        changed = 0
        for w in detours:
            if ctx.native_search_expired():
                break
            conn = ctx.conns[w]
            if not conn.routed:
                continue
            saved = ctx.lift(conn)
            short = find(ctx, conn, mode="relaxed", congestion=False)
            ctx.put_back(conn, saved)
            if short is None or was[w] - short.length < 2.0 * pitch:
                continue  # its short way is not much shorter than the way it has: nothing to win
            move = {ctx.conns[x].parent or x for x in short.blocking}
            for r in short.routes:  # and what fills the gates of the short way that have no room for it
                state = ctx.layers[r.layer].state
                for g in r.gates:
                    if not state.fits(g, conn.weight):
                        move |= {ctx.conns[x].parent or x for x in state.gate_order[g]}
            move.discard(w)
            if not move or len(move) > MOST_MOVED or move & hold or (w, frozenset(move)) in failed:
                continue  # (the same try, refused already in this call: it would be refused again but for chance)
            nets = {conn.net_id} | {ctx.conns[x].net_id for x in move} | {ctx.conns[x].net_id for x in ctx.unrouted}
            before, open_before, over_before = total(nets), set(ctx.unrouted), over()
            check = ctx.snapshot() if CHECK_UNDO else None
            # Lifted, not ripped, and what goes in recorded: a try that does not pay is
            # undone exactly, by taking out what it put in and putting back what it lifted, last first.
            lifted = [(ctx.conns[x], ctx.lift(ctx.conns[x])) for x in (w, *sorted(move)) if ctx.conns[x].routed]
            ctx.record()
            plan = find(ctx, conn, hard_cap=True, congestion=False)
            if plan is not None and ctx.commit(conn, plan):
                # What was moved goes back where it now fits, shortest first; the
                # first that does not fit ends the try (it would be left open).
                for x in ordered(ctx, move, key=lambda x: (ctx.conns[x].air_len, x)):
                    if not place(ctx, ctx.conns[x], find(ctx, ctx.conns[x], hard_cap=True), hard_cap=True):
                        break
            after = over()
            if (conn.routed and ctx.unrouted <= open_before and total(nets) < before - pitch
                    and all(n <= over_before.get(g, 0) for g, n in after.items())):  # (no gate over-full that was not, or more)
                ctx.trail = None
                changed += 1
            else:
                failed.add((w, frozenset(move)))
                try:
                    ctx.undo()
                    for c, saved in reversed(lifted):
                        ctx.put_back(c, saved)
                except (ValueError, IndexError, KeyError, AssertionError):
                    import traceback
                    if ctx.events is not None:
                        ctx.events(dict(type="undo_recovery", traceback=traceback.format_exc()))
                    ctx._recover_lift(lifted[0][1]["full"])
                if check is not None:
                    _same(ctx, check)
        ctx.rebuild_barrier()
        kept += changed
        if not changed:
            break
    return kept


CHECK_UNDO = bool(os.environ.get("WEAVEENGINE_CHECK_UNDO"))  # tests: after each undone try, compare everything with before


def _same(ctx: Context, snap) -> None:
    """Raises if the routing is not exactly as in ``snap`` (``CHECK_UNDO``). The
    state's tables may have grown since, for via sites made and taken out
    again (they never shrink): the rows beyond have to be empty."""
    def equal(now, then, empty) -> bool:
        n = min(len(now), len(then))
        return list(now[:n]) == list(then[:n]) and all(x == empty for x in list(now[n:]) + list(then[n:]))

    now = ctx.snapshot()
    assert now.get("bridges33", {}) == snap.get("bridges33", {}), "pad bridges differ after undo"
    for a, b in zip(now["states"], snap["states"]):
        order, cnt, paths, load, weight, nets = a
        order0, cnt0, paths0, load0, weight0, nets0 = b
        n = min(len(load), len(load0))
        drift = abs(load[:n] - load0[:n]).max(initial=0.0) <= 1e-9 and not load[n:].any() and not load0[n:].any()  # (sums of weights, added and taken off)
        if not (equal(order, order0, []) and equal(cnt, cnt0, [0, 0, 0]) and drift):
            n = min(len(order), len(order0))
            li = now["states"].index(a)
            st = ctx.layers[li].state
            bad = [i for i, (x, y) in enumerate(zip(load.tolist(), load0.tolist())) if abs(x - y) > 1e-9][:3]
            raise AssertionError(f"tally now: {[(e, st.tally(e), [(w, st.net.get(w), st.weight.get(w)) for w in st.gate_order[e]]) for e in bad]} -- state differs after undo: order {[(e, order[e], order0[e]) for e in range(n) if order[e] != order0[e]][:3]} "
                                 f"tail {[x for x in order[n:] + order0[n:] if x][:3]} cnt {[(i, cnt[i], cnt0[i]) for i in range(min(len(cnt), len(cnt0))) if cnt[i] != cnt0[i]][:3]} "
                                 f"load {[(i, x, y) for i, (x, y) in enumerate(zip(load.tolist(), load0.tolist())) if x != y][:3]}")
        # A wire's steps keep the place it had on each gate when it went in, which a wire
        # put back (``put_back``) has afresh; where it is, is in the gates' orders above.
        paths = {w: [s[:3] for s in steps] for w, steps in paths.items()}
        paths0 = {w: [s[:3] for s in steps] for w, steps in paths0.items()}
        if not (paths == paths0 and weight == weight0 and nets == nets0):
            pw = [w for w in set(paths) | set(paths0) if paths.get(w) != paths0.get(w)][:3]
            raise AssertionError(f"wires differ after undo: {[(w, w in paths, w in paths0, (paths.get(w) or [])[:3], (paths0.get(w) or [])[:3]) for w in pw]} "
                                 f"weight {[(w, weight.get(w), weight0.get(w)) for w in set(weight) | set(weight0) if weight.get(w) != weight0.get(w)][:3]} "
                                 f"nets {[(w, nets.get(w), nets0.get(w)) for w in set(nets) | set(nets0) if nets.get(w) != nets0.get(w)][:3]}")
    assert now["vias"] == snap["vias"] and now["pieces"] == snap["pieces"] and now["next"] == snap["next"], "vias or pieces differ after undo"


def refine(ctx: Context, passes: int = 2, hold=frozenset()) -> int:
    """Phase 4 (topology refinement): take each connection out and put it back
    by the cheapest legal route, longest detours first. A connection only moves
    when its layer-weighted copper cost decreases (shared copper adds no
    length); soft layer preferences can justify a longer physical trace.
    Returns the number moved.
    Connections through vias are left to ``replan``."""
    moved = 0
    for _ in range(passes):
        if ctx.native_search_expired():
            break
        was = ctx.copper()
        plain = [w for w in was if not ctx.conns[w].sites and w not in hold]
        changed = 0
        for w in ordered(ctx, plain, key=lambda w: ctx.conns[w].air_len - was[w]):
            if ctx.native_search_expired():
                break
            changed += _replan(ctx, ctx.conns[w], was[w], 0, 1e-6)
        moved += changed
        if not changed:
            break
    ctx.rebuild_barrier()
    return moved


def replan(ctx: Context, passes: int = 3, hold=frozenset()) -> int:
    """Plans each connection through vias again as a whole, vias and all,
    longest detours first: where it changes layer was decided under the prices
    of the moment it was routed, often long before the board looked as it does
    now. One that moves leaves room for another, so this is done again while
    any does. Returns the number of times a connection came out better."""
    moved = 0
    for _ in range(passes):
        if ctx.native_search_expired():
            break
        was = ctx.copper()
        through = [w for w in was if ctx.conns[w].sites and w not in hold]
        # better by a pitch at least: less is not worth moving a via for
        changed = 0
        for w in ordered(ctx, through, key=lambda w: ctx.conns[w].air_len - was[w]):
            if ctx.native_search_expired():
                break
            changed += _replan(ctx, ctx.conns[w], was[w], len(ctx.conns[w].sites), ctx.layers[0].pmap.pitch)
        moved += changed
        if not changed:
            break
    return moved


def via_worth(ctx: Context) -> float:
    """What a via is worth in length of trace when a routing is tidied: the
    track it takes away, which is the width it keeps clear, on every layer. A
    route is better without a via if that makes it no more than this much
    longer. (Not the price of a via while the board is negotiated (9): that
    one decides who gets a layer, and would trade a via for a detour of many
    times its size.)"""
    return board_via_worth(ctx.board)


def board_via_worth(board) -> float:
    rules = board.rules
    return len(board.layers) * (rules.via_diameter + 2.0 * rules.clearance + rules.base_width)


def _planned(ctx: Context, plan, worth: float, net: int = -1) -> float:
    """A plan's copper at its layer and net preference prices:
    what the search charged for it, less its vias, and the way to each via
    (the way on from it the search has counted)."""
    total = plan.cost - worth * len(plan.vias)
    for joint, before in zip(plan.joints, plan.routes):
        if not isinstance(joint, int):
            pmap = ctx.layers[before.layer].pmap
            total += math.dist(pmap.edge_mid_list[before.steps[-1][0]], joint) * pmap.length_cost * ctx.board.layer_factor(net, before.layer)
    return total


def _own_vias(ctx: Context, pieces) -> int:
    """How many vias these pieces of a connection have to themselves: no trace of another connection ends on them."""
    site, mine = ctx.layers[0].pmap.sites, {piece.wire_id for piece in pieces}
    return sum(1 for pad in {piece.dst for piece in pieces[:-1]} if pad in site
               and all(w in mine for layer in ctx.layers for e in layer.pmap.sites[pad].hole for w in layer.state.gate_order[e]))


def _replan(ctx: Context, conn, was: float, most: int, margin: float) -> bool:
    """Plans one connection again, with at most ``most`` new vias (as many as
    it goes through now, its own or its net's: it is given no more), and keeps the new plan if,
    once it is in, the connection is better off by ``margin``: less weighted copper,
    counting each via it has to itself at ``via_worth``. So a via goes where a
    trace would do, a via of its own comes where the way round by one of its
    net's is longer than a via is worth, and a trace of its own goes where its
    net's copper would do. The connection is lifted for this; if no plan is
    better, or none fits, it is put back exactly."""
    worth = via_worth(ctx)
    was += worth * _own_vias(ctx, [ctx.conns[w] for w in conn.pieces]) - margin
    priced = was + sum(ctx.wire_copper(ctx.layers[p.layer], p.wire_id)
                       * (ctx.layers[p.layer].pmap.length_cost * ctx.board.layer_factor(conn.net_id, p.layer) - 1.0)
                       for p in ([ctx.conns[w] for w in conn.pieces] or [conn]) if p.layer is not None)
    lower_factor = min((layer.pmap.length_cost * ctx.board.layer_factor(conn.net_id, layer.index)
                        for layer in ctx.layers if ctx.board.can_route(conn.net_id, layer.index)), default=1.0)
    # As good as any route could be: the straight line, with the via its pads force. (Only for a
    # net of two pads: one of more may do better still, since beside its own copper a trace is free.)
    if conn.net_id in ctx.pairs and conn.air_len * lower_factor + (0.0 if conn.layers else worth) >= priced:
        return False

    def better(pieces) -> bool:
        """Asked by ``commit`` with the plan in: is it what it promised, and is no gate over-full?"""
        copper = sum(ctx.wire_copper(ctx.layers[piece.layer], piece.wire_id) * ctx.layers[piece.layer].pmap.length_cost
                     * ctx.board.layer_factor(conn.net_id, piece.layer) for piece in pieces)
        return copper + worth * _own_vias(ctx, pieces) < priced and not any(layer.state.overflowed_gates() for layer in ctx.layers)

    # What it has now at the search's prices: its copper on a layer made dear costs it more (``CostParams.layer_cost``).
    saved = ctx.lift(conn)
    # With the fewest vias first: the search's cheapest plan is not always the
    # one that does best once it is in, and a plan without a via is the one wanted.
    for vias in range(most + 1):
        struck, through = [], True
        for _ in range(3):  # what does not fit as planned is struck out, and the plan made again (``path.place``)
            plan = find(ctx, conn, bound=math.inf if ctx.board.native_easyeda else priced, struck=struck, hard_cap=True, congestion=False, max_vias=vias, via_cost=worth, through=through)
            if plan is None or not _planned(ctx, plan, worth, conn.net_id) + worth * len(plan.vias) < priced:
                break  # Compare physical copper separately from search penalties.
            if ctx.commit(conn, plan, within=better if plan.joints else None):
                return True
            struck += plan.vias
            through = through and bool(plan.vias)
    ctx.put_back(conn, saved)
    return False
