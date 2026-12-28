"""Targeted MCP routing. Bind GEOS contacts, Rust editor and local topology
to the same whole-board acceptance test as the manual editor.
"""
from collections import Counter
from time import monotonic
from types import SimpleNamespace

import shapely as geo
from shapely.errors import GEOSException
from shapely.ops import nearest_points

from weaveengine import manual_session30
from weaveengine.execution import connection_counts
from weaveengine.manual30 import ManualEditor
from weaveengine.mcp_edits30 import _cells, _MAX_GRID_CELLS
from weaveengine.mcp_inspect30 import _json, _View
from weaveengine.plan import regional, signal_bridge
from weaveengine.topo.effort import SearchDeferred


def _anchors(src, dst):
    """Contacts are endpoints *inside* copper, including concave/rotated pads.
    Never shrink a pad in the design, the DRC oracle or the exported board.
    """
    yield "center", src.centre, dst.centre
    axis = geo.LineString((src.centre, dst.centre))
    for inset in (.03, .01, .001):
        a, b = (p.shape.buffer(-inset) for p in (src, dst))
        if a.is_empty or b.is_empty:
            continue
        hits = a.intersection(axis), b.intersection(axis)
        if not any(g.is_empty for g in hits):
            yield "axis", *(p.coords[0] for p in nearest_points(*hits))
        yield "boundary", *(p.coords[0] for p in nearest_points(a, b))


def _direct(editor, src, dst, layers, check, stats, budget):
    seen = set()
    for where, start, end in _anchors(src, dst):
        a, b = editor._check.xy(start), editor._check.xy(end)
        if a == b or (a, b) in seen:
            continue
        seen.add((a, b))
        if not (src.shape.covers(geo.Point(a)) and dst.shape.covers(geo.Point(b))):
            continue
        if _cells([a, b]) > budget:
            raise ValueError("Trecho fora do orçamento da grade local.")
        for layer in layers:
            for alternate, free in ((False, False), (True, False), (False, True)):
                check()
                stats["draws"] += 1
                trial = editor.draw(src.net_id, layer, a, b, alternate=alternate, free=free)
                if not trial.ok:
                    stats["blocked"][trial.reason] += 1
                    continue
                wire, path = next(iter(trial.paths.items()))
                if not editor.commit(trial):
                    raise ValueError("Prévia expirada durante o traçado.")
                return dict(method="direct", anchor=where, wire=wire, layer=layer, path=path,
                            action=dict(op="draw", net=src.net_id, layer=layer, start=a, end=b,
                                        alternate=alternate, free=free))
    return None


def _windows(board, src, dst):
    from weaveengine._core import adaptive_windows
    a, b = src.centre, dst.centre
    windows = adaptive_windows(a, b, board.outline.bounds, regional.PADDING,
                               regional.MAX_SPAN, board.rules.pitch)
    if windows:
        shapes = (geo.box(*bounds) for bounds in windows)
    else:
        # Long diagonals need a corridor rather than an unbounded rectangular map.
        line = geo.LineString((a, b))
        shapes = (line.buffer(regional.PADDING * k, quad_segs=3) for k in (1, 2, 4))
    for shape in shapes:
        for region in geo.get_parts(shape.intersection(board.outline)):
            if (region.geom_type == "Polygon" and region.area <= 4 * regional.MAX_SPAN**2
                    and region.covers(src.shape) and region.covers(dst.shape)):
                yield region


def _topology(cp, settings, src, dst, layer, check, stats):
    from weaveengine.session import _router_options
    from weaveengine.topo.costs import CostParams

    design, base, _, _ = cp
    board = base.board
    options = _router_options(design, settings)
    costs = settings.cost_overrides(board.layers)
    live = SimpleNamespace(options=options, params=CostParams(**costs))
    pair = src.net_id, src.pad_id, dst.pad_id
    fixed = None if layer is None else {pair: layer}
    first_pad = max((p.pad_id for p in (*board.pads, *base.vias)), default=-1) + 1
    for area in _windows(board, src, dst):
        for guide in ([False, True] if settings.recuperacao_local else [False]):
            check()
            live.options._harmonic_run = (stats, costs, guide)
            stats["windows"] += 1
            entered = stats["maps"]
            try:
                raw = regional._route_window(live, base, area, [pair], [], frozenset(), (),
                                             0, check, first_pad, fixed_layers=fixed)
            except (SearchDeferred, GEOSException) as exc:
                stats["blocked"][type(exc).__name__] += 1
                break
            if raw is None:
                if stats["maps"] == entered:
                    # _route_window returned before find(). The harmonic retry
                    # would construct the exact same inaccessible terminals.
                    stats["blocked"]["Um terminal não tem acesso aos portões do mapa local."] += 1
                    break
                stats["blocked"]["Busca local sem caminho realizável nesta janela."] += 1
                continue
            lines, vias, _, triangles, _ = raw
            if (not lines or (layer is not None and vias) or
                    len(vias) > min(2, settings.max_vias if settings.use_vias else 0) or
                    any(n != pair[0] or not board.can_route(n, at) or layer is not None and at != layer
                        for n, at, _, ends in lines) or any(v.net_id != pair[0] for v in vias)):
                continue
            # Preserve every original wire, lock, teardrop and via. No rip-up.
            draft = ManualEditor(*cp).result
            start = max([0, *draft.polylines, *draft.connections, *draft.wire_net]) + 1
            created = []
            for w, (n, at, path, ends) in enumerate(lines, start):
                draft.polylines[w] = list(path)
                draft.wire_net[w], draft.wire_layer[w], draft.wire_pads[w] = n, at, ends
                created.append(dict(wire=w, layer=at, points=len(path),
                                    path=path[:128], truncated=len(path) > 128))
            draft.vias.extend(vias)
            draft.board.pads.extend(vias)
            draft.stats["manual_vias"] = [*draft.stats.get("manual_vias", ()), *(v.pad_id for v in vias)]
            yield draft, dict(method="topology", guided=guide and bool(stats["guided"]),
                              bounds=area.bounds, triangles=triangles, tracks=created,
                              vias=[dict(pad_id=v.pad_id, center=v.centre) for v in vias])


