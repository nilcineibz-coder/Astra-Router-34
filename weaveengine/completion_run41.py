"""Coordinate individual recovery between the topological search and the finish."""
from copy import copy
from traceback import format_exc

from weaveengine import intensive40, manual_session30, saved_checkpoint
from weaveengine.bounded import _counts
from weaveengine.completion_source41 import can_recover_copper, is_dsn, supports_completion
from weaveengine.execution import connection_counts, verified_connectivity
from weaveengine.fabrication import assess_result, permits_result
from weaveengine.resume import stamp_resume, verify_resume


def _revision(path):
    try:
        info = path.stat()
    except FileNotFoundError:
        return None
    return info.st_mtime_ns, info.st_size, info.st_ino


def _detached(result):
    # Keep the accepted copper separate from the finish and never serialize
    # a replay journal whose paths predate the new traces and vias.
    out = result.summary()
    out.kept = None
    out.stats = dict(result.stats)
    out.stats.pop("_finish_gates", None)
    out.board = copy(result.board)
    out.board.pads = list(result.board.pads)
    out.polylines = {wire: list(points) for wire, points in result.polylines.items()}
    out.vias = list(result.vias)
    out.wire_net = dict(result.wire_net)
    out.wire_layer = dict(result.wire_layer)
    out.teardrops = dict(result.teardrops)
    out.unrouted = list(result.unrouted)
    out.violations = list(result.violations)
    return out


