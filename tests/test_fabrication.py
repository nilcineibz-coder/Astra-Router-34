import copy
import hashlib
import json
import time
from dataclasses import replace

import pytest

from weaveengine.board import Board, Pad, Rules
from weaveengine.fabrication import (COLORS, assess_result, classify, export_checked, limits, report)
from weaveengine.io.dsn import Design, read_dsn, write_dsn
from weaveengine.io.ses import write_ses
from weaveengine.router import Result, reach
from weaveengine.settings import Settings


def design_with_lines():
    board = Board.rectangle(20, 20, Rules(edge_clearance=.3), layers=["F.Cu", "B.Cu"])
    board.net_names = {0: "A", 1: "B"}
    design = Design("fixture", board, net_ids={"A": 0, "B": 1})
    result = Result(board, [], {}, {0: [(3, 5), (15, 5)], 1: [(3, 8), (15, 8)]},
                    {0: 0, 1: 1}, {0: 0, 1: 0}, [], [], stats={"routed": 2, "connections": 2})
    return design, result


@pytest.mark.parametrize("color", COLORS)
def test_colour_affects_mask_limits_only(color):
    green = limits(Settings(), 2)
    chosen = limits(Settings(solder_mask_color=color), 2)
    assert replace(chosen, mask_pad_gap=green.mask_pad_gap) == green
    assert chosen.mask_pad_gap == (.13 if color in ("black", "white") else .10)
    assert limits(Settings(solder_mask_color=color, copper_weight="2oz"), 2).mask_pad_gap == .20


@pytest.mark.parametrize("layers,copper,width", [(2, "1oz", .10), (4, "1oz", .09), (2, "2oz", .16), (6, "2oz", .15)])
def test_copper_and_layer_limits(layers, copper, width):
    settings = Settings(copper_weight=copper)
    value = limits(settings, layers)
    assert value.trace_width == width
    assert value.clearance >= .10
    assert value.via_diameter == pytest.approx(.25)
    assert limits(replace(settings, edge_process="vcut"), layers).edge_clearance == .4


def test_single_copper_layer_has_its_own_drilling_limit():
    low = limits(Settings(), 1)
    assert low.via_drill == .3 and low.via_diameter == .5


@pytest.mark.parametrize("value,grade", [(.0999, "bad"), (.10, "reasonable"), (.1999, "reasonable"), (.20, "good"), (float("nan"), "bad")])
def test_grade_boundaries(value, grade):
    assert classify(value, .10, .20) == grade


def test_old_configuration_keeps_original_rules_and_new_ones_default_to_jlc(tmp_path):
    path = tmp_path / "settings.json"
    assert Settings.load(str(path)).fabrication_profile == "jlcpcb"
    path.write_text('{"workers": 2}', encoding="utf-8")
    assert Settings.load(str(path)).fabrication_profile == "original"
    settings = Settings(solder_mask_color="white", require_good_dfm=False, copper_weight="2oz")
    settings.save(str(path))
    assert Settings.load(str(path)) == settings
    for field in ("fabrication_profile", "solder_mask_color", "copper_weight", "edge_process"):
        with pytest.raises(ValueError):
            replace(settings, **{field: "invalid"}).validate()


def test_default_cannot_relax_and_explicit_classes_are_not_rewritten(tmp_path):
    from tests.test_io import KICAD_STYLE
    path = tmp_path / "classes.dsn"
    path.write_text(KICAD_STYLE.replace("(wiring)", "(wiring)").replace(
        '(class kicad_default', '(class power GND (rule (width 1000) (clearance 600))) (class sensitive "Net-(R1-Pad2)" (rule (width 250))) (class kicad_default'), encoding="utf-8")
    original = read_dsn(str(path))
    with pytest.raises(ValueError, match="Bom"):
        Settings().apply_rules(copy.deepcopy(original), relaxed=True)
    for relaxed in (False, True):
        design = copy.deepcopy(original)
        Settings(require_good_dfm=False).apply_rules(design, relaxed=relaxed)
        assert design.board.rules.width(design.net_ids["GND"]) == 1
        assert design.board.rules.width(design.net_ids["Net-(R1-Pad2)"]) == .25  # class equals original default
        assert design.board.rules.clearance >= .6
        # Whole-net narrowing cannot erase an explicit electrical class.
        pad = next(p for p in design.board.pads if p.net_id == design.net_ids["GND"])
        assert reach(design.board, [], [pad.pad_id], 1)[2] == {}


