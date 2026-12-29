"""Local, optional geometry review. Never publish a change from this module.

Use the same native score, reconstruction, handles and swept copper checks as
the router and manual editor. A region contains the complete width of each
eligible wire. No cutting across a window boundary and no automatic unlock.
"""
from collections import Counter
from math import hypot
from time import monotonic

from shapely.errors import GEOSException
from shapely.geometry import LineString

from weaveengine import _core, manual_session30
from weaveengine.execution import connection_counts
from weaveengine.manual30 import ManualEditor
from weaveengine.mcp_edits30 import _cells, _MAX_GRID_CELLS
from weaveengine.mcp_inspect30 import _View, _bounds, _json


def _scope(checkpoint, net, layer, box, wire):
    if box is not None and (not isinstance(box, (list, tuple)) or len(box) != 4 or
                            any(type(x) not in (int, float) or not -1e12 < x < 1e12 for x in box)
                            or box[0] >= box[2] or box[1] >= box[3]):
        raise ValueError("Informe a região em mm [xmin, ymin, xmax, ymax].")
    view = _View(checkpoint, net=net, layer=layer, box=box)
    view.current_nets = {name.strip().casefold() for name in checkpoint[2].relaxamento_correntes}
    if wire is not None and (type(wire) is not int or wire not in view.result.polylines):
        raise ValueError("A trilha não pertence a esta revisão.")
    return view


def _inside(box, bounds):
    return box is None or (box[0] <= bounds[0] and box[1] <= bounds[1]
                           and box[2] >= bounds[2] and box[3] >= bounds[3])


def _metrics(points, pitch):
    # No via changes. Supply zero copper to get the native shape surcharge
    # independently of the length, so shortening cannot pay for worse bends.
    cost, m = _core.quality33([points], pitch, 0., 0, 0.)
    return dict(bends=int(m["bends"]), acute=int(m["acute"]),
                off_axis=round(m["off2_pct"] * m["segments"] / 100),
                length_mm=m["length_mm"], score=cost)


def _total(rows):
    rows = list(rows)
    return dict(wires=len(rows), **{k: sum(row[k] for row in rows)
                for k in ("bends", "acute", "off_axis", "length_mm", "score")})


def _meander(points):
    """Conservatively skip four regular alternating runs (square or bevelled).

    This is a warning about possible tuned length, not a recognition of the
    operator's electrical intent. Irregular protected runs still need locks.
    """
    runs = [(x1-x0, y1-y0) for (x0, y0), (x1, y1) in zip(points, points[1:])]
    for step in (2, 3, 4):
        for first in range(len(runs)-3*step):
            x, y = runs[first]
            length = hypot(x, y)
            if length and all(hypot(u-(-1)**j*x, v-(-1)**j*y) <= length*.15
                              for j, (u, v) in enumerate(runs[first+step:first+4*step:step], 1)):
                return True
    return False


def _inspect(view, wire):
    result = view.result
    issues, metrics = [], {}
    for w in sorted(result.polylines) if wire is None else (wire,):
        net, layer = result.wire_net[w], result.wire_layer[w]
        if ((view.net is not None and net != view.net) or
                (view.layer is not None and layer != view.layer)):
            continue
        points = result.polylines[w]
        if len(points) < 2:
            continue
        width, bounds = view.wire_geometry(w)
        if not _inside(view.box, bounds):
            continue
        m = metrics[w] = _metrics(points, view.board.rules.pitch)
        if not (m["bends"] or m["off_axis"]):
            continue
        blocked = ""
        if w in view.locked:
            blocked = "Trilha fixa ou bloqueada"
        elif net in view.board.plane_nets or view.names.get(net, "").strip().casefold() in view.current_nets:
            blocked = "Rede de plano ou com corrente especificada"
        elif result.teardrops.get(w):
            blocked = "Gotas de cobre protegidas"
        elif net < 0 or not view.board.can_route(net, layer):
            blocked = "Rede ou camada protegida"
        elif len(points) <= 2:
            blocked = "Segmento reto entre terminais"
        elif len(points) > 2048:
            blocked = "Trilha extensa demais para a revisão interativa"
        elif _meander(points):
            blocked = "Possível meandro de ajuste de comprimento"
        reasons = []
        if m["acute"]:
            reasons.append(f"Ângulos agudos {m['acute']}")
        if m["bends"]:
            reasons.append(f"Curvas {m['bends']}")
        if m["off_axis"]:
            reasons.append(f"Trechos fora dos eixos {m['off_axis']}")
        x, y, u, v = bounds
        issues.append(dict(wire=w, **view.net_fields(net), layer=layer, layer_name=view.layers[layer],
                           center=[(x+u)/2, (y+v)/2], bounds=bounds, width_mm=width,
                           reason=" · ".join(reasons), editable=not blocked, protected_reason=blocked,
                           **m))
    issues.sort(key=lambda row: (not row["editable"], -row["score"], row["wire"]))
    return issues, metrics


