"""Translate board and map data for the native repulsion field."""
from contextlib import contextmanager
from contextvars import ContextVar
from time import perf_counter_ns

import numpy as np

from weaveengine.plan.islands import polygons

suspended = ContextVar("repulsion_suspended", default=False)


@contextmanager
def inactive():
    token = suspended.set(True)
    try:
        yield
    finally:
        suspended.reset(token)


def prepare(ctx):
    if not ctx.board.native_easyeda:
        return
    from weaveengine._core import build_field, repulsion_radius

    opts, board = ctx.options, ctx.board
    model03 = getattr(opts, "repulsao_modelo03", False)
    radius = repulsion_radius(opts.fanout_reach, opts.repulsao_alcance_mm)
    rules = board.rules
    dogbone = (rules.via_diameter, rules.apart(rules.via_clearance), rules.via_drill_pitch)
    components = [((c.x, c.y), c.pads) for c in board.components]
    synthetic = getattr(getattr(ctx, "plane_plan", None), "routing_only", ())
    pads = [(p, (p.pad_id, p.centre, [list(ring.coords) for shape in polygons(p.shape)
                                     for ring in (shape.exterior, *shape.interiors)]))
            for p in board.pads if not p.is_via and not p.fanout and p.pad_id not in synthetic]
    for layer in ctx.layers:
        if ctx.search_observer is not None:
            ctx.search_observer.check()
        pm = layer.pmap
        t0 = perf_counter_ns()
        edges = pm.edge_v[:pm.num_edges].astype(np.int64, copy=False)
        preview = [] if model03 and opts.repulsao_mostrar and ctx.events is not None else None
        field, ell, s95, gates, hot, cold = build_field(
            pm.vx[:pm.num_vertices], pm.vy[:pm.num_vertices],
            edges, pm.edge_t[:pm.num_edges].astype(np.int64, copy=False), pm.tri_e[:pm.num_triangles].astype(np.int64, copy=False),
            pm.edge_kind[:pm.num_edges].astype(np.int64, copy=False), [(*row, p.on(layer.index)) for p, row in pads], components,
            opts.repulsao_alcance_mm, opts.repulsao_base_pct / 100, dogbone, model03, preview,
            (opts.fanout_reach, rules.clearance, {p.pad_id:rules.drawn(p.net_id) for p,_ in pads if p.net_id>=0})
            if model03 and getattr(opts, "regional_recovery", False) and opts.narrow else None)
        pm._repulsion = field, ell, opts.repulsao_peso, radius
        pm._model03 = model03 and opts.repulsao_peso > 0
        if pm._model03:
            pm._parallel_weight = getattr(opts, "repulsao_paralelismo", 0.8)
            pm._model03_base = field
            pm._model03_fixed = [list(poly.exterior.coords) for o in board.obstacles
                                 if o.on(layer.index) and o.net_id >= 0 and not o.via
                                 for poly in polygons(o.shape)]
            _orient(layer)
        elapsed = (perf_counter_ns() - t0) / 1e6
        if ctx.events is not None:
            ctx.events(dict(type="repulsion_field", modelo="04" if model03 else "01", camada=layer.name, isencao_mm=radius, portoes=gates, s95=s95,
                            pct_acima_05=100*hot/max(gates,1), pct_abaixo_02=100*cold/max(gates,1),
                            tempo_ms=elapsed, memoria_kb=(field.nbytes+ell.nbytes+(field.nbytes if pm._model03 else 0))/1024))
            if opts.repulsao_mostrar:
                from weaveengine._core import repulsion_heat
                ctx.events(dict(type="repulsion_heat", layer=layer.index,
                                bins=preview[0] if preview else repulsion_heat(field, edges, pm.vx, pm.vy)))


def _orient(layer):
    from weaveengine._core import model03_flow
    pm = layer.pmap
    _, ell, weight, radius = pm._repulsion
    n = pm.num_edges
    flow = model03_flow(pm._model03_base, pm.vx, pm.vy, pm.edge_v[:n].astype(np.int64, copy=False),
                        pm.edge_kind[:n].astype(np.int64, copy=False), pm.edge_mid[:n],
                        [layer.paths[w].gates for w in sorted(layer.paths)], pm._model03_fixed, weight, pm._parallel_weight)
    pm._repulsion = flow, ell, weight, radius


def refresh(ctx):
    for layer in ctx.layers:
        if getattr(layer.pmap, "_model03", False):
            _orient(layer)


def search_cost(pmap, penalty, src, dst, target, origin):
    from weaveengine._core import gate_cost
    field, ell, weight, exemption = pmap._repulsion
    ends = [point for point in (pmap.pad_centre.get(src, origin), pmap.pad_centre.get(dst, target))
            if point is not None]
    return gate_cost(field, ell, pmap.edge_mid[:pmap.num_edges], pmap.edge_kind[:pmap.num_edges].astype(np.int64, copy=False),
                     weight, ends, exemption, penalty)


def round_metrics(ctx):
    from weaveengine._core import repulsion_round
    measured = []
    roots = set()
    for layer in ctx.layers:
        pm = layer.pmap
        if not hasattr(pm, "_repulsion"):
            continue
        field, ell, weight, exemption = pm._repulsion
        rows = []
        for wire, path in layer.paths.items():
            conn = ctx.conns[wire]
            root = ctx.conns[conn.parent] if conn.parent is not None else conn
            roots.add(root.wire_id)
            rows.append((path.gates, [ctx.pad_centre(root.src), ctx.pad_centre(root.dst)]))
        measured.append(repulsion_round(field, ell, pm.edge_mid[:pm.num_edges], rows, weight, exemption))
    if measured:
        total, cold, paid = map(sum, zip(*measured))
        return dict(frac_comprimento_estradas=cold/total if total else 0.,
                    repulsao_media=paid/len(roots) if roots else 0.)
    return {}
