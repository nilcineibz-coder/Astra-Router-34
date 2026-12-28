"""Process-level parallelism (design section 22).

The hot loops hold the GIL (and the compiled kernels are single-threaded per
call), so work is spread over *processes*. Workers are forked: they inherit the
maps and the current topological state copy-on-write, so only small task
arguments and results are pickled. A fork is a snapshot, so every batch gets
fresh workers.

Where fork is not available (Windows) a batch runs in this process: same
results, one core. Only the raced variants of a pass (``first_accepted``) are
spread over processes there, started afresh, each given a copy of what it
needs once: a variant is a whole pass, so the copy costs little beside it.
(WEAVEENGINE_START=spawn does the same where fork exists, to try it.)
"""
import multiprocessing
import os
import sys
import threading
import time
from contextlib import contextmanager

before_fork: list = []  # callables run before workers are forked (to stop helper threads: fork and threads do not mix)
_task = None     # (function, shared) of the batch being run; read by forked workers
_inside = False  # set in workers: no nested pools
_serial_depth = 0  # serial variants still copy routing state, but cannot open nested pools
_runtime = None
_deadline = None
_cancel = None


@contextmanager
def resource_scope(*, deadline=None, cancel=None, runtime=None):
    global _runtime, _deadline, _cancel
    previous = _runtime, _deadline, _cancel
    _runtime, _deadline, _cancel = runtime, deadline, cancel
    try:
        yield
    finally:
        _runtime, _deadline, _cancel = previous


def _check_resources():
    if (_runtime is not None and _runtime.commands.get("safety")
            or _deadline is not None and time.monotonic() >= _deadline
            or _cancel is not None and _cancel()):
        raise Stopped()


def allocation_failed(kind, requested_bytes, reason):
    from weaveengine.resources import ResourceLimit
    return ResourceLimit(dict(kind=kind, requested_bytes=requested_bytes, reasons=[reason]))


class Parked:
    """A large object kept in a file instead of memory, for spawned workers.

    The parent pickles it once and lets go of it; each worker loads its own
    copy from the file. Without fork (Windows) the parent otherwise keeps the
    whole routing in memory while the workers, each with a copy, do the work."""

    def __init__(self, path):
        self.path = path

    def load(self):
        import pickle
        with open(self.path, "rb") as stream:
            return pickle.load(stream)

    def remove(self):
        try:
            os.remove(self.path)
        except OSError:
            pass


def park(obj):
    """Writes ``obj`` to a private temporary file; returns a ``Parked`` handle."""
    import pickle
    import tempfile
    from weaveengine import cold
    handle, path = tempfile.mkstemp(prefix="weave-park-", suffix=".pkl", dir=cold.directory())
    try:
        with os.fdopen(handle, "wb") as stream:
            pickle.dump(obj, stream, protocol=5)
    except BaseException:
        os.remove(path)
        raise
    from weaveengine.cold import note_write
    note_write(path, "writepark")
    return Parked(path)


@contextmanager
def _serial_batch():
    global _serial_depth
    _serial_depth += 1
    try:
        yield
    finally:
        _serial_depth -= 1


def _serial_run(fn, shared, items):
    with _serial_batch():
        out = []
        for item in items:
            _check_resources()
            out.append(fn(shared, item))
        return out


def cpu_count() -> int:
    """Worker count: WEAVEENGINE_WORKERS if set, else the machine's cores (at most 6)."""
    env = os.environ.get("WEAVEENGINE_WORKERS")
    if env:
        return max(1, min(6, os.cpu_count() or 1, int(env)))
    return max(1, min(6, os.cpu_count() or 1))


def can_fork() -> bool:
    return (sys.platform != "win32" and "fork" in multiprocessing.get_all_start_methods()
            and os.environ.get("WEAVEENGINE_START") != "spawn")


def travels(fn) -> bool:
    """Whether the callable ``fn`` still works in a worker that was given a
    copy of it: the ``put`` of a multiprocessing queue, or an explicitly
    marked IPC adapter (its queue is handed to the worker as it starts).
    Anything else may not survive the copy."""
    import multiprocessing.queues
    return (isinstance(getattr(fn, "__self__", None), (multiprocessing.queues.SimpleQueue, multiprocessing.queues.Queue))
            or getattr(fn, "_weave_process_safe", False) is True)


def _call(item):
    fn, shared = _task
    return fn(shared, item)


def _call_numbered(numbered):
    """``_call`` for an item given with its place in the batch, which comes back with the result."""
    n, item = numbered
    return n, _call(item)


def _orphaned() -> None:
    """In a worker: ends it once the process that started it has gone. A worker
    can outlive it (the routing process cancelled while a sibling, killed, held
    the lock of the pool's queue) and would then wait on that lock for ever,
    holding pipes that keep its grandparent from exiting."""
    parent = multiprocessing.parent_process()
    if parent is None:
        return
    ppid = os.getppid()

    def watch():
        while True:
            parent.join(1.0)
            if not parent.is_alive() or os.getppid() != ppid:
                os._exit(1)

    threading.Thread(target=watch, daemon=True).start()


