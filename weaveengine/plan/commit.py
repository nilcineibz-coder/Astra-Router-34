"""Phase 2: commit in regret order (section 10)."""
import math
from dataclasses import dataclass

from weaveengine import parallel
from weaveengine.plan import residual
from weaveengine.plan import layer_balance, pressure
from weaveengine.plan.candidates import Candidate, best_route, replay
from weaveengine.plan.comp_star import ordered
from weaveengine.plan.context import Context
from weaveengine.plan.path import Path, place
from weaveengine.topo.search import Route, route
from weaveengine.topo.effort import SearchDeferred, search_effort


@dataclass(frozen=True)
class DeferredRoute:
    """An incomplete attempt; the connection remains eligible for retry."""
    pass


def _commit_order(ctx, pending, regrets):
    wires = ordered(ctx, pending, key=lambda w: (-regrets[w], w))
    priority = getattr(ctx, "priority_plane_wires", ())
    if priority:
        ranks = ctx.comp_star_rank if ctx.connection_order == "comp_star_v2" else None
        wires.sort(key=lambda w: (ranks[w].band if ranks is not None else 0, w not in priority))
    return wires


def commit_all(ctx: Context, cands: dict[int, list[Candidate]], selection: dict[int, int]) -> list[int]:
    """Commits every unrouted connection it can. Returns the wire ids that failed."""
    params = ctx.params
    pending = set(ctx.unrouted)
    coordinated = getattr(ctx, "_coordinator37", None) is not None
    users: dict[tuple[int, int], set[int]] = {}  # (layer, gate) -> connections whose candidates use it
    for w in (() if coordinated else pending):
        for c in cands.get(w, []):
            for g in c.path.gates:
                users.setdefault((c.layer, g), set()).add(w)

    def current_cost(c: Candidate) -> float:
        state = ctx.layers[c.layer].state
        over = sum(1 for g in c.path.gates if state.load[g] + c.route_weight - state.cap[g] > 1e-9)
        return c.score + params.pres_fac * over

    def regret(w: int) -> float:
        if ctx.connection_order == "comp_star":
            return 0.0
        if not ctx.options.regret_order:
            return -ctx.conns[w].air_len  # shortest first
        costs = sorted(current_cost(c) for c in cands.get(w, []))
        if not costs:
            return -math.inf              # nothing to lose: route last
        if len(costs) == 1:
            return math.inf               # only one option: route first
        return costs[1] - costs[0]

    regrets = {} if coordinated else {w: regret(w) for w in pending}
    failed: list[int] = []
    total = len(pending)
    size = max(1, params.batch)
    retries, deferred, attempts, placed = 0, set(), {}, 0
    ctx._attempt_effort = {}
    forecast_at = 64
    flow_at = 64
    while pending:  # (not stopped by the time limit: one search per connection is the quickest way to a first routing)
        if ctx.search_observer is not None:
            ctx.search_observer.check()
        if getattr(ctx, "_flow", None) is not None and total - len(pending) >= forecast_at:
            residual.refresh(ctx)
            forecast_at += 64
        if placed >= flow_at and getattr(ctx.options, "repulsao_modelo03", False):
            from weaveengine.plan.repulsion import refresh
            refresh(ctx)
            flow_at = placed + 64
        # The next batch in regret order, placed against one snapshot in parallel.
        if coordinated:
            from weaveengine.plan.coordinator37 import choose
            chunk = choose(ctx, pending, selection)
        else:
            chunk = _commit_order(ctx, pending, regrets)[:size]
        pending.difference_update(chunk)
        for w in chunk:
            ctx._attempt_effort[w] = ctx.options.search_expansions * (4 ** attempts.get(w, 0))
        routes = parallel.run(_place_task, (ctx, cands, selection), chunk, ctx.workers)
        dirty: set[int] = set()
        for i, (w, r) in enumerate(zip(chunk, routes)):
            conn = ctx.conns[w]
            try:
                with search_effort(ctx._attempt_effort[w]):
                    if isinstance(r, DeferredRoute):
                        raise SearchDeferred()
                    if r is not None and i > 0:
                        r = replay(ctx, conn, r) or _place_task((ctx, cands, selection), w)
                        if isinstance(r, DeferredRoute):
                            raise SearchDeferred()
                    committed = place(ctx, conn, r)
            except SearchDeferred:
                deferred.add(w)
                attempts[w] = attempts.get(w, 0) + 1
                conn.fails = max(conn.fails, attempts[w])
                ctx.work_metrics["deferred_searches"] += 1
                continue
            if not committed:
                if ctx.connection_order == "comp_star_v2":
                    conn.ordering_failed = True
                failed.append(w)
                continue
            placed += 1
            # Only the legacy order uses "dirty". The planner reads current
            # occupancy directly at the start of each subsequent group.
            if not coordinated and (getattr(ctx, "_escape_gates", None) or pressure.enabled(ctx) or layer_balance.enabled(ctx)
                    or w in getattr(ctx, "_bridges33", {})):
                for ident in conn.pieces or (w,):
                    li = ctx.conns[ident].layer
                    for g in ctx.layers[li].paths[ident].gates:
                        dirty |= users.get((li, g), set())
            elif not coordinated:
                for piece in r.routes:
                    for g in piece.gates:
                        dirty |= users.get((piece.layer, g), set())
            if ctx.search_observer is not None:
                ctx.search_observer(ctx, "commit")
        for d in dirty & pending:  # only regrets touched by these commits
            regrets[d] = regret(d)
        ctx.report("commit", total - len(pending), total)
        if ctx.options.ripup and placed >= ctx.options.repair_batch and ctx.violations() >= ctx.options.repair_batch:
            from weaveengine.plan.ripup import repair_congested
            repair_congested(ctx)
            placed = 0
            regrets = {} if coordinated else {w: regret(w) for w in pending | deferred}
        if not pending and deferred:
            if retries < ctx.options.search_retry_passes:
                pending, deferred = deferred, set()
                regrets = {} if coordinated else {w: regret(w) for w in pending}
                retries += 1
            else:
                failed.extend(sorted(deferred))  # Phase 3 may retry; never mark dead.
                deferred.clear()
    return failed


