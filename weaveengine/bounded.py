"""Bounded search with parent-validated copper checkpoints.

The controller alone owns the phase clock. Search processes may finish a
non-interruptible kernel late, but their late geometry is never admitted.
"""
import copy
import math
import multiprocessing
import os
from multiprocessing.managers import SyncManager
import pickle
import queue
import time
import tempfile
import traceback
from contextlib import nullcontext
from threading import Event, Thread, current_thread, main_thread

from weaveengine.memory_control import Pressure, WorkerMemory, monitor

from weaveengine import cold, parallel
from weaveengine.filelock import FileLock
from weaveengine.checkpoint_trace import trace
from weaveengine.execution import verified_connectivity, connection_counts
from weaveengine.plan.regional_policy import NegotiationTime
from weaveengine.plan.review39 import ReviewQueue39
from weaveengine.resources import ResourceLimit

PROBE_SECONDS = 15.0  # how often memory is measured during a bounded search (``memprobe``)
SyncManager.register("RegionalNegotiationTime", NegotiationTime)
SyncManager.register("ReviewQueue39", ReviewQueue39)


def _counts(result, groups=None):
    valid, total = connection_counts(verified_connectivity(result) if groups is None else groups)
    from weaveengine.realize.relax import polyline_length, copper_length
    length = sum(polyline_length(line) for line in result.polylines.values())
    centres = {p.pad_id: p.centre for p in [*result.board.pads, *result.vias]}
    air = 0.0
    for wire, points in result.polylines.items():
        ends = result.wire_pads.get(wire)
        if ends is not None and all(pad in centres for pad in ends):
            air += math.dist(centres[ends[0]], centres[ends[1]])
        elif len(points) > 1:  # fanout stubs and geometry supplied without topological metadata
            air += math.dist(points[0], points[-1])
    result.stats.update(connections=total, routed=valid, completion=valid / total if total else 1.0,
                        vias=len(result.vias), wires=len(result.polylines), length=length,
                        airwire_length=air, length_ratio=length / air if air else math.nan,
                        wires_per_layer={name: sum(result.wire_layer[w] == layer for w in result.polylines)
                                         for layer, name in enumerate(result.board.layers)},
                        copper=sum(copper_length([line for w, line in result.polylines.items()
                                                  if result.wire_layer[w] == layer]) for layer in range(len(result.board.layers))))
    for field in ("ripup_rounds", "time_route", "time_total"):
        result.stats.setdefault(field, 0)
    return valid, total


def _empty(board):
    from weaveengine.router import Result
    result = Result(board, [], {}, {}, {}, {}, [], [], stats={"bounded_checkpoint": False})
    _counts(result)
    return result


def _quality_key(result, valid, options=None):
    # Equal terminal counts can hide a dangling native item or an empty zone.
    # A fully checked native board must not lose that property to save a via.
    incomplete = result.native_proof is not None and not result.native_proof.complete
    if getattr(options, "reconexao_dinamica33", False) and result.board.native_easyeda:
        from weaveengine._core import quality33
        from weaveengine.plan.ripup import board_via_worth
        score, metrics = quality33(list(result.polylines.values()), result.board.rules.pitch,
                                   result.stats["copper"], len(result.vias), board_via_worth(result.board))
        result.stats["quality33"] = metrics
        return (-valid, int(incomplete), round(score, 6), len(result.vias), result.stats["length"])
    return (-valid, int(incomplete), len(result.vias), result.stats["length"])


def _checkpoint_memory(events, valid, total, sample=None):
    from weaveengine.resources import MIB, process_bytes

    disk = cold.disk_report()
    events(dict(sample or {}, type="checkpoint_memory", valid=valid, total=total,
                controller_private_mib=round(process_bytes() / MIB, 1),
                disco_bytes=disk, gravados_bytes=cold.write_report(disk)))


class _Relay:
    _weave_process_safe = True  # picklable adapter whose only endpoint is a multiprocessing queue

    def __init__(self, messages):
        self.messages = messages

    def __call__(self, event):
        try:
            packet = ("event", pickle.dumps(event, protocol=5))
            if event.get("type") in ("negotiation_round", "plane_fanout", "coordination37", "management38", "replan38", "conflicts39", "corridors28", "corridors_commit28", "drc_feedback34"):
                self.messages.put(packet)
            else:
                self.messages.put_nowait(packet)
        except queue.Full:
            pass  # drawing/progress is lossy; validated checkpoints are not


_lock_error_pid = None


def _lock_error(observer, ctx, phase, error):
    global _lock_error_pid
    if _lock_error_pid != os.getpid():
        event = dict(type="checkpoint_lock_error", pid=os.getpid(), variant=getattr(ctx, "variant", None),
                     phase=phase, exception=type(error).__name__, message=str(error),
                     traceback=traceback.format_exc())
        try:
            observer.messages.put_nowait(("event", pickle.dumps(event, protocol=5)))
            _lock_error_pid = os.getpid()
        except Exception:
            pass  # Telemetry failure never authorizes a checkpoint.


