"""Single-owner handoff from negotiation to individual electrical recovery.

Only the coordinator sees both *accepted* copper and completed rounds. Keep
two progress marks and counters per variant here, never any board geometry.
"""
from time import monotonic, sleep


class Saturation41:
    MIN_ROUNDS = 6
    STALL_SECONDS = 300
    SLOW_SECONDS = 600
    RESPONSE_SECONDS = 60

    def __init__(self, control, emit, mode, minutes, reply):
        self.control, self.emit = control, emit
        self.mode, self.minutes, self.reply = mode, minutes, reply
        self.requested = False
        self.declined = False
        self.valid = self.total = self.token = 0
        self.pending = False
        self._rounds = {}
        self._last_round = {}
        self._latest = self._previous = None
        self._reason = None

    def _notify(self, action, text):
        self.emit(dict(type="completion41", action=action, text=text,
                       valid=self.valid, total=self.total, minutes=self.minutes,
                       token=self.token, reason=self._reason))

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
        self._notify("declined", "Tempo de resposta encerrado. A recuperação não será iniciada."
                     if timeout else "Recuperação intensiva recusada para esta execução.")

    def dismiss(self):
        """Invalidate an outstanding question, including any delayed Yes."""
        self.requested = False
        if self.pending:
            if self.reply.value == -self.token:
                self._decline()
            else:
                self.pending = False
                self._notify("dismiss", "O estado da busca mudou. Solicitação encerrada.")

    def checkpoint(self, result):
        """Call only after retention by the global validator, never a preview."""
        stats = result.stats
        valid, total = stats.get("routed", 0), stats.get("connections", 0)
        if (not result.board.native_easyeda or result.native_proof is not None
                or not (result.polylines or result.vias) or result.violations
                or not (stats.get("bounded_checkpoint") or stats.get("final_accepted"))
                or stats.get("final_drc_ok") is False or stats.get("final_accepted") is False
                or stats.get("memory_safety") or stats.get("resource_limited")
                or stats.get("native_validation_required") or not 0 < valid < total):
            self.dismiss()
            self.valid = self.total = 0
            self._latest = self._previous = None
            return
        if total == self.total and valid <= self.valid:
            return  # An aesthetic tie never resets electrical progress.
        # Once an invitation is withdrawn, do not immediately issue another
        # based on the same six rounds, even on a very long plateau.
        renewed = self.pending
        self.dismiss()
        mark = self.control.clock(), self._rounds.copy()
        # The previous mark starts the interval containing just one gain.
        # A larger jump must restart both windows, as must the first result.
        one = not renewed and self._latest is not None and total == self.total and valid == self.valid + 1
        self._previous = self._latest if one else mark
        self._latest = mark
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

    def _window(self):
        now = self.control.clock()
        for mark, limit, reason in ((self._latest, self.STALL_SECONDS, "stalled"),
                                    (self._previous, self.SLOW_SECONDS, "slow")):
            start, before = mark
            if now - start >= limit and any(count - before.get(v, 0) >= self.MIN_ROUNDS
                                            for v, count in self._rounds.items()):
                return reason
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
            self._reason = "exhausted" if exhausted else self._window()
            if self._reason is None:
                return False
            self.token += 1
            if self.mode == "ask":
                with self.reply.get_lock():
                    self.reply.value = 0
                self.pending = True
                why = {"stalled": "A busca está há cinco minutos ou mais sem ganho validado.",
                       "slow": "A busca ganhou apenas uma ligação nos últimos dez minutos.",
                       "exhausted": "As estratégias da busca geral se esgotaram."}
                self._notify("ask", f"{why[self._reason]} Há {self.valid} de {self.total} ligações "
                             f"válidas. Iniciar a recuperação intensiva por até {self.minutes} min, "
                             "respeitando o tempo restante da busca? Ao esgotar as estratégias, "
                             "o Astra espera uma resposta por no máximo 60 s antes do acabamento.")
                return False
        self.requested = True
        self._notify("switch", "Encerrando a negociação para recuperar uma ligação por vez.")
        return True

    def exhausted(self, result):
        """No general work remains. Only an interactive job can still be waiting."""
        self.checkpoint(result)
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
