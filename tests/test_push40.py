"""Read-only recovery against actual Rust shoves, layers and via legs."""
from copy import deepcopy

import pytest

from tests.test_easyeda_physical import board_result, pad
from tests.test_manual30 import editor
from tests.test_shove29 import _window
from weaveengine.board import Pad
from weaveengine.execution import verified_connectivity, connection_counts
from weaveengine.fabrication import assess_result
from weaveengine.io.dsn import Design
from weaveengine.layer_policy import LayerConstraint
from weaveengine.plan.push40 import empurrar, propostas


def tick():
    pass


def _lanes(**protection):
    _, base, _, _ = _window()
    base.stats.update(protection)
    design = Design("a", base.board, "mm", 100000,
                    net_ids={name: n for n, name in base.board.net_names.items()})
    return editor(design, base)


def _apply(e, plan):
    r = deepcopy(e.result)
    for w, points in plan["moves"].items():
        r.polylines[w] = list(points)
    for i, v in enumerate(r.vias):
        if v.pad_id in plan["moved_vias"]:
            r.vias[i] = Pad.circle(v.pad_id, *plan["moved_vias"][v.pad_id], v.radius, v.net_id, is_via=True)
    for i, site in enumerate(plan["vias"]):
        r.vias.append(Pad.circle(e._next_pad + i, *site, e.diameter / 2, 0, is_via=True))
    for i, (layer, width, path) in enumerate(plan["lines"]):
        r.polylines[e._next + i] = list(path)
        r.wire_net[e._next + i] = 0
        r.wire_layer[e._next + i] = layer
        assert width == e.width(0)
    r.board.pads = [p for p in r.board.pads if not p.is_via] + r.vias
    audit, _ = assess_result(e.design, r, e.settings, (.2, .3))
    assert audit.ok, audit.issues
    return r


def test_repeated_shove_opens_two_lanes_without_touching_preview():
    e = _lanes()
    before = deepcopy(e.result.polylines)
    preview = e.draw(0, 0, (6., 4.4), (6.2, 4.4))
    assert preview.ok
    src, dst = e.board.pads[:2]
    plans = propostas(e, src, dst, tick)
    assert plans and set(plans[0]["moves"]) == {2, 3}
    r = _apply(e, plans[0])
    assert connection_counts(verified_connectivity(r)) == (3, 3)
    assert e.result.polylines == before and not e.dirty
    assert e.commit(preview)


@pytest.mark.parametrize("protection", [
    {"manual_locks": [2]}, {"fanout_wires": [2]}, {"manual_pins": {2: [(1., 5.1)]}},
    {"regional_wires": [2]}, {"local_necks": {2: {"width_mm": .2}}},
])
def test_preserves_protected_traces(protection):
    e = _lanes(**protection)
    assert not propostas(e, *e.board.pads[:2], tick)
    assert not e.dirty


def _bend():
    # A through-via between two traces blocks a direct horizontal route.
    pads = [pad(0, 4, 4, .14, 0), pad(1, 16, 4, .14, 0), pad(2, 10, 10, .14, 1),
            Pad.circle(3, 10, 14, .14, 1, layers=frozenset({1}))]
    via = Pad.circle(4, 10, 4.43, .3, 1, is_via=True)
    design, r = board_result(pads, {8: [(10., 10.), via.centre], 9: [via.centre, (10., 14.)]},
                             {8: 1, 9: 1}, vias=[via])
    r.wire_layer[9] = 1
    r.wire_pads = {8: (2, 4), 9: (4, 3)}
    return design, r


def test_via_moves_with_both_legs_and_no_dangling_ends():
    d, r = _bend()
    e = editor(d, r)
    plans = empurrar(e, 0, [(0, .2, [(4., 4.), (16., 4.)])], [], tick)
    assert plans
    plan = plans[0]
    assert set(plan["moves"]) == {8, 9}
    assert plan["moves"][8][-1] == plan["moved_vias"][4] == plan["moves"][9][0]
    assert connection_counts(verified_connectivity(_apply(e, plan))) == (2, 2)
    assert not e.dirty and e.result.polylines == r.polylines


def test_via_may_not_drag_locked_leg():
    d, r = _bend()
    r.stats["manual_locks"] = [9]
    e = editor(d, r)
    assert not empurrar(e, 0, [(0, .2, [(4., 4.), (16., 4.)])], [], tick)


def test_new_via_can_open_space_against_copper_on_another_layer():
    pins = [pad(0, 6, 5, .15, 0), Pad.circle(1, 15, 5, .15, 0, layers=frozenset({1})),
            pad(2, 8, 1, .12, 1), pad(3, 8, 9, .12, 1)]
    d, r = board_result(pins, {7: [(8., 1.), (8., 9.)]}, {7: 1})
    r.wire_pads = {7: (2, 3)}
    e = editor(d, r)
    lines = [(0, .2, [(6, 5), (7.5, 5)]), (1, .2, [(7.5, 5), (15, 5)])]
    found = empurrar(e, 0, lines, [(7.5, 5)], tick)
    assert found and found[0]["vias"] == [(7.5, 5)]
    assert connection_counts(verified_connectivity(_apply(e, found[0]))) == (2, 2)
    e.board.layer_constraints[1] = LayerConstraint(allowed_nets=frozenset({1}))
    assert not empurrar(e, 0, lines, [(7.5, 5)], tick)


def test_interrupt_propagates_and_wrong_net_is_ineligible():
    e = _lanes()
    def cancel():
        raise TimeoutError
    with pytest.raises(TimeoutError):
        propostas(e, *e.board.pads[:2], cancel)
    assert not propostas(e, e.board.pads[0], e.board.pads[2], tick)
    assert not propostas(e, *e.board.pads[:2], tick, limit=0)
    assert not e.dirty
