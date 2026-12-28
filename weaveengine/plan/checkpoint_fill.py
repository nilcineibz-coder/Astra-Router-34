"""Run a bounded strict-fill attempt from copper already validated by the controller."""
from dataclasses import dataclass
from pathlib import Path
from tempfile import TemporaryDirectory
from time import monotonic

from weaveengine import cold
from weaveengine.plan import escape
from weaveengine.plan.comp_star import ordered
from weaveengine.plan.path import find, place


SLICE_SECONDS = 45.0
PREPARE_SECONDS = 90.0


class SliceEnd(Exception):
    pass


class SliceObserver:
    def __init__(self, parent, deadline):
        self.parent = parent
        self.deadline = deadline

    def check(self):
        self.parent.check()
        if monotonic() >= self.deadline:
            raise SliceEnd()

    def __call__(self, ctx, phase):
        self.check()


class CheckedLog:
    def __init__(self, log, observer):
        self.log, self.observer = log, observer

    def iter_from(self, start):
        from itertools import islice
        entries = self.log.iter_from(start) if hasattr(self.log, "iter_from") else islice(self.log, start, None)
        for i, entry in enumerate(entries):
            if not i:
                # Even a slow disk load may consume a preparation slice. Make
                # progress on this layer unless the shared search has stopped.
                self.observer.parent.check()
            elif i % 64 == 0:
                self.observer.check()
            yield entry


@dataclass(frozen=True)
class PublishedLog(cold.ForwardLog):
    """A session-owned immutable prefix and a self-contained branch tail.

    The regular cold.detach at final export turns this into a portable list.
    Its only files belong to the validated source, never the disposable slice.
    """
    tail: tuple

    def __len__(self):
        return self.length + len(self.tail)

    def iter_from(self, start=0):
        from itertools import islice
        if start < self.length:
            yield from super().iter_from(start)
        yield from islice(self.tail, max(0, start - self.length), None)


class BranchJournal:
    """Already verified map operations stay in the checkpoint's immutable log.

    Restoring that prefix only advances a cursor. Normal operations after
    replay have their own reversible suffix. No inverse entry for the prefix
    is copied into the parked mesh, including on a partially restored layer.
    """

    def __init__(self, restored):
        self.restored = restored
        self.suffix = []
        self.prefix = None
        self.replaying = False

    def __getstate__(self):
        return self.restored, list(self.suffix)

    def __setstate__(self, state):
        self.restored, self.suffix = state
        self.prefix = None
        self.replaying = False

    def __len__(self):
        return self.restored + len(self.suffix)

    def append(self, entry):
        if self.replaying:
            self.restored += 1
        else:
            self.suffix.append(entry)

    def pop(self):
        if not self.suffix:
            raise ValueError("Undo crosses the validated fill checkpoint")
        return self.suffix.pop()

    def __iter__(self):
        from itertools import islice
        yield from islice(self.prefix, self.restored)
        yield from self.suffix

    def portable(self):
        from weaveengine.topo.sites import forward_entry
        if isinstance(self.prefix, cold.ForwardLog) and self.restored == len(self.prefix):
            tail = getattr(self.prefix, "tail", ()) + tuple(self.suffix)
            return PublishedLog(self.prefix.data, self.prefix.offsets, self.prefix.length, tail)
        # The prefix is either a compact portable list or an on-disk log of
        # full entries. Removed sites in the former already carry a pad id.
        return [entry if "pad" in entry and entry["kind"] not in ("move", "site", "flip")
                else forward_entry(entry) for entry in self]


def attach_logs(ctx, logs, replay):
    branches = []
    for layer, source in zip(ctx.layers, logs):
        mapping = layer.pmap.__dict__
        previous = mapping.get("_site_log", ())
        journal = previous if isinstance(previous, BranchJournal) else BranchJournal(len(previous))
        journal.prefix = source
        journal.replaying = replay
        branches.append(journal)
        mapping["_site_log"] = journal.suffix
    cold.bind(ctx.layers)
    for layer, journal in zip(ctx.layers, branches):
        journal.suffix = layer.pmap.__dict__.get("_site_log", [])
        layer.pmap._site_log = journal


def clear_cache(parent):
    cached = getattr(parent, "fill_cache", None)
    if cached is not None:
        cached[1].remove()
        parent.fill_cache = None


