import random
from types import SimpleNamespace

import pytest
from shapely.geometry import box

from tests.test_easyeda_physical import board_result, pad
from weaveengine.board import Obstacle
from weaveengine.execution import apply_trace_batch, verified_connectivity
from weaveengine.fabrication import assess_result
from weaveengine.realize.finish import acute_count, finish
from weaveengine.realize.local_check import LocalCheck
from weaveengine.realize.relax import _breathing, gate_extra
from weaveengine.settings import Settings


WANT = (.2, .3)


def test_local_approvals_survive_real_export_and_measurement():
    design, result = board_result([pad(0, 3, 5, .3, 0), pad(1, 20, 5, .3, 0),
                                  pad(2, 10, 6, .3, 1), pad(3, 13, 4.1, .45, 1)],
                                 {1: [(3, 5), (20, 5)], 2: [(3, 8), (20, 8)]}, {1: 0, 2: 1})
    design.board.obstacles.append(Obstacle(box(6, 5.5, 6.3, 6), -1, frozenset({0})))
    design.board.pads[-1].clearance = .25
    check = LocalCheck(result, WANT, design)
    from dataclasses import replace
    settings = Settings(fabrication_profile="original")
    assert assess_result(design, result, settings, WANT)[0].ok
    rng = random.Random(91)
    approved = rejected = 0
    for _ in range(420):
        points = [(3, 5), (rng.uniform(4, 10), rng.uniform(3.6, 6.9)),
                  (rng.uniform(10, 18), rng.uniform(3.6, 6.9)), (20, 5)]
        if check.allows_trace(1, points):
            candidate = replace(result, polylines={**result.polylines, 1: points})
            assert assess_result(design, candidate, settings, WANT)[0].ok
            approved += 1
        else:
            rejected += 1
    assert approved > 30 and rejected > 30


def test_sweep_does_not_cross_a_foreign_island():
    design, result = board_result([pad(0, 10, 6, .2, 1)],
                                 {1: [(4, 6), (7, 7.5), (13, 7.5), (16, 6)]}, {1: 0})
    assert not LocalCheck(result, WANT, design).allows_trace(1, [(4, 6), (7, 4.5), (13, 4.5), (16, 6)])


def test_gate_slack_and_shared_vertex():
    assert gate_extra(1.4, [.2, .2], .2, .2, .5, boundary_inset=False) == pytest.approx(.4 / 3)
    assert gate_extra(1., [.2, .2], .2, .2, .5, boundary_inset=False) == pytest.approx(0)
    design, _ = board_result([], {}, {})
    design.board._respiro = 3
    state = SimpleNamespace(wire_path={1: [(0,), (1,)], 2: [(0,), (1,)]},
                            gate_order={0: [1, 2], 1: [1, 2]},
                            map=SimpleNamespace(edge_kind_list=[0, 0], edge_len_list=[1, .55],
                                                edge_v_list=[(0, 1), (0, 2)]))
    extra = _breathing(state, design.board, {1: 0, 2: 1}, set())
    assert extra[1, 0] == pytest.approx(.05)
    assert extra[1, 1] == pytest.approx(.2)


def test_cleanup_angle_t_junction_and_redundant_wires():
    pads = [pad(i, x, y, .25, 0) for i, (x, y) in enumerate(
        [(3, 6), (20, 6), (10, 10), (3, 13), (12, 17)])]
    lines = {1: [(3, 6), (8, 6.002), (8.006, 6.002), (20, 6)],
             2: [(10, 10), (9, 6)], 3: [(10, 6), (12, 6)],
             4: [(3, 13), (12, 13), (12, 12)], 5: [(3, 13), (16, 13), (12, 17)]}
    design, result = board_result(pads, lines, dict.fromkeys(lines, 0))
    settings = Settings(fabrication_profile="original", estilo_cantos="nenhum")
    check = LocalCheck(result, WANT, design)
    changes, report = finish(result, settings, check)
    assert changes[1] == [(3, 6), (20, 6)]
    assert changes[2][-1] == (10, 6)
    assert changes[3] is None
    assert changes[4] is None
    assert acute_count({5: changes[5]}) == 0
    accepted, _ = apply_trace_batch(result, changes, lambda r: assess_result(design, r, settings, WANT)[0].ok, lambda: True)
    assert accepted is not result and verified_connectivity(accepted) == verified_connectivity(result)


