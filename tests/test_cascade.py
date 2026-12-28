import numpy as np
import pytest

from tests.test_bounded_routing import board
from weaveengine.plan.cascade import recover
from weaveengine.plan.context import Context, Options, decompose
from weaveengine.plan.path import find
from weaveengine.router import _layers
from weaveengine.execution import verified_connectivity, connection_counts
from weaveengine.plan.cascade import CascadeAdapter

core = pytest.importorskip("weaveengine._core")


@pytest.mark.parametrize("backend", ["python", "rust"])
@pytest.mark.parametrize("reject", [True, False])
def test_copper_gain_and_rollback(backend, reject, monkeypatch):
    original = board()
    layers = _layers(original, 1, backend)
    context = Context(original, layers, decompose(original, layers)[0],
                      options=Options(core_backend=backend, recuperacao_cascata=True), workers=1)
    first, *others = context.conns.values()
    for conn in others:
        assert context.commit(conn, find(context, conn, hard_cap=True))
    before = context.snapshot(portable=True)
    if reject:
        geometry = CascadeAdapter.geometry
        def with_violation(self):
            result = geometry(self)
            if first.routed:
                result.violations.append(object())
            return result
        monkeypatch.setattr(CascadeAdapter, "geometry", with_violation)
    recover(context, set())
    if reject:
        np.testing.assert_equal(context.snapshot(portable=True), before)
        assert context.unrouted == {first.wire_id}
    else:
        assert not context.unrouted
        result = CascadeAdapter(context).geometry()
        assert not result.violations
        assert connection_counts(verified_connectivity(result)) == (4, 4)


class Chain:
    def __init__(self, depth):
        self.depth = depth
        self.placed = []
        self.accepted = False

    def expired(self):
        return False

    def begin(self, owners):
        self.removed = set(owners)
        self.placed.clear()

    def place(self, wire, penalty):
        if wire < self.depth and wire + 1 not in self.removed:
            return False
        self.placed.append(wire)
        return True

    def blockers(self, wire, penalty):
        return [wire + 1], set()

    def validate(self, target):
        return len(self.placed) == self.depth + 1

    def accept(self):
        self.accepted = True

    def rollback(self):
        self.placed.clear()


@pytest.mark.parametrize("depth, protected, expected", [(4, set(), True), (5, set(), False), (3, {2}, False)])
def test_chain_limits(depth, protected, expected):
    chain = Chain(depth)
    _, accepted, deepest = core.recover_cascade(
        chain, [(wire, 1, 1) for wire in range(depth + 1)], {0}, protected, 1.)
    assert chain.accepted == expected
    assert accepted == int(expected)
    assert deepest <= 4
    if not expected:
        assert chain.placed == []
