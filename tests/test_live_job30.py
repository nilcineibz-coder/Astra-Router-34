"""The optional local observer never changes the MCP job's public result."""
import json
import multiprocessing
import threading
from types import SimpleNamespace

import pytest

from tests.test_easyeda_output import partial_project
from tests.test_mcp_jobs30 import settings
from weaveengine import accel, mcp_jobs30, session


def snapshot(**values):
    raw = dict(type="snapshot", variant=1, wires=[(0, 7, [(1., 2.), (2., 3.)])],
               open=[((0, 1), (1, 0))], vias=[(5., 6.)], rough=False, extra="private",
               overflow=8, routed=22, total=23, rounds=4)
    return dict(raw, **values)


def test_preview_is_finite_json_with_explicit_fields():
    frame = mcp_jobs30._preview(snapshot())
    assert frame == json.loads(json.dumps(frame, allow_nan=False))
    assert frame["rough"] and frame["routed"] == 22 and "extra" not in frame
    assert frame["wires"][0][2][0] == [1., 2.]
    with pytest.raises(ValueError):
        mcp_jobs30._preview(snapshot(vias=[(1., float("nan"))]))


def test_worker_throttles_pictures_and_keeps_validation_independent(tmp_path, monkeypatch):
    source = partial_project(tmp_path / "demo.eprj2")
    gate = SimpleNamespace(value=0)

    def route(board, config, *, events, cancel_event):
        events(snapshot(variant=9))
        gate.value = 1
        events(snapshot())
        events(snapshot(variant=8))
        events(dict(type="checkpoint", valid=1, total=2))
        return SimpleNamespace(violations=[1]), None, None

    monkeypatch.setattr(session, "route_design", route)
    monkeypatch.setattr(accel, "check", lambda: SimpleNamespace(compiled=True))
    receiver, sender = multiprocessing.Pipe(duplex=False)
    with receiver:
        mcp_jobs30._run(source, settings(), tmp_path, threading.Event(), sender, gate)
        assert receiver.recv()[0] == "progress"
        assert receiver.recv() == ("frame", mcp_jobs30._preview(snapshot()))
        assert receiver.recv() == ("progress", {"valid": 1, "total": 2})
        assert receiver.recv()[0] == "error"


def test_background_observer_replaces_old_frame_without_blocking_reader():
    calls = []
    entered, release, delivered = threading.Event(), threading.Event(), threading.Event()

    def on_live(status, frame):
        calls.append((status, frame))
        if len(calls) == 1:
            entered.set()
            release.wait(5)
            raise ValueError("optional viewer unavailable")
        delivered.set()

    feed = mcp_jobs30._LiveFeed(multiprocessing.get_context("spawn"), on_live, lambda: True)
    feed.thread.start()
    feed.update(dict(status="running"))
    assert entered.wait(3) and feed.enabled.value
    for i in range(4):
        feed.update(dict(status="running"), snapshot(rounds=i))
    feed.update(dict(status="running", valid=1))
    release.set()
    assert delivered.wait(3)
    assert calls[-1][0]["valid"] == 1 and calls[-1][1]["rounds"] == 3
    feed.update(dict(status="failed"))
    feed.thread.join(timeout=3)
    assert not feed.thread.is_alive() and calls[-1][1] is None


def test_closed_panel_suppresses_geometry_but_preserves_status():
    updates, sent = [], threading.Event()

    def on_live(state, frame):
        updates.append((state, frame))
        sent.set()

    feed = mcp_jobs30._LiveFeed(multiprocessing.get_context("spawn"), on_live, lambda: False)
    feed.thread.start()
    feed.update(dict(status="running", valid=1), snapshot())
    assert sent.wait(3) and not feed.enabled.value
    assert updates == [({"status": "running", "valid": 1}, None)]
    feed.update(dict(status="completed", valid=2))
    feed.thread.join(timeout=3)
    assert updates[-1] == ({"status": "completed", "valid": 2}, None)
    assert feed.callback is None and feed.wanted is None


def test_native_search_end_is_observed_without_poll(tmp_path):
    source = partial_project(tmp_path / "demo.eprj2")
    job = mcp_jobs30.RoutingJob(source, settings(), tmp_path / "work", 1, 1)
    receipts = []

    def observe(status, frame):
        receipts.append((status, frame, job.checkpoint is not None))
        if len(receipts) == 1:
            raise RuntimeError("viewer offline")

    job.on_live = observe
    job.want_live = lambda: True
    job.start()
    try:
        job._reader.join(75)
        assert len(receipts) >= 2
        progress, frame, ready = receipts[-1]
        assert progress["status"] == "completed" and ready and frame is None
        assert progress["valid"] == progress["total"] == 2
        assert not job._live.thread.is_alive()
        assert "wires" not in job.poll() and not job.checkpoint[1].violations
        assert any(r["valid"] == 1 for r, _, _ in receipts)
        assert any(f is not None and f["rough"] for _, f, _ in receipts)
    finally:
        job.close()
