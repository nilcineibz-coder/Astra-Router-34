import time
import multiprocessing
import queue
import math
from types import SimpleNamespace

import pytest

from weaveengine.board import Board, Pad, Rules
from weaveengine.execution import RunControl, RunLimits, copper_connectivity, connection_counts
from weaveengine.plan.context import Options
from weaveengine.realize.drc import check
from weaveengine.router import route_board


def board():
    result = Board.rectangle(30, 30, Rules(.2, .2))
    for net, y in enumerate((5, 10, 15, 20)):
        result.pads += [Pad.circle(2 * net, 3, y, .5, net), Pad.circle(2 * net + 1, 27, y, .5, net)]
    return result


def valid(result):
    return not result.violations and not check(result.board, result.polylines, result.wire_net)


def assert_gui_stats(result):
    required = {"routed", "connections", "vias", "ripup_rounds", "length", "airwire_length",
                "length_ratio", "wires_per_layer", "time_total", "time_route"}
    assert required <= result.stats.keys()
    assert required <= result.summary().summary().stats.keys()
    assert result.stats["time_total"] >= result.stats["time_route"] >= 0
    assert sum(result.stats["wires_per_layer"].values()) == len(result.polylines)


def test_bounded_search_stops_at_valid_percentage_before_whole_pass():
    control = RunControl(RunLimits(60, 50, 3))
    seen = []
    result = route_board(board(), options=Options(portfolio=1, global_selection=False), workers=1,
                         search_control=control, validate_checkpoint=valid, events=seen.append)
    assert control.reason == "connection_target"
    assert connection_counts(copper_connectivity(result)) == (2, 4)
    assert result.stats["bounded_checkpoint"] and result.kept is not None
    assert len(result.summary().summary().wire_pads) == len(result.polylines)
    assert any(e["type"] == "checkpoint" for e in seen)
    assert_gui_stats(result)
    assert result.stats["airwire_length"] == pytest.approx(48.0)
    assert result.stats["length_ratio"] == pytest.approx(result.stats["length"] / 48.0)
    assert result.stats["wires_per_layer"] == {"F.Cu": 2}
    for event in seen:
        if event["type"] == "checkpoint":
            assert_gui_stats(event["result"])


def test_expired_search_does_not_spawn_or_admit_new_copper():
    control = RunControl(RunLimits(.01, 100, 0))
    time.sleep(.02)
    result = route_board(board(), search_control=control, validate_checkpoint=valid)
    assert control.reason == "search_time" and not result.polylines
    assert result.stats["routed"] == 0 and result.stats["connections"] == 4
    assert_gui_stats(result)
    assert result.stats["ripup_rounds"] == result.stats["airwire_length"] == 0
    assert math.isnan(result.stats["length_ratio"])
    assert result.stats["wires_per_layer"] == {"F.Cu": 0}


def test_draft_stats_retain_actual_rounds_and_routed_pair_lengths():
    from weaveengine.plan.context import Connection
    from weaveengine.router import _draft
    from weaveengine.bounded import _counts
    original = board()
    ctx = SimpleNamespace(board_with_vias=lambda: original,
                          conns={1: Connection(1, 0, 0, 1, layer=0, air_len=24),
                                 2: Connection(2, 1, 2, 3, air_len=24)},
                          unrouted={2}, rounds=7, route_started=time.perf_counter() - 2,
                          layers=[SimpleNamespace(index=0, name="F.Cu")])
    result = _draft(ctx, {1: [(3, 5), (15, 8), (27, 5)]}, [], {1: 0})
    assert_gui_stats(result)
    assert result.stats["ripup_rounds"] == 7
    assert result.stats["airwire_length"] == 24
    assert result.stats["length_ratio"] > 1
    assert result.stats["time_total"] >= 2
    _counts(result)
    assert result.stats["ripup_rounds"] == 7 and result.stats["airwire_length"] == 24
    assert result.stats["length_ratio"] == pytest.approx(result.stats["length"] / 24)