def test_minimums_and_manual_choices_are_preserved_during_relaxation():
    board = Board.rectangle(20, 20, Rules(electrical_min_width=.18, electrical_clearance=.3,
        electrical_via_drill=.25, electrical_via_annulus=.12, electrical_via_diameter=.55, electrical_edge=.6),
        layers=["F.Cu", "B.Cu"])
    design = Design("minimums", board)
    settings = Settings(require_good_dfm=False, trace_width=.22, margin=.02)
    want = settings.apply_rules(design, relaxed=True)
    assert board.rules.trace_width == .22
    assert want[:2] == (.3, .6)
    assert board.rules.clearance == pytest.approx(.32)
    assert board.rules.via_drill == .25 and board.rules.via_diameter == .55


def test_project_minimums_apply_without_native_board_file(tmp_path):
    path = tmp_path / "minimums.dsn"
    write_dsn(Board.rectangle(20, 20), str(path))
    project = {"board": {"design_settings": {"rules": {
        "min_clearance": .35, "min_track_width": .25, "min_copper_edge_clearance": .6,
        "min_via_annular_width": .15, "min_via_diameter": .7, "min_through_hole_diameter": .35}}}}
    (tmp_path / "minimums.kicad_pro").write_text(json.dumps(project), encoding="utf-8")
    design = read_dsn(str(path))
    want = Settings(require_good_dfm=False).apply_rules(design, str(path), relaxed=True)
    assert want[:2] == (.35, .6)
    assert design.board.rules.trace_width == .25
    assert design.board.rules.via_diameter == .7 and design.board.rules.via_drill == .35


def test_typed_dsn_clearance_is_conservatively_preserved(tmp_path):
    from tests.test_io import KICAD_STYLE
    path = tmp_path / "typed.dsn"
    path.write_text(KICAD_STYLE.replace("clearance 50 (type smd_smd)", "clearance 450 (type smd_smd)"), encoding="utf-8")
    design = read_dsn(str(path))
    assert design.board.rules.clearance == .45
    want = Settings(require_good_dfm=False).apply_rules(design, str(path), relaxed=True)
    assert want[0] == .45


def test_mask_gap_uses_colour_and_does_not_certify_missing_data():
    design, _ = design_with_lines()
    pads = [Pad.rect(0, 2, 2, 1, 1, 0, name="U1-1"), Pad.rect(1, 3.12, 2, 1, 1, 1, name="U1-2")]
    for pad in pads:
        pad.mask_layers = frozenset({0})
    design.board.pads = pads
    design.board.mask_openings = [(p.shape, 0, p.name) for p in pads]
    settings = Settings(require_good_dfm=False)
    green = report(design, settings)
    black = report(design, replace(settings, solder_mask_color="black"))
    assert green["grade"] == "reasonable" and green["accepted_checked_items"]
    assert black["grade"] == "bad" and not black["accepted_checked_items"]
    assert not green["certified_for_manufacturing"] and green["pending"]
    assert not report(design, replace(settings, require_good_dfm=True))["accepted_checked_items"]


def test_export_validates_before_replacing_existing_file(tmp_path):
    design, result = design_with_lines()
    settings = Settings()
    path = tmp_path / "board.ses"
    measured, dfm = export_checked(design, result, str(path), settings, (.2, .3))
    assert measured.ok and dfm["grade"] == "good"
    saved = path.read_bytes()
    sidecar = json.loads((tmp_path / "board.ses.dfm.json").read_text(encoding="utf-8"))
    assert sidecar["ses_sha256"] == hashlib.sha256(saved).hexdigest()
    result.polylines[1] = [(3, 5.25), (15, 5.25)]  # actual copper gap .05, below the fabrication floor
    with pytest.raises(ValueError, match="Ruim"):
        export_checked(design, result, str(path), replace(settings, require_good_dfm=False), (.2, .3))
    assert path.read_bytes() == saved
    assert json.loads((tmp_path / "board.ses.rejected.dfm.json").read_text(encoding="utf-8"))["grade"] == "bad"
    assert not list(tmp_path.glob(".weaveengine-*"))


