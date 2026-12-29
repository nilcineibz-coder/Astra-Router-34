"""A peer can request a verified-copper page without adopting other workers' maps."""
from concurrent.futures import ThreadPoolExecutor
from copy import copy
import multiprocessing

from tests.test_recovery38 import _pending
from weaveengine.bounded import _checkpoint_manager
from weaveengine.plan import checkpoint_fill as fill, review39


def _portfolio(tmp_path, count=5):
    peer = _pending(tmp_path, count)
    peer.options.gestao39 = True
    owner = copy(peer)
    owner.search_observer = copy(peer.search_observer)
    owner.variant = 1
    runtime = owner.search_observer.runtime
    # Isolate dispatch from the optional surface pre-pass. We want the
    # ordinary contact page, including the schedule's visit identities.
    owner._surface_version39 = runtime.commands["fill_best"]
    runtime.workers[1] = (2, 101)
    runtime.review39 = review39.ReviewQueue39()
    return peer, owner, runtime


def test_atomic_claim_re_elects_after_retirement():
    manager = _checkpoint_manager(multiprocessing.get_context("spawn"))
    try:
        queue = manager.ReviewQueue39()
        best = (40, "checkpoint-a")
        with ThreadPoolExecutor(max_workers=4) as pool:
            assert sum(pool.map(lambda n: queue.request(best, n, 9), range(4))) == 1
        assert queue.claim(0, [0, 1], best) is None
        old = queue.claim(1, [0, 1], best)
        assert old and not old[-1]
        assert queue.claim(1, [0, 1], best) == review39.BUSY
        new = queue.claim(0, [0], (40, "checkpoint-b"))
        assert new and new != old and new[-1]
        assert not queue.finish(old)
        assert queue.finish(new)
        assert queue.claim(0, [0], best) is None
    finally:
        manager.shutdown()


def test_resume_request_is_single_and_stays_with_controller_after_submission(tmp_path):
    peer, owner, runtime = _portfolio(tmp_path)
    best = runtime.commands["fill_best"]
    assert runtime.review39.request(best, None, 0)
    assert fill.recover38(peer) == (False, False)
    assert not runtime.updates
    with review39.dispatch(owner, owner.search_observer, False) as page:
        assert page.best == best and page.lease[2] is None
        page.published = True
        runtime.review39.submitted(page.lease)
    runtime.workers.pop(1)
    fill.try_fill(peer, peer.search_observer)
    assert not hasattr(peer.search_observer, "fill_schedule")
    review39.finish(runtime, page.lease, "rejected")
    assert runtime.review39.request(best, 0, 108)


def test_requested_page_is_serviced_once_and_rejected_by_controller(tmp_path):
    peer, owner, runtime = _portfolio(tmp_path)
    best = runtime.commands["fill_best"]
    for _ in range(2):
        assert fill.recover38(peer) == (False, False)
    assert [event["action"] for event in runtime.updates] == ["requested"]
    assert not hasattr(peer.search_observer, "fill_schedule")
    submissions = []

    def reject(candidate, *, until):
        lease = candidate.stats.pop("_review39")
        assert not runtime.review39.request(best, 0, 101)
        assert candidate.stats["_fill_trial"][1:] == best
        submissions.append(candidate.stats["_signal_pairs"])
        review39.finish(runtime, lease, "rejected")
        runtime.commands["ack38", candidate.stats["_batch38"]] = 0
        return True

    owner.search_observer.publish = reject
    fill.try_fill(owner, owner.search_observer)
    fill.try_fill(owner, owner.search_observer)
    assert len(submissions) == 1
    assert runtime.commands["fill_best"] == best
    assert not owner.search_observer.recovered38
    reports = [e for e in runtime.updates if e["type"] == "review39"]
    assert reports[-1]["action"] == "rejected" and not reports[-1]["valid_gain"]
    assert reports[-1]["requested_by"] == 0 and reports[-1]["variant"] == 1
    pages = [e for e in runtime.updates if e.get("action") == "signal_bridges"]
    assert len(pages) == 1 and pages[0]["transition38"]
    assert not getattr(peer, "regional_patches", ())


def test_pressure_postpones_request_and_no_false_gain_before_receipt(tmp_path, monkeypatch):
    peer, owner, runtime = _portfolio(tmp_path)
    fill.recover38(peer)
    runtime.commands[1] = "trim"
    fill.try_fill(owner, owner.search_observer)
    assert runtime.updates[-1]["action"] == "deferred"
    runtime.commands.pop(1)
    tokens = []
    owner.search_observer.publish = lambda proposal, until: tokens.append(
        (proposal.stats["_batch38"], proposal.stats["_review39"])) or True
    clock = [fill.monotonic()]
    monkeypatch.setattr(fill, "monotonic", lambda: clock[0])
    monkeypatch.setattr(fill, "sleep", lambda dt: clock.__setitem__(0, clock[0] + 1))
    fill.try_fill(owner, owner.search_observer)
    assert len(tokens) == 1
    assert not any(e.get("valid_gain") for e in runtime.updates)
    assert not runtime.review39.request(runtime.commands["fill_best"], 0, 102)
    token, lease = tokens[0]
    review39.finish(runtime, lease, "retained", gain=2)
    runtime.commands["ack38", token] = 2
    assert fill._verdict38(owner.search_observer, wait=False)
    assert owner.search_observer.recovered38
    assert runtime.updates[-1]["acknowledged_gain38"] == 2
    assert runtime.review39.request(runtime.commands["fill_best"], 0, 103)


def test_disabled_preserves_model38_peer_behavior(tmp_path):
    peer, owner, runtime = _portfolio(tmp_path)
    peer.options.gestao39 = False
    assert fill.recover38(peer) == (False, False)
    assert not runtime.updates
