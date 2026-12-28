import json
import os
import time
from types import SimpleNamespace

import numpy as np
import pytest

from weaveengine import bounded, cold
from weaveengine.board import Pad
from weaveengine.execution import RunControl, RunLimits
from weaveengine.memory_control import Pressure
from weaveengine.resources import MemoryInfo
from weaveengine.router import Result
from weaveengine.settings import Settings
from tests.test_bounded_routing import board


def used(percent):
    return MemoryInfo(100_000, 1000 * (100 - percent), "test")


def test_worst_validated_result_retires_with_round_and_time_cooldown():
    pressure = Pressure()
    scores = {0: (10, 0, -12), 1: (9, -1, -10), 2: (9, -1, -11)}
    assert pressure.update(used(86), 0, {0: 5, 1: 3, 2: 0}, scores)[:2] == ("reduce", 2)
    assert pressure.update(used(90), 1, {0: 5, 1: 3, 2: 0}, scores) is None
    assert pressure.update(used(90), 2, {0: 5, 1: 3}, scores) is None
    assert pressure.update(used(90), 60, {0: 6, 1: 4}, scores) is None
    assert pressure.update(used(90), 61, {0: 7, 1: 4}, scores)[:2] == ("reduce", 1)
    assert pressure.update(used(90), 62, {0: 7}, scores) is None
    assert pressure.update(used(90), 123, {0: 7}, scores) is None


def test_single_worker_trim_then_spill_then_safe_stop():
    policy = Pressure()
    workers = {0: 3}
    assert policy.update(used(90), 0, workers, {}) is None
    assert policy.update(used(96), 1, workers, {})[:2] == ("trim", 0)
    assert policy.update(used(96), 1.5, workers, {}) is None
    assert policy.update(used(97), 2, workers, {}, trimmed=False) is None
    assert policy.update(used(97), 2, workers, {})[:2] == ("spill", 0)
    assert policy.update(used(97), 3, workers, {}) is None
    assert policy.update(used(100), 4, workers, {}) == ("safety", None, "physical_limit")
    assert policy.update(used(100), 5, workers, {}) is None


def test_single_worker_actually_clears_caches_before_mapping(tmp_path):
    import queue
    import threading

    observer = bounded.SearchObserver(queue.Queue(), threading.Event(), None, 0, 0)
    observer.last_probe = time.monotonic()
    observer.runtime = SimpleNamespace(commands={0: "trim"}, updates=[], folder=tmp_path)
    state = SimpleNamespace(_relaxed={"wire": object()})
    table = SimpleNamespace(g=np.arange(20_000), reach=SimpleNamespace())
    ctx = SimpleNamespace(variant=0, layers=[SimpleNamespace(state=state, pmap=SimpleNamespace(_kernel_tables=table))])
    observer(ctx, "candidates")
    assert not hasattr(state, "_relaxed") and not hasattr(table, "reach")
    assert observer.runtime.commands["trimmed"] and not isinstance(table.g, np.memmap)
    observer.runtime.commands[0] = "spill"
    observer.next_memory_poll = 0
    observer(ctx, "candidates")
    assert isinstance(table.g, np.memmap)
    assert observer.runtime.updates[-1]["bytes_written"] == table.g.nbytes
    table.g._mmap.close()


def test_windows_commit_limit_is_independent_of_physical_memory():
    info = MemoryInfo(100_000, 50_000, "test", 98_000, 100_000)
    assert Pressure().update(info, 0, {0: 2}, {}) == ("safety", None, "windows_commit_limit")


def test_pressure_index_is_evicted_and_rebuilt_for_queried_layers_only():
    import queue
    import threading

    from weaveengine.plan.context import Connection
    from weaveengine.plan.pressure import _own_demand

    observer = bounded.SearchObserver(queue.Queue(), threading.Event(), None, 0, 0)
    observer.last_probe = time.monotonic()
    observer.runtime = SimpleNamespace(commands={0: "trim"}, updates=[])
    wires = {i: Connection(i, 7, i, i + 1, layers=(0, 1),
                           demand_gates={0: frozenset({i, i + 64}), 1: frozenset({i})})
             for i in range(1, 180)}
    layers = [SimpleNamespace(state=SimpleNamespace(), pmap=SimpleNamespace()) for _ in range(2)]
    ctx = SimpleNamespace(variant=0, layers=layers, conns=wires, unrouted=set(wires))
    gates = {1, 65, 129}
    before = _own_demand(ctx, 7, 0, gates)
    assert before == {1: .5, 65: 1., 129: 1.}
    assert _own_demand(ctx, 7, 1, gates)
    assert set(ctx._pressure_demand_index[1]) == {(7, 0), (7, 1)}

    observer(ctx, "candidates")
    assert not hasattr(ctx, "_pressure_demand_index")
    assert _own_demand(ctx, 7, 0, gates) == before
    assert set(ctx._pressure_demand_index[1]) == {(7, 0)}
    ctx.unrouted.remove(65)
    assert _own_demand(ctx, 7, 0, gates) == {1: .5, 65: .5, 129: .5}


