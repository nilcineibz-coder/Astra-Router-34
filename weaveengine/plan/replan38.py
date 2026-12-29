"""Small joint retries on the wires already lifted by negotiation."""
from collections import defaultdict
from copy import copy
from dataclasses import dataclass
from itertools import combinations, islice

from weaveengine import resources
from weaveengine.plan import candidates, coordinator37
from weaveengine.plan.path import Path, find, place
from weaveengine.topo.effort import SearchDeferred, search_effort
from weaveengine.topo.runs import cross_count, path_from_steps


# At most 4 + ... + 4**6 decision nodes per local tree, in addition
# to the native coordinator's node limit. Never store a tree between rounds.
MAX_GROUPS = 3
MAX_WIRES = 6
MAX_CHOICES = 4
MAX_WATCHED = 512
MAX_HISTORY = 64


def _ready(ctx):
    if ctx.late() or getattr(ctx.search_observer, "requested_memory_mode", None) in ("trim", "spill"):
        return False
    if ctx.search_observer is not None:
        ctx.search_observer.check()
    mem = resources.memory_info()
    return ((mem.used_fraction or 0) < .95
            and (not mem.commit_limit or mem.commit < .95 * mem.commit_limit))


def _groups(ctx, todo):
    """Use original critical groups first, then shared components on resume."""
    original = getattr(ctx, "_groups37", {})
    owner = {pad: i for i, part in enumerate(ctx.board.components) for pad in part.pads}
    buckets = defaultdict(list)
    for w in todo:
        if w not in ctx.unrouted or ctx.conns[w].dead:
            continue
        c = ctx.conns[w]
        if w in original:
            buckets["group", original[w]].append(w)
        for i in dict.fromkeys(owner[p] for p in (c.src, c.dst) if p in owner):
            buckets["part", i].append(w)
    seen = set()
    # A passage can be shared by unrelated components. Keep the ordinary
    # retry order and allow the same group to change when a blocker is lifted.
    if getattr(ctx.options, "gestao39", False):
        eligible = {w for w in todo if w in ctx.unrouted and not ctx.conns[w].dead}
        for family in getattr(ctx, "_joint_groups39", ()):
            present = eligible.intersection(family).difference(seen)
            if len(present) < 2:
                continue
            joint = [w for w in todo if w in present][:MAX_WIRES]
            seen.update(joint)
            yield joint
    for bucket in buckets.values():
        pending = [w for w in bucket if w not in seen]
        for start in range(0, len(pending) - 1, MAX_WIRES):
            group = pending[start:start + MAX_WIRES]
            seen.update(group)
            yield group


def _signature(ctx, ids, watched):
    """Ignore retries and round counters. Only local routing changes wake a group."""
    def version(li, g):
        layer = ctx.layers[li]
        state = layer.state
        if g < layer.pmap.num_edges:
            return (int(layer.pmap.edge_changed[g]), state.cap[g], state.load[g],
                    state.hist[g], tuple(state.gate_order[g]))

    ends = tuple((ctx.conns[w].src, ctx.conns[w].dst, ctx.conns[w].layers) for w in ids)
    return hash((ends, tuple(version(li, g) for li, g in watched)))


@dataclass
class _Choice:
    path: Path
    score: float
    legs: tuple
    gates38: list


def _choices(ctx, conn, width):
    def option(path, score, legs):
        keys = [li * width + g for li, leg in legs for g in leg.gates]
        return _Choice(path, score, legs, keys)

    with search_effort(ctx.options.search_expansions):
        direct = candidates.generate(ctx, conn, k=min(2, ctx.params.K_reroute))
        revised = getattr(ctx.options, "gestao39", False)
        # A local group can only be installed under hard capacity. Do not
        # spend its search tree on already impossible routes. Ordinary
        # negotiation remains free to probe temporarily congested routes.
        options = [option(Path.on_one_layer(c.route), c.score, ((c.layer, c.path),))
                   for c in direct if not revised or (
                       ctx.board.can_route(conn.net_id, c.layer)
                       and all(ctx.layers[c.layer].state.fits(g, conn.weight)
                               for g in c.path.gates))][:MAX_CHOICES]
        # Include every leg of a multilayer escape in the native reservations.
        # Drop the full-map search workspaces immediately after the probe.
        if ctx.vias and not ctx.late() and (conn.fails or (revised and not options) or not any(
                all(ctx.layers[c.layer].state.fits(g, conn.weight) for g in c.path.gates)
                for c in direct)):
            try:
                # A cheap direct arrival would otherwise stop the probe before
                # it considered a change of layer on a repeatedly blocked net.
                plain = [(c.layer, tuple(c.path.gates)) for c in direct]
                through = find(ctx, conn, hard_cap=True, _failed_direct=plain)
            except SearchDeferred:
                if not options:
                    raise
                return options
            if through is not None and through.joints:
                through.first = None
                legs = tuple((r.layer, path_from_steps(ctx.layers[r.layer].pmap, r.steps))
                             for r in through.routes)
                options = options[:MAX_CHOICES - 1] + [option(through, through.cost, legs)]
        return options


def _conflicts(ctx, options):
    conflicts = defaultdict(dict)
    for a, b in combinations(sorted(options), 2):
        for i, left in enumerate(options[a]):
            for j, right in enumerate(options[b]):
                n = sum(cross_count(ctx.layers[li].pmap, p, q)
                        for li, p in left.legs for lj, q in right.legs if li == lj)
                if n:
                    conflicts[a, i][b, j] = n
    return conflicts