def park_context(ctx, parent, path, ready):
    observer, ctx.search_observer = ctx.search_observer, None
    try:
        saved = cold.save(ctx, "fill-map-", folder=parent.runtime.folder)
    finally:
        ctx.search_observer = observer
    clear_cache(parent)
    parent.fill_cache = (path, saved, ready)


def restore_repaired_roots(ctx, removed):
    """Reflect physical deletions in a stored topology that predates its audit."""
    if not removed:
        return True
    from weaveengine._core import FillSchedule

    roots = FillSchedule.repaired_roots(
        [(conn.wire_id, conn.parent, conn.sites) for conn in ctx.conns.values()],
        [(item["kind"], item["id"]) for item in removed])
    if roots is None:
        return False
    for root in roots:
        if ctx.conns[root].routed:
            ctx.rip(root)
    if roots:
        ctx.rebuild_barrier()
    return True


def managed_trial(live, parent, best):
    """Use a private SSD copy. Only controller validation may replace the winner."""
    from weaveengine.plan.local_rules import retry_pads
    valid, path = best
    runtime = parent.runtime
    started = monotonic()
    until = min(parent.deadline or float("inf"), started + SLICE_SECONDS)
    check = SliceObserver(parent, until).check
    event = dict(type="search_operation", operation="recovery_manager", variant=live.variant,
                 round=live.rounds, baseline_valid=valid, submitted=False)
    try:
        check()
        try:
            candidate = cold.Stored(Path(path)).load()
        except FileNotFoundError:
            return False
        board = candidate.board
        if not (board.native_easyeda and board.estimated_planes and board.plane_nets):
            return False
        stats = candidate.stats
        groups = stats["checkpoint_pad_groups"]
        targets, causes = parent.manager.jobs(groups, set(board.plane_nets),
            [(row["pad"], row.get("detail", "")) for row in stats.get("priority_fanout", ())], 3)
        event.update(targets=targets, causes=causes)
        if not targets or runtime.commands.get("fill_best") != best:
            return False
        check()
        count = retry_pads(candidate, set(targets), None, live.options.fanout_reach, check)
        event["stubs"] = count
        check()
        if not count or runtime.commands.get("fill_best") != best:
            return False
        candidate.native_proof = None
        stats.update(_fill_trial=(groups, valid, path), _manager_trial=True, search_variant=live.variant,
                     recovery_manager=dict(round=live.rounds, targets=targets, stubs=count))
        event["submitted"] = parent.publish(candidate, until=until)
        return event["submitted"]
    except SliceEnd:
        event["expired"] = True
        return False
    finally:
        runtime.updates.append(dict(event, seconds=monotonic()-started))