def test_search_expiry_during_process_start_keeps_valid_baseline():
    control = RunControl(RunLimits(.05, 100, 0))
    started = time.monotonic()
    result = route_board(board(), search_control=control, validate_checkpoint=valid)
    assert time.monotonic() - started < 3
    assert control.reason == "search_time" and not result.polylines
    assert result.stats["bounded_checkpoint"]


def test_validator_finishing_late_cannot_admit_candidate():
    control = RunControl(RunLimits(.05, 100, 0))
    def late(result):
        time.sleep(.06)
        return True
    result = route_board(board(), search_control=control, validate_checkpoint=late)
    assert not result.stats["bounded_checkpoint"]
    assert control.reason == "search_time"


def test_search_needs_independent_validator():
    with pytest.raises(ValueError, match="validador independente"):
        route_board(board(), search_control=RunControl(RunLimits()))


def test_parallel_variants_share_one_goal_and_parent_validator():
    control = RunControl(RunLimits(60, 50, 0))
    calls, events = [], []
    def parent_only(result):
        calls.append(len(result.polylines))
        return valid(result)
    result = route_board(board(), options=Options(portfolio=2, global_selection=False), workers=2,
                         search_control=control, validate_checkpoint=parent_only, events=events.append)
    assert control.reason == "connection_target"
    assert connection_counts(copper_connectivity(result)) == (2, 4)
    assert 2 in calls and not result.violations
    assert any(e["type"] == "progress" and e["phase"] == "candidates" for e in events)


def test_exhausting_one_attempt_does_not_consume_next_attempt_or_optimization():
    original = board()
    original.add_keepout([(14, 0), (16, 0), (16, 30), (14, 30)])
    control = RunControl(RunLimits(60, 100, 5))
    result = route_board(original, options=Options(portfolio=1, global_selection=False, ripup=False,
                                                   refine=False, smooth=False, teardrops=False, narrow=False),
                         workers=1, search_control=control, validate_checkpoint=valid)
    assert control.stage == "search" and control.optimization_started is None
    assert connection_counts(copper_connectivity(result)) == (0, 4)


def test_rejected_copper_never_triggers_percentage_goal():
    control = RunControl(RunLimits(60, 50, 5))
    result = route_board(board(), options=Options(portfolio=1, global_selection=False, smooth=False, teardrops=False),
                         workers=1, search_control=control, validate_checkpoint=lambda candidate: False)
    assert control.stage == "search" and not result.polylines
    assert not result.stats["bounded_checkpoint"]


def test_final_check_failure_cannot_report_complete():
    result = __import__("weaveengine.bounded", fromlist=["_empty"])._empty(Board.rectangle(5, 5))
    assert result.complete
    result.stats["final_drc_ok"] = False
    assert not result.complete
    result.stats["final_drc_ok"], result.stats["final_accepted"] = True, False
    assert not result.complete


@pytest.mark.parametrize("publish_fails", [False, True])
def test_checkpoint_removes_sibling_pieces_once_and_restores_live_routes(monkeypatch, publish_fails):
    import threading
    import numpy as np
    from unittest.mock import Mock
    from tests.test_router import crossing_board
    from weaveengine import router
    from weaveengine.bounded import SearchObserver
    from weaveengine.plan.context import Context, Layer, decompose
    from weaveengine.plan.path import find
    from weaveengine.topo import planar_map

    original = crossing_board()
    layers = [Layer(i, name, planar_map.build(original, i)) for i, name in enumerate(original.layers)]
    ctx = Context(original, layers, decompose(original, layers)[0], options=Options(portfolio=1), workers=1)
    for conn in list(ctx.conns.values()):
        path = find(ctx, conn, hard_cap=True)
        assert path is not None and ctx.commit(conn, path)
    split = next(c for c in ctx.conns.values() if len(c.pieces) >= 2)
    before = ctx.snapshot()
    connections_before = {w: (c.parent, c.layer, c.pieces, c.sites, c.src, c.dst) for w, c in ctx.conns.items()}
    # Two violations on different layers can name pieces of the same route.
    violations = [SimpleNamespace(wires=(w,)) for w in split.pieces]
    monkeypatch.setattr(router, "_realize", Mock(side_effect=[({}, violations, {}), ({}, [], {})]))
    removed = []
    rip = ctx.rip
    def track_rip(wire):
        removed.append(wire)
        rip(wire)
    monkeypatch.setattr(ctx, "rip", track_rip)
    def draft(context, *args):
        assert not context.conns[split.wire_id].routed
        assert not any(c.parent == split.wire_id for c in context.conns.values())
        return SimpleNamespace(stats={})
    monkeypatch.setattr(router, "_draft", draft)
    monkeypatch.setattr("weaveengine.bounded._finish_checkpoint", lambda *args: None)
    observer = SearchObserver(None, threading.Event(), None, 0, len(connections_before))
    observer.publish = Mock(side_effect=RuntimeError("publication failed") if publish_fails else None)
    if publish_fails:
        with pytest.raises(RuntimeError, match="publication failed"):
            observer(ctx, "commit")
    else:
        observer(ctx, "commit")
    assert removed == [split.wire_id]
    observer.publish.assert_called_once()
    assert connections_before == {w: (c.parent, c.layer, c.pieces, c.sites, c.src, c.dst) for w, c in ctx.conns.items()}
    np.testing.assert_equal(ctx.snapshot(), before)
    assert not ctx.unrouted
    assert all(layer.state.invariant_errors() == [] for layer in layers)


