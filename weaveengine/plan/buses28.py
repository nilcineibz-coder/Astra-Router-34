"""Pass the native selector's candidates and the live routes to the Rust planner."""
from weaveengine import _core
from weaveengine.topo.planar_map import GATE


def _steps(layer, gates, keys):
    m = layer.pmap
    return [(key, m.edge_mid_list[g], m.edge_kind_list[g] == GATE)
            for g, key in zip(gates, keys, strict=True)]


def _record(ctx, event, values):
    ctx.work_metrics.update(values)
    if getattr(ctx, "events", None) is not None:
        ctx.events(dict(type=event, variant=ctx.variant, **values))


def plan(ctx, ids, cands, keys, costs, selection, conflict, cap, held, width):
    rank = {w: i for i, w in enumerate(ids)}
    charges = [((rank[w], i), (rank[v], j), value)
               for (w, i), row in conflict.items()
               for (v, j), value in row.items() if w < v]
    wires = []
    for w in ids:
        conn = ctx.conns[w]
        alternatives = [(costs[w][i], _steps(ctx.layers[c.layer], c.path.gates, keys[w][i]))
                        for i, c in enumerate(cands[w])]
        wires.append((w, conn.net_id, conn.weight, ctx.pad_centre(conn.src),
                      ctx.pad_centre(conn.dst), selection[w], alternatives))
    chosen, groups, stats = _core.plan28(wires, cap, held, charges, ctx.board.rules.pitch,
                                         ctx.params.lambda_conf)
    centres = {k: ctx.layers[k // width].pmap.edge_mid_list[k % width]
               for _, gates in groups for k in gates}
    ctx._buses28 = _core.signature28(groups, width, centres)
    result = dict(zip(ids, chosen, strict=True))
    ctx._bus_by_wire28 = {w: (layer, result[w], run) for members, layer, run in ctx._buses28
                          for w in members}
    _record(ctx, "corridors28", stats)
    return result


def guidance(ctx, w, chosen, index):
    item = getattr(ctx, "_bus_by_wire28", {}).get(w)
    if item is None or item[:2] != (chosen.layer, index):
        return None
    gates = chosen.path.gates
    return _steps(ctx.layers[chosen.layer], gates, gates), item[2]


def finish(ctx):
    paths = [(w, layer.index, _steps(layer, path.gates, path.gates))
             for layer in ctx.layers for w, path in layer.paths.items()
             if w in ctx._bus_by_wire28]
    stats = _core.bus_audit28(ctx._buses28, paths)
    del ctx._buses28, ctx._bus_by_wire28
    _record(ctx, "corridors_commit28", stats)
