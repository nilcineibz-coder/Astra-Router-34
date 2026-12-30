from dataclasses import replace

from tests.test_configuration_tab import app
from weaveengine.app import SettingsDialog
from weaveengine.resume import stamp_resume, verify_resume
from weaveengine.settings import Settings
from tests.test_easyeda_native_cases import make_design
from tests.test_easyeda_routing import named_plane_rows


def test_congestion_control_roundtrips_and_accepts_existing_checkpoint(app, tmp_path):
    path = tmp_path / "projeto.json"
    path.write_text("{}", encoding="utf-8")
    legacy = Settings.load(path)
    assert legacy.options().campo_congestionamento

    editor = SettingsDialog(legacy, str(path), embedded=True)
    try:
        control = editor.controls["campo_congestionamento"]
        assert control.isChecked()
        control.setChecked(False)
        editor.settings().save(path)
        disabled = Settings.load(path)
        assert not disabled.options().campo_congestionamento
        source = tmp_path / "placa.dsn"
        source.write_bytes(b"board")
        old = stamp_resume({}, None, source, disabled)
        assert "campo_congestionamento" not in old["resume_settings"]
        verify_resume(source, replace(disabled, campo_congestionamento=True), old)
    finally:
        editor.deleteLater()


def test_native_project_reports_unavailable_field(tmp_path, monkeypatch):
    from weaveengine.plan import pressure
    monkeypatch.setattr(pressure, "gate_pressures", None)
    design = make_design(tmp_path, named_plane_rows())
    _, _, notes = Settings().apply_rules(design)
    assert any("Congestion avoidance is unavailable" in note for note in notes)
