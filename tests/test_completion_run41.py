"""Recover one electrical union, then keep it through a separate finish."""
import pytest

from tests.test_easyeda_physical import pad
from tests.test_intensive40 import case
from weaveengine import completion_run41 as adapter
from weaveengine import saved_checkpoint, manual_session30
from weaveengine.execution import RunControl, RunLimits, connection_counts, verified_connectivity
from weaveengine.io.easyeda_routing import ProjectBoard


def _source(tmp_path):
    board = tmp_path / "demo.epro2"
    board.write_bytes(b"selected source")
    return ProjectBoard.select(str(board), "local", "revision")


def _control(seconds=100, goal=100):
    return RunControl(RunLimits(seconds, goal, 30))


def test_real_bridge_commits_first_gain_then_stops_at_goal(monkeypatch):
    design, original, settings, want = case([pad(2, 11, 14, .38, 0)])
    original.kept = {"geometry_gates": ("mesh",), "logs": [object()]}
    original.stats.update(bounded_checkpoint=True, final_accepted=False, final_drc_ok=False)
    control = _control(goal=50)
    events = []
    monkeypatch.setattr(manual_session30, "store_manual", lambda *a: pytest.fail("direct call wrote a file"))
    recovery = adapter.CompletionRun(None, settings, control, events.append)
    out = recovery.run(original, design, want)
    assert recovery.gained, events
    assert control.stage == "optimize" and control.reason == "connection_target"
    assert out.kept is None and out.stats["_finish_gates"] == ("mesh",)
    assert original.kept["logs"] and not original.polylines and not original.stats["final_accepted"]
    assert connection_counts(verified_connectivity(out)) == (1, 2)
    checks = [e for e in events if e["type"] == "checkpoint"]
    assert [e["valid"] for e in checks] == [1]
    assert checks[0]["result"].kept is None and "_finish_gates" not in checks[0]["result"].stats
    assert [e["action"] for e in events if e["type"] == "completion41" and e["action"] != "progress"] == [
        "started", "accepted", "finished"]
    out.stats["humanization"] = {"batches": 3}
    final = recovery.finalize(out, design, want)
    assert final.kept is None and final.stats["completion41"]["gain"] == 1
    assert final.stats["humanization"] == {"batches": 3}
    assert "_finish_gates" not in final.stats
    assert final.stats["manual30"] and final.stats["final_drc_ok"]


def test_controller_humanizes_the_recovered_board_and_reopens_it(tmp_path, monkeypatch):
    """Only the input file parser and general search are replaced in this test."""
    import numpy as np
    from weaveengine import router, session, saturation41
    from tests.test_easyeda_physical import board_result
    from weaveengine.settings import Settings
    monkeypatch.setattr(saved_checkpoint, "directory", lambda source: tmp_path / "private")
    source = _source(tmp_path)
    pads = [pad(i, x, 8., .38, 0) for i, x in enumerate((3., 11., 19.))]
    design, original = board_result(pads, {0: [(3., 8.), (11., 8.)]}, {0: 0})
    original.wire_pads = {0: (0, 1)}
    mesh = tuple(np.array([[[8., 0.], [8., 18.]]]) for _ in design.board.layers)
    valid, total = connection_counts(verified_connectivity(original))
    original.stats.update(_finish_gates=mesh, bounded_checkpoint=True, routed=valid, connections=total)
    settings = Settings(modo_completude="auto", estagnacao_minutos=4,
                        search_time_limit=10, humanizacao=True, acabamento=True,
                        recuperacao_local=False, teardrops=False)
    monkeypatch.setattr(session, "_read_design", lambda *a, **kw: design)
    import time
    offset = [0.]
    # A hard-coded 15-minute trigger cannot fit in this 10-minute search.
    control = RunControl(RunLimits(600, 100, 60), clock=lambda: time.monotonic() + offset[0])
    monkeypatch.setattr(saturation41, "sleep", lambda _: pytest.fail("unexpected stall wait"))
    def simulated_search(*args, **kwargs):
        kwargs["search_control"].saturation41.checkpoint(original)
        offset[0] += settings.estagnacao_minutos * 60
        return original
    monkeypatch.setattr(router, "route_board", simulated_search)
    events = []
    with saved_checkpoint.capture(source, settings, saved_checkpoint.begin(source), events.append):
        result, _, _ = session.route_design(source, settings, events=events.append, control=control)
    assert connection_counts(verified_connectivity(result)) == (2, 2)
    assert result.kept is None and result.stats["humanization"]
    restored = manual_session30.load_manual(source)[1]
    assert restored.stats["humanization"] and restored.stats["completion41"]["gain"] == 1
    assert connection_counts(verified_connectivity(restored)) == (2, 2)
    assert next(e["valid"] for e in events if e.get("action") == "accepted") == 2