def test_reasonable_export_requires_unlocked_good_floor(tmp_path):
    design, result = design_with_lines()
    design.board.rules.trace_width = .15
    path = str(tmp_path / "reasonable.ses")
    with pytest.raises(ValueError, match="Razoável"):
        export_checked(design, result, path, Settings(), (.2, .3))
    assert export_checked(design, result, path, Settings(require_good_dfm=False), (.2, .3))[1]["grade"] == "reasonable"


@pytest.mark.parametrize("stale", [False, True])
def test_native_completion_does_not_claim_ses_contains_planes(stale):
    from weaveengine.native_proof import NativeProof, result_signature
    design, result = design_with_lines()
    design.board.pads = [Pad.circle(0, 3, 5, .5, 0, layers=frozenset({0})),
                         Pad.circle(1, 15, 5, .5, 0, layers=frozenset({0}))]
    result.polylines.clear()
    result.wire_net.clear()
    result.wire_layer.clear()
    result.stats.update(routed=1, connections=1)
    result.native_proof = NativeProof("identity", "input", "context", result_signature(result),
                                      ((0, ((0, 1),)),), (), True, True, "unused", (), "{}", (), "10.0")
    if stale:
        result.board.rules.clearance += .01
    measured, dfm = assess_result(design, result, Settings(), (.2, .3))
    assert measured.ok and dfm["connectivity_verified"]
    assert dfm["routing_complete"] is not stale
    assert dfm["routing_complete_scope"] == "native_checkpoint"
    assert dfm["native_checkpoint"]["matches_result"] is not stale
    assert dfm["ses_connectivity"] == dict(valid=0, total=1, complete=False, verified=True,
                                            scope="ses_and_imported_fixed_copper", contains_planes=False)
    assert "SES não contém" in dfm["routing_complete_note"]


def test_same_net_vias_still_need_manufacturable_hole_spacing(tmp_path):
    design, result = design_with_lines()
    result.vias = [Pad.circle(90, 10, 12, .3, 0, is_via=True), Pad.circle(91, 10.45, 12, .3, 0, is_via=True)]
    measured, dfm = assess_result(design, result, Settings(require_good_dfm=False), (.2, .3))
    assert measured.ok  # same-net copper is allowed by electrical DRC
    assert dfm["grade"] == "bad"  # but drill spacing is .15, below .20


def test_known_router_violations_cannot_be_overruled_by_partial_measurement():
    design, result = design_with_lines()
    result.violations = ["known violation"]
    measured, dfm = assess_result(design, result, Settings(require_good_dfm=False), (.2, .3))
    assert measured.ok and dfm["grade"] == "bad"
    assert dfm["problems"] and not dfm["accepted_checked_items"]


def test_mask_opening_to_foreign_trace_is_checked():
    design, result = design_with_lines()
    pad = Pad.rect(11, 8, 5.7, .4, .4, 1, name="U1-1", layers=frozenset({0}))
    design.board.pads.append(pad)
    design.board.mask_openings = [(pad.shape.buffer(.35), 0, pad.name)]
    measured, dfm = assess_result(design, result, Settings(require_good_dfm=False), (.2, .3))
    assert measured.ok  # copper gap .4; aperture to track gap .05
    assert dfm["grade"] == "bad"


def test_smd_copper_limit_is_separate_from_mask_colour():
    design, _ = design_with_lines()
    design.board.pads = [Pad.rect(10, 4, 4, 1, 1, 0, layers=frozenset({0})),
                         Pad.rect(11, 5.12, 4, 1, 1, 1, layers=frozenset({0}))]
    dfm = report(design, Settings(require_good_dfm=False))
    assert dfm["grade"] == "bad"
    assert any(x["item"].startswith("Cobre entre pads") and x["grade"] == "bad" for x in dfm["items"])


def test_mask_and_hole_clearances_reach_the_search_rules():
    design, _ = design_with_lines()
    pad = Pad.rect(11, 8, 5.7, .4, .4, 1, name="U1-1", layers=frozenset({0}))
    pad.mask_layers, pad.mask_expansion = frozenset({0}), .15
    design.board.pads.append(pad)
    design.board.rules.electrical_hole_clearance = .35
    Settings(require_good_dfm=False).apply_rules(design, relaxed=True)
    assert pad.clearance == pytest.approx(.24)
    assert design.board.rules.via_clearance == pytest.approx(.30)  # .35 minus .05 via annulus


