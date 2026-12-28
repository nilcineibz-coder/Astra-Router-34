"""SES layer identifiers remain intact in both tracks and via padstacks."""
import copy

import pytest

from weaveengine.board import Board, Pad, Rules
from weaveengine.execution import connection_counts
from weaveengine.io.check import measure, read_session, session_connectivity
from weaveengine.io.dsn import Design, _child, _children, parse_sexpr
from weaveengine.io.ses import write_ses
from weaveengine.router import Result


@pytest.mark.parametrize("name", ["Top Layer", 'Layer "signal"', r"Inner\power/return", "F.Cu"])
@pytest.mark.parametrize("declared_shapes", [False, True])
def test_layer_names_roundtrip_tracks_and_via_shapes(tmp_path, name, declared_shapes):
    names = [name, name + " bottom"]
    board = Board.rectangle(20, 20, Rules(edge_clearance=.3), layers=names)
    board.pads = [Pad.circle(0, 3, 5, .5, 0, layers=frozenset({0})),
                  Pad.circle(1, 17, 5, .5, 0, layers=frozenset({1}))]
    design = Design("layer identifiers", board, unit="mm", resolution=10000, net_ids={"GND": 0})
    if declared_shapes:
        design.via_padstack = "Via [0-1]"
        design.via_shapes = [["circle", layer, str(board.rules.via_diameter)] for layer in names]
    result = Result(copy.deepcopy(board), [], {}, {0: [(3, 5), (10, 5)], 1: [(10, 5), (17, 5)]},
                    {0: 0, 1: 0}, {0: 0, 1: 1}, [], [],
                    vias=[Pad.circle(90, 10, 5, board.rules.via_diameter / 2, 0, is_via=True)])
    path = str(tmp_path / "layer-names.ses")
    write_ses(design, result, path)
    wires, vias = read_session(path)
    assert [wire[1] for wire in wires] == names
    assert len(vias) == 1
    with open(path, encoding="utf-8") as stream:
        root = parse_sexpr(stream.read())
    library = _child(_child(root, "routes"), "library_out")
    stack = _children(library, "padstack")[0]
    assert [shape[1][1] for shape in _children(stack, "shape")] == names
    assert not _children(_child(root, "placement"), "component")
    assert connection_counts(session_connectivity(design, result, path)) == (1, 1)
    assert measure(design, path).ok
