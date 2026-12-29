"""Marshal current obstacles, not full A* searches, to the worker's Rust history."""
from collections import defaultdict
from weaveengine.plan.feedback34 import _edge


def clear(ctx):
    ctx.__dict__.pop("_joint_groups39", None)
    ctx.__dict__.pop("_repeats39", None)
    for layer in ctx.layers:
        layer.state.__dict__.pop("_tolls39", None)


def observe(ctx, history, attempts, over):
    """Use real attempts once per negotiation turn. An unrelated gain never
    promotes an old hint. Check gate positions again when applying a toll."""
    clear(ctx)
    hints = getattr(ctx, "_regional_hints", {})
    data = {}
    for wire in attempts:
        hint = hints.get(wire)
        if hint is None or wire not in ctx.unrouted:
            continue
        layer = ctx.layers[hint.layer]
        gate = hint.gate
        if gate is None:
            data[wire] = (hint.layer, None, hint.point, (hint.point, hint.point), 0., ())
        else:
            edge = _edge(layer.pmap, gate)
            if edge and edge[0] == 0 and tuple(layer.pmap.edge_mid_list[gate]) == tuple(hint.point):
                data[wire] = (hint.layer, gate, hint.point, edge[1:], layer.state.cap[gate], hint.blockers[:8])
        if len(data) >= 2048:
            break
    # Include paths that actually collide on a full passage, regardless of
    # whether their endpoints share a component. Do not track each segment.
    for layer, gate in over:
        if len(data) >= 2048:
            break
        if not 0 <= gate < layer.pmap.num_edges or layer.state.overflow(gate) <= 0:
            continue
        edge = _edge(layer.pmap, gate)
        if edge is None or edge[0] != 0:
            continue
        roots = []
        for item in layer.state.gate_order[gate]:
            if item in ctx.conns:
                parent = ctx.conns[item].parent
                root = item if parent is None else parent
                if root not in roots:
                    roots.append(root)
                if len(roots) == 8:
                    break
        if not roots:
            continue
        for wire in roots:
            data.setdefault(wire, (layer.index, gate, layer.pmap.edge_mid_list[gate], edge[1:],
                                   layer.state.cap[gate], roots))
    decisions, families, size = history.observe(ctx.rounds, ctx.board.rules.pitch,
        [(wire, li, pt, ends, capacity, owners)
         for wire, (li, _, pt, ends, capacity, owners) in data.items()])
    repeats = ctx._repeats39 = {w: n for w, n, _ in decisions if n > 1}
    ctx._joint_groups39 = families
    local = defaultdict(dict)
    for wire, _, toll in decisions:
        li, gate, _, ends, *_ = data[wire]
        if not toll or gate is None:
            continue
        net = ctx.conns[wire].net_id
        # Repeated branches of one net pay once. The physical DRC overlay
        # already prices its proven conflicts and takes precedence.
        physical = getattr(ctx.layers[li].state, "_feedback34", None) or {}
        if any(id_ == gate for id_, _, _ in physical.get(net, ())):
            continue
        bucket = local[li, net]
        if len(bucket)<8 and (gate not in bucket or bucket[gate][2] < toll):
            bucket[gate] = (gate, tuple(sorted((tuple(ends[0]), tuple(ends[1])))), toll)
    for (li, net), cost in local.items():
        ctx.layers[li].state.__dict__.setdefault("_tolls39", {})[net] = list(cost.values())
    if ctx.events is not None:
        ctx.events(dict(type="conflicts39", variant=ctx.variant, round=ctx.rounds, remembered=size,
                        observed=len(decisions), recurring=len(repeats), joint=len(families),
                        tolls=sum(map(len,local.values())), peak=max(repeats.values(), default=0),
                        windows=sum(w in ctx.unrouted and n >= 4 for w,n in repeats.items())))
    return bool(families) or any(n >= 3 and w in ctx.unrouted for w, n in repeats.items())


def targets(ctx):
    return {wire for wire,hits in getattr(ctx,"_repeats39",{}).items()
            if hits == 4 and wire in ctx.unrouted}
