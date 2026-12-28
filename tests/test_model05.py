"""Desktop integration and protection of the portable search snapshot."""
import time
from types import SimpleNamespace
import pytest
from tests.test_configuration_tab import app
from weaveengine.session import organization_state


def test_organize_requires_valid_native_checkpoint():
    for native, kept, violations in ((True, {}, []), (False, {"a": 1}, []), (True, {"a": 1}, [1])):
        with pytest.raises(ValueError):
            organization_state(SimpleNamespace(board=SimpleNamespace(native_easyeda=native),
                                               kept=kept, violations=violations))


def test_organize_button_skips_search(app, tmp_path, monkeypatch):
    from tests.test_easyeda_native_cases import make_design
    from tests.test_easyeda_routing import named_plane_rows
    from weaveengine.app import MainWindow
    from tools.baseline import open_board
    from weaveengine.settings import Settings, project_path
    from weaveengine.execution import verified_connectivity
    (tmp_path / "local" / "Temp").mkdir(parents=True)
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "local"))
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
    Settings(fabrication_profile="original", workers=1, search_time_limit=1,
             optimization_time_limit=1, estilo_cantos="45", teardrops=False).save(project_path(source))
    window = MainWindow(str(tmp_path / "defaults.json"))
    window.interactive = False

    def finish():
        until = time.monotonic() + 85
        job = window.job
        while not job.finished:
            assert time.monotonic() < until
            window.pump()
            app.processEvents()
            time.sleep(.01)

    try:
        assert window.open(source)
        assert not window.act_organize.isEnabled()
        window.route()
        finish()
        assert window.act_organize.isEnabled()
        before = verified_connectivity(window.result)
        kept = window.result.kept
        window.act_organize.trigger()
        assert "_organize" in window.job.resume and "_organize" not in kept
        finish()
        assert window.result.stats["geometry_only"]
        assert not window.result.violations and verified_connectivity(window.result) == before
        assert "_organize" not in window.result.kept
    finally:
        if window.job:
            window.job.cancel()
        window.close()
