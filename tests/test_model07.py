"""Geometric reconstruction without a routing search."""
import numpy as np
import pytest
from tests.test_easyeda_physical import board_result, pad
from weaveengine.execution import RunControl, RunLimits, verified_connectivity
from weaveengine.fabrication import assess_result
from weaveengine.realize.humanize import humanize_result
from weaveengine.settings import Settings


@pytest.mark.parametrize("narrow,refuse", [(False, False), (True, False), (False, True)])
def test_energy_changes_corridors_only_after_audit(narrow, refuse):
    points = [(3., 4.), (20., 5.4)]
    pads = [pad(i, *p, .2, 0) for i, p in enumerate(points)]
    design, src = board_result(pads, {10: points}, {10: 0})
    src.wire_pads[10] = (0, 1)
    width = .001 if narrow else 2.
    src.stats["_finish_gates"] = (np.array([[(x, y-width), (x, y+width)]
        for x in (6., 10., 13., 17.) for y in [4 + (x-3)*1.4/17]]),)
    settings = Settings(fabrication_profile="original", estilo_cantos="45", humanizacao_curvas=True,
                        humanizacao_respiro=False, humanizacao_pads=False, humanizacao_barramentos=False,
                        humanizacao_vias=False, humanizacao_alimentacao=False)
    control = RunControl(RunLimits(1, 100, 5))
    control.stop_search()
    want = (.2, .3)
    def validate(candidate):
        return not refuse and assess_result(design, candidate, settings, want)[0].ok
    before = verified_connectivity(src)
    out = humanize_result(src, design, settings, want, control, validate, lambda _: None, lambda _: None, reconstruct=True)
    assert before == verified_connectivity(out)
    assert assess_result(design, out, settings, want)[0].ok
    path = out.polylines[10]
    assert path[0] == points[0] and path[-1] == points[-1]
    assert out.stats["humanization"]["gate_order_preserved"] == (not narrow or refuse)
    if refuse:
        assert path == points
    else:
        assert len(path) in (3, 4)
        assert out.stats["humanization"]["after"]["comprimento_0_45_90_pct"] == pytest.approx(100)



def test_search_tie_break_with_finite_cost(monkeypatch):
    from types import SimpleNamespace as NS
    from weaveengine.plan import path as module
    from weaveengine.topo.search import Route
    pmap = NS(sites={}, edge_mid_list=[(0., 0.), (10., 2.), (10., 0.)])
    ctx = NS(layers=[NS(pmap=pmap)], options=NS(geometry_guidance=True))
    monkeypatch.setattr(module, "_prices", lambda *args,**kwargs: {})
    monkeypatch.setattr(module.pressure, "via_pressure", lambda *args: 0.)
    def route(end, cost):
        return module.Path([Route([(0,), (end,)], cost, 10.)], cost=cost)
    base, candidate = route(1, 10), route(2, 10.01)
    assert module._admit(ctx, None, base, candidate)
    assert not module._admit(ctx, None, base, route(2, 11))
    ctx.options.geometry_guidance = False
    assert not module._admit(ctx, None, base, candidate)

def test_row_moves_all_attached_trace_ends_on_two_layers():
    from dataclasses import replace
    from weaveengine.board import Pad, Rules
    pads, holes, paths, nets, ends = [], [], {}, {}, {}
    for i, offset in enumerate((0., .03, -.025)):
        x = 6. + i
        h = replace(Pad.circle(20+i, x, 10.+offset, .2, i, is_via=True), drill=.2)
        holes.append(h)
        for layer, y in enumerate((5., 15.)):
            pin = 2*i+layer
            pads.append(replace(pad(pin, x, y, .2, i), layers=frozenset({layer})))
            paths[10+pin] = [(x,y),h.centre]
            nets[10+pin] = i
            ends[10+pin] = (pin,h.pad_id)
    design, result = board_result(pads,paths,nets,vias=holes,rules=Rules(.2,.1,via_diameter=.4,via_drill=.2))
    design.net_ids["C"]=2
    result.board.net_names[2]="C"
    result.wire_pads.update(ends)
    result.wire_layer = {w:w%2 for w in paths}
    result.stats["_finish_gates"] = tuple(np.empty((0,2,2)) for _ in range(2))
    cfg = Settings(fabrication_profile="original",estilo_cantos="45",humanizacao_curvas=True,
                   humanizacao_pads=False,humanizacao_vias=True,humanizacao_barramentos=False,
                   humanizacao_respiro=False,humanizacao_alimentacao=False)
    ctl=RunControl(RunLimits(10,100,10))
    ctl.stop_search()
    def audit(c):
        return assess_result(design,c,cfg,(.1,.2))[0].ok
    assert audit(result)
    out=humanize_result(result,design,cfg,(.1,.2),ctl,audit,lambda _:None,lambda _:None,reconstruct=True)
    assert audit(out) and verified_connectivity(out)==verified_connectivity(result)
    for i,h in enumerate(out.vias):
        assert h.centre[1]==pytest.approx(10.)
        for w in (10+2*i,11+2*i):
            assert out.polylines[w][-1]==pytest.approx(h.centre)

