"""Copper clearance at the EasyEDA SES boundary and during local edits."""
import math

import pytest
from shapely.geometry import box

from tests.test_easyeda_physical import board_result
from weaveengine.board import Pad, Rules
from weaveengine.fabrication import assess_result, export_checked
from weaveengine.plan.local_rules import LocalRules, Zone
from weaveengine.realize.local_check import LocalCheck
from weaveengine.settings import Settings

WANT = (.2, .3)


def _pair(kind, gap):
    lines = {1: [(4., 5.), (12., 5.)]}
    nets = {1: 0}
    vias = []
    if kind == "tracks":
        y = 5. + .2 + gap
        lines[2] = [(4., y), (12., y)]
        nets[2] = 1
    elif kind == "track_via":
        vias = [Pad.circle(11, 8., 5. + .1 + .3 + gap, .3, 1, is_via=True)]
    elif kind == "vias":
        lines, nets = {}, {}
        vias = [Pad.circle(10, 8., 5., .3, 0, is_via=True),
                Pad.circle(11, 8. + .6 + gap, 5., .3, 1, is_via=True)]
    else:
        raise ValueError(kind)
    return board_result([], lines, nets, vias=vias, rules=Rules(.2, .2, electrical_clearance=.2))


def _check_pair(design, result, metric, gap, allowed, settings):
    # assess_result writes and re-reads a real SES, including its padstacks.
    measured, _ = assess_result(design, result, settings, WANT)
    assert getattr(measured, metric) == pytest.approx(gap, abs=1e-9)
    assert measured.ok == allowed
    if allowed:
        assert not measured.issues
    else:
        assert any(issue["rule"] == metric and issue["minimum_mm"] == pytest.approx(.2)
                   and issue["measured_mm"] == pytest.approx(gap, abs=1e-9)
                   for issue in measured.issues)
    local = LocalCheck(result, WANT, design)
    for wire, points in result.polylines.items():
        assert local.allows_trace(wire, points) == allowed
    for via in result.vias:
        assert local.allows_via(via) == allowed


@pytest.mark.parametrize("kind,metric", [("tracks", "track_to_track"), ("track_via", "track_to_pad"),
                                         ("vias", "via_to_copper")])
@pytest.mark.parametrize("gap", [.199, .1999, .2, .2001])
def test_easyeda_copper_limit(kind, metric, gap):
    design, result = _pair(kind, gap)
    _check_pair(design, result, metric, gap, gap >= .2, Settings(fabrication_profile="original"))


@pytest.mark.parametrize("floor,zone_end,allowed", [(.2, 14., False), (.18, 14., True), (.18, 9., False)])
def test_local_zone_respects_electrical_floor_and_full_coverage(floor, zone_end, allowed):
    design, result = _pair("tracks", .1999)
    settings = Settings(require_good_dfm=False, relaxamento_congestionado=True)
    board = design.board
    board.rules.electrical_clearance = floor
    board._local_rules = LocalRules.for_board(settings, board)
    board._local_zones = [Zone(0, box(3., 4., zone_end, 7.), 4, "gate")]
    _check_pair(design, result, "track_to_track", .1999, allowed, settings)


@pytest.mark.parametrize("kind,metric", [("tracks", "track_to_track"), ("track_via", "track_to_pad"),
                                         ("vias", "via_to_copper")])
def test_legacy_dsn_preserves_submicron_tolerance(kind, metric):
    design, result = _pair(kind, .1999)
    design.board.native_easyeda = False
    _check_pair(design, result, metric, .1999, True, Settings(fabrication_profile="original"))


@pytest.mark.parametrize("other_via,dx,dy", [(False, .59978, .01472), (True, .79968, .01963)])
def test_oblique_via_gap_uses_true_radius(other_via, dx, dy):
    # Near the midpoint of a 128-gon edge, an inscribed polygon hides this deficit.
    vias = [Pad.circle(11, 12. + dx, 5. + dy, .3, 1, is_via=True)]
    if other_via:
        vias.append(Pad.circle(10, 12., 5., .3, 0, is_via=True))
        lines, nets, metric, radius = {}, {}, "via_to_copper", .3
    else:
        lines, nets, metric, radius = {1: [(4., 5.), (12., 5.)]}, {1: 0}, "track_to_pad", .1
    design, result = board_result([], lines, nets, vias=vias, rules=Rules(.2, .2, electrical_clearance=.2))
    gap = math.hypot(dx, dy) - .3 - radius
    assert .1999 < gap < .2
    _check_pair(design, result, metric, gap, False, Settings(fabrication_profile="original"))


def test_rejected_export_preserves_previous_ses(tmp_path):
    design, result = _pair("track_via", .1999)
    destination = tmp_path / "previous.ses"
    destination.write_bytes(b"previous session")
    with pytest.raises(ValueError):
        export_checked(design, result, str(destination), Settings(fabrication_profile="original"), WANT)
    assert destination.read_bytes() == b"previous session"
