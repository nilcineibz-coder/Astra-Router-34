"""Bounded assisted routing on a private, contact-preserving branch of an Astra checkpoint.

Pending wire numbers are local to a revision.  Keep the requested electrical
witnesses fixed while the editor rebuilds the spanning forest after each gain.
"""
from collections import Counter
from dataclasses import replace
from heapq import nsmallest
from math import dist, hypot
from time import monotonic

from shapely.geometry import LineString, Point

from weaveengine import manual_session30
from weaveengine.execution import connection_counts
from weaveengine.manual30 import ManualEditor
from weaveengine.mcp_edits30 import _cells, _MAX_GRID_CELLS
from weaveengine.mcp_inspect30 import _View, _json
from weaveengine.mcp_route30 import _direct, _topology
from weaveengine.mcp_space30 import _paths
from weaveengine.plan import regional, signal_bridge


def _validated_input(checkpoint, settings, connections):
    _, result, policy, _ = checkpoint
    if (not result.board.native_easyeda or result.native_proof is not None
            or result.stats.get("native_validation_required") or result.violations
            or any(s.ignore_keepouts or s.native_plane_validation for s in (settings, policy))
            or not result.stats.get("final_drc_ok") or not result.stats.get("final_accepted")):
        raise ValueError("Use uma placa EasyEDA validada internamente com todas as restrições ativas.")
    if not result.stats.get("manual30"):
        if connections is not None:
            raise ValueError("Consulte as pendências da revisão validada no editor antes de indicar os IDs.")
        checkpoint = manual_session30.validate(checkpoint, result)
        result = checkpoint[1]
    if "checkpoint_pad_groups" not in result.stats:
        raise ValueError("Valide a conectividade antes de recuperar pendências.")
    if connections is not None and (type(connections) not in (list, tuple)
            or not 1 <= len(connections) <= 100
            or any(type(i) is not int or i not in result.unrouted for i in connections)
            or len(set(connections)) != len(connections)):
        raise ValueError("Selecione de 1 a 100 IDs distintos de pending desta revisão.")
    return checkpoint


def _queue(checkpoint, connections):
    view = _View(checkpoint)
    base = view.result
    known = {(net, min(a, b), max(a, b))
             for net, refs in base.stats.get("manual_references", {}).items()
             for a, b, _, kind in refs if kind != "reconstructed"}
    queue = []
    for key in base.unrouted if connections is None else connections:
        c = base.connections[key]
        a, b, n = c.src, c.dst, c.net_id
        if n < 0 or any(p not in view.pins or view.pins[p].net_id != n for p in (a, b)):
            raise ValueError("Terminais inválidos na revisão de origem.")
        src, dst = view.pins[a], view.pins[b]
        shared = any(src.on(i) and dst.on(i) for i in view.allowed(n))
        rank = (not shared, dist(src.centre, dst.centre), n, a, b, key)
        queue.append((rank, key, (n, a, b), (n, min(a,b), max(a,b)) not in known))
    # Preserve operator intent when a list is supplied. Otherwise prioritize
    # short connections with a common accessible layer before costlier detours.
    return queue if connections is not None else sorted(queue)


def _access_pairs(view, witness):
    """Also consider short routes between other pads in the SAME two copper groups."""
    net, a, b = witness
    first, last = view.pins[a], view.pins[b]
    yield first, last

    def nearest(pin, other):
        group = next(g for g in view.groups[net] if pin in g)
        return nsmallest(4, (p for p in group if p in view.pins),
                         key=lambda p: (dist(view.pins[p].centre, other.centre), p))

    pairs = ((dist(view.pins[u].centre, view.pins[v].centre), u, v)
             for u in nearest(a, last) for v in nearest(b, first) if (u, v) != (a, b))
    for _, u, v in nsmallest(3, pairs):
        yield view.pins[u], view.pins[v]


def _blockage(view, editor, source, target, common, check):
    """Reuse the MCP probe for this pair. A failed probe is not proof of impossibility."""
    if not common:
        return "camadas sem acesso direto comum", []
    paths = []
    for path in _paths(view, editor, source, target, common, 5, {}):
        check()
        paths.append(path)
    if not paths:
        return "acesso ao terminal", []
    path = min(paths, key=lambda x: x["blocker_count"])
    names = {"trace": "trilha", "pad": "pad", "via": "via", "board_edge": "borda",
             "width_region": "regra de largura", "keepout": "área proibida",
             "track_keepout": "área proibida", "fixed_copper": "cobre fixo",
             "fixed_via": "via fixa", "drop": "gota de cobre"}
    obstacles = [names.get(h["type"], h["type"]) for h in path["blockers"]]
    return ", ".join(dict.fromkeys(obstacles)) or path["reason"] or "sem caminho direto", paths


