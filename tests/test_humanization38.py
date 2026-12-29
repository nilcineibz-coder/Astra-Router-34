"""Synthetic copper only. No routing search or wall-clock timing assumptions."""
import numpy as np
import pytest

from tests.test_easyeda_physical import board_result, pad
from weaveengine import _core
from weaveengine.execution import RunControl, RunLimits, copper_connectivity, verified_connectivity
from weaveengine.fabrication import assess_result
from weaveengine.realize.humanize import humanize_result
from weaveengine.settings import Settings


LINE = [(3., 4.), (20., 5.4)]
STRAIGHTENED = [(3., 4.), (4.4, 5.4), (20., 5.4)]


def fixture38():
    pads = [pad(i, *p, .2, 0) for i, p in enumerate(LINE)]
    design, source = board_result(pads, {10: LINE.copy()}, {10: 0})
    source.wire_pads[10] = (0, 1)
    source.stats["_finish_gates"] = (np.empty((0, 2, 2)),)
    settings = Settings(fabrication_profile="original", execution_mode="phased", estilo_cantos="45")
    now = [0.]
    control = RunControl(RunLimits(10, 100, 100), clock=lambda: now[0])
    now[0] = 10.
    control.stop_search("search_time")
    return source, design, settings, (.2, .3), control, now


def test_measured_reserve_releases_final_stages(monkeypatch):
    source, design, settings, want, control, now = fixture38()
    accepted = []

    def audit(item):
        now[0] += 1.
        return assess_result(design, item, settings, want)[0].ok

    def simulate(*args, gestao38, **kwargs):
        assert gestao38 and control.deadline == 110.
        ready, _, commit, progress = args[9:13]
        progress("schedule25", 0, "base")
        now[0] = 70.
        assert ready()  # the base stage may use more than its old 26%
        assert commit(1, [(10, STRAIGHTENED)], [], [])
        now[0] = 108.5
        assert not ready()
        progress("schedule25", 4, "projecao")
        assert ready()  # enter the dispatcher for the remaining stages
        progress("region", 1, 8, 0)
        assert not ready()
        progress("schedule25", 7, "eixos")
        assert ready()  # enough for one measured check, well below 10%
        now[0] = 109.5
        assert not ready()
        return (), (), [], []

    monkeypatch.setattr(_core, "budget25", lambda *_: pytest.fail("legacy budget"))
    monkeypatch.setattr(_core, "humanize", simulate)
    out = humanize_result(source, design, settings, want, control, audit, accepted.append,
                          lambda _: None, reconstruct=True, gestao38=True)
    stats = out.stats["humanization"]
    assert accepted == [out] and out.polylines[10] == STRAIGHTENED
    assert stats["stop_reason"] == "optimization_audit_reserve"
    assert stats["schedule25"][0]["handoff"] == "pending_audits"


def test_sweep_duration_before_repeating_base(monkeypatch):
    source, design, settings, want, control, now = fixture38()

    def simulate(*args, **kwargs):
        ready, progress = args[9], args[12]
        progress("schedule25", 0, "base")
        now[0] += 35.
        progress("rank", 1, .5, .4, True)
        assert ready()
        now[0] += 35.
        progress("rank", 2, .4, .3, True)
        assert not ready()
        progress("schedule25", 1, "estradas")
        assert ready()
        return (), (), [], []

    monkeypatch.setattr(_core, "humanize", simulate)
    out = humanize_result(source, design, settings, want, control, lambda _: False, pytest.fail,
                          lambda _: None, reconstruct=True, gestao38=True)
    assert out.stats["humanization"]["schedule25"][0]["handoff"] == "next_sweep"


def test_expired_drc_keeps_checkpoint_and_finishes_reporting(monkeypatch):
    source, design, settings, want, control, now = fixture38()

    def audit(_):
        now[0] = control.deadline
        return True

    def simulate(*args, **kwargs):
        ready, _, commit, progress = args[9:13]
        progress("schedule25", 0, "base")
        assert not commit(1, [(10, STRAIGHTENED)], [], [])
        assert not ready()
        progress("schedule25", 1, "estradas")
        return (), (), [], []

    monkeypatch.setattr(_core, "humanize", simulate)
    out = humanize_result(source, design, settings, want, control, audit, pytest.fail,
                          lambda _: None, reconstruct=True, gestao38=True)
    assert out.polylines[10] == LINE
    assert out.stats["humanization"]["stop_reason"] == "optimization_time"
    assert out.stats["humanization"]["batch_checks"][-1]["reason"] == "tempo"


def test_connectivity_veto_precedes_drc(monkeypatch):
    source, design, settings, want, control, _ = fixture38()

    def simulate(*args, **kwargs):
        commit = args[11]
        assert not commit(1, [(10, [(3., 4.), (9., 4.)])], [], [])
        return (), (), [], []

    monkeypatch.setattr(_core, "humanize", simulate)
    out = humanize_result(source, design, settings, want, control, pytest.fail, pytest.fail,
                          lambda _: None, reconstruct=True, gestao38=True)
    assert out.polylines[10] == LINE
    assert out.stats["humanization"]["batch_checks"][-1]["reason"] == "cobre"


@pytest.mark.parametrize("requested,mode,reason,reconstruct,collective", [
    (False, "phased", "search_time", True, False),
    (True, "legacy", "search_time", True, False),
    (True, "phased", "geometry_only", True, False),
    (True, "phased", "search_time", False, False),
    (True, "phased", "search_time", True, True),
])
def test_old_entry_points_preserved(monkeypatch, requested, mode, reason, reconstruct, collective):
    source, design, settings, want, control, _ = fixture38()
    settings.execution_mode = mode
    control.reason = reason

    def simulate(*args, **kwargs):
        assert "gestao38" not in kwargs
        return (), (), [], []

    monkeypatch.setattr(_core, "humanize", simulate)
    humanize_result(source, design, settings, want, control, pytest.fail, pytest.fail,
                    lambda _: None, reconstruct=reconstruct, collective_only=collective, gestao38=requested)


@pytest.mark.parametrize("approve", [False, True])
def test_native_sweeps_converge_and_preserve_copper(approve):
    source, design, settings, want, control, _ = fixture38()
    audits = []

    def audit(item):
        audits.append(item)
        return approve and assess_result(design, item, settings, want)[0].ok

    out = humanize_result(source, design, settings, want, control, audit,
                          lambda _: None, lambda _: None, reconstruct=True, gestao38=True)
    stats = out.stats["humanization"]
    history = stats["quality_history"]
    assert audits and stats["gestao38"] and stats["stop_reason"] == "no_improvement"
    assert not history[-1]["retained"]
    assert all(row["retained"] and row["score"] < row["previous"] for row in history[:-1])
    assert any(row["label"] == "regional26" for row in stats["schedule25"])
    assert verified_connectivity(out) == verified_connectivity(source)
    assert copper_connectivity(out) == copper_connectivity(source)
    assert assess_result(design, out, settings, want)[0].ok
    if approve:
        assert stats["after"]["comprimento_0_45_90_pct"] == pytest.approx(100.)
    else:
        assert len(history) == 1 and out.polylines[10] == LINE
