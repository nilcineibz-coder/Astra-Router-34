import threading
from types import SimpleNamespace

from tests.test_bounded_routing import board
from tests.test_configuration_tab import app
from weaveengine.app import MainWindow
from weaveengine.execution import connection_counts
from weaveengine.io.check import session_connectivity
from weaveengine.io.dsn import write_dsn
from weaveengine.session import route_design
from weaveengine.settings import Settings


def test_stop_exports_validated_partial_before_and_after_done(tmp_path, monkeypatch, app):
    path = tmp_path / "original.dsn"
    write_dsn(board(), str(path))
    settings = Settings(fabrication_profile="original", workers=1,
                        search_time_limit=1, optimization_time_limit=0,
                        smooth_corners=False, teardrops=False)
    cancel = threading.Event()
    monkeypatch.setattr(MainWindow, "_check_accel", lambda self: None)
    win = MainWindow(str(tmp_path / "settings.json"))
    win.interactive = False
    assert win.open(str(path))
    win.settings = settings
    inbox = []
    win.job = SimpleNamespace(running=lambda: False, poll=lambda: [inbox.pop(0)], cancel=lambda: None)
    def event(message):
        if message["type"] not in ("checkpoint", "board"):
            return
        inbox.append(message)
        win.pump()
        if message["type"] == "checkpoint" and 0 < message["valid"] < message["total"]:
            win.job.running = lambda: True
            win.job.request_stop = cancel.set
            win.stop()
            win.job.running = lambda: False
            assert win.act_ses.isEnabled()
            dest = tmp_path / "during.ses"
            assert win.export_ses(str(dest))
            assert connection_counts(session_connectivity(win.routed_design, message["result"], str(dest))) == (message["valid"], message["total"])
    result, design, want = route_design(str(path), settings, events=event, cancel_event=cancel)
    assert cancel.is_set() and 0 < result.stats["routed"] < result.stats["connections"]
    win.run_key = None
    win._finished(dict(result=result.summary(), design=design, want=want, seconds=1))
    assert win.act_ses.isEnabled()
    dest = tmp_path / "after.ses"
    assert win.export_ses(str(dest))
    assert connection_counts(session_connectivity(design, result, str(dest))) == (result.stats["routed"], result.stats["connections"])
    win.job = None
    win.close()
