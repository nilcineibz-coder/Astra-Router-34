import copy
import json

import pytest

from tests.test_easyeda_physical import board_result, pad
from weaveengine import manual_session30, quality36
from weaveengine.settings import Settings


def _sample(*, block=False, branch=False):
    def line(y):
        return [(4., y), (8., y), (10., y+2.), (14., y+2.), (16., y), (20., y)]

    pads = [pad(0, 4, 4, .5, 0), pad(1, 20, 4, .5, 0),
            pad(2, 4, 12, .5, 1), pad(3, 20, 12, .5, 1)]
    if block:
        pads.append(pad(4, 12, 4, .6, 1))
    if branch:
        pads.append(pad(4, 12, 8, .5, 0))
    lines, nets = {8: line(12.), 7: line(4.)}, {7: 0, 8: 1}
    if branch:
        lines[9], nets[9] = [(12., 6.), (12., 8.)], 0
    design, result = board_result(pads, lines, nets)
    rules = Settings(core_backend="rust", fabrication_profile="original", teardrops=False)
    return manual_session30.validate((design, result, rules, (.2, .3)), result)


def test_order_and_scope_are_deterministic_and_read_only():
    cp = _sample()
    previous = copy.deepcopy(cp[1].polylines)
    review = quality36.review(cp, limit=1)
    assert review["truncated"] and review["total"] == review["editable"] == 2
    row, = review["issues"]
    assert (row["wire"], row["net"], row["layer"], row["bends"]) == (7, 0, 0, 4)
    assert row["score"] > 0 and row["center"] == [12., 5.]
    assert quality36.review(cp, net="B", layer=0)["issues"][0]["wire"] == 8
    assert quality36.review(cp, layer=1)["total"] == 0
    # Neither a partial trace nor an edge clipping its copper radius qualifies.
    assert quality36.review(cp, box=[4., 3., 21., 7.])["total"] == 0
    assert quality36.review(cp, box=[3., 3., 21., 7.])["total"] == 1
    assert json.loads(json.dumps(review, allow_nan=False)) == quality36.review(cp, limit=1)
    assert cp[1].polylines == previous


def test_local_optimization_reduces_bends_and_preserves_every_contact():
    cp = _sample()
    old = copy.deepcopy(cp[1].polylines)
    checked, report = quality36.optimize(cp, box=[3., 3., 21., 7.])
    assert report["status"] == "improved" and report["drc_ok"] is True
    assert report["changed"] == [7] and report["after"]["bends"] == 0
    assert report["after"]["length_mm"] < report["before"]["length_mm"]
    assert checked[1].stats["checkpoint_pad_groups"] == cp[1].stats["checkpoint_pad_groups"]
    assert checked[1].stats["routed"] == cp[1].stats["routed"] == 2
    assert not checked[1].violations
    assert checked[1].polylines[8] == old[8] and cp[1].polylines == old
    assert checked[1].polylines[7] == [(4., 4.), (20., 4.)]
    assert quality36.optimize(checked, wire=7)[0] is None
    json.dumps(report, allow_nan=False)


@pytest.mark.parametrize("protected", ["manual_locks", "fanout_wires", "local_necks", "teardrops"])
def test_no_unlock_or_deletion_of_a_protected_trace(protected):
    cp = _sample()
    if protected == "teardrops":
        cp[1].teardrops[7] = [[(4., 4.), (5., 4.), (5., 5.)]]
    elif protected == "local_necks":
        cp[1].stats[protected] = {7: {"width_mm": .2}}
    else:
        cp[1].stats[protected] = [7]
    issue, = quality36.review(cp, net=0)["issues"]
    assert not issue["editable"] and issue["protected_reason"]
    assert quality36.optimize(cp, wire=7)[0] is None