def test_45_and_tight_channel_preserves_segment():
    design, result = board_result([pad(0, 3, 5, .3, 0), pad(1, 14, 9, .3, 0)],
                                 {1: [(3, 5), (14, 9)]}, {1: 0})
    settings = Settings(estilo_cantos="45")
    changes, report = finish(result, settings, LocalCheck(result, WANT, design))
    assert 0 <= report["seconds"] < 60
    assert len(changes[1]) == 3
    for a, b in zip(changes[1], changes[1][1:]):
        dx, dy = (abs(i-j) for i, j in zip(a, b))
        assert dx == 0 or dy == 0 or dx == dy
    design.board.obstacles.extend([Obstacle(box(6.6, 8.6, 7.4, 9.4)), Obstacle(box(9.6, 4.6, 10.4, 5.4))])
    changes, _ = finish(result, settings, LocalCheck(result, WANT, design))
    assert 1 not in changes


def test_batch_reverts_only_attributed_edit():
    pads = [pad(i, x, y, .3, 0) for i, (x, y) in enumerate([(3, 5), (20, 5), (3, 12), (20, 12)])]
    pads.append(pad(4, 10, 6, .35, 1))
    design, result = board_result(pads, {1: [(3, 5), (20, 5)], 2: [(3, 12), (20, 12)]}, {1: 0, 2: 0})
    settings = Settings(fabrication_profile="original")
    last = None
    def validate(candidate):
        nonlocal last
        last, _ = assess_result(design, candidate, settings, WANT)
        return last.ok
    changes = {1: [(3, 5), (10, 6), (20, 5)], 2: [(3, 12), (10, 12.05), (20, 12)]}
    out, reverted = apply_trace_batch(result, changes, validate, lambda: True, assessment=lambda: last)
    assert reverted == [1]
    assert out.polylines == {1: result.polylines[1], 2: changes[2]}


def test_dense_route_realizes_with_clearance_when_breathing_is_enabled():
    from weaveengine.board import Board, Pad, Rules
    from weaveengine.plan.context import Options
    from weaveengine.router import route_board

    board = Board(box(0, 0, 22, 7), Rules(.2, .2), native_easyeda=True)
    board._respiro = 1.5
    for net in range(10):
        y = 1 + net * .51
        board.pads.extend(Pad.circle(2 * net + i, x, y, .13, net)
                          for i, x in enumerate((2, 20)))
    result = route_board(board, options=Options(portfolio=1, teardrops=False), workers=1)
    assert not result.violations and not result.unrouted


def test_finish_settings_roundtrip_and_validation(tmp_path):
    path = tmp_path / "settings.json"
    path.write_text("{}")
    defaults = Settings.load(path)
    assert defaults.acabamento and not defaults.respiro and defaults.estilo_cantos == "arco"
    options = Settings(respiro=True, estilo_cantos="45", respiro_folga_alvo_mm=2.0)
    options.save(path)
    assert Settings.load(path) == options
    with pytest.raises(ValueError, match="1 a 3"):
        Settings(respiro_folga_alvo_mm=3.1).validate()


def test_rust_humanization_opens_a_via_corridor_with_full_audit():
    from dataclasses import replace
    import numpy as np
    from weaveengine.board import Pad, Rules
    from weaveengine.execution import RunControl, RunLimits
    from weaveengine.realize.humanize import humanize_result

    via = replace(Pad.circle(3, 10., 10., .2, 0, is_via=True), drill=.2)
    neighbor = replace(Pad.circle(4, 10.9, 9.75, .2, 1, is_via=True), drill=.2, fanout=True)
    pads = [pad(0, 6., 10., .25, 0), replace(pad(1, 5., 10., .25, 0), layers=frozenset({1}))]
    design, result = board_result(pads, {10: [(6., 10.), via.centre], 11: [(5., 10.), via.centre]},
                                  {10: 0, 11: 0}, vias=(via, neighbor),
                                  rules=Rules(.2, .1, via_diameter=.4, via_drill=.2))
    result.wire_layer[11] = 1
    result.wire_pads.update({10: (0, 3), 11: (1, 3)})
    result.stats["_finish_gates"] = (np.empty((0, 2, 2)), np.empty((0, 2, 2)))
    result.board.obstacles = [Obstacle(box(8., 9.30, 12., 9.42), 1, frozenset({1}))]
    settings = Settings(fabrication_profile="original", humanizacao_respiro=False,
                        humanizacao_curvas=False, humanizacao_barramentos=False,
                        humanizacao_pads=False, humanizacao_alimentacao=False)
    control = RunControl(RunLimits(10, 100, 10))
    control.stop_search()
    accepted = []
    want = (.1, .2)

    def audit(candidate):
        return assess_result(design, candidate, settings, want)[0].ok

    assert audit(result)
    out = humanize_result(result, design, settings, want, control, audit, accepted.append, lambda _: None)
    corridors = out.stats["humanization"]["via_corridors"]
    assert corridors and corridors[0]["via"] == 3
    assert corridors[0]["usable_probes_after"] >= corridors[0]["usable_probes_before"]
    assert accepted and audit(out) and verified_connectivity(out) == verified_connectivity(result)
    assert out.vias[0].centre != via.centre and out.vias[1].centre == neighbor.centre
