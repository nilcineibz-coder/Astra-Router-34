"""The final electrical slice runs on the controller's last validated partition."""
from queue import Queue
from threading import Event
from time import monotonic
from types import SimpleNamespace

import pytest

from weaveengine import cold, router
from weaveengine.board import Board, Pad, Rules
from weaveengine.bounded import SearchObserver
from weaveengine.execution import connection_counts, verified_connectivity
from weaveengine.plan import checkpoint_fill, signal_bridge
from weaveengine.plan.context import Context, Options


class _Disconnected(Board):
    """Reproduce a decomposition that omitted an entire signal, also under spawn."""
    def nets(self):
        return {}


@pytest.mark.parametrize("workers", [1, 2])
def test_controller_accepts_real_gain_when_the_empty_tree_ties_the_baseline(workers):
    from weaveengine.execution import RunControl, RunLimits
    from weaveengine.realize.drc import check

    board = _Disconnected.rectangle(18, 10, Rules(.2, .2), layers=["face", "back"])
    board.native_easyeda = True
    board.net_names = {7: "bus"}
    board.pads = [Pad.circle(i, x, 5, .38, 7) for i, x in [(11, 4), (22, 14)]]
    options = Options(demand=False, regional_recovery=True, portfolio=workers, vias=False)
    events = []
    result = router.route_board(
        board, workers=workers, options=options, events=events.append,
        search_control=RunControl(RunLimits(30, 100, 0)),
        validate_checkpoint=lambda r: not check(r.board, r.polylines, r.wire_net))
    assert [ev["valid"] for ev in events if ev["type"] == "checkpoint"] == [0, 1]
    assert not result.violations and not result.connections and not result.unrouted
    assert connection_counts(verified_connectivity(result)) == (1, 1)
    assert result.kept["key"][:2] == (0, 0)
    assert result.stats["regional_patches"][0]["recovery_lane"] == "missing_root"


def _finished(tmp_path):
    board = Board.rectangle(20, 14, Rules(.2, .2), layers=["front", "back"])
    board.native_easyeda = True
    board.net_names = {4: "bus"}
    board.pads = [Pad.circle(i, x, 7, .4, 4) for i, x in ((11, 5), (38, 12))]
    ctx = Context(board, router._layers(board, 1), [],
                  options=Options(regional_recovery=True, demand=False, vias=False), workers=1)
    ctx.resume_maps = []
    base = router._draft(ctx, {}, [], {}).summary()
    base.stats["checkpoint_pad_groups"] = {4: [[11], [38]]}
    saved = cold.save(base, folder=tmp_path)
    obs = SearchObserver(Queue(), Event(), None, 100, 1)
    obs.runtime = SimpleNamespace(folder=tmp_path, workers={}, updates=[],
                                  commands={"fill_best": (0, str(saved.path))})
    obs.regional_recovery = True
    obs.last_probe, obs.last_key = monotonic(), obs.revision(ctx)
    obs(ctx, "finished")  # An unchanged revision skips normal checkpoint drawing.
    return obs, ctx


def test_rejected_replay_cannot_permanently_hide_isolated_pairs(tmp_path):
    from copy import copy
    from weaveengine import parallel

    obs, empty = _finished(tmp_path)
    ctx = Context(empty.board, empty.layers, [(4, 11, 38)], options=empty.options, workers=1)
    ctx.variant, ctx.route_started, ctx.resume_maps = 1, monotonic(), []
    ctx.options.regional_changed_rounds = 2
    base = router._draft(ctx, {}, [], {}).summary()
    base.stats["checkpoint_pad_groups"] = {4: [[11], [38]]}
    path = str(cold.save(base, folder=tmp_path).path)
    obs.runtime.commands["fill_best"] = (0, path)
    obs.runtime.workers = {0: (1, 0), 1: (2, 0)}
    attempts = []

    def reject(candidate, *, until):
        if not attempts:
            # Exercise the race where validation finishes before publish returns.
            assert obs.runtime.commands.pop("fill_replayed") == path
        attempts.append(candidate.stats.get("_signal_pairs"))
        return True

    obs.publish = reject
    seed = copy(ctx)
    seed.layers = parallel.park(ctx.layers)
    ctx.fill_seed = parallel.park(seed)
    try:
        for ctx.rounds in (0, 2, 4):
            checkpoint_fill.try_fill(ctx, obs)
        assert attempts == [None, [(4, 11, 38)]]
        assert "fill_replayed" not in obs.runtime.commands
    finally:
        checkpoint_fill.clear_cache(obs)
        ctx.fill_seed.remove()
        seed.layers.remove()


