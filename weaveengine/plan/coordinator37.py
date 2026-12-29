"""Bridge between the native group planner and the existing topology.

All gate sequences are advisory. The live state and the DRC remain authoritative.
"""
import os
import time


def enabled(ctx):
    return (getattr(ctx.options, "coordenacao37", False)
            and ctx.options.global_selection and getattr(ctx.board, "native_easyeda", False))


def prepare(ctx, candidates, width, conflicts):
    from weaveengine._core import Coordinator37

    owners = {pad: part for part in ctx.board.components for pad in part.pads}
    positions = {pad.pad_id: pad.centre for pad in ctx.board.pads}

    def terminal(pad):
        x, y = positions[pad] if pad in positions else ctx.pad_centre(pad)
        part = owners.get(pad)
        if part is None:
            return pad, "", x, y, x, y
        return pad, str(part.reference), x, y, part.x, part.y

    rows = []
    for w in sorted(ctx.unrouted):
        conn = ctx.conns[w]
        alternatives = [(c.score, c.gates38 if hasattr(c, 'gates38') else [width * c.layer + g for g in c.path.gates])
                        for c in candidates.get(w, ())]
        rows.append((w, conn.net_id, conn.weight, terminal(conn.src), terminal(conn.dst),
                     alternatives, None))
    pairs = [(a, i, b, j, v) for (a, i), row in conflicts.items()
             for (b, j), v in row.items() if a < b]
    ctx._coordinator37 = Coordinator37(rows, pairs, width, ctx.board.rules.pitch, ctx.params.lambda_conf)
    ctx._groups37 = {}
    ctx.work_metrics.update(groups37=0, wires37=len(rows), conflicts37=len(pairs), planner_ms37=0)
    # The index becomes final only when the live capacity is read just before a group.
    return {}


def choose(ctx, pending, selection):
    now = time.monotonic()
    deadline = getattr(ctx.search_observer, "deadline", None)
    states = [(layer.state.cap, layer.state.load) for layer in ctx.layers]
    if getattr(ctx.options, "gestao38", False):
        if ctx.search_observer is not None:
            ctx.search_observer.check()
        choices, metrics = ctx._coordinator37.next_group(sorted(pending), states, 0, by_work=True)
    else:
        budget = 100 if deadline is None else min(100, max(0, int((deadline - now) * 1000)))
        choices, metrics = ctx._coordinator37.next_group(sorted(pending), states, budget)
    ids = [w for w, _ in choices]
    if not ids or len(ids) != len(set(ids)) or not pending.issuperset(ids):
        raise RuntimeError("Grupo inválido na coordenação topológica")
    work = ctx.work_metrics
    work["groups37"] += 1
    work["planner_ms37"] += round((time.monotonic() - now) * 1000, 3)
    for key, value in metrics.items():
        work[key + "37"] = work.get(key + "37", 0) + value
    for w, index in choices:
        ctx._groups37[w] = work["groups37"]
        if index is None:
            selection.pop(w, None)  # unrestricted topology, including changes of layer
        else:
            selection[w] = index
    if ctx.events is not None and (work["groups37"] % 16 == 1 or len(ids) == len(pending)):
        ctx.events(dict(type="coordination37", variant=ctx.variant, trabalhador=os.getpid(), pending=len(pending),
                        wires=ids, totals={k: v for k, v in work.items() if k.endswith("37")}))
    return ids


def retry_order(ctx, todo, ripped):
    # Keep blocked connections ahead of ripped ones. Within the same retry
    # class the existing stable ordering breaks ties inside a planned group.
    groups = getattr(ctx, "_groups37", None)
    if groups:
        todo.sort(key=lambda w: (w in ripped, -ctx.conns[w].fails, groups.get(w, float("inf"))))
