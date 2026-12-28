"""MCP jobs use native, synthetic EasyEDA projects and the real phased executor."""
import json
import multiprocessing
import threading
from pathlib import Path
from types import SimpleNamespace

import pytest

from tests.test_easyeda_copper_roundtrip import project
from tests.test_easyeda_output import partial_project
from weaveengine import accel, mcp_jobs30, session
from weaveengine.io.easyeda_output import save_routing
from weaveengine.io.easyeda_routing import ProjectBoard
from weaveengine.mcp_jobs30 import RoutingJob
from weaveengine.settings import Settings


def settings():
    return Settings(core_backend="rust", workers=2, global_selection=False,
                    fabrication_profile="original", teardrops=False, smooth_corners=False,
                    optimization_time_limit=3, search_time_limit=20, seed=7)


@pytest.mark.parametrize("portable", [False, True])
def test_route_without_client_poll_and_export(tmp_path, portable):
    source = project(tmp_path, portable)
    original = Path(source).read_bytes()
    source.study_folder = str(tmp_path / "gui")
    gui = Path(source.study_folder) / "checkpoint"
    gui.mkdir(parents=True)
    current = gui / "index.sqlite"
    current.write_bytes(b"untouched")
    config = settings()
    job = RoutingJob(source, config, tmp_path / "run", minutes=1, workers=1)
    assert job.checkpoint is None
    job.start()
    try:
        config.seed = 8
        job._reader.join(timeout=75)  # no poll calls while the worker is running
        state = job.poll()
        assert state["status"] == "completed", state
        assert state["best"] == state["valid"] == state["total"] == 2
        assert len(json.dumps(state, allow_nan=False)) < 1024
        assert not state["cancelled"]
        state.clear()
        job.stop()
        assert job.poll()["status"] == "completed"
        with pytest.raises(RuntimeError):
            job.start()
        _, result, used, _ = job.checkpoint
        assert result.kept is None and result.stats["final_drc_ok"] and result.stats["final_accepted"]
        assert (used.workers, used.search_time_limit, used.optimization_time_limit, used.seed) == (1, 1, 0, 7)
        assert (config.workers, config.search_time_limit, config.optimization_time_limit) == (2, 20, 3)
        target = tmp_path / ("out" + Path(source).suffix)
        assert save_routing(source, target, job.checkpoint).uid == source.uid
        assert Path(source).read_bytes() == original
        assert not (tmp_path / "WeaveEngine_execucoes").exists()
        assert current.read_bytes() == b"untouched"
    finally:
        job.close()
        job.close()


def test_stop_and_close_validate_fixed_copper_and_reap_worker(tmp_path):
    source = partial_project(tmp_path / "input.eprj2")
    job = RoutingJob(source, settings(), tmp_path, 1, 1, 2)
    job.start()
    pid = job._process.pid
    try:
        job.stop()
        assert job.poll()["status"] in ("stopping", "completed")
    finally:
        job.close()
    state = job.poll()
    assert state["status"] == "completed" and state["cancelled"], state
    assert (state["valid"], state["total"]) == (1, 2)
    assert job.checkpoint[1].stats["final_accepted"]
    assert pid not in {p.pid for p in multiprocessing.active_children()}


def test_revision_change_is_terminal_and_cannot_publish(tmp_path):
    source = partial_project(tmp_path / "secret.eprj2")
    source.revision = "other"
    job = RoutingJob(source, settings(), tmp_path, 1, 1)
    job.start()
    try:
        job._reader.join(timeout=30)
        state = job.poll()
        assert state["status"] == "failed" and job.checkpoint is None
        assert "secret" not in json.dumps(state)
    finally:
        job.close()


@pytest.mark.parametrize("drc,accepted,violations", [(False, True, []), (True, False, []), (True, True, [1])])
def test_refused_result_never_becomes_checkpoint(tmp_path, monkeypatch, drc, accepted, violations):
    source = partial_project(tmp_path / "in.eprj2")

    def route(board, config, *, events, cancel_event):
        assert board != source and board.uid == source.uid and board.revision == source.revision
        events(dict(type="snapshot", routed=9, total=9, wires=object()))
        events(dict(type="checkpoint", valid=1, total=2, result=object()))
        events(dict(type="search_operation", operation="x" * 10000, action="started", payload=object()))
        result = SimpleNamespace(stats=dict(final_drc_ok=drc, final_accepted=accepted), violations=violations)
        return result, None, None

    monkeypatch.setattr(session, "route_design", route)
    monkeypatch.setattr(accel, "check", lambda: SimpleNamespace(compiled=True))
    receiver, sender = multiprocessing.Pipe(duplex=False)
    with receiver:
        mcp_jobs30._run(source, settings(), tmp_path, threading.Event(), sender)
        assert receiver.recv() == ("progress", {"compiled": True})
        assert receiver.recv() == ("progress", {"valid": 1, "total": 2})
        assert receiver.recv() == ("progress", {"operation": "x" * 80, "action": "started"})
        assert receiver.recv()[0] == "error"
        with pytest.raises(EOFError):
            receiver.recv()


@pytest.mark.parametrize("minutes,workers,optimize", [
    (0, 1, 0), (True, 1, 0), (1, 7, 0), (1, True, 0), (1, 1, -1), (1, 1, 0.5)
])
def test_bounds(tmp_path, minutes, workers, optimize):
    source = ProjectBoard.select(str(tmp_path / "in.eprj2"), "board", "head")
    with pytest.raises(ValueError):
        RoutingJob(source, settings(), tmp_path, minutes, workers, optimize)


def test_reject_raw_path_redo_and_ignored_keepouts(tmp_path):
    raw = str(tmp_path / "in.eprj2")
    source = ProjectBoard.select(raw, "pcb", "rev")
    for candidate in (raw, ProjectBoard.select(raw, "pcb", "rev", redo=True)):
        with pytest.raises(ValueError):
            RoutingJob(candidate, settings(), tmp_path, 1, 1)
    config = settings()
    config.ignore_keepouts = True
    with pytest.raises(ValueError):
        RoutingJob(source, config, tmp_path, 1, 1)