def test_changed_copper_after_finish_rolls_back_without_journal():
    design, original, settings, want = case()
    events = []
    recovery = adapter.CompletionRun(None, settings, _control(), events.append)
    out = recovery.run(original, design, want)
    assert recovery.gained
    saved = dict(out.polylines)
    out.polylines.clear()
    out.stats["routed"] = 1
    final = recovery.finalize(out, design, want)
    assert final.polylines == saved and final.kept is None
    assert connection_counts(verified_connectivity(final)) == (1, 1)
    assert events[-1]["action"] == "error" and events[-1]["trace"]


def test_owned_revision_reopens_and_external_change_is_not_overwritten(tmp_path, monkeypatch):
    monkeypatch.setattr(saved_checkpoint, "directory", lambda source: tmp_path / "private")
    source = _source(tmp_path)
    design, original, settings, want = case()
    events = []
    owner = saved_checkpoint.begin(source)
    with saved_checkpoint.capture(source, settings, owner, events.append):
        recovery = adapter.CompletionRun(source, settings, _control(), events.append)
        out = recovery.run(original, design, want)
        assert recovery.gained, events
        assert manual_session30.load_manual(source)[1].stats["routed"] == 1
        out.stats["humanization"] = {"batches": 2}
        recovery.finalize(out, design, want)
        restored = manual_session30.load_manual(source)[1]
        assert restored.stats.get("humanization", {}).get("batches") == 2 and restored.kept is None, events[-1]
        target = manual_session30.manual_file(source)
        target.write_bytes(b"external revision")
        recovery.finalize(out, design, want)
        assert events[-1]["action"] == "error" and target.read_bytes() == b"external revision"


def test_newer_owner_blocks_publication(tmp_path, monkeypatch):
    monkeypatch.setattr(saved_checkpoint, "directory", lambda source: tmp_path / "private")
    source = _source(tmp_path)
    design, original, settings, want = case()
    events = []
    owner = saved_checkpoint.begin(source)
    with saved_checkpoint.capture(source, settings, owner, events.append):
        recovery = adapter.CompletionRun(source, settings, _control(), events.append)
        saved_checkpoint.begin(source)
        assert recovery.run(original, design, want) is original
        assert not recovery.gained and not manual_session30.manual_file(source).exists()
        assert any(e.get("action") == "error" for e in events)


@pytest.mark.parametrize("search,expected", [(0, 60), (17, 14), (300, 60)])
def test_budget_is_minimum_of_cap_and_remaining_search(search, expected, monkeypatch):
    design, original, settings, want = case()
    settings.completude_minutos = 1
    now = [100.]
    control = RunControl(RunLimits(search, 100, 20), clock=lambda: now[0])
    now[0] += 3
    observed = []
    def fake(checkpoint, seconds, save, emit, cancelled, **kwargs):
        observed.append(seconds)
        assert not cancelled()
        now[0] += seconds
        assert cancelled() and control.stage == "search"
        return checkpoint
    monkeypatch.setattr(adapter.intensive40, "run", fake)
    recovery = adapter.CompletionRun(None, settings, control, lambda e: None)
    assert recovery.run(original, design, want) is original
    assert observed == [expected] and not recovery.gained
    control.stop_search()
    assert control.deadline - now[0] == 20


@pytest.mark.parametrize("block", ["cancel", "memory", "proof", "drc", "keepouts", "goal"])
def test_no_action_on_ineligible_checkpoint(block, monkeypatch):
    design, original, settings, want = case()
    control = _control()
    if block == "cancel":
        control.cancelled = lambda: True
    elif block == "memory":
        original.stats["memory_safety"] = True
    elif block == "proof":
        original.native_proof = object()
    elif block == "drc":
        original.violations.append("drc issue")
    elif block == "keepouts":
        settings.ignore_keepouts = True
    else:
        original.stats["routed"] = 1
    monkeypatch.setattr(adapter.intensive40, "run", lambda *a, **k: pytest.fail("unexpected call"))
    recovery = adapter.CompletionRun(None, settings, control, lambda e: None)
    assert recovery.run(original, design, want) is original
    assert recovery.finalize(original, design, want) is original


def test_only_guide_may_cross_from_original_journal(monkeypatch):
    from weaveengine import session
    design, original, settings, want = case()
    original.kept = {"snapshot": "previous journal"}
    control = _control()
    recovery = adapter.CompletionRun(None, settings, control, lambda e: None)
    out = recovery.run(original, design, want)
    def prepare(seed, *args):
        assert seed.kept is original.kept
        seed.stats["_finish_gates"] = ("mesh",)
    monkeypatch.setattr(session, "_ensure_finish_gates", prepare)
    recovery.prepare_finish(out, design)
    assert "_finish_gates" not in original.stats
    assert out.kept is None and out.stats["_finish_gates"] == ("mesh",)