class SearchObserver:
    """Picklable endpoint shared by all portfolio variants, never a validator."""
    def __init__(self, messages, stop, deadline, target, total, acknowledgement=None):
        self.messages, self.stop, self.deadline = messages, stop, deadline
        self.target, self.total = target, total
        self.last = 0.0
        self.last_key = None
        self.last_goal = -1
        self.checkpoint_cost = 0.0
        self.checkpoints = 0
        self.checkpoint_seconds = 0.0
        self.skipped = 0
        self.acknowledgement = acknowledgement
        self.last_probe = 0.0
        self.variant_stop = None

    @staticmethod
    def revision(ctx):
        # Epochs cover inserts/removals/restores; map changes cover via edits.
        # No full geometry copy is needed to detect a repeated report.
        layers = getattr(ctx, "layers", None)
        return tuple((l.state.epoch, l.pmap.changes) for l in layers) if layers else None

    def check(self):
        if getattr(self, "variant_stop", None) is not None and self.variant_stop.is_set():
            raise parallel.Stopped()
        runtime = getattr(self, "runtime", None)
        if (runtime is not None and time.monotonic() >= getattr(self, "next_safety_poll", 0)):
            self.next_safety_poll = time.monotonic() + .1
            if runtime.commands.get("safety"):
                raise parallel.Stopped()
            # The variant can acknowledge the pause between batches. A path
            # running in a thread cannot acknowledge while its peers still run.
            if getattr(self, "regional_recovery", False) and current_thread() is main_thread():
                self._wait_for_region(runtime)
        if self.stop.is_set() or (self.deadline is not None and time.monotonic() >= self.deadline):
            raise parallel.Stopped()

    def publish(self, result, *, until=None):
        self.check()
        runtime = getattr(self, "runtime", None)
        if (cold.directory() or runtime is not None) and not result.stats.get("_signal_pairs") and not result.stats.get("_manager_trial"):
            result.stats["checkpoint_roots"] = {wire: (conn.src, conn.dst) for wire, conn in result.connections.items()
                                                if conn.parent is None}
        if runtime is not None:
            payload = cold.save(result.summary(), "candidate-", folder=runtime.folder)
        elif cold.directory():
            payload = cold.save(result.summary(), "candidate-")
        else:
            payload = pickle.dumps(result.summary(), protocol=5)
        if self.acknowledgement is not None:
            self.acknowledgement.clear()
        while True:
            self.check()
            if until is not None and time.monotonic() >= until:
                if isinstance(payload, cold.Stored):
                    payload.remove()
                return False
            try:
                self.messages.put(("candidate", payload), timeout=.05)
                break
            except queue.Full:
                continue
        # With a single requested CPU, do not race the next search step against
        # validation in the controller. Release CPU while awaiting its verdict.
        while self.acknowledgement is not None and not self.acknowledgement.wait(.05):
            self.check()
            if until is not None and time.monotonic() >= until:
                return True  # already queued for the controller
        return True

    def _wait_for_region(self, runtime):
        pause = runtime.commands.get("regional_pause")
        if pause is None or pause[0] == os.getpid():
            return
        token = ("regional_paused", os.getpid())
        runtime.commands[token] = pause
        try:
            while time.monotonic() < pause[1] and runtime.commands.get("regional_pause") == pause:
                if self.stop.is_set() or (self.variant_stop is not None and self.variant_stop.is_set()):
                    raise parallel.Stopped()
                time.sleep(.05)
        finally:
            runtime.commands.pop(token, None)

    def finish_fill(self):
        """Give a short search that never plateaued one chance at disconnected copper."""
        live = self.__dict__.pop("_fill_context", None)
        if live is None or self.runtime.commands.get("bridge_attempted"):
            return
        from weaveengine.plan.checkpoint_fill import PREPARE_SECONDS, try_fill

        self.check()
        if self.acknowledgement is None:
            # route_board has joined the portfolio. The controller may still
            # be validating the last queued drafts. Never guess their winner.
            until = time.monotonic() + PREPARE_SECONDS
            while time.monotonic() < until:
                self.check()
                try:
                    self.messages.put(("fill_barrier", None), timeout=.05)
                    break
                except queue.Full:
                    continue
            else:
                return
            while not self.runtime.commands.get("fill_ready"):
                self.check()
                if time.monotonic() >= until:
                    return
                time.sleep(.03)
        try_fill(live, self, final=True)

    def _regional(self, ctx, base, lines, violations, wire_net):
        from weaveengine.plan import regional
        from weaveengine.plan.regional_policy import material
        from weaveengine.router import _keep

        runtime = getattr(self, "runtime", None)
        if runtime is None:
            return None
        stalls = ctx._regional_stalls
        eligible = stalls.due(ctx.options)
        while True:
            selected = regional.choose(ctx, base, eligible=eligible)
            if selected is None:
                for wire in eligible:
                    stalls.mark(wire, stalls.tried.get(wire))
                return None
            signature = material(base, selected[1])
            if stalls.tried.get(selected[0]) != signature:
                break
            stalls.mark(selected[0], signature)
            eligible.discard(selected[0])
        started = time.monotonic()
        pid = os.getpid()
        until = self.deadline if self.deadline is not None else float("inf")
        if not getattr(ctx.options, "gestao38", False):
            until = min(started + regional.PAUSE_SECONDS, until)
        pause = (pid, until)
        token = ("regional_verdict", pid, ctx.rounds)
        runtime.commands["regional_pause"] = pause
        patch = None
        accepted = False
        gain = 0
        attempted = False

        def check_region():
            self.check()
            if time.monotonic() >= until:
                raise regional.Expired()

        try:
            barrier = min(time.monotonic() + 2, until)
            while True:
                self.check()
                peers = {worker[0] for worker in runtime.workers.values()} - {pid}
                if all(runtime.commands.get(("regional_paused", peer)) == pause for peer in peers):
                    break
                if time.monotonic() >= barrier:
                    return None
                time.sleep(.03)
            attempted = True
            runtime.regional.pause(True, True, pause)
            groups = None
            clean = ctx.snapshot()
            for patch, candidate in regional.proposals(ctx, base, selected, check_region):
                if groups is None:
                    # The complete electrical partitions are needed only once per window.
                    groups = verified_connectivity(base)
                check_region()
                regional.install(ctx, patch)
                outside = {w: points for w, points in lines.items()
                           if w in ctx.conns and (ctx.conns[w].parent or w) not in patch.roots}
                candidate.kept = _keep(ctx, outside, violations, wire_net, ctx.resume_maps)
                candidate.stats["_regional_trial"] = token, groups, until
                self.publish(candidate, until=until)
                # Bound only a lost inter-process acknowledgement, not the search.
                ack_until = min(until, time.monotonic() + regional.PAUSE_SECONDS)
                while time.monotonic() < ack_until:
                    self.check()
                    verdict = runtime.commands.pop(token, None)
                    if verdict is not None:
                        accepted, gain = verdict
                        break
                    time.sleep(.03)
                if accepted:
                    return patch
                ctx.restore(clean)
                check_region()
            return None
        except regional.Expired:
            return None
        finally:
            if attempted:
                stalls.mark(selected[0], signature)
                runtime.regional.pause(False, True)
            runtime.commands.pop("regional_pause", None)
            runtime.commands.pop(token, None)
            if ctx.events is not None:
                wire, bounds, *_ = selected
                hint = ctx._regional_hints.get(wire)
                blocked, capacity, recurrence = ctx._regional_priorities.get(wire, (1, None, 0))
                ctx.events(dict(type="regional_recovery", variant=ctx.variant, round=ctx.rounds,
                                wire=wire, attempted=attempted, accepted=accepted, valid_gain=gain,
                                region_bounds=bounds, blocked_connections=blocked, available_capacity=capacity,
                                recurrence=recurrence, choke_layer=hint.layer if hint is not None else None,
                                choke_gate=hint.gate if hint is not None else None,
                                blockage=("unobserved" if hint is None else
                                          "gate_capacity" if hint.capacity is not None and hint.capacity < 1 else
                                          "blocking_copper" if hint.gate is not None else "search_frontier"),
                                blocking_wires=hint.blockers if hint is not None else (),
                                seconds=time.monotonic() - started,
                                **(patch.details if patch is not None else {})))

    def __call__(self, ctx, phase):
        now = time.monotonic()
        runtime = getattr(self, "runtime", None)
        if (runtime is not None and getattr(self, "regional_recovery", False)
                and (phase == "finished" or phase.endswith(" kept"))):
            # Keep no maps or routing state alive after route_board returns.
            from types import SimpleNamespace
            self._fill_context = SimpleNamespace(options=ctx.options, params=ctx.params,
                                                 variant=ctx.variant, rounds=ctx.rounds)
        if runtime is not None and ctx.layers:
            buffers = getattr(ctx.layers[0].pmap, "_search_buffers", None)
            if phase == "rip-up":
                from weaveengine.resources import process_memory
                runtime.workers[ctx.variant] = (os.getpid(), ctx.rounds)
                private, resident = process_memory()
                runtime.updates.append(dict(type="round_memory", variant=ctx.variant, round=ctx.rounds,
                                            at=time.time(), private_bytes=private, working_set_bytes=resident,
                                            astar_buffers=buffers.stats() if buffers is not None else {}))
            if now >= getattr(self, "next_memory_poll", 0):
                self.requested_memory_mode = runtime.commands.get(ctx.variant)
                self.next_memory_poll = now + .5
            mode = getattr(self, "requested_memory_mode", None)
            previous = getattr(self, "memory_mode", None)
            if mode in ("trim", "spill") and previous is None:
                import gc
                # Only the lookup is disposable. Live demand stays on each
                # connection and queried layers rebuild their blocks lazily.
                ctx.__dict__.pop("_pressure_demand_index", None)
                for layer in ctx.layers:
                    layer.state.__dict__.pop("_relaxed", None)
                    tables = layer.pmap.__dict__.get("_kernel_tables")
                    if tables is not None:
                        tables.__dict__.pop("reach", None)
                if buffers is not None:
                    buffers.take_idle()
                gc.collect()
                self.memory_mode = "trim"
                runtime.commands["trimmed"] = True
                runtime.updates.append(dict(type="variant_memory", action="trimmed",
                                            variant=ctx.variant, at=time.time()))
            if mode == "spill" and now >= getattr(self, "next_spill", 0):
                self.memory_mode = "spill"
                self.next_spill = now + 2
                try:
                    written = cold.spill_workspace(ctx.layers, runtime.folder)
                except (OSError, MemoryError) as error:
                    runtime.updates.append(dict(type="variant_memory", action="spill_failed",
                                                variant=ctx.variant, at=time.time(), reason=str(error)))
                else:
                    if written or previous != "spill":
                        runtime.updates.append(dict(type="variant_memory", action="spilled",
                                                    variant=ctx.variant, at=time.time(), bytes_written=written))
        self.check()
        if phase == "rip-up" and (getattr(ctx, "fill_seed", None) is not None or
                                  (runtime is not None and getattr(self, "regional_recovery", False))):
            from weaveengine.plan.checkpoint_fill import try_fill
            try_fill(ctx, self)
        if now - getattr(self, "last_probe", 0.0) >= PROBE_SECONDS:
            self.last_probe = now
            try:
                from weaveengine import memprobe
                self.messages.put_nowait(("event", pickle.dumps(memprobe.report(ctx, phase), protocol=5)))
            except Exception:  # measuring must never disturb the search
                pass
        if phase in ("candidates", "global selection") or phase.startswith("racing variants"):
            return
        now = time.monotonic()
        revision = self.revision(ctx)
        regional_due = False
        if phase == "rip-up" and getattr(ctx, "_regional_stalls", None) is not None:
            regional_due = bool(ctx._regional_stalls.due(ctx.options))
        if revision is not None and revision == self.last_key and not regional_due:
            self.skipped += 1
            trace(getattr(ctx, "variant", None), phase, "skip_revision", self.deadline)
            return
        routed = sum(c.parent is None and c.routed for c in ctx.conns.values())
        potential_goal = bool(self.target and (not self.total or 100 * routed / self.total >= self.target))
        goal_advanced = potential_goal and routed > self.last_goal
        # Spend roughly four units on search for each unit spent checkpointing.
        # The cooldown starts AFTER restoring the live topology, not before.
        if phase != "finished" and not goal_advanced and not regional_due and now - self.last < max(.75, 4 * self.checkpoint_cost):
            self.skipped += 1
            trace(getattr(ctx, "variant", None), phase, "skip_cooldown", self.deadline)
            return
        from weaveengine.router import _realize, _draft
        lock = getattr(self, "checkpoint_lock", None)
        if lock is not None:
            try:
                locked = lock.try_acquire()
                while not locked and goal_advanced and getattr(self, "runtime", None) is not None:
                    self.check()
                    time.sleep(.02)
                    locked = lock.try_acquire()
            except parallel.Stopped:
                raise
            except Exception as error:
                _lock_error(self, ctx, phase, error)
                locked = False
            if not locked:
                self.skipped += 1
                trace(getattr(ctx, "variant", None), phase, "skip_lock", self.deadline)
                return
        if potential_goal:
            self.last_goal = routed
        missing = object()
        snapshot = missing
        drc_guide = None
        regional_patch = None
        queued = False
        audit = None
        try:
            trace(getattr(ctx, "variant", None), phase, "enter", self.deadline)
            snapshot = ctx.snapshot()
            from weaveengine.plan import ripup
            dynamic33 = getattr(ctx.options, "reconexao_dinamica33", False)
            weighted = dynamic33 or getattr(ctx.options, "saneamento_ponderado", False)
            trials33 = {}
            audit = dict(type="checkpoint_sanitation", variant=getattr(ctx, "variant", 0),
                         round=getattr(ctx, "rounds", 0),
                         phase=phase, candidate=self.checkpoints + 1, topological=routed,
                         rule="weighted" if weighted else "max_wire", retired=0, evicted=0,
                         published=False, retained=False, valid_signal=None, valid_plane=None)
            audit["overflowed"] = sum(len(layer.state.overflowed_gates()) for layer in ctx.layers) if routed else 0
            if dynamic33:
                audit["rule"] = "electrical33"
            started = time.monotonic()
            if regional_due:
                from weaveengine.plan import shove29
                if shove29.enabled(ctx, ctx.board):
                    ctx._shove29_origin = shove29.origin(ctx)
            if getattr(ctx.options, "legalizar_antes_checkpoint", False):
                try:
                    audit["evicted"] = len(ripup.evict_overflow(ctx, **(
                        {"audit39": audit} if getattr(ctx.options, "gestao39", False) else {})))
                except ripup.UnresolvedOverflow as error:
                    # Discard this proposal only. The finally block restores the snapshot.
                    import traceback
                    audit.update(decision="unresolved_overflow", error=str(error),
                                 traceback=traceback.format_exc())
                    return
                audit["refilled"] = ripup.fill(ctx)
            audit["legalize_seconds"] = time.monotonic() - started
            audit["after_legalize"] = sum(c.parent is None and c.routed for c in ctx.conns.values())
            if regional_due:
                owners = {}
                for connection in ctx.conns.values():
                    if connection.parent is not None:
                        for pad in (connection.src, connection.dst):
                            owners.setdefault(pad, set()).add(connection.parent)
                ctx._regional_via_owners = owners
            started = time.monotonic()
            if ctx.board.native_easyeda and os.environ.get("ASTRA34_STAGE", "full") == "full":
                ctx._repair34 = True
            lines, violations, wire_net = _realize(ctx)
            if getattr(ctx, "_repair34", False):
                from weaveengine.realize.via34 import repair_via
                audit.update(ctx._local34_stats)
                audit["before_via34"] = len(violations)
                lines, violations = repair_via(ctx, lines, violations, wire_net, audit, self.check)
            audit["realize_seconds"] = time.monotonic() - started
            started = time.monotonic()
            before_repair = audit["initial_violations"] = len(violations)
            if ctx.board.native_easyeda and os.environ.get("ASTRA34_STAGE") != "precision":
                from weaveengine.plan import feedback34
                feedback34.observe(ctx, violations)
                drc_guide = feedback34
            # Negotiation can overfill gates. Remove offending routes in this
            # private checkpoint, then restore the live search exactly below.
            while violations:
                self.check()
                check39 = ({"lines39": lines, "audit39": audit}
                           if getattr(ctx.options, "gestao39", False) else {})
                if dynamic33:
                    connections = ripup.weighted_retirements(
                        ctx, violations, trials33=trials33, generation33=self.checkpoints + 1, **check39)
                elif weighted:
                    connections = ripup.weighted_retirements(ctx, violations, **check39)
                else:
                    wires = {max(v.wires) for v in violations if v.wires}
                    connections = {ripup._root(ctx, wire) for wire in wires if wire in ctx.conns}
                if not connections:
                    return
                audit["retired"] += len(connections)
                before = sum(c.routed for c in ctx.conns.values())
                for wire in sorted(connections):
                    ctx.rip(wire)
                if sum(c.routed for c in ctx.conns.values()) >= before:
                    return
                lines, violations, wire_net = _realize(ctx)
            audit["repair_seconds"] = time.monotonic() - started
            started = time.monotonic()
            result = _draft(ctx, lines, violations, wire_net)
            result.stats["retirement_violations"] = before_repair
            _finish_checkpoint(result, ctx.options, self.check)
            result.stats["checkpoint_work"] = dict(count=self.checkpoints + 1,
                seconds=self.checkpoint_seconds + time.monotonic() - now, skipped=self.skipped)
            if cold.directory():
                from weaveengine import memprobe
                result.stats["checkpoint_memory"] = memprobe.report(ctx, phase)
            if regional_due and not ctx.late():
                regional_patch = self._regional(ctx, result, lines, violations, wire_net)
                if regional_patch is not None:
                    return
            audit["finish_seconds"] = time.monotonic() - started
            if trials33:
                audit["retired33"] = sorted(trials33)
                audit["recurrences33"] = sum(hits > 1 for _, _, hits in trials33.values())
            result.stats["_sanitation"] = audit
            queued = self.publish(result)
            if queued and trials33 and not ctx.late():
                from weaveengine.plan import rescue33
                metrics = {}
                extra = rescue33.propose(ctx, result, trials33, self.check, self.deadline, metrics)
                if extra is not None:
                    extra.stats["_sanitation"] = dict(audit, phase="drc_reconnect33", rescue33=metrics)
                    self.publish(extra)
                elif metrics and getattr(ctx, "events", None) is not None:
                    ctx.events(dict(type="drc_reconnect33", variant=audit["variant"],
                                    round=audit["round"], candidate=audit["candidate"], **metrics))
            trace(getattr(ctx, "variant", None), phase, "published", self.deadline)
        finally:
            ctx.__dict__.pop("_repair34", None)
            ctx.__dict__.pop("_local34_stats", None)
            try:
                trace(getattr(ctx, "variant", None), phase, "leave", self.deadline)
            finally:
                if lock is not None:
                    try:
                        lock.release()
                    except Exception as error:
                        _lock_error(self, ctx, phase, error)
            if getattr(ctx, "_shove29_origin", None) is not None:
                del ctx._shove29_origin
            if snapshot is not missing:
                ctx.restore(snapshot)
                if regional_patch is not None:
                    from weaveengine.plan.regional import install
                    install(ctx, regional_patch)
                if drc_guide is not None:
                    drc_guide.apply(ctx)
                self.last = time.monotonic()
                duration = self.last - now
                self.checkpoint_cost = max(duration, .75 * self.checkpoint_cost)
                self.checkpoint_seconds += duration
                self.checkpoints += 1
                # A failed legalization never submitted this revision for comparison.
                self.last_key = (None if audit and audit.get("decision") == "unresolved_overflow"
                                 else self.revision(ctx))
                if audit is not None and not queued and getattr(ctx, "events", None) is not None:
                    ctx.events(audit)
                trace(getattr(ctx, "variant", None), phase, "done", self.deadline)



