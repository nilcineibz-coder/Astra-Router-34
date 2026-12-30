"""Native EasyEDA routing adapter. Shape coordinates use mil until the final transform."""
import json
import math
from collections import Counter, defaultdict

from shapely import affinity
from shapely.geometry import LineString, Point, Polygon, box
from shapely.ops import unary_union

from weaveengine.board import Board, Component, Obstacle, Pad, Rules
from weaveengine.io.dsn import Design
from weaveengine.io.easyeda_project import MIL

ROUTE_TAGS = {"PCB": {"RULE", "RULE_SELECTOR", "NET", "LAYER_PHYS", "LINE", "ARC", "VIA",
                      "FILL", "REGION", "POUR", "POURED", "STRING", "POLY"},
              "FOOTPRINT": {"FILL", "REGION", "POLY", "STRING", "LINE", "ARC"}}


class ProjectBoard(str):
    """A filesystem path with a frozen choice of board and revision, also pickled by spawn."""
    @classmethod
    def select(cls, path, uid, revision, redo=False):
        result = cls(path)
        result.uid, result.revision, result.redo = uid, revision, redo
        return result


def arc(a, b, angle):
    if a == b:
        return [a]
    theta = math.radians(angle)
    if not 0 < abs(theta) < 2*math.pi:
        raise ValueError("Unsupported angle in a native arc.")
    x,y = a
    dx,dy = b[0]-x,b[1]-y
    k = .5/math.tan(theta/2)
    cx,cy = x+dx/2-dy*k, y+dy/2+dx*k
    radius = math.hypot(x-cx,y-cy)
    # Bound the chord error to 0.01 mil.
    step = 2*math.acos(max(-1., 1-.01/radius))
    count = max(1,math.ceil(abs(theta)/step))
    start = math.atan2(y-cy,x-cx)
    return [(cx+radius*math.cos(start+theta*i/count),cy+radius*math.sin(start+theta*i/count))
            for i in range(1,count)] + [b]


def ring(path):
    if path[0] == "CIRCLE":
        _,x,y,r,*_ = path
        return Point(x,y).buffer(r,quad_segs=48)
    if path[0] == "R":
        _,x,y,w,h,rotation,*_ = path
        return affinity.rotate(box(x,y-h,x+w,y),rotation,origin=(x,y))
    return Polygon(path_points(path)).buffer(0)


def path_points(path):
    pts = [(path[0],path[1])]
    i = 2
    while i < len(path):
        if path[i] == "L":
            i += 1
        if path[i] in ("ARC","CARC"):
            angle,x,y = path[i+1:i+4]
            pts.extend(arc(pts[-1],(x,y),angle))
            i += 4
        else:
            if isinstance(path[i],str):
                raise ValueError(f"Unsupported geometry command: {path[i]}")
            pts.append((path[i],path[i+1]))
            i += 2
    return pts


def region(paths):
    if not isinstance(paths[0],list):
        paths = [paths]
    geom = ring(paths[0])
    for path in paths[1:]:
        geom = geom.symmetric_difference(ring(path))
    return geom


def pad_shape(spec):
    kind = spec["padType"]
    if kind == "POLYGON":
        return region(spec["path"])
    w,h = spec["width"],spec["height"]
    if kind == "ELLIPSE":
        return affinity.scale(Point(0,0).buffer(1,quad_segs=48),w/2,h/2,origin=(0,0))
    if kind in ("RECT","OVAL"):
        r = min(w,h)/2 if kind=="OVAL" else min(w/2,h/2,spec.get("radius",0))
        if r <= 0:
            return box(-w/2,-h/2,w/2,h/2)
        core = LineString([(-w/2+r,-h/2+r),(w/2-r,h/2-r)]) if 2*r==min(w,h) else box(-w/2+r,-h/2+r,w/2-r,h/2-r)
        return core.buffer(r,quad_segs=32)
    raise ValueError(f"Unsupported pad shape: {kind}")


def entries(rows, tag):
    return ((key,v) for (kind,key),v in rows.items() if kind==tag)