def test_early_goal_with_zero_optimization_preserves_enabled_teardrops(tmp_path):
    from weaveengine.io.dsn import write_dsn
    from weaveengine.session import route_design
    from weaveengine.settings import Settings
    path = tmp_path / "finished-checkpoint.dsn"
    write_dsn(board(), str(path))
    result, _, _ = route_design(str(path), Settings(fabrication_profile="original", global_selection=False,
                                              workers=1, connection_target=50,
                                              optimization_time_limit=0, teardrops=True, smooth_corners=True))
    assert result.stats["execution"]["search_stop_reason"] == "connection_target"
    assert result.stats["routed"] == 2 and result.stats["connections"] == 4
    assert result.teardrops and all(len(polys) == 2 for polys in result.teardrops.values())
    assert result.stats["final_drc_ok"] and result.stats["final_accepted"]
    assert all(item["stage"] != "optimize" for item in result.stats["execution"]["history"])


def _write_large_checkpoint(messages, ready):
    from weaveengine import parallel
    parallel._orphaned()
    payload = b"c" * (32 * 1024 * 1024)
    ready.set()
    messages.put(payload)


def _stress_checkpoint_transport():
    from weaveengine import parallel
    from weaveengine.bounded import _checkpoint_manager
    parallel._orphaned()
    ctx = multiprocessing.get_context("spawn")
    manager = _checkpoint_manager(ctx)
    try:
        messages = manager.Queue(maxsize=2)
        for delay in (.001, .02):
            ready = ctx.Event()
            writer = ctx.Process(target=_write_large_checkpoint, args=(messages, ready))
            writer.start()
            try:
                assert ready.wait(10), "large checkpoint writer did not start"
                time.sleep(delay)
                writer.terminate()  # may interrupt the middle of a large IPC frame
                writer.join(2)
                assert not writer.is_alive()
                messages.put("after-kill", timeout=1)
                item = messages.get(timeout=1)
                if item != "after-kill":  # the complete large item may have arrived before termination
                    assert len(item) == 32 * 1024 * 1024
                    item = messages.get(timeout=1)
                assert item == "after-kill"
                with pytest.raises(queue.Empty):
                    messages.get(timeout=.05)
            finally:
                if writer.is_alive():
                    writer.kill()
                    writer.join(2)
                writer.close()
    finally:
        manager.shutdown()


def test_killed_large_checkpoint_writer_cannot_corrupt_parent_queue():
    # A hard timeout surrounds the probe so a transport regression fails the
    # test instead of hanging the entire routing/test process.
    process = multiprocessing.get_context("spawn").Process(target=_stress_checkpoint_transport)
    process.start()
    try:
        process.join(25)
        assert not process.is_alive(), "checkpoint queue hung after a writer was killed"
        assert process.exitcode == 0
    finally:
        if process.is_alive():
            process.kill()
            process.join(2)
        process.close()
