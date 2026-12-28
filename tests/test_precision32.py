"""Full, unmodified copper checks for the native precision corrections."""
from copy import deepcopy

import pytest

from weaveengine.board import Board, Pad, Rules
from weaveengine.realize import drc
from weaveengine.realize.relax import repair32


def sample(*, margin=.01, gap=.2096):
    board = Board.rectangle(10, 10, Rules(.2, .2 + margin, margin=margin, electrical_clearance=.2))
    board.native_easyeda = True
    lines = {1: [(1., 3.), (9., 3.)], 2: [(2., 3.5), (5., 3.2 + gap), (8., 3.5)]}
    return board, lines, {1: 1, 2: 2}


@pytest.mark.parametrize("margin", [.01, 0.])
def test_projection_changes_geometry_and_preserves_rules_and_anchors(margin):
    board, lines, nets = sample(margin=margin, gap=.2 + margin - .0004)
    original = deepcopy(lines)
    errors = drc.check(board, lines, nets)
    assert len(errors) == 1 and errors[0].kind == "spacing"
    corrected, remaining = repair32(board, lines, errors, nets, 0)
    assert not remaining and not drc.check(board, corrected, nets)
    assert lines == original and corrected[1] == lines[1]
    assert corrected[2][::2] == lines[2][::2]
    assert corrected[2][1][1] > 3.4 + margin
    assert board.rules.clearance == .2 + margin and board.rules.margin == margin
    assert drc.check(board, lines, nets) == errors


def test_opposing_trace_blocks_projection():
    board, lines, nets = sample()
    lines[3] = [(4.999, 3.8199), (5.001, 3.8199)]
    nets[3] = 3
    errors = drc.check(board, lines, nets)
    assert len(errors) == 1
    corrected, remaining = repair32(board, lines, errors, nets, 0)
    assert corrected == lines and remaining == errors


def test_rounding_near_foreign_pad():
    board, lines, nets = sample()
    del lines[1]
    board.pads.append(Pad.rect(1, 5., 2.9996002, .2, .2, 3))
    errors = drc.check(board, lines, nets)
    assert len(errors) == 1 and errors[0].kind == "clearance"
    corrected, remaining = repair32(board, lines, errors, nets, 0)
    assert not remaining and not drc.check(board, corrected, nets)


def test_large_deficit_survives_and_legacy_board_is_untouched():
    board, lines, nets = sample(gap=.199)
    errors = drc.check(board, lines, nets)
    assert errors and repair32(board, lines, errors, nets, 0) == (lines, errors)
    board.native_easyeda = False
    assert repair32(board, lines, errors, nets, 0) == (lines, errors)
