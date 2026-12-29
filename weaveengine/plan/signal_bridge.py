"""Bind the electrical recovery plan to real copper on a frozen EasyEDA checkpoint."""
from time import monotonic
from types import SimpleNamespace

from shapely import union_all
from shapely.errors import GEOSException
from shapely.geometry import LineString, Point, box
from shapely import get_parts

from weaveengine.board import Obstacle, Pad
from weaveengine.execution import _candidate
from weaveengine.plan import plane_bridge, regional
from weaveengine.plan.islands import copper_access, net_access
from weaveengine.topo.effort import SearchDeferred


def _contacts(base, src, dst, area, first, check):
    """Convert the destination's actual pads, vias and exposed centerlines to local pins."""
    from weaveengine._core import FillSchedule

    board, net = base.board, src.net_id
    access = copper_access(base, net, check)
    part = next((g for g in access["groups"].get(net, ()) if dst.pad_id in g), None)
    if not part or src.pad_id in part:
        return []
    terminals = [p for p in board.pads if not p.is_via and p.pad_id in part]
    terminals.extend(p for p in base.vias if access["vias"].get(("pad", p.pad_id)) == part)
    choices, rows = [], []
    half = board.rules.drawn(net) / 2
    from weaveengine._core import trunk_taps
    pending = [p.centre for p in board.pads if p.net_id == net and not p.is_via
               and p.pad_id not in part and p.pad_id != src.pad_id and area.intersects(p.shape)]
    first_virtual = first
    guard = area.buffer(half)
    terminals = [p for p in terminals if guard.intersects(p.shape)]
    for layer in range(len(board.layers)):
        check()
        if not board.can_route(net, layer):
            continue
        contacts = [p for p in terminals if p.on(layer)]
        mask = union_all([p.shape for p in contacts]).buffer(half)
        branches = []
        for li, shape, group in access["traces"]:
            if li != layer or group != part or shape.geom_type != "LineString" or not shape.intersects(area):
                continue
            exposed = shape.difference(mask).intersection(area)
            branches.extend(list(seg.coords) for seg in get_parts(exposed)
                            if seg.geom_type == "LineString" and not seg.is_empty)
        for x, y in trunk_taps(src.centre, branches, pending, board.rules.pitch):
            contacts.append(Pad.circle(first, x, y, half, net, layers=frozenset({layer})))
            first += 1
        for p in contacts:
            if p.pad_id == dst.pad_id or not area.covers(p.shape):
                continue
            kind = 2 if p.pad_id >= first_virtual else int(p.is_via)
            rows.append((p.centre, src.on(layer), kind, layer, p.pad_id))
            choices.append((p, ("pad", "via", "trace")[kind]))
    # No large geometry index survives while a local map is open.
    return [choices[i] for i in FillSchedule.signal_contacts(src.centre, rows, 6)]


def _local_patch(live, base, job, area, source, end, pins, kind, next_ids, check, guided):
    wire, net, witnesses, _, _ = job
    first_wire, first_pin = next_ids
    pair = (net, source, end.pad_id)
    try:
        raw = regional._route_window(live, base, area, [pair], pins, frozenset(), (), 0, check, first_pin,
                                     **({} if guided is None else dict(fixed_layers={pair: guided})))
    except (SearchDeferred, GEOSException, ValueError, RuntimeError):
        return None
    if raw is None:
        return None
    lines, vias, zones, triangles, _ = raw
    tracks = tuple((i, *line) for i, line in enumerate(lines, first_wire))
    half = base.board.rules.drawn(net) / 2
    copper = tuple(Obstacle(LineString(points).buffer(half), net_id=net, layers=frozenset({layer}))
                   for _, _, layer, points, _ in tracks)
    roots = [] if wire is None else [wire]
    details = dict(signal_contact=kind, net=net, witnesses=list(witnesses), roots=roots,
                   level="Bom", bounds=area.bounds, tracks=len(tracks), vias=len(vias), triangles=triangles)
    return regional.Patch(frozenset(roots), tracks, vias, zones, copper, details)