def _place_task(shared, w: int) -> Path | None:
    ctx, cands, selection = shared
    chosen = cands[w][selection[w]] if w in selection and cands.get(w) else None
    independent = getattr(ctx, "_coordinator37", None) is None
    if chosen is not None and independent and getattr(ctx, "_flow", None) is not None:
        chosen = residual.reconsider(ctx, w, cands[w], selection[w])
    if chosen is not None and independent and len(cands[w]) > 1:
        from weaveengine.plan import incremental
        if incremental.enabled(ctx):
            chosen = incremental.choose(ctx, w, cands[w], chosen)
    if chosen is not None and not ctx.board.can_route(ctx.conns[w].net_id, chosen.layer):
        chosen = None
    try:
        with search_effort(ctx._attempt_effort[w]):
            found = _place(ctx, ctx.conns[w], chosen)
    except SearchDeferred:
        return DeferredRoute()
    if isinstance(found, Route):
        path = Path.on_one_layer(found)
        if chosen is not None and found.gates == chosen.route.gates:
            path.detour_reference = chosen.detour_reference
        return path
    return found


def _place(ctx: Context, conn, chosen: Candidate | None):
    params = ctx.params
    if chosen is not None:
        # 1. Replay the selected gate sequence through the feasibility rules.
        layer = ctx.layers[chosen.layer]
        pmap, state = layer.pmap, layer.state
        gates = set(chosen.path.gates)
        r = route(pmap, state, conn.src, conn.dst, params, mode="corridor", corridor=gates, weight=conn.weight, net=conn.net_id, forecast=residual.data(ctx, conn, layer),
                  length_factor=ctx.board.layer_factor(conn.net_id, chosen.layer))
        if r is not None:
            r.layer = chosen.layer
            return r
        # 2. Search a corridor around the candidate.
        wide: set[int] = set()
        for _, t, _, _ in chosen.route.steps[1:]:
            wide.update(pmap.tri_e_list[t])
            for n in pmap.tri_n[t].tolist():
                if n >= 0:
                    wide.update(pmap.tri_e_list[n])
        r = route(pmap, state, conn.src, conn.dst, params, mode="corridor", corridor=wide, weight=conn.weight, net=conn.net_id, forecast=residual.data(ctx, conn, layer),
                  length_factor=ctx.board.layer_factor(conn.net_id, chosen.layer))
        if r is not None:
            r.layer = chosen.layer
            return r
    # 3. Unrestricted search.
    return best_route(ctx, conn)
