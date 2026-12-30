"""One unresolved copper union at a time. Only the coordinator can save a revision."""
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from copy import copy
from math import dist, isfinite
from time import monotonic

from shapely.geometry import LineString

from weaveengine.board import Pad
from weaveengine.execution import connection_counts, _candidate
from weaveengine.manual30 import ManualEditor
from weaveengine.manual_session30 import _partitions, preferred_pairs, require_saved_contacts
from weaveengine.plan import channel40, push40
from weaveengine.recovery36 import _accept
from weaveengine.resources import memory_info, process_memory


class StopWork(Exception):
    pass


def _through_stack(design):
    """A generated via in the local editor spans every layer, including unrouted ones."""
    if not design.via_shapes:
        # The SES writer builds a round through stack from the configured rules.
        return True
    layers = set(design.board.layers + design.board.unrouted)
    diameters = set()
    for desc in design.via_shapes:
        if len(desc) not in (3, 5) or desc[0] != "circle" or desc[1] not in layers:
            return False
        diameter = float(desc[2])
        if not isfinite(diameter) or diameter <= 0 or any(float(v) != 0 for v in desc[3:]):
            return False
        layers.remove(desc[1])
        diameters.add(diameter)
    return not layers and len(diameters) == 1


def _eligible_net(editor, net):
    if editor.board.native_easyeda:
        return True
    # A DSN zone boundary does not prove continuity after the CAD tool refills it.
    # Never extend a narrower search-time exception to a new class-width trace.
    rules = editor.design.board.rules
    floor = max(rules.width(net), rules.electrical_min_width)
    return (net not in editor.board.plane_nets and net not in editor.design.board.plane_nets
            and editor.width(net) >= floor - 1e-9)


def workers(requested, info):
    """All strategies still run in serial mode. They share a read-only spatial index."""
    load=info.used_fraction
    if load is None or load>=.85 or info.available<1200*1024**2:
        return 1
    return min(max(1,requested),2 if load>=.76 else 3)


def rank(groups, editor, visits):
    centres={i:p.centre for i,p in editor._pads.items() if not p.is_via}
    queue=[]
    for n,parts in groups.items():
        if len(parts)<2 or n<0 or not _eligible_net(editor,n):
            continue
        # Use the closest terminal in each actual group even if the old
        # minimum spanning tree used two pins on opposite sides of the PCB.
        members={p:g for g in parts for p in g}
        for i,j,_ in preferred_pairs(editor.result,n,parts,centres):
            a,b=members[i],members[j]
            if a==b:
                continue
            length,x,y=min((dist(centres[u],centres[v]),u,v) for u in a for v in b)
            if (len(a),x)>(len(b),y):
                x,y=y,x
            key=(n,min(x,y),max(x,y))
            queue.append((visits[key],length,key,(n,x,y)))
    return sorted(queue)


def _reader(editor):
    clone=copy(editor)
    clone._check=copy(editor._check)
    clone._check._trees={}
    clone._check._windows={}
    clone._check._window=None
    return clone


def _plan(lane,editor,witness,sides,depth,check,neck):
    local=_reader(editor)
    info=Counter()
    n,a,b=witness
    picks=[]
    if lane=='push':
        for i,j in [(a,b),*( (i,j) for i in sides[0][0][:2] for j in sides[1][0][:2] if (i,j)!=(a,b))][:1+depth]:
            check()
            picks.extend(push40.propostas(local,local._pads[i],local._pads[j],check,limit=4))
            if picks:
                break
    else:
        picks.extend(channel40.channels(local,witness,sides,check,depth,info,
                                      dogbone=lane=='escape',allow_neck=neck))
    for offer in picks:
        offer['lane']=lane
    return picks,dict(info)


def score(editor,offer):
    """All successful proposals must join the same contacts before scoring matters."""
    cable=0.
    turns=0
    for k,w,path in offer['lines']:
        cable+=LineString(path).length*editor.settings.layer_cost.get(editor.board.layers[k],1.)
        turns+=max(0,len(path)-2)
    change=sum(LineString(editor.result.polylines[i]).hausdorff_distance(LineString(new))
               for i,new in offer['moves'].items())
    scale=editor.rules.pitch
    price=cable+change+scale*(.55*turns+len(offer['moves'])+2*len(offer.get('necks',{}))
                                  +3*len(offer.get('moved_vias',{}))+6*len(offer['vias']))
    return price,len(offer['vias']),turns,offer['lane']


