"""Real native drag, physical audit and contact preservation through MCP."""
import json
from copy import deepcopy

import pytest
from shapely.geometry import box

from tests.test_easyeda_physical import board_result, pad
from tests.test_manual30 import lanes
from weaveengine.mcp_edits30 import run_edits
from weaveengine.settings import Settings


def checkpoint(pair=None):
    if pair is None:
        pair = board_result([pad(0, 4, 4, .5, 0), pad(1, 20, 4, .5, 0)], {}, {})
    return *pair, Settings(core_backend="rust", fabrication_profile="original", teardrops=False), (.2, .3)


DRAW = dict(op="draw", net=0, layer=0, start=[4, 4], end=[20, 4])
VIA = dict(op="via", net=0, layer=0, to_layer=1, start=[4, 4], point=[8, 4])
MOVE = dict(op="move", wire=0, segment=0, target=[10, 9])
LOCK = dict(op="lock", wire=0, locked=True)


def test_draw_updates_real_counts_without_mutating_source():
    case = checkpoint()
    case[1].kept = {"obsolete": True}
    case[1].stats.update(routed=20, connections=70)
    before = deepcopy(case)
    checked, report = run_edits(case, [DRAW])
    assert report["before"] == {"routed": 0, "missing": 1}
    assert report["after"] == {"routed": 1, "missing": 0}
    assert report["delta"] == {"routed": 1, "missing": -1}
    assert report["actions"][0]["created_wires"] == [1]
    assert checked[1].stats["manual30"] and checked[1].stats["final_drc_ok"]
    assert checked[1].kept is None and not checked[1].unrouted
    assert case == before
    assert json.loads(json.dumps(report, allow_nan=False)) == report


def test_via_and_draw_across_layers_and_safe_removal():
    case = checkpoint()
    actions = [dict(VIA, alternate=True),
               dict(DRAW, layer=1, start=[8, 4], end=[14, 6], free=True)]
    original_actions = deepcopy(actions)
    checked, report = run_edits(case, actions)
    assert actions == original_actions
    assert report["actions"][0]["created_via"] == 2
    assert report["actions"][0]["created_wires"] == [1]
    assert report["actions"][0]["point"] == pytest.approx([8, 4])
    assert report["actions"][1]["path"] == [[8, 4], [14, 6]]
    assert json.loads(json.dumps(report, allow_nan=False)) == report
    assert checked[1].polylines[2] == [(8., 4.), (14., 6.)]
    assert checked[1].wire_layer == {1: 0, 2: 1}
    assert not case[1].vias and not case[1].polylines
    remove = dict(op="delete_via", pad_id=2)
    with pytest.raises(ValueError, match="segments attached"):
        run_edits(checked, [remove])
    clean, report = run_edits(checked, [dict(op="delete", wire=i, segment=0) for i in (1, 2)] + [remove])
    assert not clean[1].vias and not clean[1].polylines
    assert report["delta"] == {"routed": 0, "missing": 0}
    assert checked[1].vias and len(checked[1].polylines) == 2


def test_via_on_existing_wire_and_split_keep_their_actual_ids():
    case = checkpoint()
    case[1].polylines[5] = [(4., 4.), (8., 4.), (12., 4.), (16., 4.)]
    case[1].wire_net[5] = case[1].wire_layer[5] = 0
    checked, report = run_edits(case, [
        dict(op="via", net=0, layer=0, to_layer=1, point=[6, 4]),
        dict(op="delete", wire=5, segment=1),
    ])
    via, cut = report["actions"]
    assert via["created_via"] == 2 and not via["created_wires"]
    assert cut["created_wires"] == [6] and cut["remaining_wires"] == [5, 6]
    assert checked[1].polylines[6] == [(12., 4.), (16., 4.)]


def test_native_clamp_reports_actual_displacements():
    case = checkpoint(lanes())
    before = deepcopy(case)
    checked, report = run_edits(case, [MOVE])
    action, = report["actions"]
    assert action["limited"] and action["reason"]
    assert [m["wire"] for m in action["movements"]] == list(range(5))
    for item in action["movements"]:
        assert item["segment"] == 0
        assert item["path"] == [list(p) for p in checked[1].polylines[item["wire"]]]
    assert max(p[1] for p in checked[1].polylines[0]) == pytest.approx(4.5, abs=.0001)
    assert checked[1].polylines[5] == case[1].polylines[5]
    assert report["before"] == report["after"] == {"routed": 6, "missing": 0}
    assert json.loads(json.dumps(report, allow_nan=False)) == report
    assert case == before


