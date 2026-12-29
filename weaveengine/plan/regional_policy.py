"""Round counters and elapsed-time reporting for regional negotiation."""
from hashlib import blake2b
from math import dist
from threading import Lock
from time import monotonic

from shapely import normalize, set_precision
from shapely.geometry import LineString, box

from weaveengine.plan.regional import FOCUS_RADIUS


class NegotiationTime:
    """Report wall time spent negotiating after local recovery first runs."""

    def __init__(self, clock=monotonic):
        self.clock = clock
        self.workers = set()
        self.enabled = self.paused = False
        self.lease = None
        self.elapsed = 0.0
        self.last = clock()
        self.lock = Lock()

    def _sample(self):
        now = self.clock()
        if self.paused and self.lease is not None and now >= self.lease[1]:
            self.last = max(self.last, self.lease[1])
            self.paused = False
            self.lease = None
        if self.enabled and not self.paused and self.workers:
            self.elapsed += now - self.last
        self.last = now

    def worker(self, pid, active):
        with self.lock:
            self._sample()
            (self.workers.add if active else self.workers.discard)(pid)

    def pause(self, value, started=False, lease=None):
        with self.lock:
            self._sample()
            self.paused = value
            self.lease = lease if value else None
            self.enabled |= started

    def seconds(self):
        with self.lock:
            self._sample()
            return self.elapsed


def material(result, bounds):
    """Remember the copper present when an unsuccessful window was tried."""
    window = box(*bounds).buffer(result.board.rules.inflation)
    tracks = []
    for w, points in result.polylines.items():
        line = LineString(points)
        if window.intersects(line):
            copper = normalize(set_precision(window.intersection(line), .0001)).wkb
            tracks.append((result.wire_net[w], result.wire_layer[w], copper))
    vias = ((v.net_id, tuple(round(x, 4) for x in v.centre), v.radius, v.drill, tuple(sorted(v.layers or ())))
            for v in result.vias if window.intersects(v.shape))
    return blake2b(repr((tuple(round(x, 3) for x in bounds), sorted(tracks), sorted(vias, key=repr))).encode(),
                   digest_size=16).digest()


class Stalls:
    def __init__(self):
        self.rows = {}
        self.validated = set()
        self._tried = {}
        self._push_tried = {}
        self.early40 = set()
        self._last_push = 0
        self.rounds = 0

    @property
    def tried(self):
        # An early shove on unchanged copper must not mask a later full
        # recovery (which can also reroute, change layers and retry fanout).
        return self._push_tried if self.early40 else self._tried

    @staticmethod
    def _point(ctx, wire):
        hint = ctx._regional_hints.get(wire)
        if hint is not None:
            return hint.point
        conn = ctx.conns[wire]
        a, b = ctx.pad_centre(conn.src), ctx.pad_centre(conn.dst)
        return tuple((x+y)/2 for x, y in zip(a, b))

    def step(self, ctx, validated):
        self.rounds += 1
        self.due39 = set()
        self.early40.clear()
        if getattr(getattr(ctx, "options", None), "gestao39", False):
            from weaveengine.plan.conflicts39 import targets
            self.due39 = targets(ctx)
        gains = [self._point(ctx, w) for w in validated - self.validated if w in ctx.conns]
        self.validated = validated
        pending = {}
        for w in ctx.unrouted:
            hint = ctx._regional_hints.get(w)
            signature = hint.signature if hint is not None else None
            old, same, total = self.rows.get(w, (signature, 0, 0))
            if gains and any(dist(p, self._point(ctx, w)) <= FOCUS_RADIUS for p in gains):
                same, total = 0, 0
                self.due39.discard(w)
            else:
                same, total = (same + 1 if old == signature else 1), total + 1
            pending[w] = signature, same, total
        self.rows = pending
        opts = getattr(ctx, "options", None)
        if (getattr(opts, "gestao40", False) and opts.regional_recovery
                and opts.geometria_incremental and ctx.board.native_easyeda
                and self.rounds - self._last_push >= 2 and not self.due(opts)):
            # The checkpoint observer consults due() *before* the next
            # rip-up. Only request a short push there if no normal recovery
            # is pending. Require a recent observation, not just an old hint.
            repeat = getattr(ctx, "_repeats39", {})
            self.early40 = {w for w, (_, _, total) in pending.items()
                            if total >= 2 and repeat.get(w, 0) >= 2
                            and w in ctx._regional_hints and w not in validated}
            if self.early40:
                self._last_push = self.rounds

    def due(self, options):
        return self.early40 | getattr(self, "due39", set()) | {w for w, (_, same, total) in self.rows.items()
                if same >= options.regional_same_rounds or total >= options.regional_changed_rounds}

    def mark(self, wire, signature):
        if wire in self.early40:
            self.early40.discard(wire)
            self._push_tried[wire] = signature
            return
        getattr(self, "due39", set()).discard(wire)
        block, _, _ = self.rows.get(wire, (None, 0, 0))
        self.rows[wire] = block, 0, 0
        self._tried[wire] = signature
