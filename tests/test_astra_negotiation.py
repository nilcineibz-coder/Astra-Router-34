from types import SimpleNamespace

import pytest

from tests.test_regional_recovery import corridor
from weaveengine import bounded
from weaveengine.execution import RunControl, RunLimits
from weaveengine.fabrication import assess_result
from weaveengine.io.dsn import Design
from weaveengine.plan.context import Options
from weaveengine.plan.regional import improves, plane_witnesses_match
from weaveengine.topo.costs import CostParams

core = pytest.importorskip("weaveengine._core")


@pytest.mark.parametrize("backend", ["python", "rust"])
def test_blocked_corridor_runs_periodic_review(monkeypatch, backend):
    from weaveengine import router
    board, _, _ = corridor(2)
    options = Options(core_backend=backend, memoria_bloqueios=True, refine=False, vias=False,
                      narrow=False, smooth=False, fanout=False, portfolio=1)
    metrics = {}
    negotiate = router.negotiate

    def observe(ctx, *args):
        negotiate(ctx, *args)
        metrics.update(ctx.work_metrics)

    monkeypatch.setattr(router, "negotiate", observe)
    router.route_board(board, options=options, workers=1, cost_overrides={"max_rounds": 10})
    assert metrics["full_reviews"] == 1
    assert metrics["blocked_skips"] == 7


def test_joint_signal_gain_and_required_witness():
    before = {0: [{1, 2}], 1: [{i} for i in range(3, 9)]}
    after = {0: [{1}, {2}], 1: [set(range(3, 9))]}
    assert not improves(before, after)
    assert improves(before, after, allow_exchange=True)
    assert not improves(before, before, allow_exchange=True)
    result = SimpleNamespace(stats={"regional_patches": [
        dict(plane_bridge=True, net=0, witnesses=[1, 2]), dict(net=1)]})
    assert not plane_witnesses_match(result, after)


def test_sleep_and_wake():
    memory = core.RetryMemory()
    rows = [((0, 5), (1., 1.), 1., 1., 1., [4])]
    for n in (1, 2):
        memory.begin(n, {3}, [], 1., False)
        assert memory.sleeping(rows) == []
        memory.remember(3, rows, [])
    assert memory.watched() == [(0, 5)]
    memory.begin(3, {3}, [], 1., False)
    assert memory.sleeping(rows) == [3]
    memory.clear()
    assert memory.sleeping(rows) == []


@pytest.mark.parametrize("gain", [False, True])
def test_worker_verdict_matches_retained_exchange(monkeypatch, gain):
    board, settings, policy = corridor(2)
    design = Design("native", board, net_ids={"S": 0, "FIXED": 1})
    opts = Options(local_rules=policy, regional_recovery=True, core_backend="rust",
                   regional_same_rounds=2, regional_changed_rounds=4, vias=False,
                   narrow=False, demand=False, global_selection=False, fanout=False,
                   smooth=False, refine=False, proteger_planos=True, memoria_bloqueios=True)
    original = bounded.verified_connectivity
    verdicts = []

    # The local base has already lost a plane contact retained by the parent.
    def audit(candidate):
        ok = assess_result(design, candidate, settings, (.30, .20))[0].ok
        candidate.board.plane_nets = {10}
        candidate.board._plane_guard = True
        if trial := candidate.stats.get("_regional_trial"):
            trial[1].update({10: [{2}, {3}], 11: [{4}, {5}]})
        return ok

    def groups(candidate):
        partitions = original(candidate)
        patch = candidate.stats.get("regional_patches")
        partitions[10] = [{2}, {3}] if patch else [{2, 3}]
        partitions[11] = [{4, 5}] if patch and gain else [{4}, {5}]
        return partitions

    def observe(event):
        if event["type"] == "regional_recovery" and event["attempted"]:
            verdicts.append((event["accepted"], event["valid_gain"]))

    monkeypatch.setattr(bounded, "verified_connectivity", groups)
    result = bounded.route_bounded(board, RunControl(RunLimits(45, 0, 0)), audit, options=opts,
                                   params=CostParams(max_rounds=7), workers=1, events=observe)
    assert verdicts and verdicts[0] == (gain, 2 if gain else 0)
    assert bool(result.stats.get("regional_patches")) == gain
    assert result.stats["routed"] == 1 + int(gain)