def test_lock_is_idempotent_and_limits_propagation():
    case = checkpoint(lanes(3, .8))
    lock = dict(LOCK, wire=1)
    checked, report = run_edits(case, [lock, lock, MOVE])
    assert checked[1].stats["manual_locks"] == [1]
    assert not report["actions"][1]["changed"]
    assert [v["wire"] for v in report["actions"][2]["movements"]] == [0]
    with pytest.raises(ValueError, match="Protected trace"):
        run_edits(checked, [dict(op="delete", wire=1, segment=0)])
    unlocked, _ = run_edits(checked, [dict(lock, locked=False)])
    assert not unlocked[1].stats["manual_locks"]
    assert checked[1].stats["manual_locks"] == [1]


def test_exact_action_limit_and_single_wire_clamp():
    case = checkpoint(lanes(3, .8))
    checked, report = run_edits(case, [dict(LOCK, wire=2)] * 39 + [dict(MOVE, limit=1)])
    action = report["actions"][-1]
    assert len(report["actions"]) == 40 and action["limited"]
    assert "Limite de 1" in action["reason"]
    assert [m["wire"] for m in action["movements"]] == [0]
    assert checked[1].polylines[1] == case[1].polylines[1]


def test_second_action_failure_discards_prior_edits():
    case = checkpoint()
    before = deepcopy(case)
    with pytest.raises(ValueError, match=r"actions\[1\].*Board edge"):
        run_edits(case, [VIA, dict(DRAW, layer=1, start=[8, 4], end=[8, .01])])
    assert case == before


def test_cannot_trade_preexisting_contacts_for_an_equal_count_on_the_same_net():
    case = checkpoint(lanes(1))
    case[1].board.pads += [pad(2, 4, 10, .5, 0), pad(3, 20, 10, .5, 0)]
    before = deepcopy(case)
    cut = dict(op="delete", wire=0, segment=0)
    with pytest.raises(ValueError, match="breaks"):
        run_edits(case, [cut, dict(DRAW, start=[4, 10], end=[20, 10])])
    assert case == before
    restored, report = run_edits(case, [cut, dict(DRAW, start=[2, 4], end=[22, 4])])
    assert 0 not in restored[1].polylines and restored[1].stats["routed"] == 1
    assert report["before"] == report["after"]


@pytest.mark.parametrize("actions", [
    None, {}, [], [DRAW] * 41, [None], [{}], [{"op": []}], [{"op": "commit"}],
    [dict(DRAW, extra=True)], [dict(DRAW, layer=True)], [dict(DRAW, net=-1)],
    [dict(DRAW, net=1.)], [dict(DRAW, layer=2)], [dict(DRAW, free="true")],
    [dict(DRAW, alternate=1)], [dict(DRAW, start=[True, 4])], [dict(DRAW, end=[4])],
    [dict(DRAW, start=(4, 4))], [dict(DRAW, end=[4, "4"])], [dict(DRAW, end=[4, float("nan")])],
    [dict(DRAW, end=[4, float("inf")])], [dict(DRAW, end=[4, 10**500])],
    [dict(VIA, point=[1e300, 4])], [dict(VIA, start=None)], [dict(VIA, to_layer=-1)],
    [dict(MOVE, limit=0)], [dict(MOVE, limit=6)], [dict(MOVE, limit=True)],
    [dict(MOVE, target=[-1, 4])], [dict(MOVE, wire=2**63)], [dict(MOVE, segment=-1)],
    [dict(LOCK, locked=1)], [dict(LOCK, wire=False)], [dict(op="lock", wire=0)],
    [dict(op="delete", wire=0, segment=-1)], [dict(op="delete_via", pad_id=False)],
])
def test_reject_bad_json_actions_before_editing(actions):
    with pytest.raises(ValueError, match="actions"):
        run_edits(checkpoint(lanes(1)), actions)


def test_reject_move_into_cutout_and_oversized_grid():
    case = checkpoint(lanes(1))
    board = case[1].board
    board.outline = board.outline.difference(box(8, 8, 11, 10))
    with pytest.raises(ValueError, match="contorno"):
        run_edits(case, [MOVE])
    board.outline = box(0, 0, 5000, 5000)
    with pytest.raises(ValueError, match="grade"):
        run_edits(case, [dict(DRAW, end=[4000, 4000])])


def test_protected_inputs_and_nonexistent_targets_are_rejected():
    case = checkpoint(lanes(1))
    case[1].stats["regional_wires"] = [0]
    for command in [dict(LOCK, locked=False), MOVE, dict(LOCK, wire=3, locked=False),
                    dict(op="delete_via", pad_id=0)]:
        with pytest.raises(ValueError):
            run_edits(case, [command])
    case[1].native_proof = object()
    with pytest.raises(ValueError, match="externa"):
        run_edits(case, [DRAW])
    case[1].native_proof = None
    case[2].ignore_keepouts = True
    with pytest.raises(ValueError, match="restrições"):
        run_edits(case, [DRAW])
