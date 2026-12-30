"""Electrical evidence for intensive recovery from SPECCTRA, without a native board."""
from copy import deepcopy

import pytest

from weaveengine.execution import connection_counts
from weaveengine.fabrication import export_checked
from weaveengine.io.check import session_connectivity
from weaveengine.io.dsn import read_dsn
from weaveengine.layer_policy import LayerConstraint
from weaveengine.manual_session30 import _partitions, validate
from weaveengine.router import Result
from weaveengine.settings import Settings


@pytest.fixture
def checkpoint(tmp_path):
    source = tmp_path / "example.dsn"
    source.write_text("""(pcb example (resolution mm 10000)
      (structure (layer Top (type signal)) (layer Inner (type signal))
        (boundary (rect pcb 0 0 20 18))
        (rule (width 0.2) (clearance 0.2))
        (plane COM (rect Inner 1 1 19 17)))
      (placement (component Block (place U1 0 0 front 0)))
      (library (image Block (pin P 1 4 6) (pin P 2 8 6) (pin P 3 15.00002 6)
                            (pin P 4 4 12) (pin P 5 15 12))
        (padstack P (shape (rect Top -0.4 -0.4 0.4 0.4))))
      (network (net A (pins U1-1 U1-2 U1-3)) (net COM (pins U1-4 U1-5)))
      (wiring (wire (path Top 0.2 4 6 6 6) (net A))))""", encoding="utf-8")
    design = read_dsn(str(source))
    assert design.board.plane_nets == {1}
    design.board.layer_constraints[1] = LayerConstraint(allowed_nets={1})
    result = Result(design.board, [], {}, {1: [(6., 6.), (8., 6.)]}, {1: 0}, {1: 0}, [], [])
    result.stats.update(final_accepted=True, final_drc_ok=True, connections=3, routed=1)
    return design, result, Settings(fabrication_profile="original"), (.2, .2)


def bridge(checkpoint, endpoint=15.):
    draft = deepcopy(checkpoint[1])
    draft.polylines[2] = [(8., 6.), (endpoint, 6.)]
    draft.wire_net[2] = draft.wire_layer[2] = 0
    return draft


def test_recovery_reuses_fixed_wire_but_does_not_credit_unfilled_plane(checkpoint, tmp_path):
    assert connection_counts(_partitions(checkpoint[1])) == (1, 3)
    design, accepted, settings, want = validate(checkpoint, bridge(checkpoint))
    assert connection_counts(_partitions(accepted)) == (2, 3)
    assert accepted.stats["final_drc_ok"] and accepted.stats["final_accepted"]
    assert [accepted.connections[w].net_id for w in accepted.unrouted] == [1]
    output = str(tmp_path / "recovered.ses")
    export_checked(design, accepted, output, settings, want)
    assert session_connectivity(design, accepted, output) == _partitions(accepted)
    assert set(checkpoint[1].polylines) == {1}


def test_equal_number_of_connections_does_not_hide_contact_loss(checkpoint):
    draft = bridge(checkpoint)
    del draft.polylines[1]
    assert connection_counts(_partitions(draft)) == (1, 3)
    with pytest.raises(ValueError, match="breaks"):
        validate(checkpoint, draft)


def test_copper_touch_lost_by_ses_rounding_is_rejected(checkpoint):
    # The pad starts at 14.60002. Rounded to four decimals the end cap
    # reaches only 14.60000 even though the draft reaches 14.60004.
    draft = bridge(checkpoint, 14.50004)
    assert connection_counts(_partitions(draft)) == (2, 3)
    with pytest.raises(ValueError, match="SES connectivity"):
        validate(checkpoint, draft)


@pytest.mark.parametrize("change,reason", [
    ("reserved", "DRC"), ("keepouts", "keepouts"), ("proof", "external plane verification"),
    ("pad", "fixed geometry"), ("rules", "rules"), ("width", "neck-down"),
    ("plane", "planes"), ("estimated", "external plane verification"),
])
def test_dsn_recovery_cannot_bypass_electrical_rules(checkpoint, change, reason):
    draft = bridge(checkpoint)
    if change == "reserved":
        draft.wire_layer[2] = 1
    elif change == "keepouts":
        checkpoint[2].ignore_keepouts = True
    elif change == "proof":
        checkpoint[2].native_plane_validation = True
    elif change == "pad":
        draft.board.pads.pop()
    elif change == "rules":
        draft.board.rules.clearance = .05
    elif change == "width":
        draft.stats["humanization_widths"] = {2: .1}
    elif change == "plane":
        draft.polylines[2] = [(4., 12.), (15., 12.)]
        draft.wire_net[2] = 1
    elif change == "estimated":
        draft.board.estimated_planes = True
    with pytest.raises(ValueError, match=reason):
        validate(checkpoint, draft)