def review(checkpoint, *, net=None, layer=None, box=None, limit=20):
    """Rank trace irregularities, not electrical failures. All IDs are revision-local."""
    if type(limit) is not int or not 1 <= limit <= 100:
        raise ValueError("Use de 1 a 100 resultados na revisão estética.")
    view = _scope(checkpoint, net, layer, box, None)
    issues, metrics = _inspect(view, None)
    return _json(dict(units="mm", scope=dict(net=view.net, layer=layer, box=box),
                      metrics=_total(metrics.values()), total=len(issues),
                      editable=sum(item["editable"] for item in issues),
                      issues=issues[:limit], truncated=len(issues) > limit,
                      note="Trilhas inteiras na região. Desvios acima de 2° em relação a 0°, "
                           "45° ou 90° são indicações estéticas, não erros de DRC. "
                           "Fixe previamente meandros e trilhas com requisitos especiais."))


def _improves(old, new):
    return (new["score"] < old["score"] - 1e-8 and new["length_mm"] <= old["length_mm"] + 1e-9
            and all(new[k] <= old[k] for k in ("acute", "bends", "off_axis")))


def _choices(editor, row, box, deadline):
    """Prefer fixed-to-fixed shortcuts. In tight spaces also try single corners."""
    wire = row["wire"]
    path = editor.result.polylines[wire]
    handles = editor.handle_states(wire)
    anchors = [i for i, flag in enumerate(handles) if flag]
    spans = [(a, b) for a, b in zip(anchors, anchors[1:]) if b > a + 1]
    check = editor._check
    shape = check.entries[("trace", wire)]
    pitch = editor.rules.pitch

    def candidates():
        for a, b in spans[:8]:
            if monotonic() >= deadline:
                return
            area = LineString(path[a:b+1])
            bounds = [item.shape.bounds for item in check.nearby(row["layer"], area, 3. + check.max_gap)
                      if item.keepout or item.net != row["net"]]
            yield from _core.manual_rebuild(path, a, b, shape.width, max(check.clearance, shape.clearance),
                                            bounds, 1. / check.factor, 12)
        for i, fixed in enumerate(handles[:96]):
            if not fixed:
                yield _core.edit307_remove(path, i, "45")

    # Rank the small native alternatives before doing expensive sweep checks.
    ranked = {}
    for trial in candidates():
        if monotonic() >= deadline:
            break
        if not trial or not _inside(box, _bounds(trial, shape.width / 2)):
            continue
        m = _metrics(trial, pitch)
        if _improves(row, m):
            ranked[tuple(trial)] = m["score"]
    for points in sorted(ranked, key=lambda p: (ranked[p], p))[:16]:
        if monotonic() >= deadline:
            break
        yield points


def _signature(groups):
    return {net: sorted(sorted(ids) for ids in parts) for net, parts in groups.items()}