def _finish_checkpoint(result, options, check):
    """Finish the actual copper while it is still inside the search budget.

    Early percentage goals and zero optimization time must retain the user's
    smoothing and teardrop settings. Fanout sees the finished copper too.
    """
    from weaveengine.router import _smooth_task, _teardrop_task
    rounded = sharp = 0
    fixed = set(result.stats.get("regional_wires", ()))
    for layer in range(len(result.board.layers)):
        check()
        lines = {w: points for w, points in result.polylines.items() if result.wire_layer[w] == layer and w not in fixed}
        if options.smooth:
            new, count, left = _smooth_task((result.board, result.wire_net), (lines, layer))
            result.polylines.update(new)
            rounded, sharp = rounded + count, sharp + left
            lines = new
        if options.teardrops and not result.board.native_easyeda:
            check()
            ends = {w: result.wire_pads[w] for w in lines if w in result.wire_pads}
            limits = (options.teardrop_max_length, options.teardrop_max_width, options.teardrop_breathing)
            result.teardrops.update(_teardrop_task((result.board, result.wire_net, limits), (lines, ends, layer)))
    result.stats.update(corners_rounded=rounded, corners_left_sharp=sharp)
    check()
    if options.fanout and result.board.pours and "plane_before_recovery" not in result.stats:
        _fanout(result, check=check if result.board.estimated_planes else None, reach=options.fanout_reach)
    check()


