"""Integration checks for the Rust final drawing and its audit boundaries."""
import math

import numpy as np
import pytest

from weaveengine import _core


def test_edits_across_cells_share_an_audit_and_one_failed_wire_can_be_rolled_back():
    gates = [np.empty((0, 2, 2))]
    traces = []
    for i in range(20):
        x = i * 18.
        path = [(x, 0.), (x + 2., 1.), (x + 3., 0.), (x + 5., 1.), (x + 7., 0.)]
        traces.append((i, 0, i, .2, i == 19, False, path, (None, None), None))
    calls, changed = [], {}

    def commit(phase, edits, vias, widths):
        ids = {w for w, _ in edits}
        calls.append((phase, ids))
        if 7 in ids:
            return False
        changed.update(edits)
        return True

    before, after, *_ = _core.humanize(
        traces, [], [], gates, [True, True, False, False, False, False], True, .2, 1., 1e-6,
        lambda: True, lambda *args: True, commit)
    assert calls[0] == (1, set(range(19)))
    assert set(changed) == set(range(19)) - {7}
    for i, path in changed.items():
        assert path == [traces[i][6][0], traces[i][6][-1]]
    assert after[1] < before[1] and after[4] == 0 and after[8] < before[8]


@pytest.mark.parametrize("arc", [False, True])
def test_off_axis_terminals_can_be_centred_by_sliding_a_single_diagonal(arc):
    def terminal(x, y):
        return (x, y), [(x+u, y+v) for u, v in
                        [(-.8,-.3), (.8,-.3), (.8,.3), (-.8,.3), (-.8,-.3)]]
    points = [(1., 1.), (2., 1.12), (4., 1.), (5., 1.), (6., 2.),
              (7., 3.), (8., 3.), (10., 2.88), (11., 3.)]
    trace = (9, 0, 1, .2, False, False, points, (terminal(1.,1.), terminal(11.,3.)), (1, 2))
    gates = [np.array([[(3., .9), (3., 1.1)], [(6., 1.92), (6., 2.08)], [(9., 2.9), (9., 3.1)]])]
    edits = {}
    before, after, *_ = _core.humanize(
        [trace], [], [], gates, [False, False, False, True, False, False], arc, .2, 1., 1e-6,
        lambda: True, lambda *args: True, lambda phase, pairs, *rest: edits.update(pairs) or True)
    assert before[6] == 2 and after[6] == 0
    path = edits[9]
    assert path[0] == (1., 1.) and path[-1] == (11., 3.)
    assert path[1][1] == pytest.approx(1.) and path[-2][1] == pytest.approx(3.)
    assert after[2] == 2 and after[4] == 0
    assert min(math.dist(*path[:2]), math.dist(*path[-2:])) > 1.
    assert len(path) > 4 if arc else len(path) == 4


def test_fast_polish_does_not_skip_an_obligatory_gate_or_locked_wire():
    path = [(1., 1.), (4., 4.), (8., 4.), (11., 1.)]
    traces = [(i, 0, i, .2, i == 1, False, path, (None, None), None) for i in (0, 1)]
    gates = [np.array([[(6., 3.97), (6., 4.03)]])]
    proposed = []
    before, after, *_ = _core.humanize(
        traces, [], [], gates, [True, True, False, False, False, False], False, .2, 1., 1e-6,
        lambda: True, lambda w, points, *args: proposed.append((w, points)) or False, lambda *args: False)
    assert before == after
    assert all(w == 0 and max(y for x, y in points) >= 3.97 for w, points in proposed)
