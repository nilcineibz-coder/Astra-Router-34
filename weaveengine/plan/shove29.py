"""Bindings for the Model 29 Rust displacement solver and regional transactions."""
from dataclasses import dataclass
from shapely.geometry import LineString
from shapely import get_parts

from weaveengine.board import drawn_width
from weaveengine.execution import fixed_fanout_ids


@dataclass(frozen=True)
class Move:
    via: object
    roots: frozenset
    removed: frozenset
    tracks: tuple
    details: dict


def enabled(ctx, board):
    return (board.native_easyeda and getattr(ctx.options, 'regional_recovery', False)
            and getattr(ctx.options, 'geometria_incremental', False))


def origin(ctx):
    """Capture only the IDs, owners and centres before the private cleanup."""
    simple = {w: c.layer for w,c in ctx.conns.items() if c.parent is None and c.layer is not None and not c.pieces}
    via_owners = {}
    for c in ctx.conns.values():
        if c.parent is not None:
            for pid in (c.src,c.dst):
                via_owners.setdefault(pid,set()).add(c.parent)
    centres = {i: (site.centre, via_owners.get(i,set()))
               for i,site in ctx.layers[0].pmap.sites.items() if site.active and not site.keep}
    return simple, centres


def _emit(ctx, target, action, **extra):
    if getattr(ctx, 'events', None) is not None:
        ctx.events(dict(type="shove29", variant=ctx.variant, round=ctx.rounds,
                        wire=target.wire_id, action=action, **extra))


def _unchanged_outside(area, before, after):
    a, b = LineString(before), LineString(after)
    return (area.covers(a.difference(b.buffer(1e-8))) and
            area.covers(b.difference(a.buffer(1e-8))))


def moves(ctx, base, target, guide, area, owners, layer, check, via=None):
    """Convert the exact live window to native rows. Never edit input polylines."""
    from weaveengine import _core
    from weaveengine.plan.regional import locked_roots
    board = base.board
    if not enabled(ctx, board):
        return
    check()
    rules=board.rules
    fixed=fixed_fanout_ids(base,"stub") | locked_roots(ctx)
    for key in ("fanout_wires","local_necks","humanization_widths"):
        fixed.update(base.stats.get(key,()))
    old=getattr(ctx,"_shove29_origin",None)
    layers=[k for k in range(len(board.layers)) if (layer is None or layer==k)
            and board.can_route(target.net_id,k)]
    if not layers:
        return
    guard=area.buffer(max(4*rules.pitch,rules.via_site_spacing))
    pad=None if via is None else via.via
    driver=None
    skipped=frozenset()
    inherited=()
    previous=frozenset()
    if via is not None:
        if old is not None:
            original=next((p.centre for p in base.vias if p.pad_id==pad.pad_id), None)
            if old[1].get(pad.pad_id)!=(original,via.roots):
                return
        skipped=via.removed
        previous=via.roots
        inherited=via.tracks
        driver=(pad.net_id,pad.centre,pad.radius,pad.clearance,
                [k for k in range(len(board.layers)) if pad.on(k)])
    lines=[]
    relevant=set(layers)
    if driver is not None:
        relevant.update(driver[-1])
    for w,pts in base.polylines.items():
        li=base.wire_layer[w]
        if li not in relevant or w in skipped or len(pts)<2 or not guard.intersects(LineString(pts)):
            continue
        c=ctx.conns.get(w)
        net=base.wire_net[w]
        movable=(w not in fixed and w!=target.wire_id and w in base.wire_pads and c is not None
                 and c.parent is None and not c.pieces and c.layer==li and c.net_id==net
                 and (old is None or old[0].get(w)==li))
        lines.append((w,net,li,drawn_width(board,net,w,base.stats),list(pts),movable))
    if not any(r[-1] for r in lines):
        _emit(ctx,target,"no_movable")
        return
    sentinel=min(0,min(r[0] for r in lines))-1
    for i,(net,li,pts,ends) in enumerate(inherited):
        lines.append((sentinel-i,net,li,rules.drawn(net),list(pts),False))
    pads={p.pad_id:p for p in (*board.pads,*base.vias)}
    if pad is not None:
        pads[pad.pad_id]=pad
    shapes=[]
    for item in (*pads.values(),*board.obstacles):
        if not guard.intersects(item.shape):
            continue
        for shape in get_parts(item.shape):
            if shape.geom_type!="Polygon":
                continue
            for li in sorted(relevant):
                if item.on(li):
                    shapes.append((item.net_id,li,rules.apart(item.clearance),list(shape.exterior.coords)))
    check()
    changes=_core.shove29(lines,shapes,list(guide.coords),area.bounds,target.net_id,
                          rules.drawn(target.net_id),rules.clearance,rules.pitch,layers,sorted(owners),driver)
    _emit(ctx,target,"planned",proposals=len(changes),with_via=via is not None,
          stages=[kind for kind,_,_ in changes])
    for kind,cost,rows in changes:
        check()
        shifted=frozenset(w for w,_ in rows)
        tracks=tuple((base.wire_net[w],base.wire_layer[w],tuple(points),base.wire_pads[w])
                     for w,points in rows)
        # Splitting a long oblique edge introduces floating point roundoff.
        # Check both changed portions at geometry precision. No electrical
        # clearance is reduced, and the unrounded result goes to the DRC.
        if not all(_unchanged_outside(area, base.polylines[w], points) for w,points in rows):
            _emit(ctx, target, "outside_window", stage=kind)
            continue
        yield Move(pad,shifted|previous,shifted|skipped,inherited+tracks,
                   dict(shove29=kind,shove29_count=len(rows),shove29_cost=cost,shove29_wires=sorted(shifted)))


def retry(ctx, base, target, check):
    """One local attempt on the disposable, replayed copy of a saved checkpoint.

    The caller has already tried hard-cap insertion. No live worker or archived
    snapshot is edited here. Published geometry and its topology are rebuilt
    together and must be approved by the parent validator.
    """
    from time import monotonic
    from shapely.geometry import box
    from shapely.errors import GEOSException
    from weaveengine import _core
    from weaveengine.plan import regional
    from weaveengine.topo.effort import SearchDeferred
    from weaveengine.router import _realize, _draft
    from weaveengine.bounded import _finish_checkpoint
    a,b=ctx.pad_centre(target.src),ctx.pad_centre(target.dst)
    windows=_core.adaptive_windows(a,b,base.board.outline.bounds,regional.PADDING,regional.MAX_SPAN,base.board.rules.pitch)
    if not windows:
        return None
    stop=monotonic()+regional.SECONDS/2
    def within():
        check()
        if monotonic()>=stop:
            raise regional.Expired()
    guide=LineString([a,b])
    area=box(*windows[0]).intersection(base.board.outline)
    if area.is_empty:
        return None
    try:
        for move in moves(ctx,base,target,guide,area,(),None,within):
            try:
                patch=regional._solve(ctx,base,[target.wire_id],move.removed,{},area,0,within,move=move)
            except (SearchDeferred, GEOSException, ValueError, RuntimeError):
                continue
            if patch is None:
                continue
            within()
            saved=ctx.snapshot()
            try:
                regional.install(ctx,patch)
                lines,issues,nets=_realize(ctx)
                if issues:
                    continue
                candidate=_draft(ctx,lines,[],nets)
                _finish_checkpoint(candidate,ctx.options,check)
                candidate.stats["_shove29_trial"]=dict(move.details,shove29_source="checkpoint",
                                                        shove29_contact=(target.net_id,target.src,target.dst))
                return candidate
            finally:
                ctx.restore(saved)
    except regional.Expired:
        pass
    return None