def _moves(editor, paths, check):
    """Try small normal offsets only at an observed obstruction, via the native drag solver."""
    seen = set()
    for path in sorted(paths, key=lambda p: p["blocker_count"]):
        if path["blocker_count"] != 1:
            continue
        hit = path["blockers"][0]
        if hit.get("type") != "trace" or hit.get("locked") or "point" not in hit:
            continue
        wire = hit["wire"]
        pts = editor.result.polylines[wire]
        near = Point(hit["point"])
        segment = min(range(len(pts)-1),
                      key=lambda k: LineString(pts[k:k+2]).distance(near))
        x, y = pts[segment]
        dx, dy = pts[segment+1][0]-x, pts[segment+1][1]-y
        length = hypot(dx, dy)
        if not length:
            continue
        margin = max(2/editor._check.factor, editor.rules.pitch/20)
        shift = min(editor.rules.pitch * 2,
                    max(0., hit["required_mm"] - hit["gap_mm"]) + margin)
        for direction in (1, -1):
            desired = (x + .5*dx - direction*dy*shift/length,
                       y + .5*dy + direction*dx*shift/length)
            key = (wire, segment, editor._check.xy(desired))
            if key in seen:
                continue
            check()
            seen.add(key)
            preview = editor.move(wire, segment, desired, limit=5)
            if (not preview.ok or sum(_cells(path) for path in preview.paths.values()) > _MAX_GRID_CELLS
                    or not editor.commit(preview)):
                continue
            try:
                yield sorted(preview.paths)
            finally:
                editor.undo()


def _accept(checkpoint, draft, witnesses, before, total):
    prior = checkpoint[1].stats["checkpoint_pad_groups"]
    checked = manual_session30.validate(checkpoint, draft, prior=prior)
    result = checked[1]
    current = result.stats["checkpoint_pad_groups"]
    after, count = connection_counts(current)
    if (count != total or after-before < len(witnesses) or not signal_bridge.witnessed(witnesses, current)
            or result.violations or not result.stats["final_drc_ok"]):
        raise ValueError("A validação não confirmou a ligação solicitada.")
    return checked, after


def _item(target):
    _, key, (net, src, dst), inferred = target
    return dict(connection=key, net=net, pads=[src, dst], inferred=inferred,
                status="blocked", method=None, cause="", delta=0, via_delta=0,
                moved_wires=[])


def _direct_batch(checkpoint, queue, settings, limit, deadline, stop, emit, explicit):
    """Share a single full-board DRC across promising, locally legal routes.

    Test a bounded sample on one disposable editor. An unverified batch never
    reaches the persistent proposal. If one contact fails, the ordinary loop
    retries the candidates independently against the untouched checkpoint.
    """
    view = _View(checkpoint)
    start = monotonic()
    stats = dict(draws=0, blocked=Counter())
    info = dict(probed=0, proposed=0, status="empty")
    found, targets, seen = [], [], set()
    cutoff = min(deadline, start + min(12., (deadline-start)/4))
    budget = _MAX_GRID_CELLS

    def check():
        if stop() or monotonic() >= cutoff:
            raise regional.Expired()

    def scan():
        nonlocal budget
        # Explicit requests must not be displaced by later items outside the
        # operator's selection. Automatic mode can scan past blocked pairs.
        sample = limit if explicit else min(128, max(16, 12*limit))
        for target in queue[:sample]:
            check()
            _, key, (net, src, dst), _ = target
            pair = net, min(src, dst), max(src, dst)
            if pair in seen or signal_bridge.witnessed([target[2]], view.groups):
                continue
            seen.add(pair)
            layers = sorted(view.allowed(net), key=lambda k: (settings.layer_cost.get(view.layers[k], 1.), k))
            info["probed"] += 1
            for a, b in _access_pairs(view, target[2]):
                common = [k for k in layers if a.on(k) and b.on(k)]
                if not common:
                    continue
                try:
                    trial = _direct(editor, a, b, common, check, stats, budget)
                except ValueError:
                    # A long diagonal can exceed the editor's spatial budget.
                    break
                if trial is None:
                    continue
                budget -= _cells(trial["path"])
                item = _item(target)
                method = "direct" if (a.pad_id, b.pad_id) == (src, dst) else "copper"
                item.update(net_name=view.names.get(net), access=[a.pad_id, b.pad_id],
                            method=method, batch=True)
                found.append(item)
                targets.append(target)
                break
            if len(found) >= min(limit, 8) or budget <= 0:
                break

    emit(dict(phase="scan", index=1, limit=limit, connection=queue[0][1]))
    if stop():
        return None, queue, [], info
    editor = ManualEditor(*checkpoint)
    try:
        scan()
    except regional.Expired:
        pass
    info["proposed"] = len(found)
    chosen = {target[1] for target in targets}
    ordered = targets + [row for row in queue if row[1] not in chosen]
    if len(found) < 2 or stop() or monotonic() >= deadline:
        return None, queue if explicit else ordered, [], info
    emit(dict(phase="validate", index=1, limit=limit, method="direct_batch",
              connection=found[0]["connection"], count=len(found)))
    if stop() or monotonic() >= deadline:
        return None, queue, [], info
    before, total = connection_counts(view.groups)
    try:
        checked, after = _accept(checkpoint, editor.result, [row[2] for row in targets], before, total)
    except ValueError as exc:
        info.update(status="rejected", reason=str(exc)[:240])
        return None, queue if explicit else ordered, [], info
    info.update(status="connected", delta=after-before, elapsed_seconds=monotonic()-start)
    for item in found:
        item.update(status="connected", delta=1)
    return checked, ordered[len(found):], found, info


