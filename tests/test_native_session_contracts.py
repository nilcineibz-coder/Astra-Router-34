"""Phase/checkpoint contracts with controlled native evidence, no KiCad process."""
import copy
from dataclasses import dataclass
from pathlib import Path
import pickle
import threading
import time
from types import SimpleNamespace

import pytest

from weaveengine.board import Board, Pad
from weaveengine.bounded import _empty, route_bounded
from weaveengine.execution import RunControl, RunLimits, connection_counts, optimize_geometry, verified_connectivity
from weaveengine.io.dsn import Design
from weaveengine.io.native_kicad import NativeExportCancelled
from weaveengine.native_proof import NativeProofProvider, result_signature
from weaveengine.native_session import NativeCheckpoints
from weaveengine.router import Result
from weaveengine.settings import Settings


@pytest.fixture(autouse=True)
def opt_into_deferred_native_backend(monkeypatch):
    monkeypatch.setattr("weaveengine.features.NATIVE_INTEGRATIONS_ENABLED", True)


PARTIAL = {0: frozenset((frozenset((0, 1)), frozenset((2,)))), 1: frozenset((frozenset((3,)),))}
COMPLETE = {0: frozenset((frozenset((0, 1, 2)),)), 1: frozenset((frozenset((3,)),))}


class Clock:
    def __init__(self):
        self.now = time.monotonic()
    def __call__(self):
        return self.now


def design_fixture():
    board = Board.rectangle(20, 15)
    board.net_names = {0: "GND", 1: "SIG"}
    board.pads = [Pad.circle(0, 2, 4, .4, 0, name="J1-1"), Pad.circle(1, 10, 4, .4, 0, name="J2-1"),
                  Pad.circle(2, 18, 4, .4, 0, name="J3-1"), Pad.circle(3, 10, 12, .4, 1, name="J4-1")]
    board.plane_nets = {0}
    board.native_fill_status = dict(source_path="source.kicad_pcb", zones=1)
    return Design("contract", board, net_ids={"GND": 0, "SIG": 1})


@dataclass(frozen=True)
class Proof:
    signature: str
    partitions: dict
    admissible: bool = True
    context_sha256: str = "same-source-rules-and-regions"
    native_complete: bool | None = None

    @property
    def complete(self):
        if self.native_complete is not None:
            return self.native_complete
        valid, total = connection_counts(self.partitions)
        return valid == total

    def matches_result(self, result):
        return self.signature == result_signature(result)

    def summary(self):
        valid, total = connection_counts(self.partitions)
        return dict(admissible=self.admissible, complete=self.complete, valid=valid, total=total)


class Provider:
    def __init__(self, actions):
        self.actions = list(actions)
        self.preserved = []
        self.closed = False

    def validate(self, candidate, want, *, deadline, cancel, on_event):
        action = self.actions.pop(0)
        if callable(action):
            return action(candidate, deadline, cancel)
        return Proof(result_signature(candidate), action)

    def preserve(self, proof):
        if proof not in self.preserved:
            self.preserved.append(proof)

    def unpin(self, proof):
        self.preserved.remove(proof)

    def close(self):
        self.closed = True


def install_provider(monkeypatch, actions):
    provider = Provider(actions)
    monkeypatch.setattr("weaveengine.native_session.NativeProofProvider", lambda *args, **kwargs: provider)
    return provider


def candidate_worker(board, kwargs, messages, stop, deadline, target, total, *unused):
    """One later search candidate; the controller still performs all validation."""
    result = _empty(board)
    result.polylines = {7: [(2, 4), (6, 5), (10, 4)]}
    result.wire_net, result.wire_layer = {7: 0}, {7: 0}
    messages.put(("candidate", pickle.dumps(result, protocol=5)))
    messages.put(("end", None))


def shorter_candidate_worker(board, kwargs, messages, stop, deadline, target, total, *unused):
    for points in ([(2, 4), (10, 9), (18, 4)], [(2, 4), (18, 4)]):
        result = _empty(board)
        result.polylines = {7: points}
        result.wire_net, result.wire_layer = {7: 0}, {7: 0}
        messages.put(("candidate", pickle.dumps(result, protocol=5)))
    messages.put(("end", None))


