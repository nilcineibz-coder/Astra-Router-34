"""Physical windows for the independent contact and escape workers.

Polygons are inflated only to steer the raster. Every final edge must still
pass the editor and a candidate is never published by this module.
"""
from dataclasses import dataclass
from math import ceil, dist, sqrt

import shapely as sh
from shapely.geometry import LineString, Point, box
from shapely.ops import nearest_points

from weaveengine import _core
from weaveengine.plan.dogbone40 import escapes
from weaveengine.plan.islands import copper_access, polygons


@dataclass(frozen=True)
class Port:
    xy: tuple
    pin: int
    stubs: tuple = ()
    layer: int = -1
    cost: float = 0.


def contacts(editor, groups, witness, check):
    """Get entry points on either *electrical* group, including via barrels and trunks."""
    n, a, b = witness
    result = editor.result
    access = copper_access(result, n, check)
    board = editor.board
    layers = [k for k in range(len(board.layers)) if board.can_route(n,k)]
    sides = []
    for i, j in ((a,b),(b,a)):
        group = next(set(s) for s in groups[n] if i in s)
        dest = Point(editor._pads[j].centre)
        closest = sorted(group, key=lambda k:(dist(editor._pads[k].centre, dest.coords[0]), k))
        choices = list(dict.fromkeys([i,*closest[:5]]))
        ports = {k: {} for k in layers}
        for pid in choices:
            p = editor._pads[pid]
            for k in layers:
                if not p.on(k):
                    continue
                for point in (p.centre, nearest_points(p.shape, dest)[0].coords[0]):
                    xy = editor._check.xy(point)
                    if p.shape.distance(Point(xy)) < 1e-5:
                        ports[k][xy] = Port(xy,pid)
        for via in result.vias:
            part=access['vias'].get(('pad',via.pad_id))
            if via.net_id == n and part and group.intersection(part):
                for k in layers:
                    if via.on(k):
                        xy=editor._check.xy(via.centre)
                        ports[k][xy]=Port(xy,i)
        for k, line, part in access['traces']:
            if k not in ports or not group.intersection(part):
                continue
            check()
            point = nearest_points(line, dest)[0]
            for pos in (point, line.interpolate(.5,normalized=True)) if line.geom_type=='LineString' else (point,):
                xy=editor._check.xy(pos.coords[0])
                ports[k][xy]=Port(xy,i)
        sides.append((choices, {k:sorted(rows.values(),key=lambda x:(dist(x.xy,dest.coords[0]),x.xy))[:32]
                                for k,rows in ports.items()}))
    return sides


def _mask(editor,n,k,window,step,check):
    lc = editor._check
    radius = editor.width(n)/2
    padding = radius + lc.max_gap + .003
    clipped = window.buffer(step*2,quad_segs=1)
    outer = lc.outline.buffer(-lc.edge-radius-.002,quad_segs=8)
    shapes = [clipped.difference(outer)]
    for index,row in enumerate(lc.nearby(k,window,padding)):
        if index%50==0:
            check()
        if not row.keepout and row.net==n:
            continue
        offset = radius + .001 + (0 if row.keepout else max(lc.clearance,row.clearance))
        if row.line is not None:
            obj = row.line.buffer(offset+row.width/2,quad_segs=12)
        elif row.centre is not None:
            obj = row.centre.buffer(offset+row.radius,quad_segs=12)
        else:
            obj = row.shape.buffer(offset,quad_segs=12)
        if obj.intersects(clipped):
            shapes.append(obj)
    for layer,region,lo,hi,_ in getattr(editor.board,'width_regions',()):
        if layer==k and not _core.region_width_ok(2*radius,lo,hi) and region.intersects(window):
            shapes.append(region.buffer(radius))
    x,y=window.bounds[:2]
    result=[]
    for shape in shapes:
        for p in polygons(shape):
            result.append([[((u-x)/step,(v-y)/step) for u,v in ring.coords]
                           for ring in (p.exterior,*p.interiors)])
    return result


def _simplify(editor,n,k,points,check):
    lc=editor._check
    def ok(pts):
        t=lc.track(('channel40',-1),k,n,pts,editor.width(n))
        return t is not None and t.line.is_simple and not lc.blocked(t)
    path=[]
    for point in points:
        if not path or path[-1]!=point:
            path.append(point)
    if len(path)<2:
        return None
    # Shortcuts keep 45-degree bends where feasible. Never cut a corner
    # solely because both sampled grid vertices were free.
    out=[path[0]]
    i=0
    while i<len(path)-1:
        check()
        found=False
        for j in range(min(i+12,len(path)-1),i,-1):
            for pts in (_core.manual_path(path[i],path[j],False),
                        _core.manual_path(path[i],path[j],True),[path[i],path[j]]):
                if ok(pts):
                    out.extend(tuple(p) for p in pts[1:])
                    i=j
                    found=True
                    break
            if found:
                break
        if not found:
            return None
    return tuple(out) if ok(out) else None


