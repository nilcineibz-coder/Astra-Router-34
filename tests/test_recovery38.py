"""Coverage and controller ownership for the supervised bridge sweep."""
from time import monotonic
from types import SimpleNamespace

import pytest

from weaveengine import cold, router
from weaveengine.board import Board, Pad, Rules
from weaveengine.execution import connection_counts, verified_connectivity
from weaveengine.plan import checkpoint_fill, regional, signal_bridge
from weaveengine.plan.context import Context, Options
from weaveengine.realize.drc import check


def _pending(tmp_path, count):
    board = Board.rectangle(20, 8 + count * 4, Rules(.2, .2), layers=["front", "back"])
    board.native_easyeda = True
    board.net_names = {n: f"bus{n}" for n in range(1, count + 1)}
    board.pads = [Pad.circle(2 * n + pin, 5 + 7 * pin, 4 + 4 * n, .4, n)
                  for n in board.net_names for pin in (0, 1)]
    options = Options(regional_recovery=True, demand=False, vias=False)
    options.gestao38 = True
    options.reconexao_dinamica33 = True
    ctx = Context(board, router._layers(board, 1), [], options=options, workers=1)
    ctx.resume_maps = []
    ctx.rounds = 101
    base = router._draft(ctx, {}, [], {}).summary()
    base.stats["checkpoint_pad_groups"] = {n: [[2 * n], [2 * n + 1]] for n in board.net_names}
    path = cold.save(base, folder=tmp_path).path
    runtime = SimpleNamespace(folder=tmp_path, workers={0: (1, 101)}, updates=[],
                              commands={"fill_best": (0, str(path))})
    ctx.search_observer = SimpleNamespace(runtime=runtime, deadline=monotonic() + 30,
                                          check=lambda: None)
    return ctx


def test_supervised_gain_requires_verified_witness_and_keeps_baseline(tmp_path, monkeypatch):
    ctx = _pending(tmp_path, 13)
    obs = ctx.search_observer
    commands = obs.runtime.commands
    baseline = commands["fill_best"]
    monkeypatch.setattr(checkpoint_fill, "SLICE_SECONDS", 0)
    monkeypatch.setattr(regional, "SECONDS", 0)

    def approve(candidate, *, until):
        assert until == obs.deadline
        groups = verified_connectivity(candidate)
        assert signal_bridge.witnessed(candidate.stats.pop("_signal_pairs"), groups)
        assert not check(candidate.board, candidate.polylines, candidate.wire_net)
        valid, total = connection_counts(groups)
        assert total == 13
        _, old, path = candidate.stats.pop("_fill_trial")
        assert commands["fill_best"] == (old, path)
        token = candidate.stats.pop("_batch38")
        candidate.stats["checkpoint_pad_groups"] = {n: [sorted(p) for p in parts]
                                                    for n, parts in groups.items()}
        commands["fill_best"] = (valid, str(cold.save(candidate.summary(), folder=tmp_path).path))
        commands[("ack38", token)] = valid - old
        return True

    obs.publish = approve
    for size, expected in [(4, 4), (8, 12), (16, 13)]:
        assert checkpoint_fill.recover38(ctx)[0]
        assert commands["fill_best"][0] == expected
        assert obs.runtime.updates[-1]["batch_limit38"] == size
    assert checkpoint_fill.recover38(ctx) == (False, False)
    assert not getattr(ctx, "regional_patches", ())
    assert not cold.Stored(tmp_path / baseline[1]).load().polylines


def test_rejected_pages_are_not_retried_or_rewarded(tmp_path):
    ctx = _pending(tmp_path, 5)
    obs = ctx.search_observer
    submitted = []

    def reject(candidate, *, until):
        submitted.extend(candidate.stats["_signal_pairs"])
        obs.runtime.commands[("ack38", candidate.stats["_batch38"])] = 0
        return True

    obs.publish = reject
    assert checkpoint_fill.recover38(ctx) == (False, True)
    assert obs.fill_schedule.batch_size38() == 4
    ctx.rounds = 1
    assert checkpoint_fill.recover38(ctx) == (False, False)
    assert checkpoint_fill.recover38(ctx) == (False, False)
    assert len(submitted) == len(set(submitted)) == 5
    assert obs.runtime.commands["fill_best"][0] == 0


def test_regular_round_does_not_wait_or_guess_validation(tmp_path):
    ctx = _pending(tmp_path, 5)
    obs = ctx.search_observer
    queue = []
    obs.publish = lambda candidate, until: queue.append(candidate.stats["_batch38"]) or True
    for _ in range(3):
        checkpoint_fill.try_fill(ctx, obs)
        ctx.rounds += 1
    assert len(queue) == 1 and obs.fill_schedule.batch_size38() == 4
    obs.runtime.commands[("ack38", queue[0])] = 0
    checkpoint_fill.try_fill(ctx, obs)
    assert len(queue) == 2 and obs.fill_schedule.batch_size38() == 4


def test_delayed_controller_does_not_hide_the_next_page(tmp_path, monkeypatch):
    ctx = _pending(tmp_path, 5)
    obs = ctx.search_observer
    clock = SimpleNamespace(now=monotonic())
    monkeypatch.setattr(checkpoint_fill, "monotonic", lambda: clock.now)
    monkeypatch.setattr(checkpoint_fill, "sleep", lambda _: setattr(clock, "now", clock.now + 1.))
    queue = []
    obs.publish = lambda candidate, until: queue.append(candidate.stats["_batch38"]) or True
    assert checkpoint_fill.recover38(ctx) == (False, True)
    assert len(queue) == 1
    obs.runtime.commands[("ack38", queue[0])] = 0
    assert checkpoint_fill.recover38(ctx) == (False, True)
    assert len(queue) == 2
    # If the last controller never responds, the transition still terminates.
    clock.now += checkpoint_fill.PREPARE_SECONDS
    assert checkpoint_fill.recover38(ctx) == (False, False)
    assert obs.runtime.updates[-1]["timed_out"]


@pytest.mark.parametrize("blocked", ["off", "peer", "trim", "spill", "safety", "expired"])
def test_no_recovery_when_disabled_or_unavailable(tmp_path, blocked):
    ctx = _pending(tmp_path, 1)
    obs = ctx.search_observer
    if blocked == "off":
        ctx.options.gestao38 = False
    elif blocked == "peer":
        obs.runtime.workers[1] = (2, 101)
    elif blocked == "expired":
        obs.deadline = monotonic() - 1
    elif blocked == "safety":
        obs.runtime.commands["safety"] = True
    else:
        obs.runtime.commands[ctx.variant] = blocked
    assert checkpoint_fill.recover38(ctx) == (False, False)
    assert not obs.runtime.updates
