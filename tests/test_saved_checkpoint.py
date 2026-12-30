import pickle
import time

import pytest

from tests.test_bounded_routing import board
from tests.test_configuration_tab import app
from weaveengine import cold, saved_checkpoint
from weaveengine.io.dsn import write_dsn
from weaveengine.session import route_design
from weaveengine.settings import Settings, project_path


def settings_for_test():
    return Settings(fabrication_profile="original", workers=1, search_time_limit=1,
                    optimization_time_limit=0, smooth_corners=False, teardrops=False)


@pytest.fixture(autouse=True)
def private_storage(tmp_path, monkeypatch):
    (tmp_path / "local" / "Temp").mkdir(parents=True)
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "local"))


def test_durable_journal_and_failed_or_superseded_writer(tmp_path, monkeypatch):
    source = tmp_path / "test.dsn"
    write_dsn(board(), str(source))
    settings = settings_for_test()
    result, design, want = route_design(str(source), settings)
    owner = saved_checkpoint.begin(source)
    with cold.run_folder() as tmp, cold.scope(tmp):
        log = cold.MapArchive()
        journal = cold.MapJournal(log, 0)
        journal.append(dict(kind="flip", e=123))
        result.kept["logs"] = [journal.portable()]
        try:
            assert saved_checkpoint.write(source, settings, design, result, want, owner, final=True)
            journal.append(dict(kind="flip", e=456))
        finally:
            journal.close()
            log.close()
    assert list(saved_checkpoint.load(source)[1].kept["logs"][0]) == [dict(kind="flip", e=123)]
    owner2 = saved_checkpoint.begin(source)
    assert not saved_checkpoint.write(source, settings, design, result, want, owner, final=True)
    result.kept["logs"] = [[]]
    with monkeypatch.context() as patch:
        def fail(*args, **kwargs):
            raise OSError("disco cheio")
        patch.setattr(pickle, "dump", fail)
        with pytest.raises(OSError, match="disco cheio"):
            saved_checkpoint.write(source, settings, design, result, want, owner2, final=True)
    assert next(iter(saved_checkpoint.load(source)[1].kept["logs"][0]))["e"] == 123
    source.write_bytes(b"revisao diferente")
    with pytest.raises(ValueError, match="changed"):
        saved_checkpoint.load(source)


@pytest.mark.parametrize("close_during_search", [False, True], ids=["parar", "fechar"])
def test_desktop_stop_reopen_and_resume_native(app, tmp_path, monkeypatch, close_during_search):
    from tests.test_easyeda_native_cases import make_design
    from tests.test_easyeda_routing import named_plane_rows
    from weaveengine.app import MainWindow
    from tools.baseline import open_board

    monkeypatch.setattr(MainWindow, "_check_accel", lambda self: None)
    rows = named_plane_rows()
    for key in list(rows):
        if key[0] in ("POUR", "POURED", "LINE"):
            del rows[key]
    rows["POLY", "outline"]["path"] = ["R", 0, 600, 800, 600, 0]
    for i, x in enumerate((150, 650)):
        rows["PAD", str(i)].update(centerX=x, centerY=300,
                                   defaultPad=dict(padType="ELLIPSE", width=52, height=52))
    make_design(tmp_path, rows)
    source, _ = open_board(str(tmp_path / "synthetic.epro2"))
    settings_for_test().save(project_path(source))

    def open_window():
        window = MainWindow(str(tmp_path / "defaults.json"))
        window.interactive = False
        assert window.open(source)
        return window

    def pump_until(window, condition):
        until = time.monotonic() + 65
        while not condition():
            assert time.monotonic() < until, window.phase_label.text()
            window.pump()
            app.processEvents()
            time.sleep(.01)

    first = open_window()
    assert first.act_stop.text() == "Stop"
    first.route()
    job = first.job
    assert job is not None
    poll = job.poll
    notices = []
    def one_event():
        events = poll(limit=1)
        notices.extend((e["type"], e.get("valid"), e.get("text")) for e in events
                       if e["type"] in {"done", "error", "note", "checkpoint", "checkpoint_saved"})
        if any(e["type"] == "checkpoint_saved" and e["valid"] for e in events):
            if close_during_search:
                first.close()
            else:
                first.act_stop.trigger()
        return events
    job.poll = one_event
    try:
        pump_until(first, lambda: job.finished)
        assert first._stopping and first.result.kept and not first.result.violations, notices
        assert first._route_close_pending == close_during_search
    finally:
        job.cancel()
        first.close()
    reopened = open_window()
    try:
        assert reopened.act_route.text() == "Resume" and reopened.act_ses.isEnabled()
        kept = reopened.result.kept
        assert kept["snapshot"] and kept["validated_result"].stats["routed"] == 1
        reopened.act_route.trigger()
        assert reopened.job.resume is kept
        pump_until(reopened, lambda: reopened.job.finished)
        assert reopened.result.stats["final_accepted"] and reopened.result.stats["routed"] == 1
        assert not reopened.result.violations
    finally:
        if reopened.job:
            reopened.job.cancel()
        reopened.close()
