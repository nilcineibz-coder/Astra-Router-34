"""Native plane checkpoints owned by the phase coordinator, never search workers."""
from weaveengine.execution import verified_connectivity
from weaveengine.io.native_kicad import NativeExportCancelled
from weaveengine.native_proof import NativeProofProvider
from weaveengine.native_regions import resolve_regions


class NativeCheckpoints:
    def __init__(self, design, settings, want, control, emit):
        self.control, self.emit, self.want = control, emit, want
        self.provider = NativeProofProvider(design, design.board.native_fill_status["source_path"], settings,
                                            resolve_regions(design.board, settings.native_regions))
        self.selected = None
        self.has_fallback = False
        self.failure = None

    @classmethod
    def create(cls, design, settings, want, control, emit):
        from weaveengine import features
        if not features.NATIVE_INTEGRATIONS_ENABLED:
            return None
        if not settings.native_plane_validation:
            return None
        status = design.board.native_fill_status
        if not status.get("source_path"):
            if settings.native_regions:
                raise ValueError("A verificação dos planos exige a placa KiCad original ao lado do DSN. "
                                 "Reabra o projeto com o arquivo .kicad_pcb correspondente.")
            return None
        if not (status.get("zones", 0) or settings.native_regions):
            return None
        # An outline is not an electrical connection. Keep every terminal in
        # search; only the coordinator's freshly refilled proof can stop it.
        design.board.plane_nets = set()
        instance = cls(design, settings, want, control, emit)
        emit({"type": "note", "text": "Conexões dos planos serão verificadas no cobre preenchido pelo KiCad, "
              "dentro do tempo da fase. Redes ainda abertas permanecem na busca."})
        return instance

    def validate(self, candidate, stage, deadline):
        candidate.native_proof = None
        candidate.stats["native_validation_required"] = True
        if stage not in ("search", "optimize") or self.control.refresh() != stage:
            candidate.stats["native_validation_reason"] = "phase_expired"
            return False
        try:
            proof = self.provider.validate(candidate, self.want, deadline=deadline,
                cancel=self.control.cancelled,
                on_event=lambda event: self.emit(dict(type="native_validation", **event)))
        except NativeExportCancelled:
            self.control.refresh()
            candidate.stats["native_validation_reason"] = "cancelled_or_expired"
            return False
        except (OSError, ValueError) as error:
            if self.selected is None and not self.has_fallback:
                raise
            # A failed new proposal must not destroy previously validated
            # bytes. They remain publishable even if the source was edited.
            self.failure = str(error)
            self.control.stop_search("native_validation_failed")
            self.control.finish_optimization("native_validation_failed")
            self.emit({"type": "note", "text": "Verificação nativa interrompida; preservado o último "
                       "checkpoint validado. " + self.failure})
            return False
        candidate.stats["native_validation"] = proof.summary()
        if not proof.admissible or self.control.refresh() != stage:
            return False
        candidate.native_proof = proof
        verified_connectivity(candidate)  # All original terminals, exactly once.
        return True

    def commit(self, result):
        proof = result.native_proof
        if proof is None:
            return
        previous = self.selected
        self.provider.preserve(proof)
        self.selected = proof
        if previous is not None and previous != proof:
            self.provider.unpin(previous)

    def close(self, retained=None):
        if self.selected is not None and self.selected != retained:
            self.provider.unpin(self.selected)
        self.provider.close()


def saved_native_valid(result, required):
    if not required:
        return True
    if result.native_proof is None:
        return False
    try:
        verified_connectivity(result)
    except ValueError:
        return False
    return True