def route_pending(checkpoint, settings, connection, *, layer=None, seconds=30, strategy="auto"):
    original = checkpoint[1]
    if type(seconds) is not int or not 1 <= seconds <= 60 or strategy not in ("auto", "direct", "topology"):
        raise ValueError("Use auto, direct ou topology, com 1 a 60 segundos.")
    if type(connection) is list:
        if strategy != "direct" or not 1 <= len(connection) <= 12:
            raise ValueError("O lote exige direct e de 1 a 12 pendências.")
        ids = connection
    else:
        ids = [connection]
    if (any(type(i) is not int or i not in original.unrouted for i in ids)
            or len(set(ids)) != len(ids)):
        raise ValueError("Use IDs distintos de pending nesta revisão.")
    if (not original.board.native_easyeda or original.native_proof is not None or
            settings.native_plane_validation or settings.ignore_keepouts or original.violations or
            original.stats.get("native_validation_required") or not original.stats.get("final_drc_ok")
            or not original.stats.get("final_accepted")):
        raise ValueError("Use uma placa EasyEDA validada internamente, com todas as restrições ativas.")
    view = _View(checkpoint, layer=layer)
    targets = []
    for i in ids:
        c = original.connections[i]
        src, dst = view.pins[c.src], view.pins[c.dst]
        layers = view.allowed(c.net_id)
        if c.net_id < 0 or src.net_id != c.net_id or dst.net_id != c.net_id:
            raise ValueError("Terminais incompatíveis com a rede.")
        if layer is not None:
            if layer not in layers or not (src.on(layer) and dst.on(layer)):
                raise ValueError("A camada precisa ser permitida e alcançar os dois terminais.")
            layers = [layer]
        common = [at for at in layers if src.on(at) and dst.on(at)]
        common.sort(key=lambda at: (settings.layer_cost.get(view.layers[at], 1.), at))
        targets.append((i, src, dst, common))
    witnesses = [(a.net_id, a.pad_id, b.pad_id) for _, a, b, _ in targets]
    prior = original.stats["checkpoint_pad_groups"]
    before, total = connection_counts(prior)
    stats = dict(draws=0, windows=0, maps=0, solves=0, guided=0, iterations=0,
                 links=0, field_seconds=0., blocked=Counter(), audits=0, audit_seconds=0.)
    report = dict(connection=connection, strategy=strategy, layer=layer, seconds=seconds,
                  targets=[dict(id=i, net=a.net_id, name=view.names.get(a.net_id), src=a.pad_id,
                                dst=b.pad_id, pads=[a.name, b.name]) for i, a, b, _ in targets],
                  before=before, total=total, stats=stats)
    start = monotonic()

    def check():
        if monotonic() - start - stats["audit_seconds"] >= seconds:
            raise regional.Expired()

    def finish(status, checked=None):
        report.update(status=status, elapsed_seconds=monotonic() - start)
        stats["blocked"] = dict(stats["blocked"].most_common(8))
        return checked, _json(report)

    def accept(draft, routes):
        stats["audits"] += 1
        tick = monotonic()
        try:
            checked = manual_session30.validate(checkpoint, draft, prior=prior)
        except ValueError as exc:
            stats["blocked"][str(exc)[:320]] += 1
            return None
        finally:
            stats["audit_seconds"] += monotonic() - tick
        r = checked[1]
        groups = r.stats["checkpoint_pad_groups"]
        after, count = connection_counts(groups)
        if count != total or after <= before or not signal_bridge.witnessed(witnesses, groups):
            stats["blocked"]["A conexão solicitada não foi comprovada."] += 1
            return None
        report.update(after=after, delta=after-before, routes=routes, drc_ok=True)
        return checked

    try:
        if strategy != "topology":
            editor = ManualEditor(*checkpoint)
            routes, budget = [], _MAX_GRID_CELLS
            for i, src, dst, common in targets:
                route = _direct(editor, src, dst, common, check, stats, budget)
                if not route:
                    report["blocked_connection"] = i
                    break
                budget -= _cells(route["path"])
                routes.append(route)
            else:
                checked = accept(editor.result, routes)
                if checked is not None:
                    return finish("connected", checked)
        if strategy != "direct":
            _, src, dst, _ = targets[0]
            for draft, route in _topology(checkpoint, settings, src, dst, layer, check, stats):
                checked = accept(draft, [route])
                if checked is not None:
                    report.pop("blocked_connection", None)
                    return finish("connected", checked)
                if stats["audits"] >= 2:
                    return finish("rejected")
    except regional.Expired:
        return finish("timeout")
    return finish("rejected" if stats["audits"] else "no_candidate")
