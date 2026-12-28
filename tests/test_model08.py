"""Geometric reconstruction without a routing search."""
import numpy as np
import pytest
from tests.test_easyeda_physical import board_result, pad
from weaveengine.execution import RunControl, RunLimits, verified_connectivity
from weaveengine.fabrication import assess_result
from weaveengine.realize.humanize import humanize_result
from weaveengine.settings import Settings


def test_split_failed_rows_and_preserve_both_layers():
    from dataclasses import replace
    from weaveengine.board import Pad, Rules
    pads, holes, paths, nets, ends = [], [], {}, {}, {}
    for i, offset in enumerate((0., .03, -.025, 0., .03, -.025)):
        x = 6. + i + (7. if i>=3 else 0.)
        h = replace(Pad.circle(20+i, x, 10.+offset, .2, i, is_via=True), drill=.2)
        holes.append(h)
        for layer, y in enumerate((5., 15.)):
            pin = 2*i+layer
            pads.append(replace(pad(pin, x, y, .2, i), layers=frozenset({layer})))
            paths[10+pin] = [(x,y),h.centre]
            nets[10+pin] = i
            ends[10+pin] = (pin,h.pad_id)
    design, result = board_result(pads,paths,nets,vias=holes,rules=Rules(.2,.1,via_diameter=.4,via_drill=.2))
    for i in range(2,6):
        design.net_ids[chr(65+i)]=i
        result.board.net_names[i]=chr(65+i)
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
        return c.vias[1].centre == holes[1].centre and assess_result(design,c,cfg,(.1,.2))[0].ok
    assert audit(result)
    out=humanize_result(result,design,cfg,(.1,.2),ctl,audit,lambda _:None,lambda _:None,reconstruct=True)
    assert audit(out) and verified_connectivity(out)==verified_connectivity(result)
    assert out.vias[4].centre[1]==pytest.approx(10.)
    assert any(row["reason"]=="auditoria" for row in out.stats["humanization"]["batch_checks"])
    for i,h in enumerate(out.vias):
        if i>=3: assert h.centre[1]==pytest.approx(10.)
        for w in (10+2*i,11+2*i):
            assert out.polylines[w][-1]==pytest.approx(h.centre)