def test_shorter_native_candidate_with_extra_pending_item_keeps_complete_checkpoint(monkeypatch):
    design, clock = design_fixture(), Clock()
    control = RunControl(RunLimits(20, 0, 0), clock)
    def incomplete(candidate, deadline, cancelled):
        # All known terminals remain joined, but native validation found an
        # extra dangling copper item which is not a DSN terminal.
        return Proof(result_signature(candidate), COMPLETE, native_complete=False)
    provider = install_provider(monkeypatch, [
        lambda candidate, *_: Proof(result_signature(candidate), PARTIAL, admissible=False),
        COMPLETE, incomplete])
    check = NativeCheckpoints.create(design, Settings(native_plane_validation=True), (.2, .2), control, lambda event: None)
    monkeypatch.setattr("weaveengine.bounded._worker", shorter_candidate_worker)
    checkpoints = []
    def event(message):
        if message["type"] == "checkpoint":
            checkpoints.append(message["result"])
            check.commit(message["result"])
    result = route_bounded(design.board, control, lambda candidate: check.validate(candidate, "search", control.deadline), events=event)
    assert not provider.actions  # both complete and shorter-incomplete candidates were checked
    assert connection_counts(verified_connectivity(result)) == (2, 2)
    assert result.complete and result.polylines[7] == [(2, 4), (10, 9), (18, 4)]
    assert result.stats["bounded_accepted"] == 1 and len(checkpoints) == 1
    assert provider.preserved == [result.native_proof] and check.selected is result.native_proof


def test_first_checkpoint_counts_filled_connections_only_after_validation(monkeypatch):
    design, clock = design_fixture(), Clock()
    control = RunControl(RunLimits(20, 100, 0), clock)
    provider = install_provider(monkeypatch, [COMPLETE])
    check = NativeCheckpoints.create(design, Settings(native_plane_validation=True), (.2, .2), control, lambda event: None)
    assert not design.board.plane_nets
    monkeypatch.setattr("weaveengine.bounded._checkpoint_manager", lambda *args: pytest.fail("goal already proved; search must not start"))
    events = []
    def event(message):
        events.append(message)
        if message["type"] == "checkpoint":
            check.commit(message["result"])
    result = route_bounded(design.board, control, lambda candidate: check.validate(candidate, "search", control.deadline), events=event)
    assert (result.stats["routed"], result.stats["connections"]) == (2, 2)
    assert control.reason == "connection_target" and result.complete
    assert events[0]["valid"] == 2 and provider.preserved == [result.native_proof]


def test_native_required_without_proof_cannot_be_finally_accepted(monkeypatch):
    from weaveengine.session import route_design
    design = design_fixture()
    provider = install_provider(monkeypatch, [])
    monkeypatch.setattr("weaveengine.io.dsn.read_dsn", lambda path: copy.deepcopy(design))
    monkeypatch.setattr("weaveengine.fabrication.assess_result", lambda *args: (SimpleNamespace(ok=True), None))
    def search(board, **kwargs):
        # A claimed raw checkpoint is not authority to skip native evidence.
        return Result(board, [], {}, {7: [(2, 4), (18, 4)]}, {7: 0}, {7: 0}, [], [],
                      stats={"bounded_checkpoint": True})
    monkeypatch.setattr("weaveengine.router.route_board", search)
    result, _, _ = route_design("contract.dsn", Settings(native_plane_validation=True, fabrication_profile="original", optimization_time_limit=0))
    assert result.stats["routed"] == result.stats["connections"] == 2
    assert result.native_proof is None and result.stats["native_validation_required"]
    assert not result.stats["final_accepted"] and not result.complete
    assert provider.closed


