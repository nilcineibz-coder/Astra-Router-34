from time import monotonic
from tests.test_signal_bridge import prepared
from tests.test_astra_connectivity import _without_roots
from weaveengine.execution import connection_counts, verified_connectivity
from weaveengine.plan import signal_bridge
from weaveengine import _core


def test_guide_replanned():
    ctx, base = _without_roots()
    ctx._guides20 = [(7,42,21,0,[(8.5,6.),(5.,6.)])]
    metrics = dict(attempted=0)
    result = signal_bridge.propose(ctx, base, lambda:None, monotonic()+30, metrics)
    assert metrics["donor_windows20"] == 1
    assert result.stats["regional_patches"][0]["guide20"]
    assert connection_counts(verified_connectivity(result)) == (1,1)
    assert connection_counts(verified_connectivity(base)) == (0,1)


def test_trunk_recovery():
    ctx, base = prepared(2)
    metrics = dict(attempted=0)
    result = signal_bridge.propose(ctx,base,lambda:None,monotonic()+30,metrics)
    assert metrics["branch_windows20"] > 0
    assert connection_counts(verified_connectivity(result))[0] > 1
    assert signal_bridge.witnessed(result.stats["_signal_pairs"],verified_connectivity(result))


def test_guide_net_isolation():
    assert not _core.merge_guides([],[(7,1,2,0,[(0.,0.),(1.,1.)])],{1:7,2:8})
