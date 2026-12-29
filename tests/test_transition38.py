"""Use a real worker, controller, and native geometry on a tiny two-layer fixture."""
import time

import pytest

from tests.test_easyeda_physical import board_result, pad
from weaveengine.execution import RunControl, RunLimits, verified_connectivity, connection_counts
from weaveengine.session import route_design
from weaveengine.settings import Settings


@pytest.mark.parametrize("reason", ["exhausted", "search_time"])
def test_controller_handoff_after_verified_copper(monkeypatch, tmp_path, reason):
    design, _ = board_result([pad(0, 3, 4, .35, 0), pad(1, 20, 5.4, .35, 0)], {}, {})
    source = tmp_path / "demo.dsn"
    source.write_text("simulated input")
    monkeypatch.setattr("weaveengine.io.dsn.read_dsn", lambda path: design)
    jump = [0.]
    now = lambda: time.monotonic() + jump[0]
    control = RunControl(RunLimits(30, 0, 15), clock=now)
    settings = Settings(fabrication_profile="original", execution_mode="phased",
                        workers=1, core_backend="rust", teardrops=False,
                        humanizacao=True, acabamento=True, estilo_cantos="45",
                        recuperacao_local=True, coordenacao37=True,
                        max_ripup_rounds=1, connection_target=0)
    checkpoints = []

    def observe(event):
        if event["type"] == "checkpoint" and event["valid"] > 0:
            checkpoints.append(verified_connectivity(event["result"]))
            if reason == "search_time":
                jump[0] = 30.

    result, _, _ = route_design(str(source), settings, control=control, events=observe)
    assert checkpoints and verified_connectivity(result) == checkpoints[-1]
    assert connection_counts(verified_connectivity(result)) == (1, 1)
    assert result.stats["humanization"]["gestao38"]
    assert result.stats["final_accepted"] and result.stats["final_drc_ok"]
    assert not result.violations
    assert control.reason == reason
    assert [h["stage"] for h in control.history] == ["search", "optimize", "validate", "complete"]
