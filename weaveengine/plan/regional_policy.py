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
        self.tried = {}
        self.rounds = 0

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
        gains = [self._point(ctx, w) for w in validated - self.validated if w in ctx.conns]
        self.validated = validated
        pending = {}
        for w in ctx.unrouted:
            hint = ctx._regional_hints.get(w)
            signature = hint.signature if hint is not None else None
            old, same, total = self.rows.get(w, (signature, 0, 0))
            if gains and any(dist(p, self._point(ctx, w)) <= FOCUS_RADIUS for p in gains):
                same, total = 0, 0
            else:
                same, total = (same + 1 if old == signature else 1), total + 1
            pending[w] = signature, same, total
        self.rows = pending

    def due(self, options):
        return {w for w, (_, same, total) in self.rows.items()
                if same >= options.regional_same_rounds or total >= options.regional_changed_rounds}

    def mark(self, wire, signature):
        block, _, _ = self.rows.get(wire, (None, 0, 0))
        self.rows[wire] = block, 0, 0
        self.tried[wire] = signature
