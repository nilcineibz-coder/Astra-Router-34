"""Model 14. Bind live candidates, the native scorer and the existing rollback/DRC."""
from weaveengine.plan.comp_star import ordered
from weaveengine.topo.effort import search_effort, SearchDeferred


def enabled(ctx):
    return ctx.board.native_easyeda and getattr(ctx.options, "geometria_incremental", False)


def choose(ctx, w, candidates, chosen):
    from weaveengine._core import incremental_choice
    from weaveengine.plan.residual import charge

    def row(c):
        layer = ctx.layers[c.layer]
        state, mid = layer.state, layer.pmap.edge_mid_list
        cap, load, queues = state.cap, state.load, state.gate_order
        base = c.score
        if getattr(ctx, "_flow", None) is not None:
            base += charge(ctx, w, c)
        return base, [(mid[g], cap[g], load[g], list(queues[g]))
                      for g in c.path.gates]

    index = next(i for i, c in enumerate(candidates) if c is chosen)
    from weaveengine.plan.buses28 import guidance
    pick = incremental_choice(index, [row(c) for c in candidates], ctx.conns[w].weight,
                              ctx.board.rules.pitch, guidance(ctx, w, chosen, index))
    return candidates[pick]


def _drawing(ctx):
    from weaveengine._core import Drawing
    from weaveengine.plan.ripup import _root
    from weaveengine.realize.relax import realize
    board = ctx.board_with_vias(reserve_regional=True)
    lines, faults = [], []
    for layer in ctx.layers:
        if ctx.late():
            raise SearchDeferred()
        if ctx.search_observer is not None:
            ctx.search_observer.check()
        paths, issues, _ = realize(layer.state, board)
        lines.extend(paths[w] for w in sorted(paths))
        faults.extend((layer.index, v.kind, [_root(ctx, w) if w in ctx.conns else w for w in v.wires],
                       v.required - v.distance) for v in issues)
    return Drawing(ctx.violations(), lines, sum(s.active for s in ctx.layers[0].pmap.sites.values()),
                   ctx.board.rules.pitch, faults)


def attempt(ctx, owners):
    """A bounded transaction. Reuse normal hard-cap placement including via checks."""
    from weaveengine.plan.path import find, place
    saved = ctx.snapshot()
    pending = set(ctx.unrouted)
    flags = {w: (ctx.conns[w].fails, ctx.conns[w].dead, ctx.conns[w].search_deferred,
                 ctx.conns[w].ordering_failed) for w in owners}
    keep = False
    try:
        before = _drawing(ctx)
        for w in owners:
            ctx.rip(w)
        ctx.rebuild_barrier()
        with search_effort(ctx.options.search_expansions):
            for w in owners:
                if ctx.late():
                    return False
                c = ctx.conns[w]
                if not place(ctx, c, find(ctx, c, hard_cap=True), hard_cap=True):
                    return False
        if ctx.unrouted == pending:
            keep = _drawing(ctx).improves(before) and not ctx.late()
        return keep
    except SearchDeferred:
        return False
    finally:
        if not keep:
            ctx.restore(saved)
            for w, values in flags.items():
                c = ctx.conns[w]
                c.fails, c.dead, c.search_deferred, c.ordering_failed = values
        ctx.rebuild_barrier()


def run(ctx):
    from weaveengine._core import incremental_group
    from weaveengine.plan.ripup import _root
    group = incremental_group(ctx.rounds, [
        (l.index, g, l.state.overflow(g), [_root(ctx, w) for w in l.state.gate_order[g]])
        for l in ctx.layers for g in l.state.overflowed_gates()])
    if not group or ctx.late():
        return False
    metrics = ctx.work_metrics
    metrics["incremental_trials"] = metrics.get("incremental_trials", 0) + 1
    accepted = attempt(ctx, ordered(ctx, group))
    metrics["incremental_accepted"] = metrics.get("incremental_accepted", 0) + int(accepted)
    return accepted
