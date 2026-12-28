"""Checkpoint gains must not starve electrical bridges later in the sweep."""
import pytest

from weaveengine import _core


def contacts(*, joined=None, rooted=True, reverse=False):
    roots, groups, pads = [], [], {}
    for net in range(1, 9):
        a, b, c = 10 * net, 10 * net + 1, 10 * net + 2
        for pad, x in [(a, 0.), (b, float(net)), (c, net + .5)]:
            pads[pad] = net, (x, float(net)), [0]
        if net == joined:
            groups.append((net, [[a, b, c]]))
            continue
        groups.append((net, [[c, b], [a]] if reverse else [[a], [b, c]]))
        if rooted:
            roots.append((100 + net, net, a, c))
    if reverse:
        groups.reverse()
        roots.reverse()
    return roots, groups, pads


def batch(sched, valid, turn, data, attempted):
    offset = sched.bridge_offset(valid, turn, 1, 0, [0])
    assert offset is not None
    counts, jobs = _core.reconnect_plan(*data, set(), .4, offset, lambda: None, sched)
    assert 0 <= attempted <= len(jobs) <= 4
    sched.advance_bridges(attempted, counts["remaining"])
    return offset, [job[1] for job in jobs]


@pytest.mark.parametrize("rooted", [True, False])
def test_gain_defers_attempts_until_all_unseen_bridges_have_had_a_turn(rooted):
    sched = _core.FillSchedule()
    assert sched.bridge_offset(8, 0, 1, 0, [0]) is None
    assert batch(sched, 8, 1, contacts(rooted=rooted), 4) == (0, [1, 2, 3, 4])

    # Net 2 closed. Reusing the old offset would skip 5, restarting the
    # original order would waste the first three slots on failed attempts.
    after = contacts(joined=2, rooted=rooted, reverse=True)
    assert sched.bridge_offset(9, 2, 1, 0, [0]) is None
    assert batch(sched, 9, 3, after, 4) == (0, [5, 6, 7, 8])
    assert batch(sched, 9, 4, after, 3) == (4, [1, 3, 4])
    assert sched.bridge_offset(9, 5, 1, 0, [0]) is None


def test_gain_after_partial_batch_keeps_unattempted_part_of_page_fresh():
    sched = _core.FillSchedule()
    assert sched.bridge_offset(8, 0, 1, 0, [0]) is None
    assert batch(sched, 8, 1, contacts(reverse=True), 2) == (0, [1, 2, 3, 4])
    after = contacts(joined=2)
    assert sched.bridge_offset(9, 2, 1, 0, [0]) is None
    assert batch(sched, 9, 3, after, 4) == (0, [3, 4, 5, 6])
    assert batch(sched, 9, 4, after, 3) == (4, [7, 8, 1])
    assert sched.bridge_offset(9, 5, 1, 0, [0]) is None


def test_rounds_advance_only_by_actual_attempts_even_if_inputs_are_reordered():
    sched = _core.FillSchedule()
    assert sched.bridge_offset(8, 10, 1, 0, [0]) is None
    assert batch(sched, 8, 11, contacts(), 0) == (0, [1, 2, 3, 4])
    assert sched.bridge_offset(8, 11, 1, 0, [0]) is None
    assert batch(sched, 8, 12, contacts(reverse=True), 2) == (0, [1, 2, 3, 4])
    assert batch(sched, 8, 13, contacts(), 4) == (2, [3, 4, 5, 6])
    assert batch(sched, 8, 14, contacts(reverse=True), 2) == (6, [7, 8])
    assert sched.bridge_offset(8, 15, 1, 0, [0]) is None


def test_contacts_sharing_one_net_have_independent_attempts():
    sched = _core.FillSchedule()
    # Three source groups on net 7 share the same destination component.
    groups = [(7, [[12], [11], [10], [2, 1]]), (8, [[21], [20]])]
    roots = [(i, 7, i, 1) for i in (12, 11, 10)] + [(20, 8, 20, 21)]
    pads = {i: (net, (float(i), 0.), [0]) for net, parts in groups for part in parts for i in part}
    assert sched.bridge_offset(1, 0, 1, 0, [0]) is None
    assert sched.bridge_offset(1, 1, 1, 0, [0]) == 0
    counts, jobs = _core.reconnect_plan(roots, groups, pads, set(), .4, 0, lambda: None, sched)
    assert jobs == _core.reconnect_plan(roots, groups, pads, set(), .4, 0, lambda: None)[1]
    assert [job[0] for job in jobs] == [10, 20, 11, 12]
    sched.advance_bridges(2, counts["remaining"])

    # Net 8 closed. Only the attempted source on net 7 should move back.
    assert sched.bridge_offset(2, 2, 1, 0, [0]) is None
    assert sched.bridge_offset(2, 3, 1, 0, [0]) == 0
    counts, jobs = _core.reconnect_plan(roots[:-1], groups[:1], pads, set(), .4, 0, lambda: None, sched)
    assert [job[0] for job in jobs] == [11, 12, 10]
    sched.advance_bridges(3, counts["remaining"])
    assert sched.bridge_offset(2, 4, 1, 0, [0]) is None


def test_equal_score_reopens_only_different_contacts_after_exhaustion():
    sched = _core.FillSchedule()
    assert sched.bridge_due(8, 0, 1, 0, [0], "first") is None
    assert batch(sched, 8, 1, contacts(joined=7), 4) == (0, [1, 2, 3, 4])
    assert batch(sched, 8, 2, contacts(joined=7), 3) == (4, [5, 6, 8])
    assert sched.bridge_due(8, 3, 1, 0, [0], "first") is None
    # The board has the same count, but the new checkpoint connected net 3
    # instead of net 7. Do not repeat the six jobs both drawings share.
    off = sched.bridge_due(8, 4, 1, 0, [0], "replacement")
    assert off == 0
    info, jobs = _core.reconnect_plan(*contacts(joined=3), set(), .4, off, lambda: None, sched)
    assert [job[1] for job in jobs] == [7]
    assert info["remaining"] == info["untried"] == 1


def test_known_contacts_are_retried_oldest_first_across_several_gains():
    sched = _core.FillSchedule()
    assert sched.bridge_offset(8, 0, 1, 0, [0]) is None
    assert batch(sched, 8, 1, contacts(), 4)[1] == [1, 2, 3, 4]
    assert batch(sched, 8, 2, contacts(), 4)[1] == [5, 6, 7, 8]
    # Gains on unrelated networks should not always reset the retries to net 1.
    assert sched.bridge_offset(9, 3, 1, 0, [0]) is None
    assert batch(sched, 9, 4, contacts(), 2)[1] == [1, 2, 3, 4]
    assert sched.bridge_offset(10, 5, 1, 0, [0]) is None
    assert batch(sched, 10, 6, contacts(reverse=True), 4)[1] == [3, 4, 5, 6]