def test_independent_measurement_cannot_waive_an_electrical_class(tmp_path):
    from weaveengine.io.check import measure
    design, result = design_with_lines()
    design.board.rules.net_width = {0: .8}
    Settings().apply_rules(design)
    path = tmp_path / "tampered.ses"
    write_ses(design, result, str(path))
    content = path.read_text().replace("(path F.Cu 8000 ", "(path F.Cu 2000 ")
    path.write_text(content)
    measured = measure(design, str(path), .2, .3)
    assert not measured.ok and measured.wrong_width == ["A"]


def test_changed_via_is_the_one_written_in_ses(tmp_path):
    design, result = design_with_lines()
    design.via_padstack = "Via[0-1]_600:300_um"
    design.via_shapes = [["circle", "F.Cu", "600"], ["circle", "B.Cu", "600"]]
    settings = Settings(fabrication_profile="original", via_diameter=.4, via_drill=.2)
    want = settings.apply_rules(design)[:2]
    result.vias = [Pad.circle(99, 10, 10, .2, 0, is_via=True)]
    path = tmp_path / "via.ses"
    write_ses(design, result, str(path))
    text = path.read_text()
    assert "400:200_um" in text and "circle F.Cu 4000" in text
    assert "circle F.Cu 6000" not in text
    assert assess_result(design, result, settings, want)[0].ok


@pytest.mark.parametrize("allow,first,second,expired,expected", [
    (False, 1, 2, False, [False]),
    (True, 2, 2, False, [False]),
    (True, 1, 2, True, [False]),
    (True, 1, 1, False, [False, True]),
    (True, 1, 2, False, [False, True]),
])
def test_retry_control_uses_fresh_rules_and_keeps_good_without_gain(monkeypatch, tmp_path, allow, first, second, expired, expected):
    from weaveengine.session import route_design
    calls = []
    board = Board.rectangle(20, 20, layers=["F.Cu", "B.Cu"])
    path = str(tmp_path / "retry.dsn")
    write_dsn(board, path)
    def fake_route(board, *args, **kwargs):
        relaxed = board.rules.trace_width < .2
        calls.append(relaxed)
        assert board.rules.clearance == pytest.approx((.10 if relaxed else .20) + .01)
        assert kwargs["resume"] is None
        count = second if relaxed else first
        return Result(board, [], {}, {}, {}, {}, [], [], stats={"connections": 2, "routed": count}, kept={"fake": True})
    monkeypatch.setattr("weaveengine.router.route_board", fake_route)
    result, design, want = route_design(path, Settings(require_good_dfm=not allow, workers=1, execution_mode="legacy"),
                                       deadline=time.time() - 1 if expired else None)
    assert calls == expected
    assert bool(design.fabrication["relaxed"]) == (len(calls) == 2 and second > first)
    if design.fabrication["relaxed"]:
        assert result.kept is None


def test_real_routing_and_export_follow_selected_profile(tmp_path, monkeypatch):
    from weaveengine.session import route_design
    from weaveengine.topo import planar_map
    original_build = planar_map.build
    built = []
    def count_build(*args, **kwargs):
        built.append(True)
        return original_build(*args, **kwargs)
    monkeypatch.setattr(planar_map, "build", count_build)
    board = Board.rectangle(20, 10)
    board.pads = [Pad.circle(0, 3, 5, .5, 0), Pad.circle(1, 17, 5, .5, 0)]
    path = str(tmp_path / "real.dsn")
    write_dsn(board, path)
    settings = Settings(workers=1, max_ripup_rounds=1, untangle=False, teardrops=False, execution_mode="legacy")
    result, design, want = route_design(path, settings)
    assert result.complete
    assert len(result.stats["dfm_attempts"]) == 1
    measured, dfm = export_checked(design, result, str(tmp_path / "real.ses"), settings, want)
    assert measured.ok and measured.traces > 0
    assert dfm["label"] == "Bom"
    assert len(built) == 1  # derive cost parameters from the actual map, without building a throwaway map
