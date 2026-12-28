"""Bind a bounded local harmonic sweep to the existing EasyEDA recovery and DRC."""
from time import monotonic
from types import SimpleNamespace

import numpy as np

from weaveengine.plan import regional, signal_bridge
from weaveengine.execution import verified_connectivity, connection_counts


def guide(ctx, conn, limit, check, report):
    from weaveengine._core import harmonic_field
    from weaveengine.plan.path import GRID, locate

    t0 = monotonic()
    layers = [l for l in ctx.layers if ctx.board.can_route(conn.net_id,l.index)]
    samples = None
    if limit and len(layers)>1:
        legal = ctx.legal
        cells = np.argwhere(legal.grid)
        samples = (cells + .5)*GRID + (legal.x0,legal.y0)
    rows = []
    for layer in layers:
        check()
        p = layer.pmap
        p.catch_up()
        sites = locate(p, samples).tolist() if samples is not None and len(samples) else []
        rows.append((layer.index, list(map(tuple,p.edge_mid[:p.num_edges].tolist())),p.tri_e[:p.num_triangles].tolist(),
                     p.edge_kind[:p.num_edges].tolist(),p.pad_edges.get(conn.src,()),p.pad_edges.get(conn.dst,()),
                     sites,ctx.params.layer_cost.get(layer.index,1.)*ctx.board.layer_factor(conn.net_id,layer.index)))
    toll, steps, sites = harmonic_field(rows,ctx.board.rules.pitch,ctx.params.via_cost,check)
    for layer in ctx.layers:
        layer.pmap._harmonic_toll = toll.get(layer.index)
    report["solves"] += 1
    report["guided"] += int(bool(toll))
    report["iterations"] += steps
    report["links"] += sites
    report["field_seconds"] += monotonic()-t0


def sweep(base, options, costs, control, audit, emit, publish=None, *, guided=True, pages=None, retry=False):
    from weaveengine._core import FillSchedule
    from weaveengine.bounded import _counts
    from weaveengine.topo.costs import CostParams

    from dataclasses import replace

    start = monotonic()
    groups = verified_connectivity(base)
    initial,total = connection_counts(groups)
    report = dict(type="harmonic", enabled=guided, retry=retry, retries=0, maps=0, proposals=0, before=initial, attempts=0, batches=0, accepted=0,
                  solves=0, guided=0, iterations=0, links=0, field_seconds=0., rejected=0)
    live = SimpleNamespace(options=replace(options),params=CostParams(**costs),
                           variant=base.stats.get("search_variant",0))
    live.options._harmonic_run = (report,costs, guided and not retry)
    schedule=FillSchedule()
    best=base
    def check():
        if not control.can_search():
            raise regional.Expired()
    def note():
        emit(dict(report, after=connection_counts(groups)[0], seconds=monotonic()-start))
    try:
        while control.can_search() and (pages is None or report["batches"]<pages):
            metrics={"attempted":0}
            trial=signal_bridge.propose(live,best,check,float("inf"),metrics,schedule=schedule)
            if not metrics["attempted"]:
                break
            schedule.advance_bridges(metrics["attempted"],metrics["remaining"])
            report["batches"]+=1
            report["attempts"]+=metrics["attempted"]
            check()
            if trial is not None:
                pairs=trial.stats.pop("_signal_pairs")
                if audit(trial):
                    new=verified_connectivity(trial)
                    if (regional.improves(groups,new) and signal_bridge.witnessed(pairs,new)
                            and regional.plane_witnesses_match(trial,new)
                            and signal_bridge.retained_contacts(trial,new)):
                        count,total=_counts(trial,new)
                        if not control.admit_search_checkpoint(count,total):
                            break
                        report["accepted"]+=1
                        trial.stats.update(checkpoint_pad_groups={n:sorted(sorted(g) for g in gs)
                                           for n,gs in new.items()},bounded_checkpoint=True)
                        best,groups=trial,new
                        if publish:
                            publish(best)
                        snapshot=best.summary()
                        snapshot.kept=None
                        emit(dict(type="checkpoint",result=snapshot,valid=count,total=total))
                    else:
                        report["rejected"]+=1
                else:
                    report["rejected"]+=1
            note()
            if metrics["remaining"]<=metrics["attempted"]:
                break
    except MemoryError:
        report["interrupted"]=True
        control.stop_search("memory_safety")
        control.finish_optimization("memory_safety")
        best.stats["memory_safety"]=True
    except regional.Expired:
        report["interrupted"]=True
    note()
    best.stats["harmonic"] = dict(report,after=connection_counts(groups)[0],seconds=monotonic()-start)
    return best