def test_disk_workspace_round_trips_live_buffers(tmp_path):
    expected = np.arange(20_000, dtype=np.int32).reshape(10_000, 2)
    tables = SimpleNamespace(tr=expected.copy())
    layer = SimpleNamespace(pmap=SimpleNamespace(_kernel_tables=tables))
    assert cold.spill_workspace([layer], tmp_path) == expected.nbytes
    assert isinstance(tables.tr, np.memmap)
    np.testing.assert_array_equal(tables.tr, expected)
    tables.tr[5, 1] = -5
    assert cold.spill_workspace([layer], tmp_path) == 0
    assert tables.tr[5, 1] == -5
    tables.tr._mmap.close()


def test_old_settings_warn_and_preserve_operator_choice(tmp_path):
    path = tmp_path / "old.json"
    path.write_text(json.dumps(dict(workers=3, memory_adaptive=False, memory_limit_mb=1,
                                    memory_spill=False, limitar_variantes_memoria=True)), encoding="utf-8")
    with pytest.warns(UserWarning, match="limitar_variantes_memoria"):
        settings = Settings.load(path)
    assert settings.workers == settings.options().portfolio == 3
    settings.validate()
    settings.save(path)
    assert not json.loads(path.read_text(encoding="utf-8")).keys() & {
        "memory_adaptive", "memory_limit_mb", "memory_spill", "limitar_variantes_memoria",
    }


def _publisher(pcb, kwargs, messages, stop, deadline, target, total, directory, runtime, ack, lock):
    """Give each fictitious worker one parent-validated result."""
    runtime.begin(0, os.getpid())
    runtime.begin(1, os.getpid())
    runtime.commands["ready"] = True
    from weaveengine.bounded import SearchObserver

    observer = SearchObserver(messages, stop, deadline, target, total, ack)
    observer.runtime = runtime
    for index in (0, 1):
        vias = [Pad.circle(99, 20, 8, .25, 0, is_via=True)] if index else []
        line = [(3, 5), (15, 6), (27, 5)] if not index else [(3, 5), (27, 5)]
        result = Result(pcb, [], {}, {0: line}, {0: 0}, {0: 0}, [], [], vias=vias,
                        stats={"search_variant": index}, wire_pads={0: (0, 1)})
        observer.publish(result)
    while not stop.is_set():
        if runtime.commands.get("retire") == 0:
            runtime.end(0)
            break
        time.sleep(.01)
    stop.wait(10)


def test_safety_returns_last_validated_checkpoint_of_a_retired_worker(monkeypatch):
    seen = []

    def simulated(runtime, scores, policy, finished, events):
        while not finished.wait(.02):
            if len(scores) != 2:
                continue
            from pathlib import Path
            assert Path(scores[0][1]).is_file()
            decision = policy.update(used(86), 0, {0: 0, 1: 0},
                                     {index: record[0] for index, record in scores.items()})
            assert decision[:2] == ("reduce", 0)
            runtime.commands["retire"] = 0
            while 0 in runtime.workers and not finished.wait(.02):
                pass
            decision = policy.update(used(100), 1, {1: 0}, {})
            runtime.commands["safety"] = decision[2]
            return

    monkeypatch.setattr(bounded, "_worker", _publisher)
    monkeypatch.setattr(bounded, "monitor", simulated)
    control = RunControl(RunLimits(15, 100, 10))
    result = bounded.route_bounded(board(), control, lambda _: True, workers=2, events=seen.append)
    assert result.stats["memory_safety"] and control.reason == "memory_safety"
    assert control.stage == "validate"
    assert result.stats["search_variant"] == 0
    assert result.stats["routed"] == 1
