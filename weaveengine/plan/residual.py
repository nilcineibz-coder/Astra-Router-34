"""Adapt existing candidates and live state arrays to the native flow forecast."""
import numpy as np


def arrays(pmap, state):
    return state.cap, state.load, pmap.edge_mid, pmap.edge_kind.astype(np.int64, copy=False)


def data(ctx, conn, layer):
    if (book := getattr(ctx, "_flow", None)) is not None:
        return book, conn.parent or conn.wire_id, layer.index


def register(book, conn, candidates, through=None):
    rows = [(c.route.cost, [(c.layer, c.path.gates)]) for c in candidates]
    if through is not None:
        rows.append((through.cost, [(r.layer, r.gates) for r in through.routes]))
    book.register(conn.wire_id, conn.weight, rows)


def refresh(ctx, *, probe=False):
    if (book := getattr(ctx, "_flow", None)) is None:
        return
    book.reset(sorted(ctx.unrouted))
    if probe:
        from weaveengine.plan.candidates import _generate_task
        from weaveengine.plan.path import find
        from weaveengine.topo.effort import search_effort, SearchDeferred
        for w in book.probes(ctx.rounds):
            if ctx.late():
                break
            if ctx.search_observer is not None:
                ctx.search_observer.check()
            conn = ctx.conns[w]
            options = _generate_task(ctx, w)
            multi = None
            if ctx.vias:
                try:
                    with search_effort(ctx.options.search_expansions):
                        multi = find(ctx, conn)
                except SearchDeferred:
                    pass
            if options or multi is not None:
                register(book, conn, options, multi)
                ctx.work_metrics["flow_resampled"] = ctx.work_metrics.get("flow_resampled", 0) + 1
    values = book.refresh([arrays(l.pmap, l.state) for l in ctx.layers])
    ctx.work_metrics.update(zip(("flow_wires", "flow_paths", "flow_gates", "flow_mandatory_pairs",
                                 "flow_predicted_overloads"), values))
    ctx.work_metrics["flow_refreshes"] = ctx.work_metrics.get("flow_refreshes", 0) + 1


def prepare(ctx, candidates):
    from weaveengine._core import ResidualFlow
    from weaveengine.plan.candidates import _generate_task
    from weaveengine.plan.path import find
    from weaveengine.topo.effort import search_effort, SearchDeferred

    book = ResidualFlow(ctx.board.rules.pitch)
    for w in sorted(ctx.unrouted):
        if ctx.search_observer is not None:
            ctx.search_observer.check()
        if ctx.late():
            break
        conn = ctx.conns[w]
        options = candidates.get(w) if candidates is not None else None
        if options is None:
            options = _generate_task(ctx, w)
        multi = None
        if ctx.vias and not options:
            try:
                with search_effort(ctx.options.search_expansions):
                    multi = find(ctx, conn)
            except SearchDeferred:
                pass
        register(book, conn, options, multi)
    ctx._flow = book
    refresh(ctx)


def charge(ctx, w, c):
    state = ctx.layers[c.layer].state
    return ctx._flow.charge(w, c.layer, c.path.gates, state.cap, state.load)


def scores(ctx, cands, ids):
    def cost(w, c):
        if getattr(ctx, "_flow", None) is None:
            return c.score
        c.initial_flow = charge(ctx, w, c)
        return c.score + c.initial_flow
    return {w: [cost(w, c) for c in cands[w]] for w in ids}


def reconsider(ctx, w, candidates, chosen):
    rows = [(c.score, c.initial_flow, charge(ctx, w, c)) for c in candidates]
    return candidates[ctx._flow.reconsider(chosen, rows)]
