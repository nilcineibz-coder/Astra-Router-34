"""Test the real negotiation loop with a controlled search clock and frontier."""
from types import SimpleNamespace

import pytest

from tests.test_replan38 import _board
from weaveengine.execution import RunControl, RunLimits
from weaveengine.plan import checkpoint_fill, ripup
from weaveengine.session import _router_options, effective_config
from weaveengine.settings import Settings


class Observer:
    def __init__(self, clock):
        self.clock = clock
        self.deadline = clock.deadline

    def check(self):
        assert self.clock.can_search()

    def __call__(self, ctx, phase):
        self.check()


def setup_search(monkeypatch, backend, change=True):
    ctx = _board(backend)
    ctx.params.max_rounds = 100
    ctx.options.coordenacao37 = False
    ctx.options.regional_seconds = 1
    now = [0]
    clock = RunControl(RunLimits(125, 0, 20), lambda: now[0])
    ctx.search_observer = Observer(clock)
    ctx.late = lambda: not clock.can_search()
    # Keep the topology under contention with controlled candidate generation.
    monkeypatch.setattr(ripup, "find", lambda *a, **kw: SimpleNamespace(blocking=set()))
    monkeypatch.setattr(ripup, "route_batch", lambda *a: [])
    monkeypatch.setattr(ripup, "open_passage", lambda *a: False)
    monkeypatch.setattr(checkpoint_fill, "recover38", lambda c: (False, False))
    captures = []
    ctx.report = lambda phase, *a, **kw: captures.append(kw)
    def step(c, part, _):
        if part == "end":
            now[0] += 1
            assert now[0] <= 125
    token = ripup.round_probe.set(step)
    if change:
        # Use a strictly improving topology score. The checkpoint still needs
        # its own controller audit for every real electrical gain.
        ctx.estimated_length = lambda: 500 - now[0]
    return ctx, clock, captures, token


@pytest.mark.parametrize("backend", ["rust", "python"])
@pytest.mark.parametrize("start", [0, 99, 135])
def test_actual_loop_is_open_on_fresh_and_resumed_runs(monkeypatch, backend, start):
    ctx, clock, events, token = setup_search(monkeypatch, backend)
    ctx.rounds = start
    try:
        ripup.negotiate(ctx, max_rounds=start + 5)
    finally:
        ripup.round_probe.reset(token)
    assert ctx.rounds == start + 125
    assert len(events) == 125 and all(item["most"] is None for item in events)
    assert clock.reason == "search_time" and clock.stage == "optimize"
    assert clock.deadline == 145 and not clock.admit_search_checkpoint(2, 2)
    assert [h["stage"] for h in clock.history] == ["search", "optimize"]


def test_unchanged_frontier_gives_recovery_a_chance_then_exhausts(monkeypatch):
    ctx, clock, _, token = setup_search(monkeypatch, "rust", False)
    calls = []
    def review(c):
        calls.append(c.rounds)
        return False, len(calls) < 3
    monkeypatch.setattr(checkpoint_fill, "recover38", review)
    try:
        ripup.negotiate(ctx)
    finally:
        ripup.round_probe.reset(token)
    assert len(calls) == 3 and 0 < ctx.rounds < 125
    clock.stop_search("exhausted")
    assert clock.can_optimize() and clock.deadline == ctx.rounds + 20


def test_no_open_wire_does_not_abandon_recovery_after_first_gain(monkeypatch):
    ctx, clock, _, token = setup_search(monkeypatch, "rust", False)
    for c in ctx.conns.values():
        c.dead = True
    work = [(True, True), (True, True), (False, False)]
    monkeypatch.setattr(checkpoint_fill, "recover38", lambda ctx: work.pop(0))
    try:
        ripup.negotiate(ctx)
    finally:
        ripup.round_probe.reset(token)
    assert not work and ctx.rounds == 0


def test_explicit_legacy_limit_survives(monkeypatch):
    ctx, clock, events, token = setup_search(monkeypatch, "rust")
    ctx.options.gestao38 = False
    try:
        ripup.negotiate(ctx, max_rounds=2)
    finally:
        ripup.round_probe.reset(token)
    assert ctx.rounds == 2 and clock.can_search()
    assert [e["most"] for e in events] == [2, 1]


def test_project_profile_knobs_do_not_cap_managed_search():
    s = Settings(max_ripup_rounds=3, negociacao_adicional_min=1, recuperacao_local=True)
    config = effective_config(s)
    assert config["gestao38"] and config["negotiation_round_limit"] is None
    assert config["negotiation_minutes"] == 0
    options = _router_options(SimpleNamespace(board=_board().board), s)
    assert options.gestao38 and options.regional_seconds == 0
    s.execution_mode = "legacy"
    assert effective_config(s)["negotiation_round_limit"] == 3
    assert not _router_options(SimpleNamespace(board=_board().board), s).gestao38