def test_respect_manual_handles_obstacles_and_midsegment_contacts():
    cp = _sample()
    cp[1].stats["manual_pins"] = {7: ((10., 6.),)}
    out, _ = quality36.optimize(cp, wire=7)
    assert (10., 6.) in (out or cp)[1].polylines[7]
    for other in (_sample(block=True), _sample(branch=True)):
        out, _ = quality36.optimize(other, wire=7)
        assert (out or other)[1].polylines[7] != [(4., 4.), (20., 4.)]
        assert (out or other)[1].stats["checkpoint_pad_groups"] == other[1].stats["checkpoint_pad_groups"]


def test_skip_regular_length_matching_and_nets_with_design_constraints():
    cp = _sample()
    cp[2].relaxamento_correntes = {" a ": 1.2}
    cp[1].board.plane_nets = {1}
    assert quality36.review(cp)["editable"] == 0
    assert quality36.optimize(cp)[0] is None
    pads = [pad(0, 4, 4, .5, 0), pad(1, 20, 4, .5, 0)]
    points = [(4., 4.), (6., 4.), (6., 8.), (7., 8.), (7., 4.),
              (8., 4.), (8., 8.), (9., 8.), (9., 4.), (20., 4.)]
    design, r = board_result(pads, {7: points}, {7: 0})
    settings = Settings(core_backend="rust", fabrication_profile="original")
    case = manual_session30.validate((design, r, settings, (.2, .3)), r)
    assert "meandro" in quality36.review(case)["issues"][0]["protected_reason"]
    assert quality36.optimize(case)[0] is None


def test_validation_failure_rolls_back_the_entire_batch(monkeypatch):
    cp = _sample()
    saved = copy.deepcopy(cp[1].polylines)

    def deny(checkpoint, draft, **kw):
        assert all(len(p) == 2 for p in draft.polylines.values())
        raise ValueError("Conflito no DRC")

    monkeypatch.setattr(manual_session30, "validate", deny)
    out, report = quality36.optimize(cp)
    assert out is None and report["status"] == "rejected"
    assert not report["changed"] and report["before"] == report["after"]
    assert cp[1].polylines == saved


def test_exact_group_proof_required_even_if_completion_is_unchanged(monkeypatch):
    cp = _sample()
    original = manual_session30.validate

    def tamper(*args, **kw):
        out = original(*args, **kw)
        out[1].stats["checkpoint_pad_groups"] = {0: [[0, 2]], 1: [[1, 3]]}
        return out

    monkeypatch.setattr(manual_session30, "validate", tamper)
    assert quality36.optimize(cp, wire=7)[0] is None


def test_unexpected_change_to_other_copper_rejects_proposal(monkeypatch):
    cp = _sample()
    original = manual_session30.validate

    def tamper(*args, **kw):
        out = original(*args, **kw)
        out[1].polylines[8] = [(4., 12.), (20., 12.)]
        return out

    monkeypatch.setattr(manual_session30, "validate", tamper)
    assert quality36.optimize(cp, wire=7)[0] is None


def test_bad_scope_budget_and_nonvalidated_inputs():
    cp = _sample()
    for params in (dict(wire=True), dict(wire=999), dict(wire=7, net="B"), dict(layer=-1),
                   dict(limit=21), dict(seconds=0), dict(box=(1, 0, 0, 1)), dict(box=(0, 0, 1, float("nan")))):
        with pytest.raises(ValueError):
            quality36.optimize(cp, **params)
    cp[1].stats["native_validation_required"] = True
    with pytest.raises(ValueError):
        quality36.optimize(cp)


def test_timed_out_search_has_no_proposal(monkeypatch):
    cp = _sample()
    tick = iter([0., 2., 2., 2.])
    monkeypatch.setattr(quality36, "monotonic", lambda: next(tick))
    out, report = quality36.optimize(cp, seconds=1)
    assert out is None and report["status"] == "timeout"


def test_stop_between_attempts_drops_provisional_work():
    cp = _sample()
    events = []
    original = copy.deepcopy(cp[1].polylines)
    out, report = quality36.optimize(cp, progress=events.append,
                                     cancelled=lambda: any(e["action"] == "preview" for e in events))
    assert out is None and report["status"] == "stopped"
    assert events[-1]["provisional"] == 1
    assert report["changed"] == [] and original == cp[1].polylines