def optimize(checkpoint, *, wire=None, net=None, layer=None, box=None, seconds=15, limit=5,
             cancelled=None, progress=None):
    """Return only a fully checked private proposal. Final validation runs to completion."""
    if type(limit) is not int or not 1 <= limit <= 20 or type(seconds) is not int or not 1 <= seconds <= 60:
        raise ValueError("Use de 1 a 20 trilhas e de 1 a 60 segundos.")
    view = _scope(checkpoint, net, layer, box, wire)
    result = view.result
    if (not view.board.native_easyeda or checkpoint[2].ignore_keepouts
            or checkpoint[2].native_plane_validation or result.native_proof
            or result.stats.get("native_validation_required") or result.violations
            or not result.stats.get("final_accepted", True) or not result.stats.get("final_drc_ok", True)):
        raise ValueError("É preciso um checkpoint EasyEDA validado com todas as restrições ativas.")
    start = monotonic()
    deadline = start + seconds
    issues, metrics = _inspect(view, wire)
    if wire is not None and wire not in metrics:
        raise ValueError("A trilha deve estar inteira na região, rede e camada selecionadas.")
    before = _total(metrics.values())
    valid, total = connection_counts(view.groups)
    report = dict(scope=dict(wire=wire, net=view.net, layer=layer, box=box),
                  before=before, after=before, changed=[], attempted=0, trials=0, drc_ok=None,
                  routed=valid, connections=total, vias=len(result.vias), audit_seconds=0.)
    blocked = Counter()

    def finish(status, reason, checked=None):
        report.update(status=status, reason=reason, blocked=dict(blocked.most_common(6)),
                      elapsed_seconds=monotonic()-start)
        return checked, _json(report)

    def stopped():
        return cancelled is not None and cancelled()

    def notify(action, wire=None):
        if progress is not None:
            progress(dict(phase="quality", action=action, wire=wire, tried=report["attempted"],
                          candidates=report["trials"], provisional=len(changed), limit=limit))

    changed = []
    if stopped():
        return finish("stopped", "Revisão interrompida antes de alterar a geometria.")
    if not issues or not issues[0]["editable"]:
        return finish("unchanged", issues[0]["protected_reason"] if issues else "Sem ajuste local indicado.")
    notify("index")
    editor = ManualEditor(*checkpoint)
    budget = _MAX_GRID_CELLS
    for row in issues:
        if not row["editable"] or len(changed) >= limit or stopped() or monotonic() >= deadline:
            break
        w = row["wire"]
        report["attempted"] += 1
        if report["attempted"] == 1 or report["attempted"] % 25 == 0:
            notify("try", w)
        try:
            for trial in _choices(editor, row, box, deadline):
                if stopped():
                    break
                cells = _cells(trial)
                if cells > budget:
                    blocked["Limite do mapa local"] += 1
                    break
                report["trials"] += 1
                preview = editor._checked_paths([([(w, trial)], "")], "Geometria protegida")
                if preview.ok and editor.commit(preview):
                    changed.append(w)
                    budget -= cells
                    notify("preview", w)
                    break
                blocked[preview.reason[:240]] += 1
        except GEOSException:
            # A failed spatial check cannot be treated as permission to edit.
            return finish("rejected", "Falha na verificação geométrica. Lote descartado.")
    if stopped():
        return finish("stopped", "Revisão interrompida. Ajustes não validados descartados.")
    if not changed:
        if monotonic() >= deadline:
            return finish("timeout", "Tempo da tentativa esgotado antes de obter uma melhoria.")
        return finish("unchanged", "Sem melhoria que preserve os contatos e as folgas.")
    notify("audit")
    tick = monotonic()
    try:
        checked = manual_session30.validate(checkpoint, editor.result, prior=view.groups)
    except (ValueError, GEOSException) as exc:
        report["audit_seconds"] = monotonic() - tick
        report["drc_ok"] = False
        return finish("rejected", str(exc)[:350])
    report["audit_seconds"] = monotonic() - tick
    final = checked[1]
    if (_signature(final.stats["checkpoint_pad_groups"]) != _signature(view.groups)
            or final.violations or not final.stats.get("final_drc_ok")
            or tuple(final.vias) != tuple(result.vias)):
        return finish("rejected", "A proposta alterou a conectividade, as vias ou a validação.")
    if (final.polylines.keys() != result.polylines.keys() or final.wire_net != result.wire_net
            or final.wire_layer != result.wire_layer or final.teardrops != result.teardrops
            or any(path != final.polylines[w] for w, path in result.polylines.items() if w not in changed)):
        return finish("rejected", "A proposta alterou cobre fora dos trechos avaliados.")
    for w in changed:
        m = _metrics(final.polylines[w], view.board.rules.pitch)
        if not _improves(metrics[w], m):
            return finish("rejected", "O ganho não foi confirmado após a validação.")
        metrics[w] = m
    report.update(after=_total(metrics.values()), changed=changed, drc_ok=True)
    return finish("improved", "Melhoria local verificada com os mesmos grupos de pads.", checked)
