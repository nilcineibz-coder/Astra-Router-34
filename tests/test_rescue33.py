"""Check the DRC rescue branch independently of the normal fill schedule."""
from threading import Event
from time import monotonic
from types import SimpleNamespace

import pytest

from tests.test_signal_bridge import prepared
from weaveengine import resources, router
from weaveengine.bounded import SearchObserver
from weaveengine.execution import connection_counts, verified_connectivity
from weaveengine.plan import rescue33, ripup
from weaveengine.plan.context import Connection
from weaveengine.realize.drc import Violation

core = pytest.importorskip("weaveengine._core")


@pytest.fixture
def free_ram(monkeypatch):
    monkeypatch.setattr(resources, "memory_info", lambda: resources.MemoryInfo(
        physical=8 << 30, available=4 << 30, source="mock"))


def test_individual_cost_and_repeat_recognition():
    ctx, _ = prepared(2)
    ctx.options.reconexao_dinamica33 = True
    ctx.conns = {1: Connection(1, 10, 1, 2, 1., layer=0),
                 2: Connection(2, 20, 3, 4, 8., layer=0)}
    ctx.board.rules.net_width[10] = .6
    conflict = Violation("clearance", (1, 2), .1, .2, (11., 12.))
    trials = {}
    for generation in (1, 1, 2):
        retired = ripup.weighted_retirements(ctx, [conflict] * 3, trials33=trials,
                                              generation33=generation)
        assert retired == [2] and trials[2][-1] == generation
    conflict.layer = 1
    ripup.weighted_retirements(ctx, [conflict], trials33=trials, generation33=3)
    assert trials[2][-1] == 1
    ctx.options.reconexao_dinamica33 = False
    assert ripup.weighted_retirements(ctx, [conflict]) == [1]


def test_no_rip_of_locked_contact():
    ctx, _ = prepared(2)
    ctx.options.reconexao_dinamica33 = True
    ctx.regional_patches = [SimpleNamespace(roots=(1,), details={})]
    conflict = Violation("outline", (1,), .1, .2, (11., 12.))
    assert ripup.weighted_retirements(ctx, [conflict]) == []


def test_bounded_priority_and_backoff():
    trials = {i: (float(i), 3., 1) for i in range(8)}
    trials.update({9: (12., 1., 3), 10: (13., 2., 4)})
    assert core.rescue_queue33(trials, 20., .5, 0., 2 << 30) == ([7, 6, 5, 4], 6.)
    assert core.rescue_queue33({9: trials[9], 10: trials[10]}, 5., .5, 0., 2 << 30) == ([10], 4.)
    for limits in [(1., .2, .2, 1 << 30), (90., .85, .2, 1 << 30),
                   (90., .7, .93, 1 << 30), (90., .6, .7, 90 << 20)]:
        assert core.rescue_queue33(trials, *limits) == ([], 0.)


def test_additive_patch_isolated_to_retirement_and_verified(free_ram):
    ctx, base = prepared(2)
    ctx.options.reconexao_dinamica33 = True
    before = verified_connectivity(base)
    extra = rescue33.propose(ctx, base, {2: (1., 8., 1)}, lambda: None, monotonic() + 20., {})
    assert extra is not None
    assert set(base.unrouted) == ctx.unrouted == {2, 3}
    assert extra.unrouted == [3] and extra.polylines[1] == base.polylines[1]
    assert verified_connectivity(base) == before and "_rescue33" not in base.stats
    groups = verified_connectivity(extra)
    assert connection_counts(groups) == (2, 3)
    assert rescue33.accepted(extra, groups) and "_rescue33" not in extra.stats
    router._adopt(ctx, extra.kept)
    assert ctx.unrouted == {3}
    assert verified_connectivity(router._draft(ctx, *router._realize(ctx))) == groups


def test_clean_draft_published_first_and_live_topology_restored(free_ram, monkeypatch):
    ctx, _ = prepared(2)
    ctx.options.reconexao_dinamica33 = True
    ctx.options.smooth = ctx.options.teardrops = False
    realize = router._realize

    def inject(context):
        lines, violations, nets = realize(context)
        if context is ctx and 1 in lines:
            violations = [Violation("outline", (1,), .1, .2, (11., 12.))]
        return lines, violations, nets

    monkeypatch.setattr(router, "_realize", inject)
    observer = SearchObserver(None, Event(), None, 0, 3)
    events = []
    ctx.events = events.append
    sent = []
    observer.publish = lambda proposal: sent.append(proposal.summary()) or True
    observer(ctx, "finished")
    assert len(sent) == 2 and "_rescue33" not in sent[0].stats, str(events)
    assert sent[0].stats["_sanitation"]["retired33"] == [1]
    assert sent[1].stats["_sanitation"]["phase"] == "drc_reconnect33"
    assert ctx.conns[1].routed and ctx.unrouted == {2, 3}
    assert not rescue33.accepted(sent[1], verified_connectivity(sent[0]))
