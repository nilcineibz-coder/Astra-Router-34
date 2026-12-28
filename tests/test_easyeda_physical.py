import pytest
from shapely.geometry import box

from tests.test_easyeda_routing import native_rows
from weaveengine.board import Board, Pad, Rules
from weaveengine.fabrication import assess_result, export_checked
from weaveengine.io.dsn import Design
from weaveengine.io.easyeda_routing import MIL, make_design
from weaveengine.physical import repair
from weaveengine.plan.context import Connection, Context, Layer, Options
from weaveengine.plan.path import Path
from weaveengine.realize.safe_teardrops import decorate
from weaveengine.router import Result
from weaveengine.settings import Settings
from weaveengine.topo import planar_map


def board_result(pads, lines, nets, *, vias=(), rules=None):
    board = Board(box(0, 0, 24, 20), rules or Rules(.2, .2), pads=list(pads),
                  net_names={0: "A", 1: "B"}, layers=["top", "bottom"], native_easyeda=True)
    design = Design("demo", board, "mm", 100000, net_ids={"A": 0, "B": 1})
    result = Result(board, [], {}, lines, nets, {w: 0 for w in lines}, [], [], list(vias))
    return design, result


def pad(i, x, y, radius, net, **kw):
    return Pad.circle(i, x, y, radius, net, layers=frozenset({0}), name=f"P{i}", **kw)


def test_drop_is_reduced_or_omitted_next_to_foreign_pad():
    pads = [pad(0, 4, 5, .8, 0), pad(1, 18, 5, .8, 0), pad(2, 4.8, 5.48, .13, 1)]
    # The existing track meets .2 mm, while a wider fan at the first pad
    # would come too close to the neighboring pad.
    design, result = board_result(pads, {10: [(4, 5), (18, 5)]}, {10: 0})
    result.wire_pads[10] = (0, 1)
    settings = Settings(fabrication_profile="original")
    assess = lambda item: assess_result(design, item, settings, (.2, .3))
    assert assess(result)[0].ok
    decorated = decorate(result, settings, (.2, .3), assess)
    report = decorated.stats["teardrop_report"]
    assert report["full"] == 1
    assert report["reduced"] + report["omitted"] == 1
    assert assess(decorated)[0].ok and decorated.polylines == result.polylines


def test_physical_repair_removes_only_the_trace_that_hits_a_foreign_pad():
    pads = [pad(0, 4, 4, .3, 0), pad(1, 20, 4, .3, 0),
            pad(2, 4, 12, .3, 0), pad(3, 20, 12, .3, 0), pad(4, 10, 4.35, .2, 1)]
    design, result = board_result(pads, {7: [(4, 4), (20, 4)], 8: [(4, 12), (20, 12)]}, {7: 0, 8: 0})
    assess = lambda item: assess_result(design, item, Settings(fabrication_profile="original"), (.2, .3))
    result.kept = {"lines": result.polylines}
    measured, _ = assess(result)
    assert not measured.ok
    assert any(issue["items"][0]["id"] == 7 and issue["rule"] == "track_to_pad" for issue in measured.issues)
    measured, _ = repair(result, assess, lambda: True)
    assert measured.ok and set(result.polylines) == {8}
    assert result.stats["physical_repairs"][0]["connections_lost"] == 1
    assert set(result.kept["lines"]) == {7, 8}


def test_hole_distance_in_import_router_and_ses():
    rows = native_rows()
    rows["RULE", '["RULE","OTHER","default"]'] = dict(ruleState="DEFAULT",
                                                     ruleContext={"holeClearance": 20})
    assert make_design("demo", rows, {}).board.rules.via_hole_spacing == pytest.approx(20 * MIL)
    rules = Rules(.2, .2, via_diameter=.25, via_drill=.15, via_hole_spacing=.2)
    vias = [Pad.circle(50 + i, x, 5, .125, 0, is_via=True) for i, x in enumerate((6, 6.32))]
    design, result = board_result([], {}, {}, vias=vias, rules=rules)
    opts = Options(portfolio=1)
    layers = [Layer(i, name, planar_map.build(design.board, i, core_backend=opts.core_backend))
              for i, name in enumerate(design.board.layers)]
    ctx = Context(design.board, layers, [], options=opts, workers=1)
    assert not ctx.commit(Connection(1, 0, 0, 1), Path([], [(6, 5), (6.32, 5)]))
    settings = Settings(fabrication_profile="original")
    assess = lambda item: assess_result(design, item, settings, (.2, .3))
    checked, _ = assess(result)
    assert checked.drill_to_drill == pytest.approx(.17)
    assert not checked.ok
    checked, _ = repair(result, assess, lambda: True)
    assert checked.ok and len(result.vias) == 1


def test_original_smd_defect_is_advisory_and_keeps_native_export(tmp_path):
    pads = [Pad.rect(i, x, 5, 1, 1, i, name=f"P{i}", layers=frozenset({0}))
            for i, x in enumerate((4, 5.004))]
    design, result = board_result(pads, {}, {})
    settings = Settings(fabrication_profile="jlcpcb")
    measured, dfm = export_checked(design, result, str(tmp_path / "clean.ses"), settings, (.2, .3))
    assert measured.ok and dfm["advisory"] and dfm["grade"] == "bad"
    assert dfm["label"] == "Abaixo de Razoável"
    item = next(item for item in dfm["items"] if item["origin"] == "original")
    assert item["locations"][0]["pads"] == ["P0", "P1"]
    assert item["measured_mm"] == pytest.approx(.004)


def test_fanout_checks_a_new_hole_against_an_existing_generated_site():
    import math
    from weaveengine.plan.fanout import fanout

    rules = Rules(.2, .2, via_diameter=.25, via_drill=.15, via_hole_spacing=.8)
    board = Board(box(0, 0, 18, 12), rules, layers=["top", "bottom"], estimated_planes=True)
    existing = Pad.circle(9, 4, 5, .125, 1, is_via=True)
    board.pads = [pad(0, 4.75, 5, .32, 0), existing,
                  Pad.circle(1, 11, 5, .3, 0, layers=frozenset({1}))]
    board.plane_nets = {0}
    board.pours = [(0, 1, box(2, 2, 17, 10))]
    vias, _, left = fanout(board, {}, {}, {})
    assert len(vias) == 1 and not left
    assert math.dist(vias[0].centre, existing.centre) >= rules.via_drill_pitch - 1e-9
