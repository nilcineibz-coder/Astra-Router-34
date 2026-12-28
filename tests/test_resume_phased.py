import copy
import threading

import pytest

from weaveengine.settings import Settings
from weaveengine.session import route_design
from weaveengine.io.dsn import write_dsn
from weaveengine.resume import compatible_settings, stamp_resume, verify_resume
from tests.test_configuration_tab import app


def test_resume_identity_allows_resources_but_rejects_input_and_rules(tmp_path):
    path = tmp_path / 'board.dsn'
    path.write_text('input')
    settings = Settings()
    state = stamp_resume({}, None, path, settings)
    changed = copy.copy(settings)
    changed.workers = 1
    changed.search_time_limit = 2
    verify_resume(path, changed, state)
    changed.clearance = .4
    with pytest.raises(ValueError, match='configurações'):
        verify_resume(path, changed, state)
    path.with_suffix('.kicad_pro').write_text('{}')
    with pytest.raises(ValueError, match='arquivo de regras'):
        verify_resume(path, settings, state)
    path.write_text('different')
    with pytest.raises(ValueError, match='DSN mudou'):
        verify_resume(path, settings, state)


def test_stop_then_resume_preserves_validated_copper_and_completes(tmp_path):
    from tests.test_bounded_routing import board
    path = tmp_path / 'resume.dsn'
    write_dsn(board(), str(path))
    settings = Settings(fabrication_profile='original', workers=1,
                        search_time_limit=1, optimization_time_limit=0,
                        smooth_corners=False, teardrops=False)
    cancel = threading.Event()
    def stop_after_checkpoint(event):
        if event.get('type') == 'checkpoint' and event.get('valid', 0) > 0:
            cancel.set()
    first, _, _ = route_design(str(path), settings, events=stop_after_checkpoint, cancel_event=cancel)
    assert first.kept is not None
    assert first.stats['routed'] > 0 and first.stats['final_accepted']
    assert first.kept['validated_result'].kept is None
    resumed, _, _ = route_design(str(path), settings, resume=first.kept)
    assert resumed.stats['final_accepted'] and resumed.complete
    assert resumed.stats['routed'] >= first.stats['routed']
    fresh, _, _ = route_design(str(path), settings)
    assert fresh.complete and fresh.stats['final_accepted']


def test_operator_buttons_choose_resume_or_fresh(app, tmp_path, monkeypatch):
    from types import SimpleNamespace
    from weaveengine.app import MainWindow
    monkeypatch.setattr(MainWindow, '_check_accel', lambda self: None)
    monkeypatch.setattr(MainWindow, '_show', lambda *args: None)
    calls = []
    class Job:
        def __init__(self, dsn, settings, resume):
            calls.append(resume)
        def start(self):
            pass
        def running(self):
            return False
        def poll(self):
            return []
        def cancel(self):
            pass
    monkeypatch.setattr('weaveengine.app.Job', Job)
    window = MainWindow(str(tmp_path/'settings.json'))
    window.interactive = False
    window.dsn_path = str(tmp_path/'board.dsn')
    checkpoint = {'marker': 'valid'}
    window.result = SimpleNamespace(kept=checkpoint)
    window._idle()
    assert window.act_route.text() == 'Retomar'
    assert window.act_restart.text() == 'Iniciar do zero'
    window.route()
    assert calls == [checkpoint]
    window.restart()
    assert calls == [checkpoint, None]
    window.close()