def apply(editor,net,offer):
    """Build one disposable branch. Adjust all dependent records or none at all."""
    old=editor.result
    if not old.board.native_easyeda:
        if not _eligible_net(editor,net):
            raise ValueError("Plane net or width incompatible with the DSN class.")
        if (offer['vias'] or offer.get('moved_vias')) and not _through_stack(editor.design):
            raise ValueError("Recovery requires round through vias.")
        if offer.get('necks') or any(w < editor.width(net)-1e-9 for _,w,_ in offer['lines']):
            raise ValueError("The DSN does not authorize local neck-downs.")
    draft=_candidate(old)
    draft.teardrops=dict(old.teardrops)
    draft.wire_layer=dict(old.wire_layer)
    draft.wire_net=dict(old.wire_net)
    draft.wire_pads=dict(old.wire_pads)
    draft.stats['local_necks']=dict(old.stats.get('local_necks',{}))
    draft.stats['fanout_wires']=list(old.stats.get('fanout_wires',()))
    draft.stats.pop('quality33',None)
    for wire,path in offer['moves'].items():
        if not push40._mobile(editor,wire):
            raise ValueError("Protected trace")
        draft.polylines[wire]=list(path)
    moved=offer.get('moved_vias',{})
    if not set(moved).issubset(v.pad_id for v in old.vias) or editor._fixed_vias.intersection(moved):
        raise ValueError("Via is locked or missing")
    for i,via in enumerate(draft.vias):
        if via.pad_id in moved:
            draft.vias[i]=Pad.circle(via.pad_id,*moved[via.pad_id],via.radius,via.net_id,via.name,is_via=True)
    if len(offer['vias'])>editor.settings.max_vias or (offer['vias'] and not editor.settings.use_vias):
        raise ValueError("Via limit")
    for i,xy in enumerate(offer['vias']):
        draft.vias.append(Pad.circle(editor._next_pad+i,*xy,editor._check.via_radius,net,is_via=True))
    for i,(k,width,pts) in enumerate(offer['lines']):
        if not 0<=k<len(draft.board.layers) or not draft.board.can_route(net,k):
            raise ValueError("Reserved layer")
        w=editor._next+i
        draft.polylines[w]=list(pts)
        draft.wire_net[w]=net
        draft.wire_layer[w]=k
        if width < editor.width(net)-1e-6:
            pid=offer.get('necks',{}).get(i)
            pin=editor._pads.get(pid)
            if pin is None or pin.net_id!=net or not pin.on(k):
                raise ValueError("No pad access identified for neck-down")
            draft.stats['local_necks'][w]=dict(pad=pid,name=pin.name,net=draft.board.net_names[net],
                layer=k,level=0,width_mm=width,at=pts[0],length_mm=LineString(pts).length,access_bom=True)
            draft.stats['fanout_wires'].append(w)
    draft.board.pads=[p for p in old.board.pads if not p.is_via]+draft.vias
    return draft


def _witness_ok(draft,witness,check):
    net,a,b=witness
    if net in draft.board.plane_nets:
        return draft.board.native_easyeda  # only the native audit can repour this plane
    groups=channel40.copper_access(draft,net,check)['groups'].get(net,())
    return any(a in part and b in part for part in groups)


def _regional(cp,editor,witness,check):
    from weaveengine.mcp_route30 import _topology
    _,a,b=witness
    stats=dict(draws=0,windows=0,maps=0,solves=0,guided=0,iterations=0,links=0,
               field_seconds=0.,blocked=Counter())
    for draft,_ in _topology(cp,editor.settings,editor._pads[a],editor._pads[b],None,check,stats):
        yield draft,dict(lane="topology",moves={},vias=[],lines=[])


