"""Phase 1: choose one candidate per connection for all connections at once (section 10)."""
import random

from weaveengine.plan.candidates import Candidate
from weaveengine.plan.comp_star import ordered
from weaveengine.plan.context import Context
from weaveengine.topo.runs import cross_count


def select(ctx: Context, cands: dict[int, list[Candidate]]) -> dict[int, int]:
    """Iterated conditional modes with random restarts. Returns wire id -> candidate index."""
    params = ctx.params
    ids = ordered(ctx, (w for w, cs in cands.items() if cs))
    from weaveengine.plan import coordinator37
    coordinated = coordinator37.enabled(ctx)
    if not ids:
        if coordinated and ctx.unrouted:
            return coordinator37.prepare(ctx, cands, max(l.pmap.num_edges for l in ctx.layers), {})
        return {}
    from weaveengine.plan.residual import scores
    costs = None if coordinated else scores(ctx, cands, ids)
    rng = random.Random(ctx.seed)

    # Sparse conflict table between candidates of different connections that share a gate.
    by_gate: dict[tuple[int, int], list[tuple[int, int]]] = {}
    for w in ids:
        for ci, c in enumerate(cands[w]):
            for g in c.path.gates:
                by_gate.setdefault((c.layer, g), []).append((w, ci))
    conflict: dict[tuple[int, int], dict[tuple[int, int], int]] = {}
    seen: set[tuple] = set()
    for users in by_gate.values():
        for i, a in enumerate(users):
            for b in users[i + 1:]:
                if a[0] == b[0] or (a, b) in seen:
                    continue
                seen.add((a, b))
                ca, cb = cands[a[0]][a[1]], cands[b[0]][b[1]]
                n = cross_count(ctx.layers[ca.layer].pmap, ca.path, cb.path)
                if n:
                    conflict.setdefault(a, {})[b] = n
                    conflict.setdefault(b, {})[a] = n

    if (getattr(ctx.board, "native_easyeda", False) and getattr(ctx.options, "repulsao_modelo03", False)
            and getattr(ctx.options, "repulsao_paralelismo", 0) > 0 and len(ids) > 1):
        from weaveengine._core import corridor_pairs
        rows = [((w, i), ctx.conns[w].net_id, c.layer,
                 [(g, ctx.layers[c.layer].pmap.edge_mid_list[g]) for g in c.path.gates])
                for w in ids for i, c in enumerate(cands[w])]
        pairs = corridor_pairs(rows, ctx.board.rules.pitch)
        ctx.work_metrics.update(corridor_pairs20=len(pairs),
                                corridor_inversions20=sum(inv for _, _, inv, _ in pairs))
        for a, b, _, penalty in pairs:
            value = conflict.get(a, {}).get(b, 0) + ctx.options.repulsao_paralelismo * penalty
            conflict.setdefault(a, {})[b] = conflict.setdefault(b, {})[a] = value
        del rows, pairs

    # Gates as one number over all layers, and what each holds before this selection.
    width = max(layer.pmap.num_edges for layer in ctx.layers)
    if coordinated:
        # One owner for forecast reservations and candidate choice, with no
        # second ICM, bus assignment or reserve21 overwriting its decisions.
        return coordinator37.prepare(ctx, cands, width, conflict)
    held = [x for layer in ctx.layers for x in layer.state.load[:layer.pmap.num_edges].tolist() + [0.0] * (width - layer.pmap.num_edges)]
    cap = [x for layer in ctx.layers for x in layer.state.cap[:layer.pmap.num_edges].tolist() + [0.0] * (width - layer.pmap.num_edges)]
    keys = {w: [[c.layer * width + g for g in c.path.gates] for c in cands[w]] for w in ids}
    weight = {w: ctx.conns[w].weight for w in ids}
    if (getattr(ctx.board, "native_easyeda", False) and getattr(ctx.options, "fluxo_residual", False)
            and len(ids) > 1):
        from weaveengine._core import reserve21
        prices, exits, gates = reserve21([keys[w] for w in ids], [costs[w] for w in ids],
                                       [weight[w] for w in ids], cap, held, params.lambda_conf)
        ctx.work_metrics.update(escape_reservations21=exits, corridor_gates21=gates)
        for w, row in zip(ids, prices):
            for ci, extra in enumerate(row):
                costs[w][ci] += extra
        del prices
    no_conflict: dict = {}

    marginal_excess = None
    if getattr(ctx.options, "icm_marginal", False) and ctx.board.native_easyeda:
        from weaveengine._core import marginal_excess

    def marginal(w: int, ci: int, sel: dict[int, int], load: dict) -> float:
        crossings = sum(n for (w2, cj), n in conflict.get((w, ci), no_conflict).items() if sel.get(w2) == cj)
        overflow, mine = 0.0, weight[w]
        for key in keys[w][ci]:
            if marginal_excess is not None:
                overflow += marginal_excess(held[key] + load.get(key, 0.0), mine, cap[key])
                continue
            over = held[key] + load.get(key, 0.0) + mine - cap[key]
            if over > 1e-9:
                overflow += over
        return costs[w][ci] + params.lambda_conf * (crossings + overflow)

    def run(sel: dict[int, int]) -> float:
        load: dict[int, float] = {}
        for w, ci in sel.items():
            for key in keys[w][ci]:
                load[key] = load.get(key, 0.0) + weight[w]
        for _ in range(30):
            changed = False
            visit = ids[:]
            if getattr(ctx, "comp_star_rank", None) is None:
                rng.shuffle(visit)
            for w in visit:
                for key in keys[w][sel[w]]:
                    load[key] -= weight[w]
                best = min(range(len(cands[w])), key=lambda ci: marginal(w, ci, sel, load))
                changed |= best != sel[w]
                sel[w] = best
                for key in keys[w][best]:
                    load[key] = load.get(key, 0.0) + weight[w]
            if not changed:
                break
        # Objective: single scores + pairwise crossings (each pair once) + overflow.
        total = sum(costs[w][ci] for w, ci in sel.items())
        pair = sum(n for a, row in conflict.items() if sel[a[0]] == a[1]
                   for b, n in row.items() if sel[b[0]] == b[1]) / 2
        over = sum(max(0.0, held[key] + n - cap[key]) for key, n in load.items())
        return total + params.lambda_conf * (pair + over)

    best_sel, best_cost = None, None
    for restart in range(params.restarts + 1):
        sel = {w: 0 for w in ids} if restart == 0 else {w: rng.randrange(len(cands[w])) for w in ids}
        cost = run(sel)
        if best_cost is None or cost < best_cost:
            best_sel, best_cost = dict(sel), cost
    if (getattr(ctx.board, "native_easyeda", False) and len(ids) > 1
            and getattr(ctx.options, "global_selection", False)):
        from weaveengine.plan.buses28 import plan
        return plan(ctx, ids, cands, keys, costs, best_sel, conflict, cap, held, width)
    return best_sel