def _attempt(live, base, job, area, pads, next_ids, check, *, guided=None, branch=False):
    wire, net, witnesses, (source, destination), lane = job
    src, dst = pads[source], pads[destination]
    if not area.covers(src.shape) or (not branch and not area.covers(dst.shape)):
        return None
    first_pin = next_ids[1]

    def endpoints():
        if branch:
            yield from _contacts(base, src, dst, area, first_pin, check)
            return
        yield dst, "original" if destination == witnesses[1] else "pad"
        if guided is None and lane != "isolated":
            yield from _contacts(base, src, dst, area, first_pin, check)

    for end, kind in endpoints():
        check()
        pins = [end] if kind == "trace" else []
        patch = _local_patch(live, base, job, area, source, end, pins, kind, next_ids, check, guided)
        if patch is not None:
            return patch
    return None


def _isolated(base):
    candidate = _candidate(base)
    for field in ("wire_net", "wire_layer", "wire_pads"):
        setattr(candidate, field, dict(getattr(base, field)))
    return candidate


def _surface_sweep39(candidate, groups, terminals, roots, pads, first_wire, check, metrics):
    """Try a bounded batch on the real pad faces, even on a rootless resume.

    A short edge can be absent from the chosen tree. Only consume a queue
    root if its actual endpoints match. Never attribute a bridge between two
    isolated pins to the distant rail they still need to reach.
    """
    from weaveengine._core import surface_pairs39, surface_paths39
    from weaveengine.realize.local_check import LocalCheck

    board = candidate.board
    rows = [(n, group, pid, xy, layers)
            for n, parts in groups if n not in board.plane_nets
            for part in parts if part for group in (min(part),)
            for pid in part if pid in terminals
            for net, xy, layers in (terminals[pid],) if net == n and layers]
    pairs = surface_pairs39(rows, regional.FOCUS_RADIUS, check)
    metrics.update(surface_pairs39=len(pairs), surface_checked39=0, surface_proposed39=0)
    if not pairs:
        return []
    linked = {(n, min(a, b), max(a, b)): w for w, n, a, b in roots}
    check()
    local = LocalCheck(candidate)
    patches = []
    known = {}
    for src, dst, layer in pairs:
        check()
        net = pads[src].net_id
        if not board.can_route(net, layer):
            continue
        if net in known and witnessed([(net, src, dst)], known[net]):
            continue
        a, b = (local.entries[("pad", pid, layer)].shape for pid in (src, dst))
        if (a.geom_type != "Polygon" or b.geom_type != "Polygon" or a.is_empty or b.is_empty
                or len(a.exterior.coords) > 4096 or len(b.exterior.coords) > 4096):
            continue
        width = board.rules.drawn(net)
        wire = first_wire + len(patches)
        for points in surface_paths39(list(a.exterior.coords), list(b.exterior.coords), width):
            check()
            metrics["surface_checked39"] += 1
            if not (a.contains(Point(points[0])) and b.contains(Point(points[-1]))):
                continue
            item = local.track(("trace", wire), layer, net, points, width)
            if item is None or not local.allows_copper(item):
                continue
            root = linked.get((net, src, dst))
            owners = [] if root is None else [root]
            tracks = ((wire, net, layer, tuple(points), (src, dst)),)
            copper = (Obstacle(item.shape, net_id=net, layers=frozenset({layer})),)
            details = dict(signal_contact="pad", net=net, witnesses=[src, dst], roots=owners,
                           level="Bom", bounds=item.shape.bounds, tracks=1, vias=0, triangles=0,
                           surface39=True, contact_points39=points, contact_layer39=layer)
            patch = regional.Patch(frozenset(owners), tracks, (), (), copper, details)
            trial = regional.output(_isolated(candidate), (patch,))
            proof = copper_access(trial, net, check)["groups"]
            if not witnessed([(net, src, dst)], proof):
                continue
            known[net] = proof
            regional.output(candidate, (patch,))
            local.put(item)
            patches.append(patch)
            metrics["surface_proposed39"] += 1
            break
        if len(patches) >= 4:
            break
    return patches


_KINDS33 = ("pad", "via", "trace", "fixed_trace", "fixed_via")


