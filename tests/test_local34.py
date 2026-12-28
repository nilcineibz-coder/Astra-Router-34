"""Geometrical repair with the actual whole-layer verifier."""
from copy import deepcopy

from shapely.geometry import box

from weaveengine.board import Board, Pad
from weaveengine.realize import drc
from weaveengine.realize.local34 import repair34


def board_with_pad():
    board = Board.rectangle(14, 12)
    board.native_easyeda = True
    board.pads = [Pad(9, 6, box(4.7, 3.7, 5.3, 4.73))]
    return board


def repair(board, lines, nets):
    unchanged = deepcopy(lines)
    before = drc.check(board, lines, nets)
    assert before
    result, after = repair34(board, lines, before, nets, 0)
    assert after == drc.check(board, result, nets)
    assert lines == unchanged and set(lines) == set(result)
    for w, original in lines.items():
        assert result[w][0] == original[0] and result[w][-1] == original[-1]
    return result, after


def test_straight_trace_can_skirt_a_pad_without_moving_endpoints():
    board = board_with_pad()
    lines = {1: [(1., 5.), (9., 5.)]}
    nets = {1: 3}
    new, issues = repair(board, lines, nets)
    assert not issues and len(new[1]) > 2
    assert board._local34_stats["local34_resolved"] == 1
    assert repair(board, lines, nets)[0] == new
    assert board._local34_stats["local34_resolved"] == 2


def test_two_bends_share_one_spacing_correction():
    board = board_with_pad()
    board.pads = []
    lines = {1: [(1., 4.), (5., 5.), (9., 4.)],
             2: [(1., 6.), (5., 5.38), (9., 6.)]}
    new, issues = repair(board, lines, {1: 3, 2: 4})
    assert not issues and new[1] != lines[1] and new[2] != lines[2]
    assert board._local34_stats["local34_changed"] == 2


def test_pinned_end_can_be_left_in_place_while_moving_the_other_side():
    board = board_with_pad()
    board.pads = []
    lines = {1: [(1., 5.), (9., 5.)], 2: [(4.8, 5.38), (5.2, 5.38)]}
    new, issues = repair(board, lines, {1: 3, 2: 4})
    assert not issues and new[1] != lines[1] and new[2] == lines[2]


def test_neighbour_is_pushed_without_weakening_checks():
    board = board_with_pad()
    lines = {1: [(1., 5.), (9., 5.)], 2: [(1., 5.41), (9., 5.41)]}
    new, issues = repair(board, lines, {1: 3, 2: 4})
    assert not issues and new[1] != lines[1] and new[2] != lines[2]
    assert board._local34_stats["local34_neighbours"] == 1
    assert board._local34_stats["local34_checks"] == 2


def test_impossible_shove_rolls_back_its_group_but_keeps_independent_fix():
    board = board_with_pad()
    board.pads.extend([Pad(10, 7, box(4., 5.715, 6., 6.)),
                       Pad(11, 8, box(4.7, 7.7, 5.3, 8.73))])
    lines = {1: [(1., 5.), (9., 5.)], 2: [(1., 5.41), (9., 5.41)],
             3: [(1., 9.), (9., 9.)]}
    new, issues = repair(board, lines, {1: 3, 2: 4, 3: 5})
    assert new[1] == lines[1] and new[2] == lines[2] and new[3] != lines[3]
    assert len(issues) == 1 and issues[0].wires == (1,)
    assert board._local34_stats["local34_checks"] == 3
    assert board._local34_stats["local34_neighbours"] == 0


def test_interior_branch_contact_is_preserved():
    board = board_with_pad()
    lines = {1: [(1., 5.), (9., 5.)], 2: [(5.8, 5.), (5.8, 8.)]}
    new, issues = repair(board, lines, {1: 3, 2: 3})
    assert new is lines and len(issues) == 1


def test_crossing_is_not_a_small_spacing_adjustment():
    board = board_with_pad()
    board.pads = []
    lines = {1: [(1., 5.), (9., 5.)], 2: [(5., 1.), (5., 8.)]}
    new, issues = repair(board, lines, {1: 3, 2: 4})
    assert new is lines and issues[0].kind == "crossing"


def test_no_change_to_non_native_or_clean_boards():
    board = board_with_pad()
    lines = {1: [(1., 5.), (9., 5.)]}
    nets = {1: 3}
    board.native_easyeda = False
    assert repair(board, lines, nets)[0] is lines
    board.native_easyeda = True
    board.pads = []
    assert not drc.check(board, lines, nets)
    assert repair34(board, lines, [], nets, 0)[0] is lines
    assert not hasattr(board, "_local34_stats")
