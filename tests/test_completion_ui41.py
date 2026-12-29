"""Interaction, saved choices and the nonblocking operator handoff."""
import os
import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
pytest.importorskip("PySide6")
from PySide6.QtCore import Qt
from PySide6.QtWidgets import QApplication, QMessageBox

from weaveengine.app import MainWindow, SettingsDialog
from weaveengine.settings import Settings
from weaveengine.session import Job, effective_config
from weaveengine.resume import compatible_settings


@pytest.fixture
def qt41():
    return QApplication.instance() or QApplication([])


def test_old_settings_new_block_and_resume(qt41, tmp_path):
    path = tmp_path / "project.json"
    path.write_text('{"execution_mode":"phased"}')
    old = Settings.load(str(path))
    assert old.modo_completude == "ask" and old.completude_minutos == 30
    form = SettingsDialog(old, str(path), embedded=True)
    form.show()
    qt41.processEvents()
    try:
        assert form.completion_block.isVisible()
        combo = form.controls["modo_completude"]
        assert combo.currentText() == "Mediante solicitação"
        combo.setCurrentIndex(combo.findData("auto"))
        assert combo.currentText() == "Automático"
        form.controls["completude_minutos"].setValue(11)
        form.settings().save(str(path))
        updated = Settings.load(str(path))
        assert effective_config(updated)["modo_completude"] == "auto"
        assert updated.completude_minutos == 11
        assert compatible_settings(old) == compatible_settings(updated)
        form.writers["execution_mode"]("legacy")
        assert not form.completion_block.isEnabled()
        form.writers["execution_mode"]("phased")
        assert form.completion_block.isEnabled()
    finally:
        form.close()


@pytest.mark.parametrize("option", ["accept", "decline", "expire", "close", "replace"])
def test_question_does_not_block_the_router(qt41, monkeypatch, tmp_path, option):
    monkeypatch.setattr(MainWindow, "_check_accel", lambda _: None)
    window = MainWindow(str(tmp_path / "app.json"))
    job = Job("local", Settings())
    assert job._reply41 is None
    job.enable_questions()
    window.job = job
    monkeypatch.setattr(job, "running", lambda: True)
    try:
        ask = dict(type="completion41", action="ask", text="Recuperar?", token=7)
        window._completion_event(ask)
        dialog = window._question41
        assert dialog.isVisible() and dialog.windowModality() == Qt.NonModal
        if option in ("accept", "decline"):
            role = QMessageBox.AcceptRole if option=="accept" else QMessageBox.RejectRole
            next(b for b in dialog.buttons() if dialog.buttonRole(b)==role).click()
            assert job._reply41.value == (7 if option=="accept" else -7)
        elif option == "expire":
            window._completion_event(dict(action="dismiss"))
            assert not job._reply41.value
        elif option == "replace":
            window._completion_event(dict(ask, token=8))
            assert not job._reply41.value
            window._question41.close()
            assert job._reply41.value == -8
        else:
            dialog.close()
            assert job._reply41.value == -7
        assert window._question41 is None
        assert window.main_tabs.tabText(window.main_tabs.indexOf(window.donation_tab)) == "Doações"
    finally:
        window._dismiss_completion()
        window.job = None
        window.close()
        qt41.processEvents()


@pytest.mark.parametrize("value", [0, -1, 1441, 2.2, True])
def test_invalid_budget(value):
    assert Settings(completude_minutos=value).validation_errors()
    assert Settings(modo_completude="invalid").validation_errors()