@pytest.mark.parametrize("mode", ["deadline", "cancel"])
def test_search_proof_interruption_preserves_previous_valid_checkpoint(monkeypatch, mode):
    design, clock, cancel = design_fixture(), Clock(), threading.Event()
    control = RunControl(RunLimits(10, 100, 0), clock, cancelled=cancel.is_set)
    def interrupted(candidate, deadline, cancelled):
        assert deadline == control.search_started + 10
        if mode == "deadline":
            clock.now = deadline + .01
        else:
            cancel.set()
        raise NativeExportCancelled("interrupted proof")
    provider = install_provider(monkeypatch, [PARTIAL, interrupted])
    check = NativeCheckpoints.create(design, Settings(native_plane_validation=True), (.2, .2), control, lambda event: None)
    monkeypatch.setattr("weaveengine.bounded._worker", candidate_worker)
    def event(message):
        if message["type"] == "checkpoint":
            check.commit(message["result"])
    result = route_bounded(design.board, control, lambda candidate: check.validate(candidate, "search", control.deadline), events=event)
    assert result.native_proof is check.selected and provider.preserved == [result.native_proof]
    assert not result.polylines and connection_counts(verified_connectivity(result)) == (1, 2)
    assert result.stats["bounded_checkpoint"] and result.stats["bounded_accepted"] == 0
    assert control.stage == "validate" and control.reason == ("search_time" if mode == "deadline" else "cancelled")


@pytest.mark.parametrize("mode", ["deadline", "cancel"])
def test_optimization_proof_interruption_keeps_geometry_and_selected_proof(monkeypatch, mode):
    design, clock, cancel = design_fixture(), Clock(), threading.Event()
    control = RunControl(RunLimits(10, 100, 5), clock, cancelled=cancel.is_set)
    def interrupted(candidate, deadline, cancelled):
        if mode == "deadline":
            clock.now = deadline + .01
        else:
            cancel.set()
        raise NativeExportCancelled("interrupted optimization proof")
    provider = install_provider(monkeypatch, [PARTIAL, interrupted])
    check = NativeCheckpoints.create(design, Settings(native_plane_validation=True), (.2, .2), control, lambda event: None)
    best = _empty(design.board)
    best.polylines, best.wire_net, best.wire_layer = {7: [(2, 4), (6, 7), (10, 4)]}, {7: 0}, {7: 0}
    assert check.validate(best, "search", control.deadline)
    check.commit(best)
    selected = best.native_proof
    control.stop_search("exhausted")
    result = optimize_geometry(best, control, lambda candidate: check.validate(candidate, "optimize", control.deadline))
    assert result.polylines == best.polylines and result.native_proof is selected
    assert result.stats["optimization_accepted"] == 0 and check.selected is selected
    assert provider.preserved == [selected] and control.stage == "validate"


def test_operational_proof_failure_after_checkpoint_preserves_final_result(monkeypatch):
    from weaveengine.session import route_design
    design, clock = design_fixture(), Clock()
    control = RunControl(RunLimits(20, 100, 0), clock)
    def failure(candidate, deadline, cancelled):
        raise OSError("native helper temporarily unavailable")
    provider = install_provider(monkeypatch, [PARTIAL, failure])
    monkeypatch.setattr("weaveengine.io.dsn.read_dsn", lambda path: copy.deepcopy(design))
    monkeypatch.setattr("weaveengine.fabrication.assess_result", lambda *args: (SimpleNamespace(ok=True), None))
    monkeypatch.setattr("weaveengine.bounded._worker", candidate_worker)
    result, _, _ = route_design("contract.dsn", Settings(native_plane_validation=True, fabrication_profile="original", optimization_time_limit=0), control=control)
    assert result.stats["final_accepted"] and not result.complete
    assert connection_counts(verified_connectivity(result)) == (1, 2)
    assert not result.polylines and result.native_proof in provider.preserved and provider.closed
    assert result.stats["native_validation_failures"]
    assert control.reason == "native_validation_failed"


