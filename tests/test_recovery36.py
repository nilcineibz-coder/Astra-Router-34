"""Model 36 assisted recovery. Exercise the native DRC, contacts and live editor."""
from copy import deepcopy
from dataclasses import replace
import json

import pytest
from shapely.geometry import box

from tests.test_easyeda_physical import board_result, pad
from tests.test_mcp_edits30 import checkpoint
from tests.test_mcp_space30 import pending
from weaveengine import manual_session30, recovery36
from weaveengine.board import Pad, Rules, Obstacle
from weaveengine.layer_policy import LayerConstraint
from weaveengine.recovery36 import recover


def _case(pins, lines=None, nets=None, rules=None):
    raw = checkpoint(board_result(pins, lines or {}, nets or {}, rules=rules))
    return manual_session30.validate(raw, raw[1])


def _three():
    return pending([pad(2, 22, 4, .5, 0)])


def _neighbour():
    return _case([pad(0, 4, 4, .12, 0), pad(1, 20, 4, .12, 0),
                  pad(2, 2, 4.55, .1, 1), pad(3, 22, 4.55, .1, 1)],
                 {14: [(2., 4.55), (22., 4.55)]}, {14: 1}, Rules(.4, .2))


def test_atomic_direct_group_uses_one_drc():
    base = _three()
    original = deepcopy(base)
    events = []
    new, report = recover(base, base[2], progress=events.append)
    assert base == original
    assert new[1].stats["routed"] == report["after"] == 2
    assert not new[1].violations and report["drc_ok"] and not new[1].unrouted
    assert report["delta"] == report["attempted"] == report["connected"] == 2
    assert [x["pads"] for x in report["attempts"]] == [[1, 2], [0, 1]]
    assert [x["connection"] for x in report["attempts"]] == [2, 1]
    assert all(a["method"] == "direct" and a["inferred"] for a in report["attempts"])
    assert report["via_delta"] == 0 and not report["moved_wires"]
    assert [x["phase"] for x in events] == ["scan", "validate", "end", "end"]
    assert report["batch"]["status"] == "connected"
    assert report["batch"]["proposed"] == report["batch"]["delta"] == 2
    assert json.loads(json.dumps(report, allow_nan=False)) == report


def test_batch_rollback_retries_alone_and_rebinds_renumbered_targets(monkeypatch):
    cp = _three()
    original = deepcopy(cp)
    full = manual_session30.validate
    calls = []

    def audit(checkpoint, draft, prior):
        calls.append((len(checkpoint[1].polylines), len(draft.polylines)))
        if len(calls) == 1:
            raise ValueError("DRC conjunto")
        return full(checkpoint, draft, prior=prior)

    monkeypatch.setattr(manual_session30, "validate", audit)
    result, report = recover(cp, cp[2])
    assert report["batch"]["status"] == "rejected"
    assert report["batch"]["reason"] == "DRC conjunto"
    assert calls == [(0, 2), (0, 1), (1, 2)]
    assert report["delta"] == 2 and not result[1].unrouted
    assert [row["pads"] for row in report["attempts"]] == [[1, 2], [0, 1]]
    assert cp == original


def test_operator_selection_and_limit():
    base = _three()
    for ids in ([1], [1, 2]):
        new, report = recover(base, base[2], connections=ids, limit=1)
        assert len(new[1].unrouted) == 1 and report["delta"] == 1
        assert report["attempts"][0]["pads"] == [0, 1]
        assert report["status"] == ("limit" if len(ids) > 1 else "complete")


def test_previously_connected_group_is_a_legal_alternate_access():
    cp = _case([pad(0, 4, 4, .4, 0), pad(1, 20, 4, .4, 0),
                pad(2, 4, 14, .4, 0), pad(3, 12, 4, .8, 1)],
               {3: [(4., 4.), (4., 14.)]}, {3: 0})
    new, report = recover(cp, cp[2])
    chosen, = report["attempts"]
    assert chosen["method"] == "copper" and chosen["access"] == [2, 1]
    assert chosen["pads"] == [0, 1] and report["delta"] == 1
    assert new[1].stats["checkpoint_pad_groups"][0] == [[0, 1, 2]]
    assert new[1].polylines[3] == cp[1].polylines[3]


def test_signal_topology_around_pad_and_no_via():
    cp = pending([pad(2, 12, 4, .5, 1)])
    before = deepcopy(cp)
    new, report = recover(cp, cp[2], allow_vias=False, seconds=120)
    item, = report["attempts"]
    assert item["cause"] == "pad" and item["method"] == "topology"
    assert new and not new[1].violations and not new[1].vias
    assert before == cp


