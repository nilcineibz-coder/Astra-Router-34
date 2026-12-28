"""Geometric reconstruction without a routing search."""
import numpy as np
import pytest
from tests.test_easyeda_physical import board_result, pad
from weaveengine.execution import RunControl, RunLimits, verified_connectivity
from weaveengine.fabrication import assess_result
from weaveengine.realize.humanize import humanize_result
from weaveengine.settings import Settings


@pytest.mark.parametrize("narrow,refuse", [(False, False), (True, False), (False, True)])
def test_compass_keeps_terminals_and_gate_sequence(narrow, refuse):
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
    out = humanize_result(src, design, settings, want, control, validate, lambda _: None, lambda _: None)
    assert before == verified_connectivity(out)
    assert assess_result(design, out, settings, want)[0].ok
    path = out.polylines[10]
    assert path[0] == points[0] and path[-1] == points[-1]
    if narrow or refuse:
        assert path == points
    else:
        assert len(path) in (3, 4)
        assert out.stats["humanization"]["after"]["comprimento_0_45_90_pct"] == pytest.approx(100)