def rules_for(rows, net_ids):
    definitions, defaults, selectors = {}, {}, {}
    for key,v in entries(rows,"RULE"):
        _,kind,name = json.loads(key)
        definitions[kind,name] = v["ruleContext"]
        if v.get("ruleState")=="DEFAULT":
            defaults[kind] = name
    for key,v in entries(rows,"RULE_SELECTOR"):
        _,(kind,name) = json.loads(key)
        selectors[kind,name] = v.get("ruleKeyValue",{})
    def chosen(kind, net="", *, optional=False):
        name = selectors.get(("NET",net),{}).get(kind) or selectors.get(("NET_CLASS",net),{}).get(kind) or defaults.get(kind)
        if (kind,name) not in definitions:
            if optional:
                return {}
            raise ValueError(f"Unresolved native {kind} rule: {name}")
        return definitions[kind,name]
    def width(net):
        values = {round(float(v["stroDef"])*MIL,9) for v in chosen("TRACK",net)["track"]["content"]}
        if len(values)!=1 or min(values)<=0:
            raise ValueError(f"Variable trace widths by layer are unsupported for net {net}")
        return values.pop()
    clear = edge = hole = reserved = drill_gap = 0.
    for net in ["",*net_ids]:
        other = chosen("OTHER", net, optional=True)
        drill_gap = max(drill_gap, float(other.get("holeClearance") or 0) * MIL)
        for layer in chosen("SAFE",net)["safeSpacing"]:
            if not layer.get("isOpen"):
                continue
            matrix = layer["content"]
            if len(matrix) != 13 or any(len(row) != i+1 for i,row in enumerate(matrix[:11])) or any(len(row)<11 for row in matrix[11:]):
                raise ValueError("Unrecognized EasyEDA clearance matrix.")
            # EasyEDA 3: track=0, via=5, pour=7, slot=8, outline=11, hole=12.
            # Only tracks and vias are added by this router. Distances between
            # two existing objects must not inflate the pitch of every track.
            for new in (0,5):
                clear=max(clear, *(matrix[max(i,new)][min(i,new)]*MIL for i in (0,1,2,3,4,5,6,9,10)))
                edge=max(edge,matrix[11][new]*MIL)
                hole=max(hole,matrix[12][new]*MIL)
                reserved=max(reserved,matrix[7][new]*MIL,matrix[8][new]*MIL)
    if clear <= 0:
        raise ValueError("The clearance rule has no usable value.")
    via = chosen("RADIUS")
    rules = Rules(width(""),clear,edge_clearance=edge,via_diameter=2*via["defRadius"]*MIL,
                  via_drill=2*via["defInner"]*MIL,net_width={i:width(net) for net,i in net_ids.items()},
                  electrical_clearance=clear,electrical_edge=edge,electrical_hole_clearance=hole,
                  via_hole_spacing=drill_gap, via_clearance=max(clear,hole-(via["defRadius"]-via["defInner"])*MIL),protect_class_widths=True)
    from weaveengine._core import escape_floor
    for net, i in net_ids.items():
        rows = chosen("TRACK", net)["track"]["content"]
        rules.escape_widths[i] = escape_floor(rules.width(i), [
            float(row["stroMin"]) * MIL if row.get("stroMin") else None for row in rows])
    rules.electrical_via_drill = 2 * float(via.get("minInner") or via["defInner"]) * MIL
    rules.electrical_via_diameter = 2 * float(via.get("minRadius") or via["defRadius"]) * MIL
    return rules,reserved

def cached_fill(cache, boundary, version):
    if not cache or not cache.get("pourFill"):
        return None
    shapes = []
    try:
        for piece in cache["pourFill"]:
            paths = piece["path"]
            if piece["fill"]:
                shapes.append(region(paths))
            else:
                shapes.append(unary_union([LineString(path_points(path)) for path in paths])
                              .buffer(piece["strokeWidth"] / 2))
    except (ValueError, KeyError, IndexError, TypeError):
        return None
    geometry = unary_union(shapes)
    if geometry.is_empty:
        return None
    # Verified against DOCHEAD.editVersion 3.2.209 files. For an unknown
    # producer accept a scale only when the outline disambiguates it.
    scales = (10,) if version == "3.2.209" else (1, 10)
    envelope = boundary.buffer(2)
    candidates = [scaled for factor in scales
                  if envelope.covers(scaled := affinity.scale(geometry, factor, factor, origin=(0, 0)))]
    return candidates[0] if len(candidates) == 1 else None


