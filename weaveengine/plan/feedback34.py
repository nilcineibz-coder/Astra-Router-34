"""Wire the worker-local DRC observations to the native search cost overlay."""
import sys

import numpy as np

from weaveengine._core import Feedback34


def _edge(pmap, gate):
    if 0 <= gate < pmap.num_edges:
        a, b = pmap.edge_v_list[gate]
        return pmap.edge_kind_list[gate], pmap.vxy[a], pmap.vxy[b]


def observe(ctx, violations):
    """Read candidate paths before sanitation. No live price changes here."""
    ctx.__dict__.pop("_pending34", None)
    if not ctx.board.native_easyeda:
        return
    paths, gates, rows = {}, {}, []
    for v in violations:
        layer = ctx.layers[v.layer]
        rows.append((v.layer, v.kind, v.at, v.distance, v.required, v.wires))
        for wire in v.wires:
            if (v.layer, wire) in paths or wire not in layer.paths or wire not in ctx.conns:
                continue
            route = layer.paths[wire].gates
            paths[v.layer, wire] = ctx.conns[wire].net_id, route
            for gate in route:
                if (v.layer, gate) not in gates:
                    edge = _edge(layer.pmap, gate)
                    if edge is not None:
                        gates[v.layer, gate] = edge
    ctx._pending34 = Feedback34.observe(ctx.board.rules.pitch, rows, paths, gates)


def apply(ctx):
    """Called after restore. Never publish the observations of an interrupted pass."""
    pending = ctx.__dict__.pop("_pending34", None)
    if pending is None or sys.exc_info()[0] is not None:
        return
    previous, memory = getattr(ctx, "_drc_memory34", (None, {}))
    live = {}
    for li, _, gate in memory.keys() | pending.keys():
        edge = _edge(ctx.layers[li].pmap, gate)
        if edge is not None:
            live[li, gate] = edge
    learned, costs, report = Feedback34.commit(
        ctx.rounds, ctx.board.rules.pitch, memory, pending, live, previous)
    ctx._drc_memory34 = ctx.rounds, learned
    for layer in ctx.layers:
        layer.state._feedback34 = costs.get(layer.index)
    observed, recurrent, priced, stale, size, peak = report
    if getattr(getattr(ctx, 'options', None), 'gestao38', False):
        ctx._recurring38 = bool(recurrent)
    if ctx.events is not None:
        ctx.events(dict(type="drc_feedback34", variant=ctx.variant, round=ctx.rounds,
                        observed=observed, recurrent=recurrent, priced=priced,
                        stale=stale, memory=size, peak_mm=peak))


def add_cost(pmap, state, net, pen, no_pen):
    """Use only the temporary A* cost vector, after repulsion and residual flow."""
    for source in (getattr(state, "_feedback34", None), getattr(state, "_tolls39", None)):
        rows = source and source.get(net)
        if not rows:
            continue
        if pen is no_pen:
            pen = np.zeros(pmap.num_edges)
        Feedback34.add(pen, rows, [_edge(pmap, gate) for gate, _, _ in rows])
    return pen