def _mark_worker():
    global _inside
    _inside = True
    _orphaned()


def _given(task):
    """Starts a worker that was not forked: it is given the task, as a copy."""
    global _task
    _task = task
    _mark_worker()


def run(fn, shared, items, workers: int | None = None, min_items: int = 2) -> list:
    """[fn(shared, item) for item in items], spread over forked workers.

    ``fn`` must be a module-level function. ``shared`` is whatever it needs
    (inherited, not pickled); items and results are pickled. Order is kept, and
    the result does not depend on the number of workers.
    """
    global _task
    items = list(items)
    if not items:
        return []
    workers = cpu_count() if workers is None else workers
    workers = min(workers, 6, os.cpu_count() or 1, len(items))
    possible = workers > 1 and len(items) >= min_items and not _inside and not _serial_depth and can_fork()
    if workers <= 1 or not possible:
        return _serial_run(fn, shared, items)
    for halt in before_fork:
        halt()
    _task = (fn, shared)
    try:
        ctx = multiprocessing.get_context("fork")
        chunk = max(1, len(items) // (workers * 4))
        with ctx.Pool(workers, initializer=_mark_worker) as pool:
            return _watch(pool, pool.map_async(_call, items, chunksize=chunk).get)
    except WorkerDied:  # the same work in this process: the same results, if slower
        return _serial_run(fn, shared, items)
    finally:
        _task = None


class WorkerDied(Exception):
    """A worker process ended while it held work (killed, out of memory, crashed)."""


POLL = 0.5  # s between looks at the workers while waiting for results


def _watch(pool, wait, seen: list | None = None):
    """``wait(timeout)`` until it returns, raising ``WorkerDied`` if one of the
    pool's workers has ended in the meantime. A pool replaces a worker that
    dies, but the work that worker held is lost and its result never comes:
    without this, the wait would never end. ``seen``: the workers watched by
    earlier waits on the same batch, to which this one adds its own; a worker
    that died while other results were still coming in has been replaced by
    the time the wait for its own result begins."""
    workers = list(pool._pool)
    if seen is not None:
        seen.extend(p for p in workers if p not in seen)
        workers = seen
    while True:
        _check_resources()
        try:
            return wait(POLL)
        except multiprocessing.TimeoutError:
            if any(p.exitcode not in (None, 0) for p in workers):
                raise WorkerDied from None


class Stopped(Exception):
    """Raised inside a worker whose result is no longer wanted."""


class VariantStop:
    def __init__(self, ctx, common):
        self.local = ctx.Event()
        self.common = common

    def is_set(self):
        return self.local.is_set() or (self.common is not None and self.common.is_set())


def _variant_process(send, fn, shared, item, signal, runtime, directory):
    from weaveengine import cold

    _mark_worker()
    context = shared[0]
    if context.search_observer is not None:
        context.search_observer.variant_stop = signal
    try:
        with cold.scope(directory), resource_scope(runtime=runtime):
            value = fn((*shared[:3], signal, *shared[4:]), item)
            if value is not None:
                value = cold.save(value, "variant-", folder=runtime.folder)
            send.send(("result", value))
    except Exception as error:
        send.send(("error", error))
    finally:
        send.close()


def _finish_variant(process, channel, signal):
    signal.local.set()
    process.join(timeout=.65)
    if process.is_alive():
        process.terminate()
        process.join(timeout=1)
    if process.is_alive():
        process.kill()
        process.join()
    channel.close()
    process.close()


def _measured_variants(fn, shared, items, accept, stop, arrived, runtime):
    """All chosen variants start once. Only the measured controller retires them."""
    from weaveengine import cold

    ctx = multiprocessing.get_context("spawn")
    active, done = {}, {}
    accepted = set()

    def finish(item):
        _finish_variant(*active.pop(item))
        runtime.end(item)

    try:
        for item in items:
            receive, send = ctx.Pipe(duplex=False)
            signal = VariantStop(ctx, stop)
            process = ctx.Process(target=_variant_process,
                                  args=(send, fn, shared, item, signal, runtime, cold.directory()))
            process.start()
            send.close()
            active[item] = (process, receive, signal)
            runtime.begin(item, process.pid)
            runtime.updates.append(dict(type="variant_memory", action="opened", variant=item,
                                        at=time.time(), pid=process.pid, active=len(active)))
        runtime.commands["ready"] = True
        while active:
            _check_resources()
            victim = runtime.commands.get("retire")
            if victim in active and len(active) > 1:
                finish(victim)
                runtime.updates.append(dict(type="variant_memory", action="retired", variant=victim,
                                            at=time.time(), active=len(active)))
            if victim is not None:
                runtime.commands.pop("retire", None)
            for item, (process, channel, signal) in list(active.items()):
                if not channel.poll(0) and process.is_alive():
                    continue
                try:
                    tag, value = channel.recv() if channel.poll(0) else ("error", WorkerDied())
                except EOFError:
                    tag, value = "error", WorkerDied()
                finish(item)
                if tag == "error":
                    from weaveengine.resources import ResourceLimit
                    if isinstance(value, (ResourceLimit, MemoryError)) and active:
                        runtime.updates.append(dict(type="variant_memory", action="allocation_failed",
                                                    variant=item, at=time.time(), reason=str(value)))
                        continue
                    raise value
                if value is not None:
                    payload = value.load()
                    if arrived is not None:
                        arrived(payload)
                    if accept(payload):
                        accepted.add(item)
                    done[item] = value
                    del payload
            if accepted and not any(i < min(accepted) for i in active):
                break
            if active:
                time.sleep(.05)
        first = min(accepted) if accepted else None
        return [done[i].load() for i in items if i in done and (first is None or i <= first)]
    finally:
        for item in list(active):
            finish(item)


def first_accepted(fn, shared, items, accept, workers=None, stop=None, arrived=None):
    """Run a portfolio under the physical-memory controller in bounded search."""
    items = list(items)
    if _runtime is not None and not _inside and not _serial_depth and len(items) > 1:
        return _measured_variants(fn, shared, items, accept, stop, arrived, _runtime)
    return _first_accepted_once(fn, shared, items, accept, workers, stop, arrived)


def _first_accepted_once(fn, shared, items, accept, workers: int | None = None, stop=None, arrived=None, compact=False) -> list:
    """Like ``run``, but stops at the first item, in order, whose result
    ``accept`` approves, and returns the results up to and including it (all of
    them if none is accepted). Later items are abandoned. Because results are
    taken in item order, what is returned does not depend on which worker
    happens to finish first.

    ``arrived``, if given, is called in this process with each result as soon
    as it comes, in the order they finish (not in item order): to save the best
    so far as it goes. It may see a result of an item after the accepted one.

    ``stop``, if given, is an event the abandoned workers can see (create it
    with ``stop_flag()`` and put it in ``shared``): it is set once a result is
    accepted, and they are given a few seconds to notice and return on their
    own before being terminated. A worker killed in the middle of writing to a
    shared pipe would leave it locked, so this matters when workers send events.
    """
    global _task
    items = list(items)
    if not items:
        return []
    workers = min(cpu_count() if workers is None else workers, 6, os.cpu_count() or 1, len(items))
    possible = workers > 1 and not _inside and not _serial_depth
    if workers <= 1 or not possible:
        return _in_order(fn, shared, items, accept, arrived, compact=compact)
    fork = can_fork()
    if fork:
        for halt in before_fork:
            halt()
        _task = (fn, shared)
    try:
        if fork:
            ctx = multiprocessing.get_context("fork")
            pool = ctx.Pool(workers, initializer=_mark_worker)
        else:
            pool = multiprocessing.get_context("spawn").Pool(workers, initializer=_given,
                                                                initargs=((fn, shared),))
        out, waiting, seen = [], {}, []
        with pool:
            # Taken as they finish, kept in order: the decision is made in item order.
            results = pool.imap_unordered(_call_numbered, list(enumerate(items)))
            for _ in items:
                n, result = _watch(pool, results.next, seen)
                if arrived is not None:
                    arrived(result)
                if compact:
                    result = (result[0], bool(accept(result)))
                waiting[n] = result
                while len(out) in waiting:
                    out.append(waiting.pop(len(out)))
                    if (out[-1][1] if compact else accept(out[-1])):
                        break
                if out and (out[-1][1] if compact else accept(out[-1])):
                    if stop is not None:
                        stop.set()
                        pool.close()
                        deadline = time.time() + 6.0
                        while time.time() < deadline and any(p.is_alive() and p.exitcode is None for p in pool._pool) \
                                and pool._cache:
                            time.sleep(0.02)
                    pool.terminate()
                    break
        return out
    except WorkerDied:  # in this process, in order, as without workers
        return _in_order(fn, shared, items, accept, arrived, compact=compact)
    finally:
        _task = None


def _in_order(fn, shared, items, accept, arrived, compact=False) -> list:
    """``first_accepted`` in this process: one item after another."""
    out = []
    for item in items:
        _check_resources()
        with _serial_batch():
            out.append(fn(shared, item))
        if arrived is not None:
            arrived(out[-1])
        accepted = accept(out[-1])
        if compact:
            out[-1] = (out[-1][0], bool(accepted))
        if accepted:
            break
    return out


def stop_flag():
    """An event the workers of ``first_accepted`` share with their parent."""
    return multiprocessing.get_context("fork" if can_fork() and _runtime is None else "spawn").Event()