def _contacts33(live, base, job, check):
    """Bind Rust to the same conductor IDs and layers used by copper_connectivity."""
    from weaveengine._core import FillSchedule

    _, net, (a, b), approach, _ = job
    board = base.board
    access = copper_access(base, net, check)
    owner = {}
    for part in access["groups"].get(net, ()):
        owner.update(dict.fromkeys(part, min(part)))
    if a not in owner or b not in owner or owner[a] == owner[b]:
        return None
    groups = (owner[a], owner[b])
    layers = [i for i in range(len(board.layers)) if board.can_route(net, i)]
    rows = []
    for p in board.pads:
        if not p.is_via and p.net_id == net and owner.get(p.pad_id) in groups:
            rows.extend((owner[p.pad_id], i, 0, p.pad_id, [p.centre]) for i in layers if p.on(i))
    for p in base.vias:
        part = access["vias"].get(("pad", p.pad_id))
        if part and p.net_id == net and (group := owner[next(iter(part))]) in groups:
            rows.extend((group, i, 1, p.pad_id, [p.centre]) for i in layers if p.on(i))
    for idx, o in enumerate(access["fixed"]):
        part = access["vias"].get(("fixed", idx))
        if part and (group := owner[next(iter(part))]) in groups and o.shape.covers(o.shape.centroid):
            rows.extend((group, i, 4, idx, list(o.shape.centroid.coords)) for i in layers if o.on(i))
    for i, shape, part in access["traces"]:
        if i in layers and (group := owner[next(iter(part))]) in groups:
            if shape.geom_type == "LineString":
                rows.append((group, i, 2, 0, list(shape.coords)))
            elif shape.geom_type == "Polygon":
                rows.append((group, i, 3, 0, list(shape.exterior.coords)))
    check()
    return FillSchedule.contacts33(groups, approach, rows, board.rules.pitch,
                                   regional.MAX_SPAN - 2 * regional.PADDING, live.options.vias, check)


def _physical33(base, job, area, ends, pins, kind, ids, check, layer, grid):
    """Bind Rust's short octilinear contacts to the same exact editor checks."""
    from weaveengine._core import physical_tap33
    from weaveengine.realize.local_check import LocalCheck

    root, net, witnesses, _, _ = job
    width = base.board.rules.drawn(net)
    if not grid:
        grid.append(LocalCheck(base))
    local = grid[0]
    check()
    def accept(points):
        check()
        item = local.track(("bridge33", ids[0]), layer, net, points, width)
        return item is not None and area.covers(item.shape) and local.allows_copper(item)

    a, b = ends
    anchors = [(a.centre, b.centre)]
    if not pins:
        from weaveengine.mcp_route30 import _anchors
        anchors = list(dict.fromkeys((x, y) for _, x, y in _anchors(a, b)))
    points = physical_tap33(anchors, base.board.rules.pitch, accept)
    if points is None:
        return None
    tracks = ((ids[0], net, layer, tuple(points), (a.pad_id, b.pad_id)),)
    copper = (Obstacle(LineString(points).buffer(width / 2), net_id=net, layers=frozenset({layer})),)
    roots = [] if root is None else [root]
    details = dict(signal_contact=kind, net=net, witnesses=list(witnesses), roots=roots,
                   level="Bom", bounds=area.bounds, tracks=1, vias=0, triangles=0, physical_tap33=True)
    return regional.Patch(frozenset(roots), tracks, (), (), copper, details)


def _dynamic33(live, base, job, ids, contacts, check, metrics, grid=None):
    """Bind temporary endpoints only to the local map. Recheck original pads."""
    from weaveengine._core import adaptive_windows

    _, net, witnesses, _, lane = job
    board = base.board
    grid = [] if grid is None else grid
    terminals = {p.pad_id: p for p in (*board.pads, *base.vias)}
    for left, right in contacts:
        check()
        windows = adaptive_windows(left[3], right[3], board.outline.bounds, regional.PADDING,
                                   regional.MAX_SPAN, board.rules.pitch)
        pins, ends = [], []
        for layer, kind, pid, (x, y) in (left, right):
            if kind < 2:
                ends.append(terminals[pid])
            else:
                pin = Pad.circle(ids[1] + len(pins), x, y, board.rules.drawn(net) / 2,
                                 net, layers=frozenset({layer}))
                pins.append(pin)
                ends.append(pin)
        for bounds in windows[:1]:
            area = box(*bounds).intersection(board.outline)
            if not all(area.covers(p.shape) for p in ends):
                continue
            metrics["windows"] += 1
            metrics["copper_attempts33"] += 1
            patch = _local_patch(live, base, job, area, ends[0].pad_id, ends[1], pins, _KINDS33[right[1]],
                                 ids, check, left[0] if left[0] == right[0] else None)
            if patch is None and left[0] == right[0]:
                metrics["physical_attempts33"] = metrics.get("physical_attempts33", 0) + 1
                patch = _physical33(base, job, area, ends, pins, _KINDS33[right[1]], ids,
                                    check, left[0], grid)
            if patch is None:
                continue
            trial = regional.output(_isolated(base), (patch,))
            if not witnessed([(net, *witnesses)], copper_access(trial, net, check)["groups"]):
                metrics["copper_unproven33"] += 1
                continue
            patch.details.update(recovery_lane=lane, dynamic33=True, source_contact33=_KINDS33[left[1]],
                                 contact_points33=[left[3], right[3]], contact_layers33=[left[0], right[0]])
            metrics["copper_bridges33"] += 1
            return patch
    return None


