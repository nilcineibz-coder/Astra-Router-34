"""Single-owner handoff from negotiation to individual electrical recovery.

Only the coordinator sees both *accepted* copper and completed rounds. Keep
one progress mark and counters per variant here, never any board geometry.
"""
from time import monotonic, sleep

from weaveengine.settings import Settings
from weaveengine.completion_source41 import can_recover_copper


class Saturation41:
    MIN_ROUNDS = 6
    RESPONSE_SECONDS = 60

    def __init__(self, control, emit, mode, minutes, reply, *, stall_minutes=Settings.estagnacao_minutos):
        self.control, self.emit = control, emit
        self.mode, self.minutes, self.reply = mode, minutes, reply
        self.stall_minutes = stall_minutes
        self.stall_label = "1 minute" if stall_minutes == 1 else f"{stall_minutes} minutes"
        self.requested = False
        self.declined = False
        self.valid = self.total = self.token = 0
        self.pending = False
        self._rounds = {}
        self._last_round = {}
        self._latest = None
        self._reason = None

    def _notify(self, action, text, **details):
        self.emit(dict(type="completion41", action=action, text=text,
                       valid=self.valid, total=self.total, minutes=self.minutes,
                       token=self.token, reason=self._reason, stall_minutes=self.stall_minutes, **details))

    def _active(self):
        # Don't call control.refresh() here. Only the session advances the
        # stage clock, after the worker tree and its scratch space are closed.
        c = self.control
        target = c.limits.connection_percent
        return (not self.declined and self.minutes > 0
                and (self.mode == "auto" or (self.mode == "ask" and self.reply is not None))
                and 0 < self.valid < self.total
                and not (target and 100 * self.valid / self.total >= target)
                and c.stage == "search" and not (c.cancelled and c.cancelled())
                and (c.deadline is None or c.clock() < c.deadline))

    def _decline(self, *, timeout=False):
        self.pending = False
        self.declined = True
        self._notify("declined", "Time to respond has expired. Skipping recovery."
                     if timeout else "Intensive recovery declined for this run.")

    def dismiss(self):
        """Invalidate an outstanding question, including any delayed Yes."""
        self.requested = False
        if self.pending:
            if self.reply.value == -self.token:
                self._decline()
            else:
                self.pending = False
                self._notify("dismiss", "Search status changed. The previous request has been closed.")

    def checkpoint(self, result):
        """Call only after retention by the global validator, never a preview."""
        stats = result.stats
        valid, total = stats.get("routed", 0), stats.get("connections", 0)
        if (result.native_proof is not None
                or not (result.polylines or result.vias) or result.violations
                or not (stats.get("bounded_checkpoint") or stats.get("final_accepted"))
                or stats.get("final_drc_ok") is False or stats.get("final_accepted") is False
                or stats.get("memory_safety") or stats.get("resource_limited")
                or stats.get("native_validation_required") or not 0 < valid < total
                or not can_recover_copper(result)):
            self.dismiss()
            self.valid = self.total = 0
            self._latest = None
            return
        if total == self.total and valid <= self.valid:
            return  # An aesthetic tie never resets electrical progress.
        # Even a single new electrical union earns a full negotiation window.
        self.dismiss()
        self._latest = self.control.clock(), self._rounds.copy()
        self.valid, self.total = valid, total

    def observe(self, event):
        if event.get("type") != "negotiation_round":
            return
        variant, number = event.get("variant"), event.get("round")
        if (type(variant) is not int or variant < 0 or type(number) is not int
                or number <= self._last_round.get(variant, 0)):
            return
        # A resumed worker can start at round 500. Count one event, not 500.
        self._last_round[variant] = number
        self._rounds[variant] = self._rounds.get(variant, 0) + 1

    def _ready_at(self):
        return self._latest[0] + self.stall_minutes * 60

    def _window(self, exhausted):
        if self.control.clock() < self._ready_at():
            return None
        if exhausted:
            return "exhausted"  # No further round can arrive.
        before = self._latest[1]
        if any(count - before.get(v, 0) >= self.MIN_ROUNDS for v, count in self._rounds.items()):
            return "stalled"
        return None

    def poll(self, *, exhausted=False):
        """Nonblocking during negotiation. True means leave just its worker loop."""
        if not self._active():
            self.dismiss()
            return False
        if self.requested:
            return True
        if self.pending:
            answer = self.reply.value
            if answer == -self.token:
                self._decline()
                return False
            if answer != self.token:
                return False
            self.pending = False
        else:
            self._reason = self._window(exhausted)
            if self._reason is None:
                return False
            self.token += 1
            if self.mode == "ask":
                with self.reply.get_lock():
                    self.reply.value = 0
                self.pending = True
                why = f"No new connection has been verified for at least {self.stall_label}."
                self._notify("ask", f"{why} {self.valid} of {self.total} connections "
                             f"verified. Start intensive recovery for up to {self.minutes} min "
                             "within the remaining search time? When search strategies run out, "
                             "Astra waits up to 60 seconds for your reply before finishing.")
                return False
        self.requested = True
        self._notify("switch", "Ending negotiation to recover one connection at a time.")
        return True

    def exhausted(self, result):
        """Respect the same stall clock after workers exit, then time the question."""
        self.checkpoint(result)
        if not self._active():
            self.dismiss()
            return False
        ready_at = self._ready_at()
        if self.control.deadline is not None and ready_at >= self.control.deadline:
            self._notify("skipped", f"Too little search time remains to wait {self.stall_label} without a gain. "
                         "Moving on to finishing.")
            return False
        if self.control.clock() < ready_at:
            self._notify("waiting", f"Search strategies exhausted. Waiting for {self.stall_label} without a gain.",
                         ready_at=ready_at)
            while self._active():
                left = ready_at - self.control.clock()
                if left <= 0:
                    break
                sleep(min(.25, left))
            else:
                self.dismiss()
                return False
        until = monotonic() + self.RESPONSE_SECONDS
        while True:
            wait = until - monotonic()
            if self.control.deadline is not None:
                wait = min(wait, self.control.deadline - self.control.clock())
            if wait <= 0 and self.pending:
                if self._active():
                    self._decline(timeout=True)
                else:
                    self.dismiss()
                return False
            if self.poll(exhausted=True):
                return True
            if not self.pending:
                return False
            sleep(min(.1, max(0., wait)))
