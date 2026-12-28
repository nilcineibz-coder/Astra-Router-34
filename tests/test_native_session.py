"""Phase goals use freshly filled KiCad connectivity, including at startup."""
from pathlib import Path

import pytest

from tests.test_native_kicad import native_board, kicad_tools, digest
from weaveengine.execution import connection_counts, verified_connectivity
from weaveengine.session import route_design


@pytest.fixture(autouse=True)
def opt_into_deferred_native_backend(monkeypatch):
    monkeypatch.setattr("weaveengine.features.NATIVE_INTEGRATIONS_ENABLED", True)


def test_filled_plane_reaches_goal_before_search_process_starts(native_board, monkeypatch):
    _, _, source, settings, _, _ = native_board
    settings.native_plane_validation = True
    settings.native_regions = [dict(layer="F.Cu", net="GND", area="board", connection="solid")]
    settings.search_time_limit = 2
    settings.optimization_time_limit = 0
    settings.connection_target = 100
    before = digest(source)
    events = []
    def unnecessary_search(*args, **kwargs):
        raise AssertionError("The native plane already meets the connection target")
    monkeypatch.setattr("weaveengine.bounded._checkpoint_manager", unnecessary_search)
    result, design, want = route_design(str(source.with_suffix(".dsn")), settings, events=events.append)
    assert result.native_proof is not None and result.native_proof.complete
    assert result.complete and result.stats["final_accepted"]
    assert result.stats["routed"] == result.stats["connections"] == 1
    assert connection_counts(verified_connectivity(result)) == (1, 1)
    assert result.stats["execution"]["search_stop_reason"] == "connection_target"
    assert result.polylines == {} and result.vias == []
    assert not design.board.plane_nets
    assert digest(source) == before
    final = [event for event in events if event["type"] == "snapshot" and event.get("final")][-1]
    assert final["open"] == [] and final["routed"] == final["total"] == 1
    assert Path(result.native_proof.artifact_dir).is_dir()
    assert all(digest(Path(result.native_proof.artifact_dir) / name) == value
               for name, value in result.native_proof.manifest)


def test_partial_plane_keeps_searching_until_new_copper_is_native_validated(native_board):
    _, _, source, settings, _, _ = native_board
    settings.native_plane_validation = True
    settings.native_regions = [dict(layer="F.Cu", net="GND", area="rectangle", bounds=[5, 5, 15, 15],
                                    connection="solid")]
    settings.search_time_limit = 3
    settings.optimization_time_limit = 0
    settings.connection_target = 100
    settings.workers = 1
    settings.teardrops = settings.smooth_corners = False
    events = []
    result, _, _ = route_design(str(source.with_suffix(".dsn")), settings, events=events.append)
    checkpoints = [event for event in events if event["type"] == "checkpoint"]
    assert checkpoints[0]["valid"] == 0 and checkpoints[0]["total"] == 1
    assert checkpoints[-1]["valid"] == checkpoints[-1]["total"] == 1
    assert result.complete and result.stats["final_accepted"] and result.polylines
    assert result.native_proof.matches_result(result)
    assert result.stats["execution"]["search_stop_reason"] == "connection_target"
    assert result.native_proof.report["validation"]["unconnected"] == []


def test_optimizer_removes_generated_trace_replaced_by_verified_plane(native_board):
    from weaveengine.execution import RunControl, RunLimits, optimize_geometry
    from weaveengine.fabrication import assess_result
    from weaveengine.native_session import NativeCheckpoints
    from weaveengine.router import Result
    design, _, source, settings, want, _ = native_board
    settings.native_plane_validation = True
    settings.native_regions = [dict(layer="F.Cu", net="GND", area="board", connection="solid")]
    control = RunControl(RunLimits(120, 100, 120))
    check = NativeCheckpoints.create(design, settings, want, control, lambda event: None)
    ground = design.net_ids["GND"]
    pads = sorted(p.pad_id for p in design.board.pads if p.net_id == ground and not p.is_via)
    before = digest(source)
    original = Result(design.board, [], {}, {10: [(10, -10), (20, -8), (30, -10)]},
                      {10: ground}, {10: design.board.layers.index("F.Cu")}, [], [],
                      wire_pads={10: tuple(pads)}, stats={"teardrops_in_ses": False})
    def validate(candidate):
        stage, deadline = control.stage, control.deadline
        measured, _ = assess_result(design, candidate, settings, want)
        return measured.ok and check.validate(candidate, stage, deadline)
    try:
        assert validate(original) and original.native_proof.complete
        check.commit(original)
        assert control.admit_search_checkpoint(*connection_counts(verified_connectivity(original)))
        result = optimize_geometry(original, control, validate, on_accept=check.commit)
        assert result.polylines == {} and result.vias == []
        assert result.native_proof.complete and result.complete
        assert result.stats["optimization_accepted"] == 1
        assert result.native_proof.identity_sha256 != original.native_proof.identity_sha256
        assert result.native_proof.context_sha256 == original.native_proof.context_sha256
        assert verified_connectivity(result) == verified_connectivity(original)
        assert original.polylines and digest(source) == before
    finally:
        check.close()
