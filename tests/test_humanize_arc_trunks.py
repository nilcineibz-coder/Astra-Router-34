import math

import numpy as np

from tests.test_easyeda_physical import board_result, pad
from weaveengine.board import Pad
from weaveengine.execution import RunControl, RunLimits, verified_connectivity
from weaveengine.fabrication import assess_result
from weaveengine.realize.humanize import humanize_result
from weaveengine.settings import Settings


def finish(design, result, *, pads=False, bus=False, curves=False):
    settings = Settings(fabrication_profile="original", estilo_cantos="arco", humanizacao_respiro=False,
                        humanizacao_pads=pads, humanizacao_barramentos=bus, humanizacao_vias=False,
                        humanizacao_curvas=curves, humanizacao_alimentacao=False)
    control = RunControl(RunLimits(10, 100, 10))
    control.stop_search()
    want = (.2, .3)

    def audit(candidate):
        return assess_result(design, candidate, settings, want)[0].ok

    assert audit(result)
    out = humanize_result(result, design, settings, want, control, audit, lambda _: None, lambda _: None)
    assert verified_connectivity(out) == verified_connectivity(result) and audit(out)
    return out


def test_arc_finishes_with_on_axis_runs_and_a_local_fillet():
    points = [(3., 3.), (6., 4.2), (10., 6.1), (12., 5.8), (16., 8.), (20., 11.)]
    pads = [pad(0, *points[0], .2, 0), pad(1, *points[-1], .2, 0)]
    design, result = board_result(pads, {10: points}, {10: 0})
    result.wire_pads[10] = (0, 1)
    result.stats["_finish_gates"] = (np.array([[(8., 1.), (8., 18.)], [(13., 1.), (13., 18.)]]),)
    out = finish(design, result, curves=True)
    before, after = (out.stats["humanization"][key] for key in ("before", "after"))
    assert after["comprimento_0_45_90_pct"] > max(90, before["comprimento_0_45_90_pct"])
    assert after["curvas_maximo"] == 1 < before["curvas_maximo"]
    assert after["angulos_agudos"] == 0
    assert len(out.polylines[10]) >= 5  # The bend still contains a sampled arc.
    assert out.polylines[10][0] == points[0] and out.polylines[10][-1] == points[-1]


def test_rotated_pad_uses_its_physical_axis_and_keeps_the_straight_entry():
    copper = Pad.rect(0, 4., 4., 1.6, .6, 0, rotation=30, layers=frozenset({0}))
    points = [(4., 4.), (6., 4.3), (10., 6.), (18., 8.)]
    design, result = board_result([copper, pad(1, *points[-1], .18, 0)], {10: points}, {10: 0})
    result.wire_pads[10] = (0, 1)
    result.stats["_finish_gates"] = (np.array([[(8., 2.), (8., 14.)]]),)
    out = finish(design, result, pads=True, curves=True)
    start, first = np.array(out.polylines[10][:2])
    np.testing.assert_allclose(start, copper.centre)
    lead = first - start
    axis = np.array([math.cos(math.pi / 6), math.sin(math.pi / 6)])
    assert abs(np.dot(lead / np.linalg.norm(lead), axis)) > .999
    assert np.linalg.norm(lead) >= .99


def test_parallel_traces_with_distinct_endpoints_follow_the_same_bend():
    center = np.array([9., 10.])
    guide = [(4., 9.), *(tuple(center + (math.sin(t), -math.cos(t))) for t in np.linspace(0, math.pi / 2, 9)),
             (10., 15.)]
    follower = [(2., 8.4), (9.9, 8.4), (10.63, 9.15), (10.7, 9.46), (10.7, 17.)]
    pads = [pad(0, *guide[0], .15, 0), pad(1, *guide[-1], .15, 0),
            pad(2, *follower[0], .15, 1), pad(3, *follower[-1], .15, 1)]
    design, result = board_result(pads, {10: guide, 11: follower}, {10: 0, 11: 1})
    result.wire_pads.update({10: (0, 1), 11: (2, 3)})
    result.stats["_finish_gates"] = (np.array([[(6., 7.), (6., 10.)], [(9., 13.), (12., 13.)]]),)
    out = finish(design, result, bus=True)
    assert out.polylines[10] == guide
    path = out.polylines[11]
    assert path[0] == follower[0] and path[-1] == follower[-1]
    loop = [np.linalg.norm(p - center) for p in path if 8.99 <= p[0] <= 10.75 and 8.3 <= p[1] <= 10.01]
    # Both circular sections turn around the guide's physical centre.
    assert len(loop) >= 8 and all(abs(radius - 1.65) < .012 for radius in loop)