def _try_one(checkpoint, settings, witness, attempt, allow_move, check, until, auditing):
    net, src, dst = witness
    view = _View(checkpoint, net=net)
    layers = sorted(view.allowed(net), key=lambda k: (settings.layer_cost.get(view.layers[k], 1.), k))
    if not layers:
        attempt.update(status="blocked", cause="nenhuma camada permitida")
        return None
    editor = ManualEditor(*checkpoint)
    stats = dict(draws=0, windows=0, maps=0, solves=0, guided=0, iterations=0, links=0,
                 field_seconds=0., blocked=Counter())
    before, total = connection_counts(view.groups)
    audits = 0

    def accept(draft, method, pins, moved=()):
        nonlocal audits
        check()
        audits += 1
        auditing(method)
        check()
        try:
            checked, after = _accept(checkpoint, draft, [witness], before, total)
        except ValueError as exc:
            attempt.update(status="rejected", reason=str(exc)[:240])
            return None
        attempt.update(method=method, status="connected", delta=after-before, access=pins,
                       via_delta=len(checked[1].vias)-len(view.result.vias), moved_wires=list(moved))
        return checked

    def common(a, b):
        return [k for k in layers if a.on(k) and b.on(k)]

    # Reuse the direct router's contour contacts, including concave pads.
    pairs = list(_access_pairs(view, witness))
    for a, b in pairs:
        check()
        at = common(a, b)
        if not at:
            continue
        if _direct(editor, a, b, at, check, stats, _MAX_GRID_CELLS):
            method = "direct" if (a.pad_id, b.pad_id)==(src,dst) else "copper"
            checked = accept(editor.result, method, [a.pad_id, b.pad_id])
            if checked:
                return checked
            editor.undo()
            if audits >= 2:
                return None

    a, b = pairs[0]
    cause, probes = _blockage(view, editor, a, b, common(a,b), check)
    attempt["cause"] = cause
    attempt["blockers"] = [h["wire"] for p in probes for h in p["blockers"] if "wire" in h][:5]
    can_drag = allow_move and bool(attempt["blockers"])
    left = max(0., until - monotonic())
    topo_end = until - (.25*left if can_drag else 0.)

    def topo_check():
        check()
        if can_drag and monotonic() >= topo_end:
            raise regional.Expired()

    try:
        for a,b in pairs[:2]:
            if not common(a,b) and not (settings.use_vias and settings.max_vias):
                continue
            if not (any(a.on(k) for k in layers) and any(b.on(k) for k in layers)):
                continue
            for draft, route in _topology(checkpoint, settings, a, b, None, topo_check, stats):
                checked = accept(draft, "topology", [a.pad_id, b.pad_id])
                if checked:
                    return checked
                if audits >= 2:
                    return None
    except regional.Expired:
        check()
        if not can_drag:
            raise
    if can_drag:
        a,b = pairs[0]
        for moved in _moves(editor, probes, check):
            if not _direct(editor, a, b, common(a,b), check, stats, _MAX_GRID_CELLS):
                continue
            # Detach all dictionaries before undo restores the explored branch.
            tried = ManualEditor(checkpoint[0], editor.result, checkpoint[2], checkpoint[3]).result
            editor.undo()
            checked = accept(tried, "shove", [src,dst], moved)
            if checked or audits >= 2:
                return checked
    attempt["blocked"] = dict(stats["blocked"].most_common(2))
    return None