def _fanout(result, *, check=None, reach=2.0):
    from shapely.geometry import Polygon
    from weaveengine.plan.fanout import fanout
    shapes = [(Polygon(poly[:5]).buffer(0), result.wire_net[w], result.wire_layer[w])
              for w, polys in result.teardrops.items() if w in result.wire_layer for poly in polys]
    vias, traces, left = fanout(result.board, result.polylines, result.wire_net, result.wire_layer, shapes, check=check, reach=reach)
    result.board = copy.copy(result.board)
    result.board.pads = list(result.board.pads) + vias
    result.vias = list(result.vias) + vias
    wire = max([*result.connections, *result.polylines], default=0) + 1
    first_stub = wire
    for net, layer, points in traces:
        result.polylines[wire], result.wire_net[wire], result.wire_layer[wire] = points, net, layer
        wire += 1
    if result.board.native_easyeda:
        result.stats["fanout_wires"] = list(range(first_stub, wire))
    result.stats.update(fanout=len(vias), plane_left=[p.pad_id for p in left])


def _worker(board, kwargs, messages, stop, deadline, target, total, directory, runtime,
            acknowledgement=None, lock_path=None):
    try:
        parallel._orphaned()
        observer = SearchObserver(messages, stop, deadline, target, total, acknowledgement)
        observer.regional_recovery = board.native_easyeda and getattr(kwargs.get("options"), "regional_recovery", False)
        observer.checkpoint_lock = FileLock(lock_path) if lock_path else None
        from weaveengine.router import route_board
        relay = _Relay(messages)
        observer.runtime = runtime
        with cold.scope(directory), parallel.resource_scope(deadline=deadline, cancel=stop.is_set, runtime=runtime):
            observer.check()
            result = route_board(board, **kwargs, events=relay, _search_observer=observer)
            observer.publish(result)
            del result
            observer.finish_fill()
    except parallel.Stopped:
        pass
    except (ResourceLimit, MemoryError) as error:
        report = error.report if isinstance(error, ResourceLimit) else dict(reasons=["allocation_failed"])
        messages.put(("resource_limit", dict(report, traceback=traceback.format_exc())))
    except BaseException as error:
        messages.put(("error", f"{type(error).__name__}: {error}\n{traceback.format_exc()}"))
    finally:
        # A terminal marker follows this process's candidates in queue order.
        try:
            messages.put(("end", None), timeout=.1)
        except queue.Full:
            pass


