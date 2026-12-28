"""Topology and validation callbacks for the Rust displacement search."""
from weaveengine.execution import verified_connectivity
from weaveengine.plan.path import find, place
from weaveengine.plan.regional import improves, plane_witnesses_match
from weaveengine.plan.signal_bridge import retained_contacts
from weaveengine.topo.effort import SearchDeferred, search_effort


class CascadeAdapter:
    def __init__(self, ctx):
        self.ctx = ctx
        self.snapshot = None
        self.groups = None
        self.proposed = None

    def expired(self):
        if self.ctx.search_observer is not None:
            self.ctx.search_observer.check()
        return self.ctx.late()

    def begin(self, owners):
        self.snapshot = self.ctx.snapshot()
        self.flags = {wire: (conn.fails, conn.dead, conn.search_deferred, conn.ordering_failed)
                      for wire, conn in self.ctx.conns.items() if conn.parent is None}
        for owner in owners:
            self.ctx.rip(owner)
        self.ctx.rebuild_barrier()

    def rollback(self):
        if self.snapshot is None:
            return
        self.ctx.restore(self.snapshot)
        for wire, flags in self.flags.items():
            conn = self.ctx.conns[wire]
            conn.fails, conn.dead, conn.search_deferred, conn.ordering_failed = flags
        self.snapshot = self.proposed = None

    def place(self, wire, penalty):
        conn = self.ctx.conns[wire]
        try:
            with search_effort(self.ctx.options.search_expansions):
                path = find(self.ctx, conn, hard_cap=True, congestion=False, penalty=penalty)
                return place(self.ctx, conn, path, hard_cap=True, congestion=False)
        except SearchDeferred:
            self.ctx.work_metrics["deferred_searches"] += 1
            return False

    def alternate(self, wire, penalty):
        conn = self.ctx.conns[wire]
        try:
            with search_effort(self.ctx.options.search_expansions):
                path = find(self.ctx, conn, hard_cap=True, congestion=False,
                            through=False, penalty=penalty, via_cost=self.ctx.params.via_cost * 0.5)
                return place(self.ctx, conn, path, hard_cap=True, congestion=False, through=False)
        except SearchDeferred:
            self.ctx.work_metrics["deferred_searches"] += 1
            return False

    def blockers(self, wire, penalty):
        from weaveengine.plan.ripup import _passage_owners
        try:
            with search_effort(self.ctx.options.search_expansions):
                path = find(self.ctx, self.ctx.conns[wire], mode="relaxed", congestion=False, penalty=penalty)
        except SearchDeferred:
            self.ctx.work_metrics["deferred_searches"] += 1
            return [], set()
        if path is None:
            return [], set()
        return (_passage_owners(self.ctx, wire, path),
                {(route.layer, gate) for route in path.routes for gate in route.gates})

    def geometry(self):
        from weaveengine.router import _draft, _realize
        return _draft(self.ctx, *_realize(self.ctx))

    def validate(self, target):
        if self.expired() or target in self.ctx.unrouted:
            return False
        if any(layer.state.overflowed_gates() for layer in self.ctx.layers):
            return False
        result = self.geometry()
        if result.violations:
            return False
        self.proposed = verified_connectivity(result)
        return (improves(self.groups, self.proposed)
                and retained_contacts(result, self.proposed)
                and plane_witnesses_match(result, self.proposed)
                and not self.expired())

    def accept(self):
        self.groups = self.proposed
        self.snapshot = self.proposed = None
        self.ctx.rebuild_barrier()


def recover(ctx, hold):
    try:
        from weaveengine._core import recover_cascade
    except ImportError as error:
        raise RuntimeError("A recuperação em cascata requer a extensão Rust atualizada.") from error
    from weaveengine.plan.ripup import _retirement_inputs

    def exits(conn, pad):
        return sum(len(layer.pmap.pad_edges.get(pad, ())) for layer in ctx.layers
                   if ctx.board.can_route(conn.net_id, layer.index))

    adapter = CascadeAdapter(ctx)
    roots = {wire: conn for wire, conn in ctx.conns.items() if conn.parent is None}
    access = [(wire, exits(conn, conn.src), exits(conn, conn.dst)) for wire, conn in roots.items()]
    _, protected = _retirement_inputs(ctx, roots)
    try:
        # Straightening terminals for the reference can edit the topology.
        adapter.begin([])
        adapter.groups = verified_connectivity(adapter.geometry())
        adapter.rollback()
        attempts, accepted, depth = recover_cascade(
            adapter, access, set(ctx.unrouted), protected | set(hold), ctx.params.cross_penalty,
            diagnose=ctx.board.native_easyeda and getattr(ctx.options, "pendencias_dirigidas", False))
    finally:
        adapter.rollback()
    metrics = ctx.work_metrics
    metrics["cascade_attempts"] = metrics.get("cascade_attempts", 0) + attempts
    metrics["cascade_accepted"] = metrics.get("cascade_accepted", 0) + accepted
    metrics["cascade_depth"] = max(metrics.get("cascade_depth", 0), depth)
    if accepted:
        ctx.report("cascade", recovered=accepted, attempts=attempts, depth=depth)
