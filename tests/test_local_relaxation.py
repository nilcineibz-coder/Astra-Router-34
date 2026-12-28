import json

import pytest
from shapely.geometry import LineString, box

from weaveengine.board import Board, Rules
from weaveengine.plan.local_rules import Escalation, LocalRules, Zone, current_width, fabrication_levels, level_inside, neck_down
from weaveengine.settings import Settings


def test_jlcpcb_levels_interpolate_and_keep_project_electrical_floors():
    board = Board.rectangle(10, 12, Rules(edge_clearance=.35))
    board.layers = ["outer", "inside-a", "inside-b", "back"]
    levels = fabrication_levels(Settings(), board)
    assert [(x.trace_width, x.clearance, x.via_drill, x.via_annulus) for x in levels] == [
        (.20, .20, .30, .15), (.175, .175, .25, .125), (.145, .15, .25, .10),
        (.12, .125, .20, .075), (.09, .10, .15, .05),
    ]
    board.rules.electrical_clearance = .18
    board.rules.electrical_edge = .44
    board.rules.electrical_min_width = .13
    board.rules.electrical_hole_clearance = .34
    board.rules.electrical_via_drill = .24
    board.rules.electrical_via_diameter = .50
    floor = fabrication_levels(Settings(copper_weight="2oz"), board)[-1]
    assert floor.clearance == .18 and floor.edge_clearance == .44
    assert floor.trace_width == .15 and floor.via_hole_spacing == .34
    assert floor.via_drill == .24 and floor.via_diameter == .50


def test_neck_starts_at_edge_and_returns_to_class_width():
    pad = box(-.30, -.15, 0, .15)
    obstacle = box(-.05, .16, .38, 1)

    def fits(points, width):
        return LineString(points).distance(obstacle) - width / 2 >= .05

    neck = neck_down(pad, [(-.1, 0), (3, 0)], full_width=.4, minimum=.18, maximum=2, fits=fits)
    assert neck.narrow[0] == pytest.approx((0, 0))
    assert neck.width == .18 and LineString(neck.narrow).length < 2
    assert neck.full[0] == neck.narrow[-1]
    assert fits(neck.full, .4)


def test_neck_must_reach_via_or_full_width_before_cap():
    pad = box(-.4, -.18, 0, .18)
    fits = lambda points, width: width < .3
    args = dict(full_width=.45, minimum=.16, maximum=2, fits=fits)
    assert neck_down(pad, [(-.1, 0), (1.7, 0)], via=False, **args) is None
    assert neck_down(pad, [(-.1, 0), (2.1, 0)], via=True, **args) is None
    assert neck_down(pad, [(-.1, 0), (1.7, 0)], via=True, current_min=.37, **args) is None
    neck = neck_down(pad, [(-.1, 0), (1.7, 0)], via=True, current_min=.24, **args)
    assert neck.width == .24 and neck.full == ()


def test_current_floor_depends_on_layer_and_copper():
    assert current_width(0, "1oz", internal=False) == 0
    outer = current_width(2, "1oz", internal=False)
    assert outer > current_width(2, "2oz", internal=False)
    assert outer != current_width(2, "1oz", internal=True)


def test_escalates_by_rounds_only_without_exceeding_maximum():
    scale = Escalation(2, 6)
    assert scale.round_finished(10, 8, 5) is None
    assert scale.round_finished(10, 7, 5) is None
    for _ in range(5):
        assert scale.round_finished(10, 7, 5) is None
    assert scale.round_finished(10, 7, 5) == 1
    for _ in range(5):
        assert scale.round_finished(10, 7, 5) is None
    assert scale.round_finished(10, 7, 5) == 2
    for _ in range(10):
        assert scale.round_finished(10, 7, 5) is None


def test_zone_does_not_cover_another_layer_or_a_crossing_piece():
    zones = [Zone(1, box(0, 0, 1, 1), 2, "gate")]
    assert level_inside(zones, 1, LineString([(.2, .2), (.8, .8)])) == 2
    assert level_inside(zones, 0, LineString([(.2, .2), (.8, .8)])) == 0
    assert level_inside(zones, 1, LineString([(.2, .2), (2, 2)])) == 0


def test_saved_conflict_prefers_good(tmp_path):
    path = tmp_path / "settings.json"
    path.write_text(json.dumps({"require_good_dfm": True, "relaxamento_congestionado": True}), encoding="utf8")
    with pytest.warns(UserWarning, match="prevaleceu"):
        config = Settings.load(path)
    assert config.require_good_dfm and not config.relaxamento_congestionado
    assert not Settings().relaxamento_congestionado


def test_regional_drc_requires_the_full_conflict_to_fit_within_a_zone():
    from weaveengine.realize.drc import check

    board = Board.rectangle(10, 10, Rules(trace_width=.2, clearance=.2, electrical_clearance=.12))
    settings = Settings(require_good_dfm=False, relaxamento_congestionado=True)
    board._local_rules = LocalRules.for_board(settings, board)
    board._local_zones = [Zone(0, box(2, 2, 8, 4), 4, "gate")]
    lines = {1: [(3, 3), (5, 3)], 2: [(3, 3.36), (5, 3.36)]}
    nets = {1: 0, 2: 1}
    assert not check(board, lines, nets)
    lines[2] = [(3, 3.31), (5, 3.31)]
    assert check(board, lines, nets)[0].required == pytest.approx(.32)
    lines = {1: [(3, 3), (9, 3)], 2: [(3, 3.36), (9, 3.36)]}
    assert check(board, lines, nets)[0].required == pytest.approx(.4)


def test_ses_checks_the_actual_sizes_and_location_of_the_local_via(tmp_path):
    from tests.test_fabrication import design_with_lines
    from weaveengine.board import Pad
    from weaveengine.io.check import measure, read_session_via_sizes
    from weaveengine.io.ses import write_ses
    from weaveengine.plan.local_rules import size_vias

    design, result = design_with_lines()
    board = design.board
    board.native_easyeda = True
    board._local_rules = LocalRules.for_board(Settings(), board)
    board._local_zones = [Zone(0, box(9, 9, 11, 11), 4, "gate")]
    board.rules.via_diameter, board.rules.via_drill = .60, .30
    original = Pad.circle(99, 10, 10, .30, 0, is_via=True)
    result.vias = size_vias(board, [original])
    path = tmp_path / "regional.ses"
    write_ses(design, result, path)
    measured = measure(design, path)
    assert measured.ok and not measured.invalid_vias
    diameter, drill = read_session_via_sizes(path, .30)[0]
    assert diameter == pytest.approx(board._local_rules.levels[4].via_diameter)
    assert drill == board._local_rules.levels[4].via_drill
    board._local_zones = [Zone(0, box(4, 4, 6, 6), 4, "other gate")]
    measured = measure(design, path)
    assert not measured.ok and measured.invalid_vias == 1