def run(checkpoint,seconds,save,emit,cancelled,*,parallel=3,neck=True,push=True):
    if not 0<seconds<=86400 or not 1<=parallel<=3:
        raise ValueError("Invalid time limit or worker count")
    cp=checkpoint
    design,base,settings,_=cp
    if (base.board.native_easyeda != design.board.native_easyeda or base.native_proof or settings.ignore_keepouts
            or settings.native_plane_validation or base.stats.get('native_validation_required')
            or base.violations or not base.stats.get('final_accepted') or not base.stats.get('final_drc_ok')):
        raise ValueError("Use a verified EasyEDA or DSN result with all restrictions enabled.")
    if not base.board.native_easyeda:
        neck = False
        if not _through_stack(design):
            # Restrict proposals, never the settings saved with a checkpoint.
            settings = copy(settings)
            settings.use_vias = settings.slide_vias = False
    names = design.net_names
    started=monotonic()
    deadline=started+seconds
    def check():
        if cancelled() or monotonic()>=deadline:
            raise StopWork
    def log(stage,**kw):
        emit(dict(stage=stage,elapsed=round(monotonic()-started,3),**kw))
    initial=base.stats['routed']
    count=initial
    total=base.stats['connections']
    log("base",valid=count,total=total,seconds=seconds,neck=neck,push=push)
    prior=_partitions(base)
    if connection_counts(prior)!=(initial,total):
        raise ValueError("Initial connectivity differs from the saved count.")
    if base.stats.get('checkpoint_pad_groups'):
        require_saved_contacts(base.stats['checkpoint_pad_groups'],prior,cp[0].net_names)
    # Do not retain any mutable router journal in exploratory drafts.
    seed=copy(base)
    seed.stats=dict(base.stats,checkpoint_pad_groups=prior)
    seed.kept=None
    cp=cp[0],seed,cp[2],cp[3]
    visits=Counter()
    tried=set()
    best=checkpoint
    editor=None
    jobs=0
    reason='esgotado'
    lanes=['copper','escape']+(['push'] if push else [])
    try:
        with ThreadPoolExecutor(max_workers=parallel,thread_name_prefix='Astra41') as pool:
            while count<total:
                check()
                if editor is None:
                    editor=ManualEditor(cp[0], cp[1], settings, cp[3])
                    pending=rank(prior,editor,visits)
                if not pending:
                    break
                depth,span,key,witness=pending.pop(0)
                if depth>=3:
                    break
                visits[key]+=1
                n,a,b=witness
                jobs+=1
                pa,pb=editor._pads[a],editor._pads[b]
                info=memory_info()
                width=workers(parallel,info)
                check()
                log('target',job=jobs,depth=depth,net=names[n],src=pa.name,dst=pb.name,
                    witness=witness,workers=width,ram=info.used_fraction,memory=process_memory(),
                    valid=count,span=round(span,3))
                sides=channel40.contacts(editor,prior,witness,check)
                picks=[]
                for offset in range(0,len(lanes),width):
                    check()
                    jobs_lanes={lane:pool.submit(_plan,lane,editor,witness,sides,depth,check,neck)
                                for lane in lanes[offset:offset+width]}
                    for lane,f in jobs_lanes.items():
                        offers,metrics=f.result()
                        picks.extend(offers)
                        log('plan',job=jobs,lane=lane,proposals=len(offers),**metrics)
                def drafts():
                    for offer in sorted(picks,key=lambda p:score(editor,p)):
                        check()
                        signature=(n,tuple((k,w,tuple(path)) for k,w,path in offer['lines']),
                                   tuple(offer['vias']),tuple(sorted(offer['moves'])))
                        if signature in tried:
                            continue
                        if len(tried)>=384:
                            tried.clear()
                        tried.add(signature)
                        try:
                            proposal = apply(editor,n,offer)
                        except ValueError as exc:
                            if base.board.native_easyeda:
                                raise
                            # An incompatible stack, reserved layer or frozen
                            # object disqualifies this proposal only.
                            log('rejected',job=jobs,lane=offer['lane'],reason=str(exc)[:440])
                            continue
                        yield proposal,offer
                    if depth>=1 and (info.used_fraction or 0.)<.89:
                        # Expanding a live topological window complements the
                        # three searches, only for a remaining hard case.
                        from weaveengine.plan.regional import Expired
                        from weaveengine.topo.effort import SearchDeferred
                        until=monotonic()+8*(depth+1)
                        def region_check():
                            check()
                            if monotonic()>=until:
                                raise Expired
                        log('window',job=jobs)
                        try:
                            yield from _regional(cp,editor,witness,region_check)
                        except (Expired,SearchDeferred):
                            pass
                for draft,offer in drafts():
                    check()
                    if not _witness_ok(draft,witness,check):
                        log('miss',job=jobs,lane=offer['lane'])
                        continue
                    check()
                    log('audit',job=jobs,lane=offer['lane'])
                    try:
                        checked,after=_accept(cp,draft,[witness],count,total)
                    except ValueError as exc:
                        log('rejected',job=jobs,lane=offer['lane'],reason=str(exc)[:440])
                        continue
                    if cancelled():
                        raise StopWork
                    event=dict(job=jobs,lane=offer['lane'],valid=after,gain=after-count,
                               moved=len(offer['moves']),via_moves=len(offer.get('moved_vias',{})),
                               vias=len(checked[1].vias),necks=len(offer.get('necks',{})),
                               net=names[n],src=pa.name,dst=pb.name)
                    checked[1].stats['intensive40']=event.copy()
                    save(checked)
                    log('accepted',**event)
                    cp=best=checked
                    count=after
                    prior=checked[1].stats['checkpoint_pad_groups']
                    editor=None
                    tried.clear()
                    break
                else:
                    log('blocked',job=jobs)
                    if not pending:
                        pending=rank(prior,editor,visits)
            if count==total:
                reason='concluido'
    except StopWork:
        reason='parada' if cancelled() else 'tempo'
    log("complete",jobs=jobs,initial=initial,valid=count,gain=count-initial,total=total,
        vias=len(best[1].vias),violations=len(best[1].violations),reason=reason)
    return best
