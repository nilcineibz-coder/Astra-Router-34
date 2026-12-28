import multiprocessing
import os
import pickle
import time
from types import SimpleNamespace
import queue
import threading

import pytest

from weaveengine.filelock import FileLock
from weaveengine.bounded import SearchObserver


def _contend(path, events, barrier):
    lock = FileLock(path)
    barrier.wait(timeout=25)
    end = time.monotonic() + 3
    while time.monotonic() < end:
        if lock.try_acquire():
            try:
                with open(events, "a", encoding="ascii", buffering=1) as log:
                    print("entrou", os.getpid(), time.monotonic_ns(), file=log)
                    time.sleep(.05)
                    print("saiu", os.getpid(), time.monotonic_ns(), file=log)
            finally:
                lock.release()
        time.sleep(.005)


def _die_locked(path):
    lock = FileLock(path)
    if lock.try_acquire():
        os._exit(17)
    os._exit(18)


def test_same_path(tmp_path):
    a, b = (FileLock(tmp_path / "checkpoint") for _ in range(2))
    assert a.try_acquire() and not b.try_acquire()
    a.release()
    assert b.try_acquire()
    b.release()


def test_spawn_mutual_exclusion(tmp_path):
    spawn = multiprocessing.get_context("spawn")
    barrier = spawn.Barrier(4)
    log = tmp_path / "intervals.txt"
    workers = [spawn.Process(target=_contend, args=(tmp_path / "lock", log, barrier)) for _ in range(3)]
    for p in workers:
        p.start()
    try:
        barrier.wait(timeout=25)
        for p in workers:
            p.join(15)
            assert p.exitcode == 0
    finally:
        for p in workers:
            if p.is_alive():
                p.terminate()
            p.join(5)
    active = None
    pids = set()
    previous = 0
    for line in log.read_text().splitlines():
        action, pid, stamp = line.split()
        assert previous <= int(stamp)
        previous = int(stamp)
        if action == "entrou":
            assert active is None
            active = int(pid)
            pids.add(active)
        else:
            assert action == "saiu" and active == int(pid)
            active = None
    assert active is None and pids == {p.pid for p in workers}


def test_released_by_os_on_death(tmp_path):
    path = tmp_path / "lock"
    p = multiprocessing.get_context("spawn").Process(target=_die_locked, args=(path,))
    p.start()
    p.join(20)
    assert p.exitcode == 17
    lock = FileLock(path)
    assert lock.try_acquire()
    lock.release()


def test_pickle_excludes_descriptor(tmp_path):
    lock = FileLock(tmp_path / "lock")
    assert lock.try_acquire()
    other = pickle.loads(pickle.dumps(lock))
    assert other._fd is None and other.path == lock.path and not other.try_acquire()
    lock.release()
    assert other.try_acquire()
    other.release()


@pytest.mark.parametrize("phase", ["commit", "finished"])
def test_observer_skips_contended_checkpoint(tmp_path, phase):
    guard = FileLock(tmp_path / "lock")
    assert guard.try_acquire()
    observer = SearchObserver(queue.Queue(), threading.Event(), None, 0, 0)
    observer.checkpoint_lock = FileLock(guard.path)
    observer.last_probe = time.monotonic()
    ctx = SimpleNamespace(layers=[], conns={}, variant=1)
    try:
        observer(ctx, phase)
    finally:
        guard.release()
    assert observer.skipped == 1 and observer.checkpoints == 0


def test_acquisition_error_is_reported_once_and_skips(tmp_path, monkeypatch):
    import weaveengine.bounded as bounded
    monkeypatch.setattr(bounded, "_lock_error_pid", None)
    messages = queue.Queue()
    observer = SearchObserver(messages, threading.Event(), None, 0, 0)
    observer.checkpoint_lock = FileLock(tmp_path / "missing" / "lock")
    observer.last_probe = time.monotonic()
    ctx = SimpleNamespace(layers=[], conns={}, variant=2)
    observer(ctx, "commit")
    observer(ctx, "finished")
    kind, payload = messages.get_nowait()
    event = pickle.loads(payload)
    assert kind == "event" and event["type"] == "checkpoint_lock_error"
    assert (event["pid"], event["variant"], event["phase"]) == (os.getpid(), 2, "commit")
    assert event["exception"] == "FileNotFoundError" and event["traceback"]
    assert messages.empty() and observer.skipped == 2 and observer.checkpoints == 0



def test_snapshot_error_releases_lock(tmp_path):
    def cannot_snapshot():
        raise RuntimeError("snapshot failed")

    observer = SearchObserver(queue.Queue(), threading.Event(), None, 0, 0)
    observer.checkpoint_lock = FileLock(tmp_path / "lock")
    observer.last_probe = time.monotonic()
    ctx = SimpleNamespace(layers=[], conns={}, variant=0, snapshot=cannot_snapshot)
    with pytest.raises(RuntimeError, match="snapshot failed"):
        observer(ctx, "finished")
    second = FileLock(tmp_path / "lock")
    assert second.try_acquire()
    second.release()
