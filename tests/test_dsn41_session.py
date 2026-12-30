"""DSN session handoff. Only the lengthy initial search and stall clock are simulated."""
import multiprocessing
import time

import pytest

from tests.test_dsn41_engine import DSN, dsn_case
from tests.test_saturation41 import _round_worker, _setup
from tests.test_bounded_routing import board
from weaveengine import bounded, manual_session30, router, saved_checkpoint, session
from weaveengine.completion_source41 import can_recover_copper, supports_completion
from weaveengine.execution import RunControl, RunLimits, connection_counts, verified_connectivity
from weaveengine.fabrication import export_checked
from weaveengine.settings import Settings


def _partial(tmp_path):
    text = DSN.replace("(place B", "(place C 10000 5000 front 0) (place B").replace("A-1 B-1", "A-1 C-1 B-1")
    design, result, settings, _ = dsn_case(tmp_path, text)
    result.polylines[0] = [(3., 5.), (10., 5.)]
    result.wire_net[0] = result.wire_layer[0] = 0
    result.wire_pads[0] = (0, 1)
    groups = verified_connectivity(result)
    assert connection_counts(groups) == (1, 2)
    result.stats.update(bounded_checkpoint=True, routed=1, connections=2, checkpoint_pad_groups=groups)
    return tmp_path / "signal.dsn", result


@pytest.mark.parametrize("mode,answer", [("auto", None), ("ask", True), ("ask", False)])
def test_dsn_phased_handoff_round_trip(tmp_path, monkeypatch, mode, answer):
    source, seed = _partial(tmp_path)
    original = source.read_bytes()
    monkeypatch.setattr(saved_checkpoint, "directory", lambda source: tmp_path / "private")
    settings = Settings(modo_completude=mode, estagnacao_minutos=2, fabrication_profile="original",
                        search_time_limit=10, teardrops=False)
    offset = [0.]
    control = RunControl(RunLimits(600, 100, 3), clock=lambda: time.monotonic()+offset[0])
    events = []

    def emit(event):
        events.append(event)
        if event.get("action") == "ask":
            assert answer is not None
            emit.reply41.value = event["token"] if answer else -event["token"]

    if mode == "ask":
        emit.reply41 = multiprocessing.get_context("spawn").Value("i", 0)

    def initial_search(board, **kwargs):
        # Use the real reader and effective routing rules, not those from the fixture.
        seed.board = board
        assert kwargs["validate_checkpoint"](seed)
        monitor = kwargs["search_control"].saturation41
        monitor.checkpoint(seed)
        for i in range(1, 7):
            monitor.observe(dict(type="negotiation_round", variant=0, round=i))
        offset[0] += 118
        assert not monitor.poll()
        offset[0] += 2
        assert monitor.poll() == (mode == "auto")
        return seed

    monkeypatch.setattr(router, "route_board", initial_search)
    with saved_checkpoint.capture(source, settings, saved_checkpoint.begin(source), emit):
        out, design, want = session.route_design(source, settings, events=emit, control=control)
    assert events[0]["monitor_completude"] and events[0]["validacao_completude"] == "SES"
    assert not any(e.get("action") == "error" for e in events), events
    assert source.read_bytes() == original
    assert out.stats["final_accepted"] and out.stats["final_drc_ok"]
    saved = manual_session30.load_manual(source)
    if answer is False:
        assert any(e.get("action") == "declined" for e in events)
        assert saved is None and out.stats["routed"] == 1
        return
    assert out.stats["completion41"]["gain"] == 1
    assert saved[1].kept is None and out.kept is None
    assert verified_connectivity(saved[1]) == verified_connectivity(out)
    assert connection_counts(verified_connectivity(out)) == (2, 2)
    measured, _ = export_checked(design, out, tmp_path / "board.ses", settings, want)
    assert measured.ok and not out.violations
    source.write_bytes(original + b"\n")
    with pytest.raises(ValueError, match="DSN has changed"):
        manual_session30.load_manual(source)


def test_dsn_real_coordinator_exits_negotiation_with_search_budget(monkeypatch, tmp_path):
    monkeypatch.setattr(bounded, "_worker", _round_worker)
    monkeypatch.setattr(bounded, "monitor", lambda *args: None)
    monitor, clock = _setup()
    clock.now = time.monotonic()
    monitor.control.search_started = clock.now
    monitor.control.saturation41 = monitor
    pcb = board()
    assert not pcb.native_easyeda

    def observe(event):
        if event["type"] == "negotiation_round":
            clock.now += 150

    result = bounded._route_bounded(pcb, monitor.control, lambda x: True, tmp_path, workers=1, events=observe)
    assert result.stats["routed"] == 1 and result.stats["bounded_checkpoint"]
    assert monitor.requested and monitor.control.stage == "search"


def test_no_recovery_on_unproven_planes_or_unsafe_settings(tmp_path):
    source, seed = _partial(tmp_path)
    assert can_recover_copper(seed)
    seed.board.plane_nets.add(0)
    assert not can_recover_copper(seed)
    seed.stats.pop("checkpoint_pad_groups")
    assert not can_recover_copper(seed)
    assert supports_completion(source, Settings())
    assert not supports_completion(source, Settings(ignore_keepouts=True))
    assert not supports_completion(source, Settings(native_plane_validation=True))
    assert not supports_completion(tmp_path / "signal.ses", Settings())
    assert not supports_completion(tmp_path / "signal.epro2", Settings())


def test_changed_source_between_search_and_switch_prevents_publication(tmp_path, monkeypatch):
    from weaveengine.completion_run41 import CompletionRun
    source, seed = _partial(tmp_path)
    monkeypatch.setattr(saved_checkpoint, "directory", lambda source: tmp_path / "private")
    events = []
    options = Settings(fabrication_profile="original")
    with saved_checkpoint.capture(source, options, saved_checkpoint.begin(source), events.append):
        source.write_bytes(source.read_bytes() + b"\n")
        attempt = CompletionRun(source, options, RunControl(RunLimits()), events.append)
        assert attempt.run(seed, None, None) is seed
    assert not manual_session30.manual_file(source).exists()
    assert any(e.get("action") == "error" and "DSN has changed" in e["text"] for e in events)


def test_dsn_invalid_finish_keeps_recovered_copper(tmp_path):
    from weaveengine.completion_run41 import CompletionRun
    from weaveengine.io.dsn import read_dsn
    source, seed = _partial(tmp_path)
    design = read_dsn(str(source))
    settings = Settings(fabrication_profile="original")
    want = settings.apply_rules(design, str(source))[:2]
    seed.board = design.board
    events = []
    runner = CompletionRun(source, settings, RunControl(RunLimits()), events.append)
    result = runner.run(seed, design, want)
    assert runner.gained, events
    result.polylines.clear()
    final = runner.finalize(result, design, want)
    assert events[-1]["action"] == "error"
    assert final.polylines and final.kept is None
    assert connection_counts(verified_connectivity(final)) == (2, 2)