def test_relaxed_policy_initialization_failure_preserves_good_checkpoint(monkeypatch):
    from weaveengine.session import route_design
    design, clock = design_fixture(), Clock()
    control = RunControl(RunLimits(20, 100, 0), clock)
    provider, initialized = Provider([PARTIAL]), []
    def factory(candidate_design, *args, **kwargs):
        initialized.append(bool(candidate_design.fabrication.get("relaxed")))
        if len(initialized) > 1:
            raise OSError("native helper unavailable for next policy")
        return provider
    monkeypatch.setattr("weaveengine.native_session.NativeProofProvider", factory)
    monkeypatch.setattr("weaveengine.io.dsn.read_dsn", lambda path: copy.deepcopy(design))
    monkeypatch.setattr("weaveengine.fabrication.assess_result", lambda *args: (
        SimpleNamespace(ok=True), {"grade": "bom", "accepted_checked_items": True}))
    def search(board, **kwargs):
        result = _empty(board)
        assert kwargs["validate_checkpoint"](result)
        result.stats["bounded_checkpoint"] = True
        kwargs["events"]({"type": "checkpoint", "result": result})
        return result
    monkeypatch.setattr("weaveengine.router.route_board", search)
    result, selected_design, _ = route_design("contract.dsn", Settings(native_plane_validation=True,
        fabrication_profile="jlcpcb", require_good_dfm=False, optimization_time_limit=0), control=control)
    assert initialized == [False, True]
    assert not selected_design.fabrication.get("relaxed")
    assert result.stats["final_accepted"] and not result.complete
    assert connection_counts(verified_connectivity(result)) == (1, 2)
    assert provider.preserved == [result.native_proof] and provider.closed
    assert result.stats["native_validation_failures"] == ["native helper unavailable for next policy"]
    assert control.reason == "native_validation_failed"


def test_selected_native_artifact_survives_rejected_candidates_and_provider_close(monkeypatch, tmp_path):
    """Use the actual cache/pinning provider with an inexpensive native backend."""
    from weaveengine.io import native_kicad as native
    design, clock = design_fixture(), Clock()
    control = RunControl(RunLimits(1000, 100, 0), clock)
    settings = Settings(native_plane_validation=True, fabrication_profile="original")
    monkeypatch.setattr(native, "_tools", lambda tools: {"python": "fake", "cli": "fake", "timeout": 1})
    def inputs(self, result, want, cancelled):
        key = result_signature(result)
        return key, "ses-" + key, {str(self.source): "source-sha"}, "same-context"
    monkeypatch.setattr(NativeProofProvider, "_inputs", inputs)
    def export(design, result, source, destination, settings, want, *args, **kwargs):
        destination = Path(destination)
        destination.mkdir()
        (destination / "board.kicad_pcb").write_text(result_signature(result))
        terminals = [dict(id=pad.pad_id, uuid=f"uuid-{pad.pad_id}", net=design.net_names[pad.net_id], name=pad.name)
                     for pad in design.board.pads]
        partitions = [dict(net=design.net_names[net], terminals=sorted(group)) for net, groups in PARTIAL.items() for group in groups]
        return dict(ses_sha256="ses-" + result_signature(result), kicad_version="fake", complete=False,
                    native_connectivity=dict(terminals=terminals, partitions=partitions),
                    validation=dict(errors=[], unconnected=[{}]))
    monkeypatch.setattr(native, "export_native", export)
    factory = lambda d, source, s, regions: NativeProofProvider(d, source, s, regions, cache_dir=tmp_path, cache_size=1)
    monkeypatch.setattr("weaveengine.native_session.NativeProofProvider", factory)
    check = NativeCheckpoints.create(design, settings, (.2, .2), control, lambda event: None)
    selected = _empty(design.board)
    assert check.validate(selected, "search", control.deadline)
    check.commit(selected)
    first = selected.native_proof
    for index in range(6):
        candidate = _empty(design.board)
        candidate.polylines = {7: [(2, 4), (6, 5 + index * .1), (10, 4)]}
        candidate.wire_net, candidate.wire_layer = {7: 0}, {7: 0}
        assert check.validate(candidate, "search", control.deadline)
        assert Path(first.artifact_dir).is_dir()  # proposed, but never selected
    check.commit(candidate)
    replacement = candidate.native_proof
    check.close(replacement)
    assert Path(replacement.artifact_dir).is_dir()
    assert not Path(first.artifact_dir).exists()