def _search(live, base, job, pads, conns, ids, check, metrics, *, _guide20=None, _branch_nets20=()):
    from weaveengine._core import adaptive_windows

    wire, net, witnesses, (src, dst), lane = job
    board = base.board
    start = pads[src].centre
    # Plane contacts can be on any useful island near the orphan. Never
    # require the remote endpoint of an old MST edge to fit inside the cut.
    end = start if lane == "plane" else pads[dst].centre
    windows = adaptive_windows(start, end, board.outline.bounds, regional.PADDING,
                               regional.MAX_SPAN, board.rules.pitch)
    if lane != "plane":
        guide = _guide20
        if guide is not None:
            _, _, _, layer, line = guide
            check()
            guided_area = LineString(line).buffer(regional.PADDING, quad_segs=2).intersection(board.outline)
            if (guided_area.geom_type == "Polygon" and guided_area.area <= regional.MAX_SPAN**2
                    and board.can_route(net, layer)):
                metrics["donor_windows20"] += 1
                patch = _attempt(live, base, job, guided_area, pads, ids, check, guided=layer)
                if patch is not None:
                    patch.details.update(recovery_lane=lane, guide20=True)
                    return patch
        if lane != "isolated" and net in _branch_nets20:
            check()
            local = adaptive_windows(start, start, board.outline.bounds, regional.PADDING,
                                     regional.MAX_SPAN, board.rules.pitch)
            if local:
                metrics["branch_windows20"] += 1
                patch = _attempt(live, base, job, box(*local[-1]).intersection(board.outline),
                                 pads, ids, check, branch=True)
                if patch is not None:
                    patch.details.update(recovery_lane=lane, branch20=True)
                    return patch
    if not windows:
        metrics["outside_budget"] += 1
        return None
    if lane == "plane":
        check()
        ctx = SimpleNamespace(conns=conns, options=live.options, params=live.params,
                              next_wire=ids[0], next_pad=ids[1])
        access = net_access(base, net, check)
    for i, bounds in enumerate(windows):
        check()
        area = box(*bounds).intersection(board.outline)
        if area.is_empty:
            continue
        metrics["windows"] += 1
        metrics["expansions"] += int(i > 0)
        if lane == "plane":
            proposals = plane_bridge.proposals(ctx, base, wire, area, ids[1], check,
                                               focus_pair=(net, *witnesses), access=access)
            trial = next(proposals, None)
            if trial is None:
                continue
            patch = trial[0]
            patch.details["signal_contact"] = "plane"
        else:
            patch = _attempt(live, base, job, area, pads, ids, check)
        if patch is not None:
            patch.details.update(recovery_lane=lane, window_index=i)
            return patch
    return None


