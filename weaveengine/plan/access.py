"""Adapter from the physical checkpoint to the Rust access planner."""
from copy import copy
from dataclasses import replace
from time import monotonic

from weaveengine.execution import _candidate, verified_connectivity, connection_counts
from weaveengine.plan.local_rules import LocalRules, retry_pads
from weaveengine.plan.regional import improves
from weaveengine.realize.local_check import LocalCheck


class Expired(Exception):
    pass


def recover(base, groups, design, settings, control, audit, emit):
    from weaveengine._core import access_jobs
    started = monotonic()
    board = base.board
    rules = board.rules
    policy = replace(LocalRules.for_board(settings, board), maximum=0)
    item = _candidate(base)
    item.kept = base.kept
    item.wire_net, item.wire_layer = dict(base.wire_net), dict(base.wire_layer)
    item.stats.update(fanout_wires=list(base.stats.get("fanout_wires", ())),
                      local_necks=dict(base.stats.get("local_necks", {})))
    old = set(item.polylines)
    pads = {p.pad_id:p for p in board.pads if not p.is_via}
    by_work = getattr(settings, "execution_mode", "legacy") == "phased"
    until = started + 8
    def check():
        if not control.can_search() or (not by_work and monotonic() > until):
            raise Expired

    isolated = {next(iter(g)) for n,parts in groups.items() if n in board.plane_nets and len(parts)>1
                for g in parts if len(g)==1}
    try:
        if isolated and settings.use_vias and settings.max_vias and settings.fanout_to_planes and board.estimated_planes:
            item.board._access_bom = True
            try:
                retry_pads(item, isolated, policy, settings.fanout_reach, check)
            except Expired:
                pass
            finally:
                del item.board._access_bom
        until = monotonic()+8
        from weaveengine.execution import copper_connectivity
        traces = []
        copper_connectivity(base, trace_contacts=traces)
        check()
        lc = LocalCheck(item, design=design)
        lc.rules = copy(rules)
        lc.rules.net_drawn = dict(rules.net_drawn)
        wire = max([*item.connections, *item.polylines, *item.stats.get("checkpoint_roots", {})], default=0)
        for net, parts in sorted(groups.items()):
            if len(parts)<2 or net in board.plane_nets:
                continue
            name = board.net_names.get(net, str(net))
            nominal = rules.drawn(net)
            contacts = {i:min(g) for g in parts for i in g}
            for layer in range(len(board.layers)):
                check()
                if not board.can_route(net,layer):
                    continue
                floor = max(rules.escape_widths.get(net,nominal), policy.minimum_width(name,layer,0))
                lc.rules.net_drawn[net] = min(nominal,floor)
                rows = [(i,min(g),len(g),pads[i].centre) for g in parts for i in g if pads[i].on(layer)]
                tracks = [(contacts[min(ids)],list(line.coords)) for at,line,ids in traces
                          if at==layer and min(ids) in contacts and line.geom_type=="LineString"]
                def fits(sections):
                    check()
                    for width,path in sections:
                        track = lc.track(("access",wire+1),layer,net,path,width)
                        if track is None or not lc.allows_copper(track):
                            return False
                    return True
                def commit(src,bridge):
                    nonlocal wire
                    for width,path in bridge:
                        wire += 1
                        item.polylines[wire],item.wire_net[wire],item.wire_layer[wire]=path,net,layer
                        item.stats["fanout_wires"].append(wire)
                        lc.put(lc.track(("trace",wire),layer,net,path,width))
                        if width < nominal:
                            item.stats["local_necks"][wire]=dict(pad=src,name=pads[src].name,net=name,
                                layer=layer,level=0,width_mm=width,at=path[0],length_mm=lc.entries[("trace",wire)].line.length)
                access_jobs(sorted(rows),tracks,nominal,floor,policy.neck_reach,fits,commit)
    except Expired:
        pass
    added = set(item.polylines)-old
    if not added or not control.can_search():
        return base,groups
    for i in added.intersection(item.stats["local_necks"]):
        item.stats["local_necks"][i]["access_bom"]=True
    item.stats.update(wires=len(item.polylines),vias=len(item.vias))
    checked = audit(item)
    after = verified_connectivity(item) if checked else groups
    gain = connection_counts(after)[0]-connection_counts(groups)[0]
    ok = checked and improves(groups,after) and control.can_search()
    report = dict(type="pad_access",added=len(added),gain=gain,accepted=ok,
                  vias=len(item.vias)-len(base.vias),seconds=monotonic()-started)
    emit(report)
    if ok:
        item.stats["pad_access"]=report
        return item,after
    return base,groups
