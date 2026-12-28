import numpy as np

from tests.test_easyeda_physical import board_result, pad
from weaveengine.execution import RunControl, RunLimits, verified_connectivity
from weaveengine.fabrication import assess_result
from weaveengine.realize.humanize import humanize_result
from weaveengine.settings import Settings


def test_simplification_stops_unproductive_copper_trials_and_uses_distinct_paths():
    from weaveengine import _core

    points = [(float(i), float(i % 4 in (1, 2))) for i in range(42)]
    trace = (0, 0, 0, .2, False, False, points, (None, None), None)
    seen = set()

    def blocked(wire, path, width, move, retain):
        native = tuple((round(x * 100000), round(y * 100000)) for x, y in path)
        assert native not in seen
        seen.add(native)
        return False

    before, after, phases, _ = _core.humanize(
        [trace], [], [], [np.empty((0, 2, 2))], (False, True, False, False, False, False),
        True, .2, 1., 1e-5, lambda: True, blocked, lambda *_: False)
    assert 1 < len(seen) <= 32
    assert before == after and phases[0][2] == 0


def test_shared_middle_run_survives_simplification_and_physical_drc():
    lines = {10: [(6., 12.), (10., 12.)],
             11: [(4., 2.), (4., 12.6), (12., 12.6), (12., 18.)],
             12: [(6., 14.), (10., 14.)]}
    nets = {10: 0, 11: 1, 12: 2}
    pads = [pad(2 * net + j, *lines[wire][end], .15, net)
            for wire, net in nets.items() for j, end in enumerate((0, -1))]
    design, result = board_result(pads, lines, nets)
    result.board.net_names[2] = "C"
    design.net_ids["C"] = 2
    result.wire_pads.update({wire: (2 * net, 2 * net + 1) for wire, net in nets.items()})
    result.stats["_finish_gates"] = (np.array([[(7., 11.8), (7., 14.2)],
                                               [(9., 11.8), (9., 14.2)]]),)
    settings = Settings(fabrication_profile="original", humanizacao_respiro=False,
                        humanizacao_pads=False, humanizacao_vias=False,
                        humanizacao_alimentacao=False, estilo_cantos="45")
    control = RunControl(RunLimits(10, 100, 10))
    control.stop_search()
    want = (.2, .3)

    def audit(candidate):
        return assess_result(design, candidate, settings, want)[0].ok

    assert audit(result)
    out = humanize_result(result, design, settings, want, control, audit, lambda _: None, lambda _: None)
    metrics = out.stats["humanization"]
    assert metrics["phases"]["barramentos"]["accepted"] >= 1
    assert metrics["after"]["desvio_folga_ponderado_mm"] < metrics["before"]["desvio_folga_ponderado_mm"]
    assert metrics["after"]["comprimento_paralelo_pares_mm"] > 0
    assert metrics["after"]["curvas_p95"] >= 1
    assert metrics["before"]["curvas_mediana"] == metrics["after"]["curvas_mediana"] == 0
    assert out.polylines[11][0] == lines[11][0] and out.polylines[11][-1] == lines[11][-1]
    assert audit(out) and verified_connectivity(out) == verified_connectivity(result)