def try_fill(live, parent, *, final=False):
    from weaveengine import _core
    from weaveengine.bounded import _finish_checkpoint
    from weaveengine.router import _adopt, _draft, _realize

    runtime = parent.runtime
    best = runtime.commands.get("fill_best")
    cached = getattr(parent, "fill_cache", None)
    if cached is not None and (best is None or cached[0] != best[1]):
        clear_cache(parent)
        cached = None
    if best is None:
        return
    valid, path = best
    pressure = (getattr(parent, "requested_memory_mode", None) in ("trim", "spill")
                or runtime.commands.get(live.variant) in ("trim", "spill"))
    bridge_offset = offset = None
    if final:
        # The portfolio has already joined. Its maps and replay seed may be
        # gone. Only the shared validated copper can still be used.
        if (pressure or runtime.commands.get("trimmed") or runtime.commands.get("safety")
                or runtime.commands.get("bridge_attempted") or runtime.commands.get("fill_replayed") == path
                or not live.options.regional_recovery):
            return
        bridge_offset = 0
    else:
        if not hasattr(parent, "fill_schedule"):
            parent.fill_schedule = _core.FillSchedule()
        schedule = parent.fill_schedule
        wait = live.options.regional_changed_rounds
        workers = list(runtime.workers.keys())
        if not pressure and getattr(live.options, "managed_recovery", False) and live.options.fanout:
            if not hasattr(parent, "manager"):
                parent.manager = _core.RecoveryManager()
            due = parent.manager.due(valid, path, live.rounds, live.options.regional_same_rounds,
                                     live.variant, workers)
            review = (not due and getattr(live.options, "post_commit_review", False)
                      and parent.manager.post_commit(live.rounds, live.variant, workers))
            if (review or due) and managed_trial(live, parent, best):
                return
        if getattr(live, "fill_seed", None) is not None:
            offset = schedule.start(valid, path, live.rounds, wait, live.variant, workers)
        # A partial replay has priority. A completed mesh is parked on SSD
        # and must not block other kinds of recovery for the entire sweep.
        if ((cached is None or cached[2]) and not pressure and runtime.commands.get("fill_replayed") != path
                and not (offset is not None and getattr(parent, "replay_due", None) == path)):
            due = (schedule.dynamic_due33 if getattr(live.options, "reconexao_dinamica33", False)
                   else schedule.bridge_due)
            bridge_offset = due(valid, live.rounds, wait, live.variant, workers, path)
    if offset is None and bridge_offset is None:
        return
    started = monotonic()
    deadline = parent.deadline if parent.deadline is not None else float("inf")
    if started >= deadline:
        return
    parent.check()
    observer = SliceObserver(parent, min(deadline, started + PREPARE_SECONDS))
    count = 0
    total = None
    submitted = False
    action = "finished"
    ready = None
    replay_seconds = 0.
    replayed = 0
    cache_bytes = 0
    map_load_seconds = 0.
    cache_write_seconds = 0.
    publish_seconds = 0.
    cache_status = "cold" if cached is None else ("ready" if cached[2] else "partial")
    try:
        # A superseded file can disappear before open. An already-open reader
        # finishes independently even if the associated worker is retired.
        try:
            baseline = cold.Stored(Path(path)).load()
        except FileNotFoundError:
            action = "superseded"
            return
        kept = baseline.kept
        groups = baseline.stats["checkpoint_pad_groups"]
        if runtime.commands.get("fill_best") != best:
            action = "superseded"
            return
        if final and (not baseline.board.native_easyeda or not any(len(parts) > 1 for parts in groups.values())):
            return
        if bridge_offset is not None:
            from weaveengine.plan import signal_bridge
            live._guides20 = runtime.commands.get("guides20", ())
            metrics = dict(attempted=0, offset=bridge_offset, contacts=[], prefer_replay=offset is not None, final=final)
            candidate = signal_bridge.propose(live, baseline, parent.check,
                                              min(deadline, started + SLICE_SECONDS), metrics,
                                              **({} if final else {"schedule": schedule}))
            if not final and "remaining" in metrics:
                schedule.advance_bridges(metrics["attempted"], metrics["remaining"])
            if metrics["attempted"] or final:
                runtime.commands["bridge_attempted"] = True
                action = "signal_bridges"
                count = metrics["attempted"]
                ready = started
                if candidate is not None and runtime.commands.get("fill_best") == best:
                    if runtime.commands.get(live.variant) in ("trim", "spill") or monotonic() >= deadline:
                        return
                    candidate.stats["_fill_trial"] = (groups, valid, path)
                    if cold.directory() and getattr(live, "layers", None):
                        from weaveengine import memprobe
                        candidate.stats["checkpoint_memory"] = memprobe.report(live, "signal_bridges")
                    publishing = monotonic()
                    submitted = parent.publish(candidate, until=min(deadline, started + PREPARE_SECONDS))
                    publish_seconds = monotonic() - publishing
                return
            if offset is None:
                return
        parent.replay_due = None
        removed = [item for audit in baseline.stats.get("physical_repairs", ()) for item in audit["removed"]]
        from weaveengine.plan import shove29
        push_base = (baseline if not pressure and not removed and shove29.enabled(live,baseline.board)
                     and not kept.get("violations") else None)
        del baseline
        with TemporaryDirectory(dir=runtime.folder) as scratch, cold.scope(scratch if cold.directory() else None):
            loading = monotonic()
            if cached is None:
                ctx = live.fill_seed.load()
                ctx.layers = ctx.layers.load()
            else:
                ctx = cached[1].load()
            map_load_seconds = monotonic() - loading
            pool = getattr(live.layers[0].pmap, "_search_buffers", None)
            if pool is not None:
                for layer in ctx.layers:
                    layer.pmap._search_buffers = pool
            ctx.search_observer = observer
            ctx.variant = live.variant
            ctx.params.h_weight = live.params.h_weight
            ctx.params.pres_growth = live.params.pres_growth
            ctx.route_started = live.route_started
            restore = cached is None or not cached[2]
            attach_logs(ctx, kept["logs"], restore)
            if restore:
                replay_start = monotonic()
                before = sum(layer.pmap._site_log.restored for layer in ctx.layers)
                try:
                    kept["logs"] = [CheckedLog(log, observer) for log in kept["logs"]]
                    try:
                        _adopt(ctx, kept)
                    finally:
                        replay_seconds = monotonic() - replay_start
                        replayed = sum(layer.pmap._site_log.restored for layer in ctx.layers) - before
                except SliceEnd:
                    parent.check()
                    writing = monotonic()
                    park_context(ctx, parent, path, False)
                    cache_write_seconds = monotonic() - writing
                    raise
                for layer in ctx.layers:
                    layer.pmap._site_log.replaying = False
                if not restore_repaired_roots(ctx, removed):
                    action = "fixed_copper_changed"
                    return
                escape.prepare(ctx)
                parent.check()
                writing = monotonic()
                park_context(ctx, parent, path, True)
                cache_write_seconds = monotonic() - writing
            del kept
            cache_bytes = parent.fill_cache[1].path.stat().st_size
            parent.check()
            todo = ordered(ctx, ctx.unrouted, key=lambda w: (ctx.conns[w].air_len, w))
            total = len(todo)
            ready = monotonic()
            until = min(deadline, ready + SLICE_SECONDS)
            observer.deadline = until
            for w in todo[offset:]:
                observer.check()
                count += 1
                conn = ctx.conns[w]
                if not place(ctx, conn, find(ctx, conn, hard_cap=True), hard_cap=True):
                    if push_base is None:
                        continue
                    candidate = shove29.retry(ctx, push_base, conn, observer.check)
                    push_base = None  # one bounded trial per replay slice
                    if candidate is None:
                        continue
                    action = "checkpoint_shove29"
                else:
                    lines, violations, nets = _realize(ctx)
                    if violations:
                        ctx.rip(w)
                        ctx.rebuild_barrier()
                        continue
                    candidate = _draft(ctx, lines, [], nets)
                    _finish_checkpoint(candidate, ctx.options, observer.check)
                if runtime.commands.get("fill_best") != best:
                    action = "superseded"
                    return
                candidate.stats["_fill_trial"] = (groups, valid, path)
                publishing = monotonic()
                # Set the pending flag BEFORE publish. A single-worker
                # controller may already have acknowledged it on return.
                runtime.commands["fill_replayed"] = path
                try:
                    submitted = parent.publish(candidate, until=until)
                finally:
                    if not submitted and runtime.commands.get("fill_replayed") == path:
                        runtime.commands.pop("fill_replayed", None)
                    publish_seconds = monotonic() - publishing
                break
    except SliceEnd:
        action = "preparation_deadline" if total is None else "slice_deadline"
    finally:
        exhausted = action == "fixed_copper_changed" or (total is not None and offset + count >= total)
        if offset is not None:
            if action == "signal_bridges":
                parent.replay_due = path
                schedule.resume_preparation()  # give the regular replay the next round
            else:
                schedule.advance(offset + count, exhausted)
        if cache := getattr(parent, "fill_cache", None):
            cache_bytes = cache[1].path.stat().st_size
            if action == "preparation_deadline" and not cache[2]:
                schedule.resume_preparation()
        if exhausted:
            clear_cache(parent)
        ended = monotonic()
        retained = getattr(parent, "fill_cache", None)
        runtime.updates.append(dict(type="search_operation", operation="checkpoint_fill", action=action,
                                    variant=live.variant, round=live.rounds, baseline_valid=valid,
                                    offset=bridge_offset if action == "signal_bridges" else offset,
                                    attempted=count, submitted=submitted,
                                    **({k: v for k, v in metrics.items() if k not in ("attempted", "offset")}
                                       if action == "signal_bridges" else {}),
                                    cache=cache_status, cache_bytes=cache_bytes,
                                    cache_ready=bool(retained and retained[2]),
                                    retained_cache_bytes=cache_bytes if retained else 0,
                                    map_load_seconds=map_load_seconds, cache_write_seconds=cache_write_seconds,
                                    replay_seconds=replay_seconds, replayed=replayed,
                                    work_seconds=ended - ready - publish_seconds if ready is not None else 0.,
                                    publish_seconds=publish_seconds,
                                    preparation_seconds=(ready if ready is not None else ended) - started,
                                    seconds=ended - started))