def propose(live, base, check, deadline, metrics, *, schedule=None, focus_roots33=None,
            visit38=None):
    """Attach only new regional copper. Restore derives pending roots from the patch list."""
    from weaveengine._core import reconnect_plan
    from weaveengine.realize.relax import copper_length

    kept = base.kept
    if monotonic() >= deadline:
        return None
    if not (kept and base.board.native_easyeda and live.options.regional_recovery):
        if visit38 is not None:
            metrics["remaining"] = 0
        return None
    if base.stats.get("physical_repairs") or kept.get("violations"):
        if visit38 is not None:
            metrics["remaining"] = 0
        return None  # Leave any topology needing physical reconciliation to the regular replay.
    # Older checkpoints appended fanout and regional legs to the topology's
    # line dictionary. They already have their own physical representation.
    fixed = set(base.stats.get("fanout_wires", ())) | set(base.stats.get("regional_wires", ()))
    topology = {w: line for w, line in kept["lines"].items() if w in kept["wire_net"] and w not in fixed}
    if not topology.keys() <= base.wire_layer.keys():
        if visit38 is not None:
            metrics["remaining"] = 0
        return None
    snap = kept["snapshot"]
    frozen = snap.get("regional_patches", ())
    locked = {w for patch in frozen for w in patch.roots}
    pads = {p.pad_id: p for p in base.board.pads if not p.is_via}
    local = live.options.local_rules
    board = base.board
    planes = board.plane_nets if board.estimated_planes and live.options.easyeda_orfaos else set()
    groups = [(int(n), parts) for n, parts in base.stats["checkpoint_pad_groups"].items() if len(parts) > 1
              and int(n) >= 0 and (int(n) not in board.plane_nets or int(n) in planes)
              and not (local and local.amps.get(board.net_names.get(int(n), "").strip().casefold(), 0))]
    if focus_roots33 is not None:
        focus_nets = {base.connections[w].net_id for w in focus_roots33 if w in base.connections}
        groups = [(n, parts) for n, parts in groups if n in focus_nets]
    nets = {n for n, _ in groups}
    roots = [(w, c.net_id, c.src, c.dst) for w in base.unrouted if (c := base.connections.get(w))
             and (focus_roots33 is None or w in focus_roots33)
             and c.parent is None and not c.routed and w not in locked and w not in snap["pieces"]
             and w not in kept["lines"] and c.net_id in nets
             and c.src in pads and c.dst in pads and c.net_id == pads[c.src].net_id == pads[c.dst].net_id]
    conns = {w: base.connections[w] for w, *_ in roots}
    terminals = {i: (p.net_id, p.centre, [li for li in range(len(board.layers))
                                        if p.on(li) and board.can_route(p.net_id, li)])
                 for i, p in pads.items() if p.net_id in nets}

    def budget():
        check()
        if monotonic() >= deadline:
            raise regional.Expired()

    metrics.update(windows=0, expansions=0, expired=0, outside_budget=0)
    try:
        budget()
        counts, jobs = reconnect_plan(roots, groups, terminals, set(planes), board.rules.pitch,
                                      metrics.get("offset", 0), budget, schedule)
    except regional.Expired:
        metrics["expired"] += 1
        return None
    metrics.update(counts)
    if focus_roots33 is not None:
        jobs = [job for job in jobs if job[0] in focus_roots33]
    candidate = _isolated(base)
    next_wire, next_pad = snap["next"]
    next_wire = max(next_wire, max(base.polylines, default=0) + 1)
    next_pad = max(next_pad, max((p.pad_id + 1 for p in (*base.board.pads, *base.vias)), default=0))
    patches = []
    if (getattr(live.options, "gestao39", False) and focus_roots33 is None
            and not metrics.get("offset", 0) and (schedule is None or visit38 is not None)):
        runtime = getattr(getattr(live, "search_observer", None), "runtime", None)
        version = runtime.commands.get("fill_best") if runtime is not None else None
        if version is None or getattr(live, "_surface_version39", None) != version:
            try:
                patches = _surface_sweep39(candidate, groups, terminals, roots, pads, next_wire, budget, metrics)
            except regional.Expired:
                metrics["expired"] += 1
                return None
            except GEOSException:
                # A failed geometric probe is never a partial commit.
                candidate = _isolated(base)
                metrics["surface_error39"] = True
            live._surface_version39 = version
    if patches:
        # No entries of the ordinary recovery page were consumed. A rejected
        # trial cannot starve those jobs or make us retry the same proposal.
        jobs = []
        metrics["attempted"] += len(patches)
        next_wire += len(patches)
    elif not jobs or (metrics.get("prefer_replay") and not counts.get("nonisolated_due")):
        return None
    from weaveengine._core import donor_order
    guides = getattr(live, "_guides20", ())
    metrics.update(donor_windows20=0, branch_windows20=0)
    branch_nets = {n for n, parts in groups if any(len(part)>1 for part in parts)}
    from weaveengine._core import rescue21
    metrics.update(reverse_attempts21=0, reverse_patches21=0)
    dynamic = getattr(live.options, "reconexao_dinamica33", False)
    # Each local map already limits its search to at most 25,000 expansions.
    # In supervised mode only the shared search deadline can cut a task short.
    global_only = getattr(live.options, "gestao38", False)
    tap_grid = []
    if dynamic:
        metrics.update(copper_attempts33=0, copper_bridges33=0, copper_unproven33=0, copper_closed33=0)
    for index, guide_index in donor_order(jobs, guides):
        job = jobs[index]
        check()
        if visit38 is not None and (monotonic() >= deadline or not visit38(index)):
            break
        if job[0] is not None and job[0] not in candidate.unrouted:
            metrics["attempted"] += 1
            continue
        until = deadline if global_only else min(deadline, monotonic() + regional.SECONDS)

        def within():
            check()
            if monotonic() >= until:
                raise regional.Expired()

        if monotonic() >= until:
            break
        metrics["attempted"] += 1
        mode = getattr(live.options, "_harmonic_run", None)
        maps = mode[0]["maps"] if mode else 0
        extra = dict(_guide20=guides[guide_index] if guide_index is not None else None,
                     _branch_nets20=branch_nets)
        try:
            patch = None
            if dynamic and job[4] != "plane":
                contacts = _contacts33(live, candidate, job, within)
                if contacts is None:
                    metrics["copper_closed33"] += 1
                    continue
                patch = _dynamic33(live, candidate, job, (next_wire, next_pad), contacts, within, metrics, tap_grid)
            if patch is None:
                patch = _search(live, candidate, job, pads, conns, (next_wire, next_pad), within, metrics, **extra)
            if patch is None:
                a, b = job[3]
                reverse = rescue21(job, groups, pads[a].centre, pads[b].centre, regional.MAX_SPAN)
                if reverse is not None:
                    within()
                    metrics["reverse_attempts21"] += 1
                    patch = _search(live, candidate, reverse, pads, conns, (next_wire, next_pad),
                                    within, metrics, _branch_nets20=branch_nets)
                    if patch is not None:
                        metrics["reverse_patches21"] += 1
                        patch.details.update(reverse21=True)
        except regional.Expired:
            metrics["expired"] += 1
            patch = None
        except (SearchDeferred, GEOSException):
            patch = None
        if patch is None and mode and mode[0]["retry"] and mode[0]["enabled"] and mode[0]["maps"]>maps:
            check()
            until = deadline if global_only else min(deadline, monotonic() + regional.SECONDS)
            mode[0]["retries"] += 1
            live.options._harmonic_run = (mode[0],mode[1],True)
            try:
                patch = _search(live,candidate,job,pads,conns,(next_wire,next_pad),within,metrics)
                if patch is not None:
                    mode[0]["proposals"] += 1
            except (regional.Expired, SearchDeferred, GEOSException):
                patch = None
            finally:
                live.options._harmonic_run = mode
        if patch is None:
            continue
        # Later searches see all earlier additions as fixed obstacles.
        regional.output(candidate, (patch,))
        tap_grid.clear()  # The next local validator must include this new copper.
        patches.append(patch)
        next_wire, next_pad = regional.next_ids(next_wire, next_pad, patch)
    if not patches:
        return None
    check()
    state = dict(snap, regional_patches=(*frozen, *patches), next=(next_wire, next_pad))
    remaining, violations, _ = kept["key"]
    lines = [(base.wire_layer[w], points) for w, points in topology.items()]
    lines.extend((i, pts) for patch in state["regional_patches"] for _, _, i, pts, _ in patch.tracks)
    copper = sum(copper_length([p for i, p in lines if i == li]) for li in range(len(base.board.layers)))
    if dynamic:
        # Match router._key on a resumed search, including previous patches.
        from weaveengine._core import quality33
        from weaveengine.plan.ripup import board_via_worth
        count = len(snap.get("vias", {})) + sum(len(p.vias) for p in state["regional_patches"])
        copper, _ = quality33([p for _, p in lines], board.rules.pitch, copper, count, board_via_worth(board))
    removed = len(base.unrouted) - len(candidate.unrouted)
    candidate.kept = dict(kept, snapshot=state, lines=topology,
                          key=(remaining - removed, violations, round(copper, 3)))
    candidate.kept.pop("validated_result", None)
    candidate.stats["_signal_pairs"] = list(_pairs(p.details for p in patches))
    for name in ("checkpoint_memory", "checkpoint_work", "retirement_violations"):
        candidate.stats.pop(name, None)
    candidate.stats["search_variant"] = live.variant
    metrics["contacts"] = [p.details["signal_contact"] for p in patches]
    return candidate


def witnessed(pairs, groups):
    return all(any(a in part and b in part for part in groups.get(net, ())) for net, a, b in pairs)


def _pairs(details):
    for patch in details:
        if patch.get("signal_contact"):
            first, *others = patch["witnesses"]
            for pad in others:
                yield patch["net"], first, pad


def retained_contacts(result, groups):
    """A later rip-up may move a supporting trace or via. Recheck original endpoints."""
    return witnessed(_pairs(result.stats.get("regional_patches", ())), groups)
