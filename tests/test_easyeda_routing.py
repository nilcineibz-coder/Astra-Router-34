import pickle

import pytest

from weaveengine.io.easyeda_project import MIL
from weaveengine.io.easyeda_routing import ProjectBoard, make_design


def native_rows():
    matrix = [[8] * (i + 1) for i in range(13)]
    return {
        ("RULE", '["RULE","TRACK","default"]'): {
            "ruleState": "DEFAULT", "ruleContext": {"track": {"content": [{"stroDef": 10}]}}},
        ("RULE", '["RULE","TRACK","power"]'): {
            "ruleContext": {"track": {"content": [{"stroDef": 20}]}}},
        ("RULE_SELECTOR", '["RULE_SELECTOR",["NET","GND"]]'): {"ruleKeyValue": {"TRACK": "power"}},
        ("RULE", '["RULE","SAFE","safe"]'): {
            "ruleState": "DEFAULT", "ruleContext": {"safeSpacing": [{"isOpen": True, "content": matrix}]}},
        ("RULE", '["RULE","RADIUS","via"]'): {
            "ruleState": "DEFAULT", "ruleContext": {"defRadius": 12, "defInner": 6}},
        ("POLY", "outline"): {"polyType": "BOARD_OUTLINE", "path": ["R", 20, 100, 100, 100, 0]},
        ("LAYER", '["LAYER",1]'): {"use": True, "layerType": "TOP"},
        ("LAYER", '["LAYER",2]'): {"use": True, "layerType": "BOTTOM"},
        ("LAYER_PHYS", '["LAYER_PHYS",1]'): {"zIndex": 0},
        ("LAYER_PHYS", '["LAYER_PHYS",2]'): {"zIndex": 1},
        ("NET", '["NET","GND"]'): {},
        ("POUR", "a"): {"layerId": 1, "path": ["R", 20, 100, 100, 100, 0]},
        ("POURED", '["POURED","a"]'): {
            "pourFill": [{"fill": True, "path": [["R", 3, 9, 1, 1, 0]]}]},
        ("LINE", "fixed"): dict(layerId=2, locked=True, netName="GND", startX=22,
                                startY=10, endX=40, endY=10, width=10),
    }


def test_cached_plane_and_locked_trace_survive_in_the_correct_modes():
    rows = native_rows()
    design = make_design("demo", rows, {})
    assert design.board.rules.width(design.net_ids["GND"]) == pytest.approx(20 * MIL)
    plane, trace = design.board.obstacles
    assert plane.net_id == -1
    assert plane.shape.bounds == pytest.approx(tuple(x * MIL for x in (10, 80, 20, 90)))
    assert trace.net_id == design.net_ids["GND"]
    with pytest.raises(ValueError, match="imported copper"):
        make_design("demo", rows, {}, redo=True)


def test_missing_pad_binding_and_changed_revision_are_identifiable():
    rows = native_rows()
    rows["PAD_NET", '["PAD_NET","c","1","pad"]'] = {"padNet": "GND"}
    with pytest.raises(ValueError, match="without a matching pad"):
        make_design("demo", rows, {})
    selection = ProjectBoard.select("demo.eprj2", "board", "revision", True)
    restored = pickle.loads(pickle.dumps(selection))
    assert (str(restored), restored.uid, restored.revision, restored.redo) == (
        "demo.eprj2", "board", "revision", True)

def named_plane_rows():
    rows = native_rows()
    rows["POUR", "a"]["netName"] = "GND"
    for i, x in enumerate((36, 90)):
        rows["PAD", str(i)] = dict(layerId=2, netName="GND", num=str(i), centerX=x, centerY=50, padAngle=0,
                                   defaultPad={"padType": "ELLIPSE", "width": 8, "height": 8})
    return rows


def test_named_pour_uses_boundary_and_excludes_its_plane_net():
    rows = named_plane_rows()
    net = make_design("demo", rows, {}).board
    legacy = make_design("demo", rows, {}, easyeda_planos="obstaculos").board
    assert net.estimated_planes and net.plane_nets == {0} and not net.nets()
    assert len(net.obstacles) == 1 and len(net.pours) == 1
    assert net.pours[0][0:2] == (0, 0)
    assert net.pours[0][2].area == pytest.approx((100 * MIL)**2)
    assert not legacy.estimated_planes and not legacy.pours and len(legacy.obstacles) == 2


def test_unknown_pour_net_preserves_cached_obstacle():
    rows = named_plane_rows()
    rows["POUR", "a"]["netName"] = "INVALID"
    board = make_design("demo", rows, {}).board
    assert not board.pours and not board.plane_nets
    assert board.obstacles[0].net_id == -1 and board.obstacles[0].copper
