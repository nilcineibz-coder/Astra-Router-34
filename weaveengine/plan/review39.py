"""Dispatch requests for the next page of the globally validated copper.

Every request has exactly the same objective, so one pending slot suffices.
Workers never exchange topology IDs, live maps or provisional geometry.
"""
from contextlib import contextmanager
from threading import Lock


BUSY = "in_progress"


class ReviewQueue39:
    """Owned by the controller's SyncManager. No lock spans a worker RPC."""

    def __init__(self):
        self._lock = Lock()
        self._generation = 0
        self._request = None
        self._lease = None
        self._submitted = False

    def request(self, source, variant, turn):
        with self._lock:
            if self._request is not None:
                return False
            self._request = source, variant, turn
            return True

    def claim(self, owner, workers, best):
        with self._lock:
            if self._request is None or not best or owner != max(workers, default=None):
                return None
            if self._lease is not None and (self._submitted or self._lease[1] in workers):
                return BUSY
            # A worker retired by the memory monitor may disappear without
            # running a finally block. An obsolete receipt cannot finish a
            # new owner's lease, even with the same valid connection count.
            source, requester, turn = self._request
            self._generation += 1
            self._lease = self._generation, owner, requester, turn, source != best
            return self._lease

    def submitted(self, lease):
        # A queued proposal survives the worker: the independent controller
        # always releases it in the same finally block that writes ack38.
        with self._lock:
            if self._lease == lease:
                self._submitted = True

    def finish(self, lease, retry=False):
        with self._lock:
            if lease is None or self._lease != lease:
                return False
            self._lease = None
            self._submitted = False
            if not retry:
                self._request = None
            return True


def request(ctx, runtime):
    queue = getattr(runtime, "review39", None)
    if queue is not None and queue.request(runtime.commands.get("fill_best"), ctx.variant, ctx.rounds):
        runtime.updates.append(dict(type="review39", action="requested",
                                    variant=ctx.variant, round=ctx.rounds))


def finish(runtime, lease, action, *, retry=False, gain=0):
    if runtime.review39.finish(lease, retry):
        serial, owner, requester, turn, rebased = lease
        runtime.updates.append(dict(type="review39", action=action, ticket=serial,
                                    variant=owner, requested_by=requester, requested_round=turn,
                                    rebased=rebased, retry=retry, valid_gain=gain))


class Page:
    def __init__(self, runtime, lease, best):
        self.runtime = runtime
        self.lease = lease
        self.best = best
        self.published = False
        self.visited = False

    def release(self):
        # A published candidate stays outstanding until the controller has
        # checked every constraint and decides whether to retain it.
        if not self.published:
            retry = not self.visited or self.runtime.commands.get("fill_best") != self.best
            finish(self.runtime, self.lease, "deferred" if retry else "no_candidate", retry=retry)


@contextmanager
def dispatch(live, parent, final):
    runtime = parent.runtime
    queue = getattr(runtime, "review39", None)
    if (final or queue is None or not getattr(live.options, "gestao39", False)
            or not getattr(live.options, "gestao38", False) or not live.options.regional_recovery):
        yield None
        return
    workers = list(runtime.workers.keys())
    if live.variant != max(workers, default=None):
        yield None
        return
    parent.check()
    best = runtime.commands.get("fill_best")
    lease = queue.claim(live.variant, workers, best)
    if lease is None or lease == BUSY:
        yield lease
        return
    page = Page(runtime, lease, best)
    try:
        yield page
    finally:
        page.release()