def _checkpoint_manager(ctx):
    """A stable queue owner, independent of disposable portfolio workers.

    Manager proxy puts complete synchronously. Killing a worker mid-request
    can close only its own RPC connection, never the controller's queue pipe.
    The server also exits if its controlling routing process disappears.
    """
    manager = SyncManager(ctx=ctx, shutdown_timeout=.5)
    manager.start(initializer=parallel._orphaned)
    return manager


def route_bounded(board, control, validate, **kwargs):
    folder = cold.directory()
    with (nullcontext(folder) if folder else cold.run_folder()) as working_folder:
        return _route_bounded(board, control, validate, working_folder, **kwargs)


def _route_bounded(board, control, validate, working_folder, *, params=None, options=None, seed=0, drc_rounds=4,
                  drop_violators=True, workers=None, progress=None, events=None, resume=None, cost_overrides=None):
    """Return the best timely, independently validated candidate of one attempt.

    Exhaustion leaves ``control`` in search: the caller may try the permitted
    DFM relaxation with the SAME budget. Time/percentage goals transition it.
    """
    if not callable(validate):
        raise ValueError("A busca por metas exige um validador independente dos checkpoints")
    saturation = getattr(control, "saturation41", None) if board.native_easyeda else None
    started = time.monotonic()
    baseline = resume.get("validated_result") if resume is not None else None
    best = copy.deepcopy(baseline) if baseline is not None else _empty(board)
    if baseline is not None:
        best.kept = resume
        best.stats.pop("resource_limited", None)
    valid, total = _counts(best)
    best_key = None
    best_reference = None
    baseline_reference = None
    variant_best = {}
    contact_baselines = {}
    if control.can_search() and validate(best):
        # Validation can add native filled-plane connectivity. Read counts only
        # afterwards, exactly as for subsequent candidates.
        groups = verified_connectivity(best)
        valid, total = _counts(best, groups)
        if control.admit_search_checkpoint(valid, total):
            best.stats["bounded_checkpoint"] = True
            best.stats["checkpoint_pad_groups"] = {net: sorted(sorted(group) for group in parts) for net, parts in groups.items()}
            best_key = _quality_key(best, valid, options)
            contact_baselines[None] = (0, groups)
            if persist := getattr(events, "persist", None):
                persist(best)
            if saturation is not None:
                saturation.checkpoint(best)
            if events is not None:
                if cold.directory():
                    _checkpoint_memory(events, valid, total, dict(phase="baseline", variant=None, camadas=[]))
                events({"type": "checkpoint", "result": best.summary(), "valid": valid, "total": total})
        else:
            best.native_proof = None
            _counts(best)
    if not control.can_search():
        elapsed = time.monotonic() - started
        best.stats.update(time_route=elapsed, time_total=elapsed)
        best.stats["execution"] = control.summary()
        return best
    # The native provider pins the proof object handed to the checkpoint
    # callback. Keep that reference when restoring its routing from disk.
    best_native_proof = best.native_proof
    ctx = multiprocessing.get_context("spawn")
    stop = ctx.Event()
    acknowledgement = ctx.Event() if workers == 1 else None
    kwargs = dict(params=params, options=options, seed=seed, drc_rounds=drc_rounds,
                  drop_violators=drop_violators, workers=workers, resume=resume, cost_overrides=cost_overrides)
    process = manager = None
    lock_path = None
    seen, accepted = 0, 0
    notices = queue.SimpleQueue()
    done_sampling = Event()
    memory = None
    runtime = None
    regional_seconds = None
    policy = Pressure()
    memory_decisions = []
    updates_sent = 0
    validated = {}

    def remove_unless_retained(reference):
        with policy.checkpoints_lock:
            if str(reference.path) not in policy.retained_checkpoints:
                try:
                    reference.remove()
                except PermissionError as error:
                    # Windows may still have a reader of this superseded file.
                    # The session owns the directory and removes it on exit.
                    if getattr(error, "winerror", None) not in (5, 32):
                        raise

    def publish_memory():
        nonlocal updates_sent
        if runtime is not None:
            updates = runtime.updates[updates_sent:]
            updates_sent += len(updates)
            for event in updates:
                notices.put(event)
        while not notices.empty():
            event = notices.get()
            if event["type"] == "variant_memory":
                memory_decisions.append(event)
            if events is not None:
                events(event)

    try:
        manager = _checkpoint_manager(ctx)
        runtime = WorkerMemory(manager, working_folder)
        if board.native_easyeda and getattr(options, "regional_recovery", False):
            runtime.regional = manager.RegionalNegotiationTime()
            if getattr(options, "gestao39", False) and getattr(options, "gestao38", False):
                runtime.review39 = manager.ReviewQueue39()
        if best_key is not None:
            best_reference = baseline_reference = cold.save(best.summary(), "validated-baseline-", folder=working_folder)
            runtime.commands["baseline"] = str(best_reference.path)
            if getattr(options, "gestao38", False):
                runtime.commands["validated38"] = valid
            if getattr(runtime, "regional", None) is not None and best.kept is not None:
                runtime.commands["fill_best"] = (valid, str(best_reference.path))
                if baseline is not None and valid < total and hasattr(runtime, "review39"):
                    # Ask for a single page before the first regular plateau.
                    # No maps are loaded here. The portfolio elects the owner.
                    runtime.review39.request(runtime.commands["fill_best"], None, 0)
                    runtime.updates.append(dict(type="review39", action="resume_requested",
                                                baseline_valid=valid))
        if control.can_search():
            messages = manager.Queue(maxsize=2)
            fd, lock_path = tempfile.mkstemp(prefix="weave-checkpoint-", suffix=".lock")
            os.close(fd)
            process = ctx.Process(target=_worker, args=(board, kwargs, messages, stop, control.deadline,
                                                       control.limits.connection_percent, total, cold.directory(),
                                                       runtime, acknowledgement, lock_path), daemon=False)
            process.start()
            memory = Thread(target=monitor, args=(runtime, validated, policy, done_sampling, notices),
                            daemon=True)
            memory.start()
        while process is not None and control.can_search():
            publish_memory()
            if runtime.commands.get("safety"):
                best.stats.update(resource_limited=True, memory_safety=True)
                control.stop_search("memory_safety")
                control.finish_optimization("memory_safety")
                break
            # Do not call stop_search here. It would start the finish clock
            # before the workers have stopped or intensive recovery has run.
            if saturation is not None and saturation.poll():
                break
            try:
                kind, payload = messages.get(timeout=.05)
            except queue.Empty:
                if not process.is_alive():
                    if process.exitcode not in (None, 0):
                        raise RuntimeError(f"O processo de busca terminou inesperadamente ({process.exitcode})")
                    break
                continue
            if kind == "fill_barrier":
                runtime.commands["fill_ready"] = True
            elif kind == "candidate":
                trial = None
                fill_trial = None
                batch38 = None
                review_ticket39 = None
                fill_gain = 0
                trial_accepted = False
                trial_gain = 0
                audit = None
                try:
                    if isinstance(payload, cold.Stored):
                        candidate = payload.load()
                        payload.remove()
                    else:
                        candidate = pickle.loads(payload)
                    validation_started = time.monotonic()
                    batch38 = candidate.stats.pop("_batch38", None)
                    review_ticket39 = candidate.stats.pop("_review39", None)
                    audit = candidate.stats.pop("_sanitation", None) or dict(
                        type="checkpoint_sanitation", variant=candidate.stats.get("search_variant"),
                        round=candidate.stats.get("ripup_rounds"), phase="external_candidate",
                        rule=None, retained=False, valid_signal=None, valid_plane=None)
                    audit.update(published=True, candidate=seen + 1, decision="interrupted",
                                 incumbent_key=best_key, violations=len(candidate.violations))
                    shove = candidate.stats.pop("_shove29_trial", None)
                    if shove is not None:
                        audit.update(shove)
                    trial = candidate.stats.get("_regional_trial")
                    manager_trial = candidate.stats.pop("_manager_trial", False)
                    fill_trial = candidate.stats.get("_fill_trial")
                    seen += 1
                    if fill_trial is not None and (best_key is None or -best_key[0] != fill_trial[1]
                                                   or runtime.commands.get("fill_best") != fill_trial[1:]):
                        audit["decision"] = "superseded_checkpoint"
                        continue  # another worker already superseded the source checkpoint
                    if trial is not None and time.monotonic() >= trial[2]:
                        audit["decision"] = "regional_timeout"
                        continue
                    if candidate.violations:
                        audit["decision"] = "unresolved_violations"
                        continue
                    if not validate(candidate):
                        audit["decision"] = candidate.stats.pop("_refusal", "validation_failed")
                        continue
                    groups = verified_connectivity(candidate)
                    if (getattr(validate, "access", None) and trial is None and fill_trial is None
                            and not manager_trial and not candidate.stats.get("regional_patches")
                            and (best_key is None or connection_counts(groups)[0] >= -best_key[0]-32)):
                        candidate, groups = validate.access(candidate, groups)
                    planes = candidate.board.plane_nets
                    audit["valid_plane"] = connection_counts({n: g for n, g in groups.items() if n in planes})[0]
                    audit["valid_signal"] = connection_counts(groups)[0] - audit["valid_plane"]
                    audit["via_count"] = len(candidate.vias)
                    audit["validation_seconds"] = time.monotonic() - validation_started
                    if candidate.stats.get("regional_patches"):
                        from weaveengine.plan.signal_bridge import retained_contacts
                        from weaveengine.plan.regional import plane_witnesses_match
                        signals_ok = retained_contacts(candidate, groups)
                        planes_ok = plane_witnesses_match(candidate, groups)
                        if not signals_ok or not planes_ok:
                            if getattr(options, "gestao39", False):
                                from weaveengine.plan.signal_bridge import _pairs
                                missing = [(n, a, b) for n, a, b in _pairs(candidate.stats["regional_patches"])
                                           if not any(a in group and b in group for group in groups.get(n, ()))]
                                audit["lost_contacts39"] = len(missing)
                                audit["lost_pairs39"] = missing[:16]
                                audit["plane_contacts_ok39"] = planes_ok
                            audit["decision"] = "regional_contacts"
                            continue
                    if "_rescue33" in candidate.stats:
                        from weaveengine.plan import rescue33
                        if not control.can_search() or not rescue33.accepted(candidate, groups):
                            audit["decision"] = "rescue33_timeout_or_contacts"
                            continue
                    if shove is not None:
                        from weaveengine.plan.signal_bridge import witnessed
                        if not witnessed([shove["shove29_contact"]], groups):
                            audit["decision"] = "shove_missing_contact"
                            continue
                    allow_exchange = (shove is None and candidate.board.native_easyeda
                                      and getattr(candidate.board, "_joint_gain", False))
                    if fill_trial is not None:
                        from weaveengine.plan.regional import improves
                        from weaveengine.plan.signal_bridge import witnessed
                        saved_groups, initial_valid, _ = candidate.stats.pop("_fill_trial")
                        prior = {net: [frozenset(part) for part in parts] for net, parts in saved_groups.items()}
                        if (not control.can_search() or not improves(prior, groups, allow_exchange=allow_exchange)
                                or not witnessed(candidate.stats.pop("_signal_pairs", ()), groups)):
                            audit["decision"] = "fill_timeout" if not control.can_search() else "fill_contacts_or_gain"
                            continue
                        fill_gain = connection_counts(groups)[0] - initial_valid
                    if trial is not None:
                        from weaveengine.plan.regional import improves
                        _, prior, until = candidate.stats.pop("_regional_trial")
                        if (time.monotonic() >= until or not control.can_search()
                                or not improves(prior, groups, allow_exchange=allow_exchange)):
                            audit["decision"] = "regional_timeout" if time.monotonic() >= until or not control.can_search() else "regional_no_gain"
                            continue
                        local_gain = connection_counts(groups)[0] - connection_counts(prior)[0]
                    valid, total = _counts(candidate, groups)
                    key = _quality_key(candidate, valid, options)
                    variant = candidate.stats.get("search_variant", 0)
                    audit["candidate_key"] = key
                    previous = variant_best.get(variant)
                    if trial is not None and previous is not None and key >= previous[0]:
                        audit["decision"] = "regional_variant_not_better"
                        continue
                    if previous is None or key < previous[0]:
                        epoch = candidate.stats.get("exchange_epoch", 0)
                        prior_epoch, prior_groups = contact_baselines.get(variant, contact_baselines.get(None, (0, {})))
                        if epoch and epoch != prior_epoch:
                            from weaveengine.plan.regional import improves
                            if not improves(prior_groups, groups, allow_exchange=allow_exchange):
                                audit["decision"] = "exchange_no_gain"
                                continue
                            candidate.stats["exchange_checkpoint_gain"] = valid - connection_counts(prior_groups)[0]
                        # A tie may improve copper length but cannot justify a lost plane contact.
                        if getattr(candidate.board, "_plane_guard", False) and valid <= connection_counts(prior_groups)[0]:
                            from weaveengine._core import preserves_contacts
                            if any(not preserves_contacts([list(g) for g in prior_groups.get(net, ())],
                                                          [list(g) for g in groups.get(net, ())])
                                   for net in candidate.board.plane_nets):
                                audit["decision"] = "plane_contacts"
                                continue
                        candidate.stats["bounded_checkpoint"] = True
                        candidate.stats["checkpoint_pad_groups"] = {
                            net: sorted(sorted(group) for group in parts) for net, parts in groups.items()}
                        reference = cold.save(candidate.summary(), "validated-", folder=working_folder)
                        if trial is not None and (time.monotonic() >= until or not control.can_search()):
                            reference.remove()
                            audit["decision"] = "regional_save_timeout"
                            continue
                        variant_best[variant] = (key, reference)
                        if candidate.board.native_easyeda and getattr(options, "regional_recovery", False):
                            from weaveengine._core import merge_guides
                            guides = merge_guides(runtime.commands.get("guides20", []),
                                [(candidate.wire_net[w], a, b, candidate.wire_layer[w], candidate.polylines[w])
                                 for w, (a, b) in candidate.wire_pads.items()
                                 if w in candidate.polylines and w in candidate.wire_net and w in candidate.wire_layer],
                                {p.pad_id: p.net_id for p in candidate.board.pads if not p.is_via})
                            runtime.commands["guides20"] = guides
                            audit["guide_count20"] = len(guides)
                        if allow_exchange or getattr(candidate.board, "_plane_guard", False):
                            contact_baselines[variant] = epoch, groups
                        if trial is not None:
                            trial_accepted, trial_gain = True, local_gain
                        if getattr(candidate.board, "_regional_auto", False):
                            runtime.commands[("region_contacts", variant)] = frozenset(
                                pad for parts in groups.values() for part in parts if len(part) > 1 for pad in part)
                        if getattr(runtime, "regional", None) is not None:
                            by_pad = {pad: part for parts in groups.values() for part in parts for pad in part}
                            runtime.commands[("regional_validated", variant)] = frozenset(
                                wire for wire, (a, b) in candidate.stats.get("checkpoint_roots", {}).items()
                                if b in by_pad.get(a, ()))
                        violations = candidate.stats.get("retirement_violations", len(candidate.violations))
                        with policy.checkpoints_lock:
                            validated[variant] = ((valid, -violations, -candidate.stats["copper"]),
                                                  str(reference.path))
                        if getattr(candidate.board, "_local_rules", None) is not None:
                            runtime.commands[("local_validated", variant)] = valid
                        if previous is not None and previous[1] is not best_reference:
                            remove_unless_retained(previous[1])
                    else:
                        reference = previous[1]
                    if best_key is not None and key >= best_key:
                        # A board without topological roots can tie its empty
                        # baseline. Keep the validated topology as a source
                        # only, without declaring an improvement or replacing
                        # the incumbent until real connectivity increases.
                        if (key == best_key and getattr(runtime, "regional", None) is not None
                                and best_reference is baseline_reference and not best.kept and candidate.kept
                                and not runtime.commands.get("fill_best")):
                            runtime.commands["fill_best"] = valid, str(reference.path)
                        audit["decision"] = ("fewer_connections" if key[0] > best_key[0] else "tie_or_worse_quality")
                        continue
                    if not control.admit_search_checkpoint(valid, total):
                        audit["decision"] = "outside_budget"
                        break
                    best_key = key
                    if getattr(options, "gestao38", False):
                        runtime.commands["validated38"] = valid
                    if persist := getattr(events, "persist", None):
                        persist(candidate)
                    old_best = best_reference
                    best_reference = reference
                    best_native_proof = candidate.native_proof
                    if getattr(runtime, "regional", None) is not None:
                        runtime.commands["fill_best"] = ((valid, str(reference.path)) if candidate.kept else None)
                    if old_best is not None and old_best is not baseline_reference and all(
                            ref is not old_best for _, ref in variant_best.values()):
                        remove_unless_retained(old_best)
                    accepted += 1
                    audit.update(retained=True, decision="retained")
                    if saturation is not None:
                        saturation.checkpoint(candidate)
                    if events is not None:
                        snapshot = candidate.summary()
                        if "_finish_gates" in snapshot.stats:
                            snapshot.stats = dict(snapshot.stats)
                            snapshot.stats.pop("_finish_gates")
                        if cold.directory():
                            snapshot.kept = None  # portable routing is returned once, after search
                            _checkpoint_memory(events, valid, total, candidate.stats.get("checkpoint_memory"))
                        events({"type": "checkpoint", "result": snapshot, "valid": valid, "total": total})
                finally:
                    if batch38 is not None:
                        if review_ticket39 is not None:
                            from weaveengine.plan import review39
                            retained = bool(audit and audit.get("retained"))
                            review39.finish(runtime, review_ticket39,
                                            "retained" if retained else "rejected",
                                            retry=bool(audit and audit.get("decision") == "superseded_checkpoint"),
                                            gain=fill_gain if retained else 0)
                        runtime.commands[("ack38", batch38)] = fill_gain if audit and audit.get("retained") else 0
                    if audit is not None and events is not None:
                        audit.setdefault("validation_seconds", time.monotonic() - validation_started)
                        events(audit)
                    # A rejected replay leaves the old checkpoint current.
                    # Release its pending marker on every validation outcome.
                    if fill_trial is not None and runtime.commands.get("fill_replayed") == fill_trial[2]:
                        runtime.commands.pop("fill_replayed", None)
                    if fill_trial is not None and events is not None:
                        events(dict(type="search_operation", operation="recovery_manager" if manager_trial else "checkpoint_fill", action="validation",
                                    variant=candidate.stats.get("search_variant"), baseline_valid=fill_trial[1],
                                    valid_gain=fill_gain, best_valid=-best_key[0] if best_key else 0))
                    candidate = snapshot = None
                    if trial is not None:
                        # The validity verdict precedes waking the single-worker publisher.
                        runtime.commands[trial[0]] = trial_accepted, trial_gain
                    if acknowledgement is not None:
                        acknowledgement.set()
            elif kind == "event":
                event = pickle.loads(payload)
                if saturation is not None:
                    saturation.observe(event)
                if events is not None:
                    events(event)
                if progress is not None and event.get("type") == "progress":
                    progress(event["phase"], event.get("done", 0), event.get("total", 1))
            elif kind == "error":
                if events is not None:
                    events(dict(type="worker_error", traceback=payload))
                raise RuntimeError(payload)
            elif kind == "resource_limit":
                best.stats["resource_limited"] = True
                best.stats["memory_safety"] = True
                best.stats["resources"] = {"decisions": [payload]}
                if events is not None:
                    events(dict(type="resources", **payload))
                    events({"type": "note", "text": "Uma alocação falhou; preservado o último checkpoint validado."})
                control.stop_search("resource_limit")
                control.finish_optimization("resource_limit")
                break
            elif kind == "end":
                break
    except MemoryError:
        best.stats.update(resource_limited=True, memory_safety=True)
        memory_decisions.append(dict(type="variant_memory", action="safety",
                                     at=time.time(), reason="allocation_failed",
                                     checkpoint=str(best_reference.path) if best_reference else None))
        control.stop_search("memory_safety")
        control.finish_optimization("memory_safety")
    finally:
        try:
            stop.set()
            done_sampling.set()
            if memory is not None:
                memory.join()
            if runtime is not None and runtime.commands.get("safety"):
                best.stats.update(resource_limited=True, memory_safety=True)
                control.stop_search("memory_safety")
                control.finish_optimization("memory_safety")
            if process is not None and process.pid is not None:
                process.join(timeout=.15)
                if process.is_alive():
                    process.terminate()
                    process.join(timeout=.5)
                if process.is_alive():
                    process.kill()
                    process.join(timeout=.5)
                if not process.is_alive():
                    process.close()
            if manager is not None:
                try:
                    publish_memory()
                    if runtime is not None and getattr(runtime, "regional", None) is not None:
                        regional_seconds = runtime.regional.seconds()
                finally:
                    manager.shutdown()
        finally:
            if saturation is not None and control.stage != "search":
                saturation.dismiss()
            if lock_path:
                try:
                    os.remove(lock_path)
                except OSError:
                    pass
    if cold.directory() and events is not None:
        disk = cold.disk_report()
        events(dict(type="cold_storage", disco_bytes=disk, gravados_bytes=cold.write_report(disk)))
    if best_reference is not None:
        terminal = {k: best.stats[k] for k in ("resource_limited", "resources", "memory_safety") if k in best.stats}
        best = best_reference.load()
        best.native_proof = best_native_proof
        best.stats.update(terminal)
    best.stats["memory_control"] = {"decisions": memory_decisions, "samples": policy.samples,
                                    "peak_fraction": policy.peak_fraction, "peak_by_variant": policy.peak_by_variant,
                                    "spilled_bytes": sum(e.get("bytes_written", 0) for e in memory_decisions),
                                    "safety": bool(best.stats.get("memory_safety")), "scratch_directory": str(working_folder)}
    if regional_seconds is not None:
        best.stats["regional_negotiation"] = {"seconds": regional_seconds}
    elapsed = time.monotonic() - started
    best.stats.update(bounded_candidates=seen, bounded_accepted=accepted, time_route=elapsed, time_total=elapsed,
                      execution=control.summary())
    return best
