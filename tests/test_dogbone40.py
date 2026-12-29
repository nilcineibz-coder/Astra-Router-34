"""Escape proposals must be physical, reversible and independent of plane membership."""
import pytest
from shapely.geometry import LineString, Point, box

from tests.test_easyeda_physical import board_result
from weaveengine.board import Component, Obstacle, Pad, Rules
from weaveengine.layer_policy import LayerConstraint
from weaveengine.manual30 import ManualEditor
from weaveengine.plan.dogbone40 import escapes
from weaveengine.settings import Settings


def fixture(*, dense=True, rotate=0, settings=None, blocked=False, zone=False):
    pads = [Pad.rect(i, 10 + i * .5, 6, .34, 1.35, 0 if not i else 1,
                     rotation=rotate, layers=frozenset({0})) for i in ([0, -1, 1] if dense else [0])]
    # Each neighbouring pad is a different net. No plane provides a special exit.
    for i, pin in enumerate(pads):
        pin.pad_id = i
    rules = Rules(.2, .2, net_width={0: .508}, escape_widths={0: .25}, protect_class_widths=True,
                  via_diameter=.65, via_drill=.3)
    design, result = board_result(pads, {}, {}, rules=rules)
    board = result.board
    board.components = [Component("Part", x=10, y=7, pads=[p.pad_id for p in pads])]
    if blocked:
        board.obstacles.append(Obstacle(box(4, 2, 16, 14), -1, layers=frozenset({1})))
    if zone:
        board.width_regions = [(0, box(4, 2, 16, 14), .4, None, "wide")]
    return ManualEditor(design, result, settings or Settings(recuperacao_local=True), (.2, .3))


def jobs(editor, **kwargs):
    return escapes(editor, editor.board.pads[0], (10., 15.), lambda: None, **kwargs)


def test_narrow_neck_dogbone_and_restore():
    editor = fixture()
    assert not jobs(editor, allow_neck=False)
    options = jobs(editor)
    assert options and len(options) <= 8
    assert jobs(editor) == options
    assert {y > 6 for x, y in (o["xy"] for o in options)} == {True, False}
    for row in options:
        width, points = row["stubs"][0]
        assert .25 <= width <= .26
        assert row["layer"] == 0 and row["cost"] > 0
        assert row["stubs"][-1][1][-1] == row["xy"]
        assert editor.board.pads[0].shape.distance(Point(points[0])) + LineString(points).length <= 2.
        assert not editor._via_check(Pad.circle(100, *row["xy"], editor.diameter / 2, 0, is_via=True))
    assert editor._check.rules.net_drawn == {}
    assert not editor.dirty and not editor.result.vias and not editor.result.polylines
    assert not jobs(editor, allow_neck=False)


@pytest.mark.parametrize("kw", [
    {"use_vias": False}, {"max_vias": 0}, {"narrow_to_reach": False}, {"recuperacao_local": False},
    {"fabrication_profile": "original"}, {"relaxamento_correntes": {"A": 12.}},
    {"relaxamento_saida_mm": .1}, {"fanout_reach": .1},
])
def test_respects_permission_current_and_reach(kw):
    assert not jobs(fixture(settings=Settings(**{"recuperacao_local": True, **kw})))


def test_no_lower_class_authorization_and_no_route():
    editor = fixture()
    editor.board.rules.escape_widths.clear()
    assert not jobs(editor)
    assert not jobs(fixture(zone=True))
    assert not jobs(fixture(dense=False, blocked=True))
    editor = fixture(dense=False)
    editor.board.layer_constraints[1] = LayerConstraint(allowed_nets={1})
    assert not jobs(editor)
    editor.board.layer_constraints.clear()
    editor.board.no_via.append(box(1, 1, 19, 14))
    assert not jobs(editor)


def test_nominal_rotated_and_cancel():
    editor = fixture(dense=False, rotate=30)
    assert not jobs(editor, limit=0)
    options = jobs(editor, allow_neck=False, limit=2)
    assert len(options) == 2
    assert all(row["stubs"][0][0] == .508 for row in options)
    checks = iter(range(10))

    def stop():
        if next(checks) == 4:
            raise TimeoutError

    with pytest.raises(TimeoutError):
        escapes(editor, editor.board.pads[0], (20., 10.), stop)
    assert not editor.dirty and not editor._check.rules.net_drawn


def test_only_an_off_axis_via_can_escape_without_thinning():
    editor = fixture(dense=False)
    slot = Point(10.4, 7.8).buffer(.36)
    editor.board.no_via.append(editor.board.outline.difference(slot))
    options = jobs(editor, allow_neck=False)
    assert len(options) == 1
    width, path = options[0]["stubs"][0]
    assert width == .508 and len(path) == 3
    assert path[-1] == pytest.approx((10.4, 7.8))
