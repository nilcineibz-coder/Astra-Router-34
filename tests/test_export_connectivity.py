import copy

import pytest

from weaveengine.board import Board, Pad, Rules
from weaveengine.execution import copper_connectivity, connection_counts
from weaveengine.io.check import Measured, measure, session_connectivity
from weaveengine.io.dsn import Design
from weaveengine.io.ses import write_ses
from weaveengine.router import Result


def fixture():
    board = Board.rectangle(20, 20, Rules(edge_clearance=.3), layers=["F.Cu", "B.Cu"])
    board.pads = [Pad.circle(0, 3, 5, .5, 0, layers=frozenset({0})),
                  Pad.circle(1, 17, 5, .5, 0, layers=frozenset({1}))]
    design = Design("connectivity", board, unit="mm", resolution=10000, net_ids={"A": 0})
    result = Result(copy.deepcopy(board), [], {}, {0: [(3, 5), (10, 5)], 1: [(10, 5), (17, 5)]},
                    {0: 0, 1: 0}, {0: 0, 1: 1}, [], [],
                    vias=[Pad.circle(90, 10, 5, .3, 0, is_via=True)])
    return design, result


def test_exported_normal_via_preserves_terminal_partitions(tmp_path):
    design, result = fixture()
    path = tmp_path / "normal.ses"
    write_ses(design, result, str(path))
    assert session_connectivity(design, result, str(path)) == copper_connectivity(result)
    assert connection_counts(session_connectivity(design, result, str(path))) == (1, 1)


def test_quantization_cannot_hide_a_broken_pad_connection(tmp_path):
    design, result = fixture()
    design.board.pads = [Pad.rect(0, 3, 5, 1, 1, 0, layers=frozenset({0})),
                         Pad.rect(1, 17.00004, 5, 1, 1, 0, layers=frozenset({0}))]
    result.board = copy.deepcopy(design.board)
    result.vias = []
    result.polylines = {0: [(3, 5), (16.400045, 5)]}
    path = tmp_path / "rounded.ses"
    write_ses(design, result, str(path))
    assert connection_counts(copper_connectivity(result)) == (1, 1)
    assert connection_counts(session_connectivity(design, result, str(path))) == (0, 1)
    assert measure(design, str(path)).ok  # clearance-only DRC cannot detect opens


@pytest.mark.parametrize("shapes", [
    [["circle", "F.Cu", ".6"]],
    [["circle", "F.Cu", ".6"], ["circle", "B.Cu", ".2"]],
])
def test_via_uses_only_its_declared_layers_and_each_actual_diameter(tmp_path, shapes):
    design, result = fixture()
    design.via_shapes = shapes
    result.polylines[1][0] = (10.25, 5)
    path = tmp_path / "span.ses"
    write_ses(design, result, str(path))
    assert connection_counts(copper_connectivity(result)) == (1, 1)
    assert connection_counts(session_connectivity(design, result, str(path))) == (0, 1)


def test_distinct_vias_do_not_share_a_conductive_node(tmp_path):
    design, result = fixture()
    result.polylines[0][-1] = (7, 5)
    result.polylines[1][0] = (13, 5)
    result.vias = [Pad.circle(90, 7, 5, .3, 0, is_via=True), Pad.circle(91, 13, 5, .3, 0, is_via=True)]
    path = tmp_path / "separate.ses"
    write_ses(design, result, str(path))
    assert connection_counts(session_connectivity(design, result, str(path))) == (0, 1)


def test_connectivity_uses_original_terminals_and_actual_ses_not_mutated_result(tmp_path):
    design, result = fixture()
    path = tmp_path / "original.ses"
    write_ses(design, result, str(path))
    result.board.pads = []
    result.polylines = {}
    result.vias = []
    assert connection_counts(session_connectivity(design, result, str(path))) == (1, 1)


def test_actual_exported_width_is_used_instead_of_rule_width(tmp_path):
    design, result = fixture()
    design.board.pads[1].layers = frozenset({0})
    result.board = copy.deepcopy(design.board)
    result.vias = []
    result.polylines = {0: [(3, 5), (16.25, 5)]}
    path = tmp_path / "width.ses"
    write_ses(design, result, str(path))
    text = path.read_text().replace("(path F.Cu 2000 ", "(path F.Cu 6000 ")
    path.write_text(text)
    assert connection_counts(copper_connectivity(result)) == (0, 1)
    assert connection_counts(session_connectivity(design, result, str(path))) == (1, 1)


def test_teardrop_connectivity_follows_the_export_flag(tmp_path):
    from weaveengine.realize.teardrop import _round
    design, result = fixture()
    design.board.pads[1].layers = frozenset({0})
    result.board = copy.deepcopy(design.board)
    result.vias = []
    result.polylines = {0: [(3, 5), (16, 5)]}
    result.teardrops = {0: [_round((17, 5), .5, (16, 5), .1)]}
    path = tmp_path / "teardrops.ses"
    write_ses(design, result, str(path), teardrops=True)
    assert connection_counts(session_connectivity(design, result, str(path))) == (1, 1)
    write_ses(design, result, str(path), teardrops=False)
    assert connection_counts(session_connectivity(design, result, str(path))) == (0, 1)


def test_unknown_stack_is_rejected_without_assuming_through_via(tmp_path):
    design, result = fixture()
    path = tmp_path / "unknown.ses"
    write_ses(design, result, str(path))
    path.write_text(path.read_text().replace('(via "via" ', '(via "missing" '))
    with pytest.raises(ValueError, match="missing via padstack"):
        session_connectivity(design, result, str(path))


def test_connectivity_error_blocks_measured_acceptance_and_is_reported():
    measured = Measured(.2, .3)
    assert measured.ok
    measured.connectivity_errors.append("The SES file lost a connection after rounding.")
    assert not measured.ok
    assert "The SES file lost a connection after rounding." in measured.additional_problems


@pytest.mark.parametrize("profile", ["original", "jlcpcb"])
def test_export_rejects_quantized_open_and_preserves_existing_session(tmp_path, profile):
    import json
    from weaveengine.fabrication import assess_result, export_checked
    from weaveengine.settings import Settings
    design, result = fixture()
    design.board.pads = [Pad.rect(0, 3, 5, 1, 1, 0, layers=frozenset({0})),
                         Pad.rect(1, 17.00004, 5, 1, 1, 0, layers=frozenset({0}))]
    result.board = copy.deepcopy(design.board)
    result.vias = []
    result.polylines = {0: [(3, 5), (16.400045, 5)]}
    result.stats.update(routed=1, connections=1)
    settings = Settings(fabrication_profile=profile, require_good_dfm=False)
    measured, dfm = assess_result(design, result, settings, (.2, .3))
    assert not measured.ok and measured.connectivity_errors
    if profile == "jlcpcb":
        assert dfm["grade"] == "bad" and not dfm["accepted_checked_items"]
        assert any("connectivity" in p for p in dfm["problems"])
    else:
        assert dfm is None
    destination = tmp_path / "existing.ses"
    destination.write_bytes(b"previous validated session")
    with pytest.raises(ValueError, match="preserved"):
        export_checked(design, result, str(destination), settings, (.2, .3))
    assert destination.read_bytes() == b"previous validated session"
    assert not list(tmp_path.glob(".weaveengine-dfm-*"))
    if profile == "jlcpcb":
        rejection = json.loads((tmp_path / "existing.ses.rejected.dfm.json").read_text(encoding="utf-8"))
        assert rejection["grade"] == "bad" and not rejection["accepted_checked_items"]