def test_finished_replay_cache_does_not_starve_the_electrical_queue(tmp_path):
    obs, ctx = _finished(tmp_path)
    ctx.options.regional_changed_rounds = 1
    obs.runtime.workers = {ctx.variant: (1, 0)}
    parked = cold.save("unused mesh", folder=tmp_path)
    obs.fill_cache = (obs.runtime.commands["fill_best"][1], parked, True)
    for ctx.rounds in (0, 1):
        checkpoint_fill.try_fill(ctx, obs)
    assert obs.runtime.updates[-1]["submitted"]
    assert obs.runtime.updates[-1]["cache"] == "ready"
    assert parked.path.exists()


def test_stopping_before_a_plan_is_ready_does_not_exhaust_the_queue(tmp_path, monkeypatch):
    obs, ctx = _finished(tmp_path)
    ctx.options.regional_changed_rounds = 1
    obs.runtime.workers = {ctx.variant: (1, 0)}
    checkpoint_fill.try_fill(ctx, obs)
    with monkeypatch.context() as patch:
        # Return without a "remaining" count, like a budget cutoff during planning.
        patch.setattr(signal_bridge, "propose", lambda *args, **kwargs: None)
        ctx.rounds += 1
        checkpoint_fill.try_fill(ctx, obs)
        assert obs.messages.empty()
    ctx.rounds += 1
    checkpoint_fill.try_fill(ctx, obs)
    assert obs.runtime.updates[-1]["submitted"]
    assert obs.runtime.updates[-1]["untried"] == 1
    assert obs.runtime.updates[-1]["deferred_retries"] == 0


def test_last_chance_without_roots_uses_latest_validated_checkpoint_once(tmp_path):
    obs, ctx = _finished(tmp_path)
    commands = obs.runtime.commands
    latest = commands["fill_best"]
    commands["fill_best"] = (0, "stale")

    class Controller(Queue):
        def put(self, message, *args, **kwargs):
            if message[0] == "fill_barrier":
                commands.update(fill_best=latest, fill_ready=True)
                return
            super().put(message, *args, **kwargs)

    obs.messages = Controller()
    obs.finish_fill()
    obs.finish_fill()
    kind, storage = obs.messages.get_nowait()
    result = storage.load()
    assert kind == "candidate" and obs.messages.empty() and not ctx.unrouted
    assert result.stats["_fill_trial"][1:] == latest
    assert connection_counts(verified_connectivity(result)) == (1, 1)
    event, = obs.runtime.updates
    assert event["action"] == "signal_bridges" and event["final"]
    assert event["missing_root"] == 1 and event["windows"] > 0
    assert not event["prefer_replay"] and not event["replayed"]


@pytest.mark.parametrize("reason", ["prior", "deadline", "trim", "spill", "disabled", "stale"])
def test_final_fill_is_optional_and_never_replays(tmp_path, monkeypatch, reason):
    obs, ctx = _finished(tmp_path)
    commands = obs.runtime.commands
    ctx.fill_seed = object()  # A replay would fail on this retired seed.
    if reason == "prior":
        commands["bridge_attempted"] = True
    elif reason == "deadline":
        obs.deadline = monotonic() - 1
    elif reason == "disabled":
        ctx.options.regional_recovery = False
    elif reason != "stale":
        commands[ctx.variant] = reason

    def propose(live, base, check, deadline, metrics):
        assert reason == "stale"
        metrics["attempted"] = 1
        commands["fill_best"] = (0, "newer")
        return base

    monkeypatch.setattr(signal_bridge, "propose", propose)
    checkpoint_fill.try_fill(ctx, obs, final=True)
    assert obs.messages.empty()
    if reason == "stale":
        assert not obs.runtime.updates[-1]["submitted"]
    else:
        assert not obs.runtime.updates
