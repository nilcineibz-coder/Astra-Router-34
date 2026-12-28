import numpy as np
import pytest

from tests.test_easyeda_physical import board_result
from tests.test_humanize_arc_trunks import finish
from weaveengine.board import Pad


@pytest.mark.parametrize("skew", [0., .2])
def test_parallel_pad_entries_keep_two_tangent_bends_across_narrow_gates(skew):
    points = [(3., 5.), (8., 5. + skew), (8.5, 7.3), (10., 7.3),
              (13., 6.7), (14.5, 6.7), (15., 9. - skew), (20., 9.)]
    pads = [Pad.rect(i, x, y, 1.6, .6, 0, layers=frozenset({0}))
            for i, (x, y) in enumerate((points[0], points[-1]))]
    design, result = board_result(pads, {10: points}, {10: 0})
    result.wire_pads[10] = (0, 1)
    result.stats["_finish_gates"] = (np.array([
        [(7., 4.8), (7., 5.2)], [(11.5, 6.9), (11.5, 7.1)], [(16., 8.8), (16., 9.2)],
    ]),)
    out = finish(design, result, curves=True)
    before, after = (out.stats["humanization"][key] for key in ("before", "after"))
    assert after["curvas_maximo"] == 2 < before["curvas_maximo"]
    assert after["angulos_agudos"] == after["entradas_fora_eixo"] == 0
    assert after["comprimento_mm"] < before["comprimento_mm"]
    assert after["comprimento_0_45_90_pct"] > before["comprimento_0_45_90_pct"]
    path = out.polylines[10]
    assert len(path) > 4
    np.testing.assert_allclose([path[1][1], path[-2][1]], [5., 9.])