def recover(checkpoint, settings, *, connections=None, seconds=60, limit=5, allow_move=False,
            allow_vias=True, progress=None, cancelled=None):
    """Return one private proposal, or None, and a JSON-safe diagnostic report.

    The wall clock includes audits. An already started native operation or
    whole-board audit finishes atomically. No new work starts after the budget.
    """
    if type(seconds) is not int or not 1 <= seconds <= 900 or type(limit) is not int or not 1 <= limit <= 100:
        raise ValueError("Use 1 a 900 segundos e um limite de 1 a 100 tentativas.")
    if type(allow_move) is not bool or type(allow_vias) is not bool:
        raise ValueError("As permissões de movimento e vias exigem valores booleanos.")
    start = monotonic()
    deadline = start + seconds
    checkpoint = _validated_input(checkpoint, settings, connections)
    policy = checkpoint[2]
    settings = replace(settings, use_vias=bool(allow_vias and settings.use_vias and policy.use_vias),
                       max_vias=min(settings.max_vias, policy.max_vias))
    original = checkpoint[1]
    before, total = connection_counts(original.stats["checkpoint_pad_groups"])
    queue = _queue(checkpoint, connections)
    attempts, moved, seen = [], set(), set()
    status = "complete"
    stop = cancelled or (lambda: False)
    best = checkpoint

    def emit(event):
        if progress is not None:
            progress(_json(event))

    batch = dict(status="skipped", probed=0, proposed=0)
    if len(queue) > 1 and limit > 1 and not stop() and monotonic() < deadline:
        grouped, queue, attempts, batch = _direct_batch(
            checkpoint, queue, settings, limit, deadline, stop, emit, connections is not None)
        if grouped is not None:
            best = grouped
            for i, item in enumerate(attempts, 1):
                emit(dict(**item, phase="end", index=i, limit=limit))

    for index, target in enumerate(queue):
        _, key, witness, inferred = target
        if stop():
            status = "cancelled"
            break
        if monotonic() >= deadline:
            status = "timeout"
            break
        if len(attempts) >= limit:
            status = "limit"
            break
        net, src, dst = witness
        identity = net, min(src,dst), max(src,dst)
        if identity in seen or signal_bridge.witnessed([witness],best[1].stats["checkpoint_pad_groups"]):
            continue
        # A regenerated pending ID can point at an entirely different pair.
        # Keep failures by the initial witness, never by a changing index.
        seen.add(identity)
        item = _item(target)
        item["net_name"] = original.board.net_names.get(net)
        attempts.append(item)
        emit(dict(**item, phase="start", index=len(attempts), limit=limit))
        tick = monotonic()
        remain = min(4, len(queue)-index, limit-len(attempts)+1)
        until = min(deadline, tick+max(1., (deadline-tick)/remain))

        def check():
            if stop() or monotonic() >= until:
                raise regional.Expired()
        def auditing(method):
            emit(dict(item, method=method, phase="validate", index=len(attempts), limit=limit))

        try:
            check()
            candidate = _try_one(best, settings, witness, item, allow_move, check, until, auditing)
            if candidate is not None:
                best = candidate
                moved.update(item["moved_wires"])
        except regional.Expired:
            item["status"] = "cancelled" if stop() else "timeout"
        except ValueError as exc:
            item.update(status="blocked", reason=str(exc)[:240])
        item["elapsed_seconds"] = monotonic()-tick
        emit(dict(**item, phase="end", index=len(attempts), limit=limit))

    if stop():
        status = "cancelled"
    elif monotonic() >= deadline:
        status = "timeout"
    result = best[1]
    after = connection_counts(result.stats["checkpoint_pad_groups"])[0]
    proposal = best if after > before else None
    report = dict(status=status, before=before, after=after, total=total, delta=after-before,
                  drc_ok=bool(result.stats["final_drc_ok"]), attempted=len(attempts),
                  connected=sum(a["status"]=="connected" for a in attempts),
                  via_delta=len(result.vias)-len(original.vias), moved_wires=sorted(moved),
                  attempts=attempts, batch=batch, elapsed_seconds=monotonic()-start, seconds=seconds,
                  limit=limit, allow_move=allow_move, allow_vias=bool(settings.use_vias and settings.max_vias),
                  estimated_planes=bool(result.board.estimated_planes))
    return proposal, _json(report)