def _route(editor,n,layer,left,right,check,depth,metrics):
    lc=editor._check
    pitch=editor.rules.pitch
    via_price=max(pitch,editor.diameter)*max(.1, editor.settings.via_cost_factor)
    def price(p):
        return p.cost + (via_price if p.stubs else 0.)
    scored=sorted(((dist(a.xy,b.xy)+price(a)+price(b),i,j) for i,a in enumerate(left)
                   for j,b in enumerate(right) if a.xy!=b.xy and
                   bool(a.stubs)+bool(b.stubs)<=editor.settings.max_vias))
    if not scored:
        return
    # The nearest alternate contact may lie in a sealed pocket. Keep
    # several distinct access choices on both sides in the same search.
    left=list(dict.fromkeys(left[i] for _,i,j in scored[:96]))[:24]
    right=list(dict.fromkeys(right[j] for _,i,j in scored[:96]))[:24]
    for _,i,j in sorted((dist(a.xy,b.xy)+price(a)+price(b),i,j) for i,a in enumerate(left)
                        for j,b in enumerate(right) if a.xy!=b.xy)[:5]:
        check()
        path=_simplify(editor,n,layer,[left[i].xy,right[j].xy],check)
        if path:
            yield left[i],right[j],path
            return
    x,y=left[0].xy
    u,v=right[0].xy
    border=max(2.5,6*pitch)*(1+depth)
    window=box(min(x,u)-border,min(y,v)-border,max(x,u)+border,max(y,v)+border)
    x,y,u,v=window.bounds
    step=max(min(.125,pitch/(3.5+depth)),.05,sqrt((u-x)*(v-y)/550000),(u-x)/4096,(v-y)/4096)
    nx,ny=ceil((u-x)/step)+1,ceil((v-y)/step)+1
    if nx*ny>800000:
        return
    mask=_mask(editor,n,layer,window,step,check)
    def terminal(p):
        return ((p.xy[0]-x)/step,(p.xy[1]-y)/step,price(p)/step)
    metrics['grids']+=1
    for retry in range(3):
        check()
        if not left or not right:
            break
        found=_core.channel40(nx,ny,mask,list(map(terminal,left)),list(map(terminal,right)))
        if found is None:
            break
        i,j,raw=found
        path=_simplify(editor,n,layer,[lc.xy((x+px*step,y+py*step)) for px,py in raw],check)
        if path:
            yield left[i],right[j],path
            break
        if len(left)>len(right):
            left.pop(i)
        else:
            right.pop(j)


def _assemble(editor,net,k,a,b,path):
    necks={}
    lines=[]
    vias=[]
    width=editor.width(net)
    for port in (a,b):
        if not port.stubs:
            continue
        vias.append(port.xy)
        for w,points in port.stubs:
            if w<width-1e-6:
                necks[len(lines)]=port.pin
            lines.append((port.layer,w,points))
    if len(vias)>editor.settings.max_vias or (len(vias)==2 and
            dist(*vias)<editor.rules.via_site_spacing):
        return None
    lines.append((k,width,path))
    return dict(lines=lines,vias=vias,necks=necks,moves={},cost=0.)


def channels(editor,witness,sides,check,depth,metrics,*,dogbone,allow_neck):
    n,a,b=witness
    layers=sorted(sides[0][1],key=lambda k:(editor.settings.layer_cost.get(editor.board.layers[k],1.),k))
    ends=[]
    for (pids,existing),other in zip(sides,[b,a]):
        ports={k:list(existing[k]) for k in layers}
        if dogbone and editor.settings.use_vias and editor.settings.max_vias:
            for pid in pids[:1+depth]:
                check()
                pad=editor._pads[pid]
                options=escapes(editor,pad,editor._pads[other].centre,check,allow_neck=allow_neck,limit=8+depth*3)
                metrics['exits']+=len(options)
                for candidate in options:
                    for k in layers:
                        if not pad.on(k):
                            ports[k].append(Port(tuple(candidate['xy']),pid,candidate['stubs'],
                                                 candidate['layer'],candidate['cost']))
        ends.append(ports)
    for k in layers:
        check()
        left,right=ends[0][k],ends[1][k]
        if not left or not right:
            continue
        if dogbone and not any(t.stubs for t in (*left,*right)):
            continue
        for l,r,path in _route(editor,n,k,left,right,check,depth,metrics):
            candidate=_assemble(editor,n,k,l,r,path)
            if candidate is not None:
                yield candidate
