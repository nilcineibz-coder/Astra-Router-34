import json
import time

import pytest

from bench.generators import random_grid
from tests.conftest import demo_board
from weaveengine.io.dsn import write_dsn
from weaveengine.session import Job
from weaveengine.settings import DESCRIPTIONS, Settings, default_path


def test_settings_round_trip_and_bad_files(tmp_path):
    path = str(tmp_path / "settings.json")
    assert Settings.load(path) == Settings.new_project()
    assert Settings.load(path).modo_completude == "ask"
    custom = Settings(workers=3, margin=0.02, teardrops=False, heuristic_weight=1.5, ignore_keepouts=True)
    custom.save(path)
    assert Settings.load(path) == custom
    data = json.load(open(path, encoding="utf-8"))
    assert data["workers"] == 3 and data["teardrops"] is False
    # hand-edited: unknown keys ignored, bad values keep their defaults, the rest is read
    data.update({"no_such_setting": 1, "margin": "not a number", "seed": 7})
    json.dump(data, open(path, "w", encoding="utf-8"))
    loaded = Settings.load(path)
    assert loaded.seed == 7 and loaded.margin == Settings().margin
    open(path, "w", encoding="utf-8").write("{ this is not json")
    assert Settings.load(path) == Settings.new_project()
    # Older saved projects must not inherit the opt-ins of a new file.
    open(path, "w", encoding="utf-8").write("{}")
    legacy = Settings.load(path)
    assert not legacy.recuperacao_local and not legacy.reconexao_dinamica33
    assert legacy.modo_completude == "ask"
    assert default_path().endswith("settings.json")
    # every setting has a label and a description for the editor
    assert set(DESCRIPTIONS) == set(vars(Settings()))
    # numbers with an "automatic" state are stored as 0 and offered as a switch, never as a magic number
    from weaveengine.settings import AUTOMATIC
    assert set(AUTOMATIC) <= set(DESCRIPTIONS)
    assert all(getattr(Settings(), name) == 0 for name in AUTOMATIC)
    assert not any("0 =" in text for _, text, _ in DESCRIPTIONS.values())


def test_settings_become_router_arguments():
    s = Settings(workers=2, refine=False, teardrop_max_width=1.2, candidates=3, heuristic_weight=1.5, use_vias=False)
    options = s.options()
    assert options.portfolio == 2 and options.refine is False and options.teardrop_max_width == 1.2 and options.vias is False
    assert s.cost_overrides() == {"K": 3, "K_reroute": 2, "max_rounds": 100, "h_weight": 1.5}


@pytest.mark.parametrize("execution_mode", ["legacy", "phased"])
def test_job_streams_events_and_returns_a_result(tmp_path, execution_mode):
    dsn = str(tmp_path / "board.dsn")
    write_dsn(demo_board(), dsn)
    job = Job(dsn, Settings(workers=2, execution_mode=execution_mode))
    seen = []
    job.start()
    last = job.wait(120, seen.append)
    assert last is not None and last["type"] == "done", last
    kinds = [e["type"] for e in seen]
    if execution_mode == "phased":
        assert "execution" in kinds and "checkpoint" in kinds
    assert kinds[0] == "status" and "board" in kinds and "progress" in kinds and "pass" in kinds
    status = seen[0]
    assert isinstance(status["compiled"], bool) and status["message"]
    assert (status["warning"] == "") == status["compiled"]
    board_event = next(e for e in seen if e["type"] == "board")
    assert len(board_event["design"].board.pads) == 6
    snaps = [e for e in seen if e["type"] == "snapshot"]
    assert {e["variant"] for e in snaps} >= {0, -1}              # live from the variants, then the outcome
    final = [e for e in snaps if e["final"]][-1]
    assert final["routed"] == final["total"] == 3 and len(final["wires"]) == 3 and final["open"] == []
    layer, net, points = final["wires"][0]
    assert layer == 0 and len(points) >= 2
    result = last["result"]
    assert result.stats["routed"] == 3 and result.layers == [] and len(result.polylines) == 3
    assert not job.running()


def test_job_can_be_cancelled(tmp_path):
    dsn = str(tmp_path / "board.dsn")
    write_dsn(random_grid(12, 12, nets=60, seed=5), dsn)        # long enough to still be running
    job = Job(dsn, Settings())
    job.start()
    deadline = time.time() + 30
    while time.time() < deadline and not any(e["type"] == "progress" for e in job.poll()):
        time.sleep(0.05)
    assert job.running()
    t = time.time()
    job.cancel()
    assert not job.running() and time.time() - t < 5
    assert job.poll() == [] or all(e["type"] != "done" for e in job.poll())


def test_job_reports_a_bad_file_instead_of_dying(tmp_path):
    path = tmp_path / "bad.dsn"
    path.write_text("(pcb broken (structure))", encoding="utf-8")
    job = Job(str(path))
    job.start()
    last = job.wait(60)
    assert last["type"] == "error" and "DSN" in last["text"]


def test_graceful_stop_keeps_last_valid_checkpoint_and_skips_optimization(tmp_path):
    from weaveengine.execution import copper_connectivity
    dsn = str(tmp_path / "cancel.dsn")
    write_dsn(random_grid(6, 6, nets=18, seed=5), dsn)
    job = Job(dsn, Settings(execution_mode="phased", fabrication_profile="original", workers=1,
                            global_selection=False, search_time_limit=2, connection_target=0,
                            optimization_time_limit=1))
    seen, checkpoints = [], []
    requested = False

    def event_received(event):
        nonlocal requested
        seen.append(event)
        if event["type"] == "checkpoint":
            checkpoints.append(event["result"])
            if not requested:
                requested = True
                job.request_stop()

    job.start()
    try:
        last = job.wait(90, event_received)
        assert last is not None and last["type"] == "done", last
        result = last["result"]
        assert requested and checkpoints
        assert result.stats["execution"]["search_stop_reason"] == "cancelled"
        assert result.stats["final_drc_ok"] and result.stats["final_accepted"]
        assert result.stats.get("optimization_accepted", 0) == 0
        assert all(item["stage"] != "optimize" for item in result.stats["execution"]["history"])
        assert copper_connectivity(result) == copper_connectivity(checkpoints[-1])
        cancelled = next(i for i, event in enumerate(seen)
                         if event["type"] == "execution" and event.get("reason") == "cancelled")
        assert all(event["type"] != "checkpoint" for event in seen[cancelled + 1:])
    finally:
        job.cancel()
