"""Read-only probes use the same geometry and policy as interactive edits."""
from copy import deepcopy
import json

import pytest
from shapely.geometry import Point, box

from tests.test_easyeda_physical import board_result, pad
from tests.test_mcp_edits30 import checkpoint
from weaveengine.board import Obstacle, Pad
from weaveengine.layer_policy import LayerConstraint
from weaveengine.manual_session30 import validate
from weaveengine.mcp_edits30 import run_edits
from weaveengine.mcp_space30 import analyze_space, diagnose


def pending(pins=(), lines=None):
    terminals = [pad(0, 4, 4, .5, 0), pad(1, 20, 4, .5, 0)]
    cp = checkpoint(board_result(terminals + list(pins), lines or {}, {w: 1 for w in lines or {}}))
    return validate(cp, cp[1])


def test_window_not_a_board_edge_and_same_net_copper_is_usable():
    case = pending()
    window = [3.8, 3.8, 4.2, 4.2]
    before = deepcopy(case)
    bare = analyze_space(case, box=window)
    assert bare["layers"][0]["free_fraction"] == 0
    assert bare["layers"][1]["free_fraction"] == pytest.approx(1)
    own = analyze_space(case, box=window, net="A", layer=0)
    assert own["area_mm2"] == pytest.approx(.16)
    assert own["layers"][0]["free_fraction"] == pytest.approx(1)
    assert own["layers"][0]["regions"][0]["center"] == pytest.approx([4, 4])
    assert own["layers"][0]["regions"][0]["radius_mm"] == pytest.approx(.2)
    assert json.loads(json.dumps(own, allow_nan=False)) == own
    assert case == before


def test_copper_barrier_splits_free_space_and_diagnosis_gives_signed_gap():
    case = pending(lines={17: [(10, 1), (10, 19)]})
    window = [7, 2, 13, 18]
    before = deepcopy(case)
    areas = analyze_space(case, net=0, box=window, limit=1)
    top, bottom = areas["layers"]
    assert top["region_count"] == 2 and len(top["regions"]) == 1
    assert top["free_area_mm2"] == pytest.approx((6 - .8) * 16, abs=.03)
    assert bottom["free_fraction"] == pytest.approx(1)
    blocked = diagnose(case, case[1].unrouted[0], limit=1)
    path, = blocked["paths"]
    assert not path["local_ok"]
    obstacle, = path["blockers"]
    assert obstacle["type"] == "trace" and obstacle["wire"] == 17
    assert obstacle["net_name"] == "B" and obstacle["point"] == [10, 4]
    assert obstacle["gap_mm"] == pytest.approx(-.2)
    assert obstacle["required_mm"] == pytest.approx(.2)
    assert json.loads(json.dumps(blocked, allow_nan=False)) == blocked
    assert case == before


def test_cutout_keepout_width_rule_and_reserved_layer_are_separate():
    case = pending()
    board = case[1].board
    board.outline = board.outline.difference(box(10, 3, 12, 6))
    board.obstacles = [Obstacle(box(7, 3, 8, 6))]
    board.width_regions = [(0, box(13, 3, 14, 6), .4, .7, "power")]
    board.layer_constraints = {1: LayerConstraint(allowed_nets={1})}
    board.unrouted = ["unrouted"]
    top, reserved, other = analyze_space(case, net=0, box=[6, 3, 15, 6])["layers"]
    assert top["region_count"] == 4
    assert not reserved["allowed"] and reserved["free_fraction"] == 0
    assert not other["allowed"] and not other["regions"]
    assert analyze_space(case, layer=1, net=1)["layers"][0]["allowed"]
    assert not analyze_space(case, layer=1)["layers"][0]["allowed"]
    data = diagnose(case, case[1].unrouted[0])
    assert data["allowed_layers"] == [0] and not data["via_samples"]
    path, = data["paths"]
    assert not path["local_ok"]
    assert {o["type"] for o in path["blockers"]} == {"width_region", "keepout", "board_edge"}
    cropped = analyze_space(case, layer=0, box=[10, 3, 12, 6])
    assert cropped["area_mm2"] == 0 and cropped["layers"][0]["free_area_mm2"] == 0


def test_foreign_pad_uses_local_clearance_and_limits_via_samples():
    other = pad(2, 8, 4.65, .2, 1)
    other.clearance = .45
    case = pending([other])
    data = diagnose(case, case[1].unrouted[0], limit=1)
    blocker, = data["paths"][0]["blockers"]
    assert blocker["pad_id"] == 2
    assert blocker["required_mm"] == pytest.approx(.45)
    assert blocker["gap_mm"] == pytest.approx(.35)
    for probe in data["via_samples"]:
        assert len(probe["sites"]) == 1 and probe["to_layers"] == [1]


def test_no_via_zone_does_not_block_trace_and_via_site_is_a_real_preview():
    case = pending()
    board = case[1].board
    board.no_via = [board.outline]
    data = diagnose(case, case[1].unrouted[0])
    assert data["paths"][0]["local_ok"] and not data["paths"][0]["blockers"]
    assert len(data["via_samples"]) == 2
    for s in data["via_samples"]:
        assert not s["sites"] and s["attempted"] == s["rejected"] > 0
        assert any("reservada" in reason for reason in s["reasons"])
    board.no_via.clear()
    site = diagnose(case, data["connection"], limit=1)["via_samples"][0]
    xy = site["sites"][0]
    edited, _ = run_edits(case, [dict(op="via", layer=0, to_layer=1, point=xy,
                                       net=0, start=data["src"]["center"])])
    assert Point(xy).distance(Point(edited[1].vias[0].centre)) < 1e-7
    assert case[1].vias == []


def test_opposite_layers_need_a_via_before_the_pads_can_join():
    pins = [pad(0, 4, 4, .5, 0), Pad.circle(1, 20, 4, .5, 0, layers=frozenset({1}))]
    cp = checkpoint(board_result(pins, {}, {}))
    case = validate(cp, cp[1])
    result = diagnose(case, case[1].unrouted[0], limit=1)
    assert not result["direct_layers"] and not result["paths"]
    assert {probe["layer"] for probe in result["via_samples"]} == {0, 1}


@pytest.mark.parametrize("options", [
    dict(net=-1), dict(net="missing"), dict(box=[0, 0, 0, 2]),
    dict(box=[0, 0, 1, float("nan")]), dict(box=[0, 0, False, 1]), dict(layer=True),
    dict(limit=0), dict(limit=True), dict(limit=21),
])
def test_bad_filters(options):
    with pytest.raises(ValueError):
        analyze_space(pending(), **options)


def test_stale_or_invalid_connection():
    case = pending()
    for invalid in [True, -1, "1", 9999]:
        with pytest.raises(ValueError):
            diagnose(case, invalid)
