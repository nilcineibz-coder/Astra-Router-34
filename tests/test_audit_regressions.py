"""Reproductions of defects confirmed in the Windows 1.0.2 audit."""
import json
import math
import xml.etree.ElementTree as ET
from dataclasses import replace

import pytest

from weaveengine.board import Board, Pad, Rules
from weaveengine.io.check import measure, read_session
from weaveengine.io.dsn import Design, parse_sexpr
from weaveengine.io.ses import write_ses
from weaveengine.router import Result
from weaveengine.settings import Settings


@pytest.mark.parametrize("data", [None, 123, [], "text"])
def test_settings_non_object_is_safe(tmp_path, data):
    path = tmp_path / "settings.json"
    path.write_text(json.dumps(data))
    assert Settings.load(str(path)) == Settings()


def test_settings_invalid_values_cannot_disable_keepouts(tmp_path):
    path = tmp_path / "settings.json"
    path.write_text(json.dumps(dict(ignore_keepouts="false", margin=-1, clearance=float("nan"),
                                   heuristic_weight=float("inf"), workers=True, seed=7)))
    settings = Settings.load(str(path))
    assert not settings.ignore_keepouts
    assert settings.margin == Settings().margin
    assert settings.clearance == 0 and math.isfinite(settings.heuristic_weight)
    assert settings.workers == Settings().workers and settings.seed == 7
    with pytest.raises(ValueError):
        Settings(margin=-1).save(str(path))


def test_settings_save_failure_preserves_old_file(tmp_path, monkeypatch):
    from weaveengine.io import atomic
    path = tmp_path / "settings.json"
    Settings(seed=1).save(str(path))
    def fail(*args):
        raise OSError("simulated failure before replace")
    monkeypatch.setattr(atomic.os, "replace", fail)
    with pytest.raises(OSError):
        Settings(seed=2).save(str(path))
    assert Settings.load(str(path)).seed == 1
    assert list(tmp_path.iterdir()) == [path]


def test_invalid_combined_via_size_does_not_mutate_board():
    board = Board.rectangle(10, 10, Rules(via_diameter=0.6, via_drill=0.3))
    design = Design("test", board)
    with pytest.raises(ValueError):
        Settings(via_diameter=0.2).apply_rules(design)
    assert board.rules.via_diameter == 0.6


def test_modes_never_change_electrical_rules(monkeypatch):
    monkeypatch.setattr("os.cpu_count", lambda: 4)
    settings = Settings(workers=6, trace_width=1.2, clearance=0.5, margin=0.02)
    settings.select_mode("speed")
    assert (settings.candidates, settings.workers) == (3, 6)
    settings.select_mode("quality")
    assert (settings.candidates, settings.workers) == (10, 6)
    assert (settings.trace_width, settings.clearance, settings.margin) == (1.2, 0.5, 0.02)
    assert settings.effective_workers() == 6
    assert Settings(workers=99).validation_errors()
    monkeypatch.setattr("os.cpu_count", lambda: 1)
    assert Settings().effective_workers() == 1


def result(board, **kwargs):
    return Result(board, [], {}, {}, {}, {}, [], [], **kwargs)


@pytest.mark.parametrize("stats", [dict(unreachable=1), dict(buried_pads=[0]), dict(plane_left=[1]),
                                   dict(connections=2, routed=1)])
def test_pending_connections_prevent_complete(stats):
    assert not result(Board.rectangle(10, 10), stats=stats).complete


@pytest.mark.parametrize("text", ['(pcb "unfinished)', '(pcb first) (pcb second)', 'extra (pcb x)', '(pcb x))'])
def test_parser_rejects_partial_or_extra_input(text):
    with pytest.raises(ValueError):
        parse_sexpr(text)


def test_quoted_name_survives_ses_roundtrip(tmp_path):
    board = Board.rectangle(10, 10)
    name = 'N"Q\\path & data'
    design = Design('board"name', board, net_ids={name: 1})
    routed = result(board)
    routed.polylines = {1: [(2, 2), (8, 2)]}
    routed.wire_net = {1: 1}
    routed.wire_layer = {1: 0}
    path = str(tmp_path / "out.ses")
    write_ses(design, routed, path)
    assert read_session(path)[0][0][0] == name


def test_xml_escapes_project_names(tmp_path):
    from weaveengine.viz.svg import export_svg
    board = Board.rectangle(10, 10)
    board.net_names = {1: "R&D <test>"}
    board.pads = [Pad.circle(0, 2, 2, .5, 1, name='U<1>&2')]
    path = tmp_path / "out.svg"
    export_svg(board, str(path), {1: [(2, 2), (8, 2)]}, {1: 1})
    root = ET.parse(path).getroot()
    assert any("R&D <test>" in (e.text or "") for e in root.iter())


def test_measure_rejects_trace_outside_board(tmp_path):
    board = Board.rectangle(10, 10)
    design = Design("test", board, net_ids={"a": 1})
    routed = result(board)
    routed.polylines = {1: [(20, 20), (30, 20)]}
    routed.wire_net, routed.wire_layer = {1: 1}, {1: 0}
    path = str(tmp_path / "outside.ses")
    write_ses(design, routed, path)
    measured = measure(design, path)
    assert measured.outside_copper == 1 and not measured.ok


@pytest.mark.parametrize("position", [(5, 5), (20, 20)])
def test_measure_rejects_overlapping_or_outside_vias(tmp_path, position):
    board = Board.rectangle(10, 10)
    design = Design("test", board, net_ids={"a": 1, "b": 2})
    routed = result(board, vias=[Pad.circle(10, 5, 5, .3, 1, is_via=True),
                                Pad.circle(11, *position, .3, 2, is_via=True)])
    path = str(tmp_path / "vias.ses")
    write_ses(design, routed, path)
    assert not measure(design, path).ok


def test_measure_uses_exported_via_diameter(tmp_path):
    board = Board.rectangle(10, 10)
    design = Design("test", board, net_ids={"a": 1, "b": 2})
    # Actual exported copper diameter 2 mm, rather than the board's 0.6 mm.
    design.via_shapes = [["circle", board.layers[0], "2000"]]
    routed = result(board, vias=[Pad.circle(10, 5, 5, .3, 1, is_via=True),
                                Pad.circle(11, 6.5, 5, .3, 2, is_via=True)])
    path = str(tmp_path / "sizes.ses")
    write_ses(design, routed, path)
    assert not measure(design, path).ok


def test_rejected_insert_leaves_state_intact(grid):
    from weaveengine.topo.state import TopoState
    _, pmap = grid
    state = TopoState(pmap)
    with pytest.raises(ValueError):
        state.insert(100, [(0, -1, -1, 0), (0, -1, -1, 0)], net=9)
    assert state.epoch == 0
    assert not state.net and not state.weight and not state.by_net and not state.wire_path
    assert not state.count.any() and not state.load.any()


def test_orphan_is_detected(grid):
    from weaveengine.topo.state import TopoState
    state = TopoState(grid[1])
    state.by_net[9] = {100}
    assert not state.check_invariants()