def _watch(ctx, ids, options):
    # Even a failed search has terminals worth monitoring. Limit retained
    # identifiers, including on boards with very long candidate corridors.
    def gates():
        for w in ids:
            conn = ctx.conns[w]
            for layer in ctx.layers:
                for pad in (conn.src, conn.dst):
                    for gate in layer.pmap.pad_edges.get(pad, ()):
                        yield layer.index, gate
        for w in ids:
            for choice in options.get(w, ()):
                for li, path in choice.legs:
                    for gate in path.gates:
                        yield li, gate
            for li, path in ctx.conns[w].airwire.items():
                for gate in path.gates:
                    yield li, gate

    return tuple(dict.fromkeys(islice(gates(), MAX_WATCHED)))


def _remember(ctx, ids, options, history):
    watched = _watch(ctx, ids, options)
    if ids not in history and len(history) >= MAX_HISTORY:
        history.pop(next(iter(history)))
    history[ids] = watched, _signature(ctx, ids, watched)


def _plan(ctx, group, history):
    # A shallow planning view shares live layers but owns the forecasts,
    # selection and counters. No second residual/demand price on the same gates.
    local = copy(ctx)
    local.options = copy(ctx.options)
    local.options.campo_congestionamento = False
    local._pricing37, local._flow, local.workers = True, None, 1
    local.work_metrics, local.events = {}, None
    width = max(layer.pmap.num_edges for layer in ctx.layers)
    options = {}
    ids = tuple(sorted(group))
    revised = getattr(ctx.options, "gestao39", False)
    deferred = 0
    for w in group:
        if not _ready(ctx):
            return []
        try:
            options[w] = _choices(local, ctx.conns[w], width)
        except SearchDeferred:
            if not revised:
                _remember(ctx, ids, options, history)
                raise
            # This wire keeps its place in the regular retry queue.
            deferred += 1
    if deferred:
        m = ctx.work_metrics
        m["replan_deferred_wires39"] = m.get("replan_deferred_wires39", 0) + deferred
    # A work-limit miss is not proof of a geometric dead end. Give the
    # incomplete group another opportunity during the periodic review.
    _remember(ctx, ids, options, history)
    if sum(bool(row) for row in options.values()) < 2 or not _ready(ctx):
        return []
    if revised:
        options = {w: choices for w, choices in options.items() if choices}
        if deferred:
            ctx.work_metrics["replan_partial39"] = ctx.work_metrics.get("replan_partial39", 0) + 1
    local.unrouted = set(options)
    conflicts = _conflicts(local, options)
    if ctx.late():
        return []
    selection = coordinator37.prepare(local, options, width, conflicts)
    if ctx.late():
        return []
    wires = coordinator37.choose(local, local.unrouted, selection)
    for key in ("nodes", "changed", "protected", "truncated"):
        name = "replan_" + key + "38"
        ctx.work_metrics[name] = ctx.work_metrics.get(name, 0) + local.work_metrics[key + "37"]
    return [(w, options[w][selection[w]].path) for w in wires if w in selection]


def _install(ctx, selected):
    """Commit the entire suggestion or undo only this group's inserts."""
    before = ctx.violations()
    keep = False
    ctx.record()
    try:
        for i, (w, proposed) in enumerate(selected):
            if not _ready(ctx):
                return False
            conn = ctx.conns[w]
            with search_effort(ctx.options.search_expansions):
                # Earlier inserts can change slots and even split triangles.
                if i:
                    proposed = (find(ctx, conn, hard_cap=True) if proposed.joints
                                else candidates.replay(ctx, conn, proposed))
                if proposed is None or ctx.late() or not place(ctx, conn, proposed, hard_cap=True):
                    return False
        keep = (not ctx.late() and ctx.violations() <= before - len(selected))
        return keep
    finally:
        if keep:
            ctx.trail = None
        else:
            ctx.undo()
            ctx.rebuild_barrier()


def replan38(ctx, todo) -> list:
    """Place small critical groups and preserve retry order for all remaining IDs."""
    if (not getattr(ctx.options, "gestao38", False) or not coordinator37.enabled(ctx)
            or len(todo) < 2 or ctx.trail is not None or not _ready(ctx)):
        return todo
    history = ctx.__dict__.setdefault("_replan_history38", {})
    metrics = ctx.work_metrics
    attempts = 0
    for group in _groups(ctx, todo):
        if attempts >= MAX_GROUPS or ctx.late():
            break
        ids = tuple(sorted(group))
        if ids in history and not (getattr(ctx.options, "gestao39", False) and ctx.rounds % 10 == 0):
            watched, previous = history[ids]
            if _signature(ctx, ids, watched) == previous:
                metrics["replan_skips38"] = metrics.get("replan_skips38", 0) + 1
                continue
        attempts += 1
        metrics["replan_groups38"] = metrics.get("replan_groups38", 0) + 1
        try:
            selected = _plan(ctx, group, history)
            if len(selected) >= 2 and _install(ctx, selected):
                metrics["replan_placed38"] = metrics.get("replan_placed38", 0) + len(selected)
        except SearchDeferred:
            metrics["replan_deferred38"] = metrics.get("replan_deferred38", 0) + 1
    return [w for w in todo if w in ctx.unrouted]