class CompletionRun:
    """Only the owning GUI job may publish. Direct runs stay entirely in memory."""

    def __init__(self, source, settings, control, emit):
        self.source = source
        self.settings = settings
        self.control = control
        self.emit = emit
        self.gained = False
        self._owner = getattr(saved_checkpoint.publisher(), "owner", None)
        self._best = None
        self._deadline = None
        self._gate_source = None
        self._initial = self._valid = self._total = 0

    def _report(self, action, text, **details):
        if self._deadline is not None:
            details["remaining_seconds"] = max(0., self._deadline - self.control.clock())
        self.emit(dict(type="completion41", action=action, text=text, valid=self._valid,
                       total=self._total, **details))

    def _stop(self):
        # Do not call control.refresh() here. It would start the optimization
        # clock while an electrical audit or a checkpoint write is still running.
        c = self.control
        return (c.stage != "search" or bool(c.cancelled and c.cancelled())
                or c.clock() >= self._deadline)

    def _publish(self, checked):
        if not self._owner:
            return
        path = manual_session30.manual_file(self.source)
        with saved_checkpoint._locked(path.parent) as db:
            row = db.execute("SELECT owner FROM current WHERE id=1").fetchone()
            if not row or row[0] != self._owner or self._revision != _revision(path):
                raise ValueError("Another session changed this board. Its revision was preserved.")
            verify_resume(self.source, checked[2], self._stamp)
            manual_session30.store_manual(self.source, checked)
            self._revision = _revision(path)

    def _save(self, checked):
        design, result, settings, want = checked
        # intensive40._accept has already run validate() (full DRC, repour and
        # witness). Require that exact detached revision, including its contacts.
        stats = result.stats
        groups = stats["checkpoint_pad_groups"]
        valid, total = connection_counts(groups)
        if (result.kept is not None or result.violations or not stats.get("manual30")
                or not stats.get("final_accepted") or not stats.get("final_drc_ok")
                or valid <= self._valid or total != self._total
                or (valid, total) != (stats["routed"], stats["connections"])):
            raise ValueError("The gain does not match the verified copper groups.")
        manual_session30.require_saved_contacts(self._groups, groups, design.net_names)
        if self._stop():
            raise intensive40.StopWork
        self._publish(checked)
        self._best = result
        self._valid = valid
        self._groups = groups
        self.gained = True
        self.emit(dict(type="checkpoint", result=_detached(result), valid=valid, total=total, want=want))
        # Do not stop for the percentage target until the improvement is safe.
        self.control.admit_search_checkpoint(valid, total)

    def _observe(self, row):
        stage = row["stage"]
        if stage == "target":
            self._report("progress", f"Target {row['job']} · {row['net']} · {row['src']} → {row['dst']}",
                         job=row["job"], net=row["net"], workers=row["workers"])
        elif stage == "audit":
            label = ("Checking contacts and design rules in the SES." if is_dsn(self.source)
                     else "Checking contacts, planes and design rules.")
            self._report("progress", label,
                         job=row["job"], lane=row["lane"])
        elif stage == "rejected":
            self._report("rejected", row["reason"], job=row["job"], lane=row["lane"])
        elif stage == "accepted":
            self._report("accepted", f"{row['net']} · +{row['gain']} verified.",
                         job=row["job"], gain=row["gain"], lane=row["lane"], net=row["net"])
        elif stage == "complete":
            self._reason = row["reason"]
            self._jobs = row["jobs"]

    def run(self, result, design, want):
        """Spend at most the remaining search budget, with rollback on failure."""
        stats, c, settings = result.stats, self.control, self.settings
        self._valid = self._initial = stats.get("routed", 0)
        self._total = stats.get("connections", 0)
        if (c.stage != "search" or self._valid >= self._total or result.violations
                or result.native_proof is not None or not can_recover_copper(result)
                or (not result.board.native_easyeda and not is_dsn(self.source))
                or (result.board.native_easyeda and is_dsn(self.source))
                or (self.source is not None and not supports_completion(self.source, settings))
                or settings.ignore_keepouts or settings.native_plane_validation
                or stats.get("native_validation_required") or stats.get("memory_safety")
                or stats.get("resource_limited")
                or (c.limits.connection_percent and 100 * self._valid / self._total >= c.limits.connection_percent)):
            return result
        self._deadline = c.clock() + min(86400., 60. * settings.completude_minutos)
        if c.deadline is not None:
            self._deadline = min(c.deadline, self._deadline)
        if self._stop():
            return result
        self._reason, self._jobs = "tempo", 0
        self._report("started", "Intensive recovery · verifying the best routing so far.")
        try:
            if self._owner:
                # Keep the identity captured before the search. A replacement
                # DSN must never inherit the old board's recovered geometry.
                self._stamp = (getattr(saved_checkpoint.publisher(), "identity", None)
                               or stamp_resume({}, None, self.source, settings))
                verify_resume(self.source, settings, self._stamp)
                self._revision = _revision(manual_session30.manual_file(self.source))
            seed = _detached(result)
            measured, dfm = assess_result(design, seed, settings, want)
            if not permits_result(seed, measured, dfm):
                raise ValueError("The starting layout failed export DRC.")
            seed.stats.update(final_accepted=True, final_drc_ok=True, dfm=dfm)
            self._groups = verified_connectivity(seed)
            if connection_counts(self._groups) != (self._valid, self._total):
                raise ValueError("The starting count changed during copper verification.")
            # Keep the old groups if present so intensive40 checks them too.
            seed.stats.setdefault("checkpoint_pad_groups", self._groups)
            seconds = self._deadline - c.clock()
            if seconds > 0 and not self._stop():
                intensive40.run((design, seed, settings, want), seconds, self._save, self._observe,
                                self._stop, parallel=min(3, max(1, settings.effective_workers())),
                                neck=bool(seed.board.native_easyeda and settings.narrow_to_reach and settings.recuperacao_local
                                          and settings.fabrication_profile == "jlcpcb"), push=True)
            if c.reason == "connection_target":
                self._reason = c.reason
            elif c.cancelled and c.cancelled():
                self._reason = "cancelled"
            elif c.clock() >= self._deadline:
                self._reason = "tempo"
        except Exception as exc:
            self._reason = "erro"
            self._report("error", f"Recovery stopped. The last verified layout was preserved. {exc}",
                         trace=format_exc())
        gain = self._valid - self._initial
        self._report("finished", f"Recovery complete · {self._valid}/{self._total} verified · +{gain}.",
                     gain=gain, reason=self._reason, jobs=self._jobs)
        self._deadline = None
        if not self.gained:
            return result
        # _save holds the rollback revision. The finish gets its own geometry.
        self._best.stats["completion41"] = dict(initial=self._initial, valid=self._valid, gain=gain,
                                                 jobs=self._jobs, reason=self._reason)
        out = _detached(self._best)
        if not out.board.native_easyeda:
            return out  # DSN finishing uses polylines, never the old topology.
        gates = stats.get("_finish_gates") or (result.kept or {}).get("geometry_gates")
        if gates:
            out.stats["_finish_gates"] = gates
        elif result.kept:
            self._gate_source = result
        return out

    def prepare_finish(self, result, design):
        """The original mesh may guide shape, but never resume the modified route."""
        if self._gate_source is None:
            return
        original, self._gate_source = self._gate_source, None
        if not self.control.can_optimize():
            return
        from weaveengine.session import _ensure_finish_gates
        seed = copy(original)
        seed.stats = dict(original.stats)
        try:
            _ensure_finish_gates(seed, design, self.settings, self.control, self.emit)
            if gates := seed.stats.get("_finish_gates"):
                result.stats["_finish_gates"] = gates
        except Exception as exc:
            self._report("error", f"Finishing mesh unavailable. Recovered copper preserved. {exc}",
                         trace=format_exc())

    def finalize(self, result, design, want):
        """Reject cosmetic replacements that change even one recovered group."""
        if not self.gained:
            return result
        try:
            if (result.violations or not result.stats.get("final_accepted")
                    or not result.stats.get("final_drc_ok") or result.native_proof is not None):
                raise ValueError("Finishing failed final validation.")
            final = _detached(result)
            if not final.board.native_easyeda:
                manual_session30._check_dsn_draft(design, self._best, final, self.settings)
            measured, dfm = assess_result(design, final, self.settings, want)
            if not permits_result(final, measured, dfm):
                raise ValueError("Finishing failed export DRC.")
            groups = verified_connectivity(final)
            expected = {net: frozenset(frozenset(group) for group in parts)
                        for net, parts in self._groups.items()}
            if groups != expected:
                raise ValueError("Finishing changed the recovered electrical groups.")
            _counts(final, groups)
            final.stats.update(manual30=True, checkpoint_pad_groups=self._groups, dfm=dfm,
                               completion41=self._best.stats["completion41"])
            self._publish((design, final, self.settings, want))
            return final
        except Exception as exc:
            self._report("error", f"Kept the last verified recovery before finishing. {exc}",
                         trace=format_exc())
            return _detached(self._best)
