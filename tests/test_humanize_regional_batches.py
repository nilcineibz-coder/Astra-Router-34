import numpy as np
import pytest

from tests.test_easyeda_physical import board_result, pad
from weaveengine.execution import RunControl, RunLimits, verified_connectivity
from weaveengine.fabrication import assess_result
from weaveengine.realize.humanize import humanize_result
from weaveengine.settings import Settings


@pytest.mark.parametrize("budget,expected,width_calls,reason", [
    (20, {10}, [[10, 11], [10], [10, 11]], "no_improvement"),
    (1.5, set(), [[10, 11]], "optimization_audit_reserve"),
])
def test_split_failed_regional_batch_or_stop_if_another_audit_will_not_fit(budget, expected, width_calls, reason):
    lines = {10: [(2., 2.), (5., 2.)], 11: [(2., 4.), (5., 4.)]}
    nets = {10: 0, 11: 1}
    pads = [pad(2 * net + end, *lines[wire][end], .2, net) for wire, net in nets.items() for end in (0, 1)]
    design, result = board_result(pads, lines, nets)
    result.wire_pads.update({10: (0, 1), 11: (2, 3)})
    result.stats["_finish_gates"] = tuple(np.empty((0, 2, 2)) for _ in result.board.layers)
    settings = Settings(fabrication_profile="original", relaxamento_correntes=["A", "B"], humanizacao_curvas=False,
                        humanizacao_respiro=False, humanizacao_barramentos=False, humanizacao_pads=False,
                        humanizacao_vias=False, humanizacao_alimentacao=True)
    now, attempts, events = [0.], [], []
    control = RunControl(RunLimits(10, 100, budget), clock=lambda: now[0])
    control.stop_search()

    def audit(candidate):
        now[0] += 1.
        edits = sorted(candidate.stats["humanization_widths"])
        attempts.append(edits)
        return assess_result(design, candidate, settings, (.2, .3))[0].ok and 11 not in edits

    finished = humanize_result(result, design, settings, (.2, .3), control, audit, lambda _: None, events.append)
    assert set(finished.stats.get("humanization_widths", {})) == expected
    assert attempts[:len(width_calls)] == width_calls
    batches = [row for row in events if row["type"] == "humanization_batch"]
    stats = finished.stats["humanization"]
    assert stats["stop_reason"] == reason and stats["batches"] == len(batches)
    assert all(row["global_drc_seconds"] == 1. and row["region"][0] == 0 for row in batches)
    assert stats["global_drc_seconds"] == len(attempts)
    assert set(stats["by_layer"]) == set(result.board.layers)
    assert stats["by_layer"]["top"]["after"]["comprimento_0_45_90_pct"] == 100.
    assert stats["by_layer"]["top"]["after"]["comprimento_por_direcao_mm"]["0"] == 6.
    assert verified_connectivity(finished) == verified_connectivity(result)
    assert assess_result(design, finished, settings, (.2, .3))[0].ok