def test_layer_policy_no_vias_and_a_real_via():
    cp = _case([pad(0, 4, 4, .4, 0), Pad.circle(1, 20, 4, .4, 0, layers=frozenset({1}))])
    for permission, settings in ((False, cp[2]), (True, replace(cp[2], max_vias=0))):
        failed, report = recover(cp, settings, allow_vias=permission)
        assert not failed and not report["allow_vias"] and not report["delta"]
    new, report = recover(cp, cp[2], allow_vias=True, seconds=120)
    assert new and report["via_delta"] == 1 and not new[1].violations
    cp[1].board.layer_constraints = {1: LayerConstraint(allowed_nets={1})}
    denied, report = recover(cp, cp[2], allow_move=True)
    assert not denied and not report["delta"]


def test_local_drag_is_opt_in_measured_and_preserves_contacts(monkeypatch):
    # Force the same search outcome on any platform to exercise the last resort.
    monkeypatch.setattr(recovery36, "_topology", lambda *args: iter(()))
    cp = _neighbour()
    original = deepcopy(cp)
    failed, report = recover(cp, cp[2])
    assert not failed and not report["moved_wires"]
    new, report = recover(cp, cp[2], allow_move=True)
    assert report["moved_wires"] == [14] and report["attempts"][0]["method"] == "shove"
    assert new[1].polylines[14] != original[1].polylines[14] and cp == original
    assert new[1].stats["checkpoint_pad_groups"][1] == [[2, 3]]
    assert len(new[1].polylines) == 2 and not new[1].violations
    cp[1].stats["manual_locks"] = [14]
    assert recover(cp, cp[2], allow_move=True)[0] is None


def test_rejected_movement_leaves_no_trace(monkeypatch):
    cp = _neighbour()
    before = deepcopy(cp)
    monkeypatch.setattr(recovery36, "_topology", lambda *args: iter(()))
    def reject(*args, **kwargs):
        raise ValueError("DRC")
    monkeypatch.setattr(manual_session30, "validate", reject)
    draft, report = recover(cp, cp[2], allow_move=True)
    assert not draft and not report["delta"] and cp == before
    assert report["attempts"][0]["status"] == "rejected"


def test_cancellation_and_deadline_preserve_last_safe_proposal(monkeypatch):
    cp = pending([pad(2, 22, 4, .5, 0), pad(3, 12, 4, .5, 1)])
    stop = []
    new, report = recover(cp, cp[2], cancelled=lambda: bool(stop),
                          progress=lambda event: stop.append(1) if event["phase"] == "end" else None)
    assert report["status"] == "cancelled" and report["delta"] == 1 and new
    assert not cp[1].polylines
    ticks = [0.]
    monkeypatch.setattr(recovery36, "monotonic", lambda: ticks[0])
    def expire(event):
        if event["phase"] == "end":
            ticks[0] += 3.
    draft, report = recover(cp, cp[2], seconds=2, progress=expire)
    assert report["status"] == "timeout" and draft and report["delta"] == 1
    assert report["attempted"] == 1 and not cp[1].polylines


def test_no_guess_for_failure_and_no_external_proof_bypass():
    cp = pending()
    cp[1].board.obstacles = [Obstacle(box(7, 0, 8, 20))]
    new, report = recover(cp, cp[2], allow_vias=False, seconds=60)
    assert new is None and not report["delta"]
    assert "proibida" in report["attempts"][0]["cause"]
    assert recover(cp, cp[2], cancelled=lambda: True)[1]["attempted"] == 0
    with pytest.raises(ValueError):
        recover(cp, replace(cp[2], ignore_keepouts=True))
    cp[1].stats["native_validation_required"] = True
    with pytest.raises(ValueError):
        recover(cp, cp[2])


def test_duplicate_target_and_wrong_witness_handling(monkeypatch):
    cp = pending()
    # Untrusted duplicates do not consume budget twice.
    prior = cp[1].unrouted[0]
    cp[1].unrouted.append(999)
    cp[1].connections[999] = cp[1].connections[prior]
    monkeypatch.setattr(recovery36.signal_bridge, "witnessed", lambda *_: False)
    new, report = recover(cp, cp[2], seconds=60)
    assert not new and report["attempted"] == 1 and report["delta"] == 0
    assert report["attempts"][0]["status"] == "rejected"


@pytest.mark.parametrize("params", [
    {"seconds": 0}, {"seconds": True}, {"seconds": 901}, {"limit": 101},
    {"limit": 0}, {"limit": 1.}, {"connections": []}, {"connections": [True]},
    {"connections": [1, 1]}, {"connections": [2]}, {"allow_move": "false"}, {"allow_vias": 1}
])
def test_reject_invalid_parameters(params):
    cp = pending()
    with pytest.raises(ValueError):
        recover(cp, cp[2], **params)