def make_design(title, rows, docs, redo=False, *, easyeda_planos="redes"):
    if easyeda_planos not in ("redes", "obstaculos"):
        raise ValueError("Unknown EasyEDA plane mode.")
    if redo:
        raise ValueError("The imported copper is preserved. Remove sections to reroute in CAD.")
    outline = None
    for _,v in entries(rows,"POLY"):
        if v.get("polyType")=="BOARD_OUTLINE":
            g = ring(v["path"])
            outline = g if outline is None else outline.symmetric_difference(g)
    if outline is None or outline.geom_type!="Polygon" or outline.is_empty:
        raise ValueError("The native board outline is missing or contains separate boards.")
    xmin,ymin,_,_ = outline.bounds
    def world(shape):
        return affinity.affine_transform(shape,[MIL,0,0,MIL,-xmin*MIL,-ymin*MIL])
    layer_ids = {json.loads(key)[1]: v["layerType"] for key,v in entries(rows,"LAYER") if v.get("use")
                 and v["layerType"] in ("TOP","BOTTOM","SIGNAL","PLANE","INNER")}
    top, = (n for n in layer_ids if layer_ids[n] == "TOP")
    bottom, = (n for n in layer_ids if layer_ids[n] == "BOTTOM")
    stack = {json.loads(k)[1]:v["zIndex"] for k,v in entries(rows,"LAYER_PHYS")}
    inner = set(layer_ids) - {top, bottom}
    if any(n not in stack for n in inner):
        raise ValueError("An active internal layer has no position in the EasyEDA stackup.")
    physical = [top, *sorted(inner, key=lambda n: (stack[n], n)), bottom]
    names = ["TopLayer", *(f"Inner{i}" for i in range(1, len(physical) - 1)), "BottomLayer"]
    indices = {n:i for i,n in enumerate(physical)}
    net_ids = {n:i for i,n in enumerate(sorted({json.loads(k)[1] for k,v in entries(rows,"NET") if json.loads(k)[1]}))}
    names_by_key = defaultdict(list)
    for name in net_ids:
        names_by_key[name.strip().casefold()].append(name)
    warnings = {}
    rules,reserved_clearance = rules_for(rows,net_ids)
    board = Board(world(outline), rules, layers=names, native_easyeda=True, allow_empty_layers=True, net_names={i:n for n,i in net_ids.items()})
    design = Design(title,board,"mil",1000,net_ids=net_ids,via_padstack="via0",
                    via_shapes=[["circle",n,str(rules.via_diameter/MIL)] for n in names])
    design.native_origin = (xmin, ymin)
    design.native_layers = dict(zip(names, physical))
    design.native_owners = []
    bindings = {}
    for k,v in entries(rows,"PAD_NET"):
        _,owner,num,pid=json.loads(k)
        bindings[owner,str(num),pid]=v.get("padNet","")
    attrs = defaultdict(dict)
    for _,v in entries(rows,"ATTR"):
        attrs[v["parentId"]][v["key"]] = v.get("value","")
    seen_pads=set()
    counts=Counter()
    known_pours = Counter()
    def warn(message):
        warnings[message] = None

    def net_id(name, *, pour=None):
        if not name:
            return -1
        if name in net_ids:
            return net_ids[name]
        matches = names_by_key[name.strip().casefold()]
        if len(matches) == 1:
            warn(f"Net {name!r} interpreted as {matches[0]!r}.")
            return net_ids[matches[0]]
        if pour is not None:
            warn(f"POUR {pour}: no unique match for net {name!r}. Copper reserved.")
            return -1
        raise ValueError(f"Net without a unique declaration: {name}")
    def layers(layer,back=False):
        if back and layer in (top, bottom):
            layer = bottom if layer == top else top
        return None if layer==12 else frozenset([indices[layer]])
    def placed(geom, comp):
        if comp is not None:
            if comp["layerId"]==bottom:
                geom=affinity.scale(geom,1,-1,origin=(0,0))
            geom=affinity.rotate(geom,comp["angle"],origin=(0,0))
            geom=affinity.translate(geom,comp["x"],comp["y"])
        return world(geom)
    def add_pad(pid,v,owner="",comp=None,part=None):
        if v.get("specialPad"):
            raise ValueError("Pads with layer-specific copper are unsupported.")
        shape=affinity.rotate(pad_shape(v["defaultPad"]),v["padAngle"],origin=(0,0))
        shape=placed(affinity.translate(shape,v["centerX"],v["centerY"]),comp)
        if shape.geom_type!="Polygon" or shape.is_empty:
            raise ValueError(f"Incompatible pad geometry: {owner}/{pid}")
        num=str(v["num"])
        seen_pads.add((owner,num,pid))
        name=bindings.get((owner,num,pid),v.get("netName",""))
        on=layers(v["layerId"],part is not None and part.side=="back")
        if v["layerId"]==12 and not v.get("plated",True):
            board.obstacles.append(Obstacle(shape,layers=on))
            return
        idx=len(board.pads)
        board.pads.append(Pad(idx,net_id(name),shape,f"{part.reference}-{num}" if part else num,on))
        if v.get("hole") and max(v["hole"].get("width",0), v["hole"].get("height",0))>0:
            board.pads[-1].clearance = max(rules.clearance,rules.electrical_hole_clearance)
        if part is not None:
            part.pads.append(idx)
    # A REGION is not copper. Keep the source selector and layer scope separate.
    board.width_regions = []
    board.pour_keepouts = []
    scoped = {json.loads(i)[1][1]: spec for i,spec in entries(rows,"RULE_SELECTOR")
              if json.loads(i)[1][0]=="REGION"}
    tracks = {json.loads(i)[2]: spec.get("ruleContext",{}).get("track",{})
              for i,spec in entries(rows,"RULE") if json.loads(i)[1]=="TRACK"}
    def add_artwork(objects,comp=None):
        back=comp is not None and comp["layerId"]==bottom
        for (tag,k),v in objects.items():
            lid=v.get("layerId")
            if lid not in layer_ids and lid!=12:
                continue
            on=layers(lid,back)
            if tag=="POUR":
                boundary=region(v["path"])
                cached=objects.get(("POURED",json.dumps(["POURED",k],separators=(",",":"))))
                counts[tag] += 1
                counts["cache"] += bool(cached and cached.get("pourFill"))
                net = net_id(v.get("netName", ""), pour=k)
                if easyeda_planos == "redes" and net >= 0 and on is not None:
                    layer = next(iter(on))
                    board.pours.append((net, layer, placed(boundary, comp)))
                    board.pour_order.append((int(v.get("order") or 0), k))
                    known_pours[net, layer] += 1
                    continue
                counts["obstaculos"] += 1
                version = cached.get("_edit_version") if cached else None
                geometry = cached_fill(cached, boundary, version)
                if geometry is None:
                    if cached and cached.get("pourFill"):
                        warn(f"POUR {k}: the cached fill does not match the outline. Outline reserved.")
                    counts["reservas"]+=1
                    geometry=boundary
                # Reserve the actual copper, without inferring any terminal connections.
                for polygon in getattr(geometry,"geoms",[geometry]):
                    board.obstacles.append(Obstacle(placed(polygon,comp),-1,on,
                                                    clearance=reserved_clearance,copper=True))
                continue
            if tag=="REGION":
                from weaveengine._core import region_policy
                zone = placed(region(v["path"]),comp)
                selector = scoped.get(k,{}) if comp is None else {}
                selected = selector.get("ruleKeyValue") or {}
                track = tracks.get(selected.get("TRACK"),{})
                limits = []
                if (set(selected)=={"TRACK"} and track.get("isOpen") and
                        not selector.get("copperValue") and not selector.get("innerPlaneValue")):
                    try:
                        limits = [(float(row["stroMin"]),float(row["stroDef"]),float(row["stroMax"]))
                                  for row in track["content"] if row.get("layerId") in (lid,12)]
                    except (KeyError,TypeError,ValueError):
                        limits = []
                bans = [str(kind) for kind in v.get("prohibitType") or ()]
                for at in sorted(on if on is not None else range(len(physical))):
                    block, via, pour, known, width = region_policy(v.get("regionType") or "",bans,
                        layer_ids[physical[at]]=="PLANE",limits)
                    if not known:
                        warn(f"REGION {k} has no resolved rule. Protected against traces, vias and plane fills.")
                    if via and not any(area is zone for area in board.no_via):
                        board.no_via.append(zone)
                    if pour:
                        board.pour_keepouts.append((at,zone))
                    if width is not None:
                        board.width_regions.append((at,zone,*width,k))
                    if block:
                        item=Obstacle(zone,-1,frozenset([at]))
                        item.track_region=True
                        item.region_id=k
                        board.obstacles.append(item)
                continue
            elif tag=="FILL":
                geom=region(v["path"])
                n=net_id(v.get("netName",""))
            elif tag in ("LINE","ARC"):
                a=(v["startX"],v["startY"]); b=(v["endX"],v["endY"])
                pts=[a,b] if tag=="LINE" else [a,*arc(a,b,v["angle"])]
                if len(set(pts))<2:
                    continue
                geom=LineString(pts).buffer(v["width"]/2,quad_segs=24)
                n=net_id(v.get("netName",""))
            elif tag in ("STRING","POLY"):
                try:
                    geom = region(v["path"]).buffer(max(v.get("strokeWidth", 0), v.get("width", 0)) / 2)
                    if geom.is_empty:
                        raise ValueError("empty geometry")
                except (ValueError, KeyError, IndexError, TypeError):
                    # Without reliable extents we cannot allow routing on this layer.
                    geom = None
                n = -1
                warn(f"{tag} {k}: reserved copper " +
                     ("according to geometry." if geom is not None else "across the entire layer because dimensions are unavailable."))
            else:
                continue
            g=world(outline) if geom is None else placed(geom,comp)
            for polygon in getattr(g,"geoms",[g]):
                if polygon.geom_type!="Polygon" or polygon.is_empty:
                    raise ValueError(f"Incompatible native geometry: {tag} {k}")
                board.obstacles.append(Obstacle(polygon,n,on,copper=(tag in ("FILL", "STRING", "POLY") and n<0)))
                if comp is None and tag in ("LINE","ARC","STRING","POLY"):
                    board.obstacles[-1].native_id = k
            counts[tag]+=1
    for owner,comp in entries(rows,"COMPONENT"):
        a={**comp.get("attrs",{}),**attrs[owner]}
        fp=docs.get(a.get("Footprint"))
        if fp is None:
            raise ValueError(f"Missing footprint: {owner}")
        part=Component(a.get("Designator") or owner,comp.get("attrs",{}).get("Name",""),a["Footprint"],
                       "back" if comp["layerId"]==bottom else "front",(comp["x"]-xmin)*MIL,(comp["y"]-ymin)*MIL,comp["angle"])
        design.native_owners.append(owner)
        board.components.append(part)
        for pid,v in entries(fp,"PAD"):
            add_pad(pid,v,owner,comp,part)
        add_artwork(fp,comp)
    for pid,v in entries(rows,"PAD"):
        add_pad(pid,v)
    if any(n and key not in seen_pads for key,n in bindings.items()):
        raise ValueError("The board contains electrical connections without a matching pad.")
    add_artwork(rows)
    for k,v in entries(rows,"VIA"):
        partial = v.get("viaType", "NORMAL") != "NORMAL" or bool(v.get("unusedInnerLayers"))
        if partial:
            warn(f"Via {k} has a partial span. Reserved across the entire stackup.")
        g=world(Point(v["centerX"],v["centerY"]).buffer(v["viaDiameter"]/2,quad_segs=32))
        board.obstacles.append(Obstacle(g, -1 if partial else net_id(v.get("netName","")),
                                        via=True, copper=partial, clearance=max(rules.clearance,rules.electrical_hole_clearance-(v["viaDiameter"]-v["holeDiameter"])*MIL/2)))
        board.obstacles[-1].native_id = k
        counts["VIA"]+=1
    if board.pours:
        board.estimated_planes = True
        for i, (net, layer, shape) in enumerate(board.pours):
            priority, key = board.pour_order[i]
            for j, (other, at, foreign) in enumerate(board.pours[:i]):
                order, other_key = board.pour_order[j]
                if net != other and layer == at and priority == order and shape.intersection(foreign).area > 0:
                    warn(f"POUR {key} and {other_key} have equal priority. Overlap excluded from connectivity.")
        # EasyEDA class widths can have more than three decimals in mil.
        # Keep at least sub-micron tolerance on the SES used for validation.
        design.resolution = 100_000
        pad_counts = Counter(pad.net_id for pad in board.pads)
        board.plane_nets = {net for net, _, _ in board.pours if pad_counts[net] >= 2}
    detail = ", ".join(f"{board.net_names[net]} on {names[layer]} ({count})"
                       for (net, layer), count in sorted(known_pours.items()))
    design.native_pour_count = counts["POUR"]
    design.native_pour_cache_count = counts["cache"]
    design.dropped_wiring=(f"Native EasyEDA · Preserved {counts['LINE']+counts['ARC']} traces/arcs and {counts['VIA']} vias. "
                          f"Traces/vias to reroute: {counts['refeitos']}. Outlines assigned to nets: {sum(known_pours.values())} "
                          f"({len(board.plane_nets)} plane nets): {detail or 'none'}. "
                          f"Planes treated as obstacles: {counts['obstaculos']} ({counts['reservas']} by outline). "
                          f"Cached fills: {counts['cache']}. Planes to refill in CAD after export: {counts['POUR']}. "
                          f"Conservative clearance from the electrical rules matrix: {rules.clearance:.4f} mm.")
    if warnings:
        design.dropped_wiring += "\n" + "\n".join(f"EasyEDA warning: {message}" for message in warnings)
    return design
