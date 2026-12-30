import hashlib

import pytest
from shapely.geometry import Point, box

from weaveengine.board import Board, Pad
from weaveengine.execution import connection_counts, copper_connectivity
from weaveengine.io.dsn import Design
from weaveengine.io.kicad import apply, read_kicad
from weaveengine.router import Result


SQUARE = "(pts (xy 1 1) (xy 5 1) (xy 5 5) (xy 1 5))"


def native(tmp_path, zones, *, version=20260206, nets=""):
    path = tmp_path / "fill.kicad_pcb"
    path.write_text(f'''(kicad_pcb (version {version})
      (layers (0 "F.Cu" signal "Top") (2 "In1.Cu" power "GND plane") (31 "B.Cu" signal))
      {nets} {zones})''', encoding="utf-8")
    return path, read_kicad(str(path))


def zone(contents, *, net='(net "GND")', layers='(layer "F.Cu")', extra=""):
    return f'''(zone {net} {layers} (uuid "test-zone") (min_thickness .2)
      (fill yes) {extra} (polygon (pts (xy 0 0) (xy 20 0) (xy 20 20) (xy 0 20))) {contents})'''


def test_native_fill_islands_and_cutout_are_preserved_without_outline_fallback(tmp_path):
    # Outer contour linked to a hole by an exact out-and-back bridge.
    hole = "(pts (xy 0 0) (xy 10 0) (xy 10 10) (xy 0 10) (xy 0 3) (xy 3 3) (xy 3 7) (xy 7 7) (xy 7 3) (xy 3 3) (xy 0 3))"
    _, board = native(tmp_path, zone(f'(filled_polygon (layer "F.Cu") {hole}) '
                                   '(filled_polygon (layer "F.Cu") (island) (pts (xy 12 1) (xy 14 1) (xy 14 3) (xy 12 3)))'))
    assert len(board.fills) == 2
    first, second = (record[2] for record in board.fills)
    assert first.area == pytest.approx(84) and len(first.interiors) == 1
    assert not first.covers(Point(5, -5))
    assert first.distance(second) > 0
    assert board.fill_status["skipped_polygons"] == 0


def test_imported_fill_is_always_cached_and_bound_to_exact_source_hash(tmp_path):
    path, board = native(tmp_path, zone(f'(filled_polygon (layer "F.Cu") {SQUARE})'))
    assert board.fill_status["status"] == "requires_refill"
    assert board.fill_status["verified"] is False
    assert board.fill_status["source_sha256"] == hashlib.sha256(path.read_bytes()).hexdigest()
    assert board.fill_status["source_path"] == str(path.resolve())
    path.write_text(path.read_text().replace("(xy 5 1)", "(xy 6 1)"))
    changed = read_kicad(str(path))
    assert changed.fill_status["source_sha256"] != board.fill_status["source_sha256"]
    assert changed.fill_status["verified"] is False


def test_outline_and_fill_flag_alone_do_not_prove_copper(tmp_path):
    _, board = native(tmp_path, zone(""))
    assert board.fills == []
    assert board.fill_status["unfilled_zones"] == 1
    assert board.fill_status["status"] == "requires_refill"


def test_legacy_net_codes_and_explicit_layer_names_are_resolved(tmp_path):
    _, board = native(tmp_path, zone(f'(filled_polygon (layer "In1.Cu") {SQUARE})',
                                   net="(net 7)", layers='(layers "F.Cu" "In1.Cu")',
                                   extra="(filled_areas_thickness no)"),
                      version=20240108, nets='(net 7 "GND")')
    assert [(net, layer) for net, layer, _ in board.fills] == [("GND", "In1.Cu")]
    assert not board.fill_status["issues"]


@pytest.mark.parametrize("contents,extra,version,expected", [
    (f"(filled_polygon {SQUARE})", "", 20260206, "missing or unknown layer"),
    (f'(filled_polygon (layer "B.Cu") {SQUARE})', "", 20260206, "outside the allowed zone layers"),
    (f'(filled_polygon (layer "F.Cu") {SQUARE})', "", 20240108, "outline thickness"),
    ('(filled_polygon (layer "F.Cu") (pts (xy 0 0) (xy 4 4) (xy 0 4) (xy 4 0)))', "", 20260206, "self-intersects"),
    ('(filled_polygon (layer "F.Cu") (pts (xy 0 0) (xy nan 4) (xy 0 4)))', "", 20260206, "finite points"),
    ('(filled_polygon (layer "F.Cu") (pts (xy 0 0) (arc (start 0 0) (mid 1 1) (end 2 0))))', "", 20260206, "arcs"),
])
def test_unverified_geometry_is_reported_instead_of_guessed(tmp_path, contents, extra, version, expected):
    _, board = native(tmp_path, zone(contents, extra=extra), version=version)
    assert not board.fills and board.fill_status["skipped_polygons"] == 1
    assert any(expected in problem for problem in board.fill_status["issues"])


def test_legacy_segments_keepouts_and_placement_areas_do_not_become_filled_copper(tmp_path):
    fill = f'(filled_polygon (layer "F.Cu") {SQUARE})'
    _, board = native(tmp_path, zone(fill, extra="(keepout (tracks not_allowed))") +
                      zone(fill, extra='(placement (enabled yes) (sheetname "x"))') +
                      zone("(fill_segments (pts (xy 1 1) (xy 2 2)))"))
    assert not board.fills
    assert board.fill_status["zones"] == 1 and board.fill_status["unfilled_zones"] == 1
    assert any("segment fill" in issue for issue in board.fill_status["issues"])


def test_applying_cached_fills_preserves_dsn_outlines_and_does_not_join_terminals(tmp_path):
    _, imported = native(tmp_path, zone(f'(filled_polygon (layer "In1.Cu") {SQUARE})', layers='(layer "In1.Cu")'))
    board = Board(box(0, -20, 20, 0), layers=["Top", "B.Cu"], unrouted=["GND plane"])
    board.pads = [Pad.circle(0, 2, -2, .3, 4, layers=frozenset({2})),
                  Pad.circle(1, 4, -4, .3, 4, layers=frozenset({2}))]
    board.pours = [(4, 2, box(0, -20, 20, 0))]
    design = Design("fill", board, net_ids={"GND": 4})
    old_outlines = list(board.pours)
    note = apply(design, imported)
    assert [(net, layer) for net, layer, _ in board.native_fills] == [(4, 2)]
    assert board.pours == old_outlines and not board.obstacles
    assert board.native_fill_status["verified"] is False
    assert "Refill" in note
    result = Result(board, [], {}, {}, {}, {}, [], [])
    assert connection_counts(copper_connectivity(result)) == (0, 1)


def test_unknown_dsn_net_is_reported_without_assigning_fill_to_another_net(tmp_path):
    _, imported = native(tmp_path, zone(f'(filled_polygon (layer "F.Cu") {SQUARE})'))
    board = Board.rectangle(20, 20, layers=["Top", "B.Cu"])
    design = Design("fill", board, net_ids={"VCC": 0})
    apply(design, imported)
    assert not board.native_fills
    assert any("not associated" in issue for issue in board.native_fill_status["issues"])
