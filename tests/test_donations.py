"""Donation controls are independent of project data, the session and the router."""
import os
from uuid import UUID

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
pytest.importorskip("PySide6")
from PySide6.QtWidgets import QApplication, QPushButton

from weaveengine import donations
from weaveengine.app import MainWindow


def test_only_copy_on_click(tmp_path, monkeypatch):
    app = QApplication.instance() or QApplication([])
    if app.platformName() != "offscreen":
        pytest.skip("Never modify the desktop clipboard in a test")
    assert str(UUID(donations.PIX_KEY)) == donations.PIX_KEY
    monkeypatch.chdir(tmp_path)
    (tmp_path / "doacoes.local.json").write_text('{"pix":"untrusted"}', encoding="utf8")
    app.clipboard().setText("test")
    tab = donations.DonationTab()
    try:
        tab.resize(820, 650)
        tab.show()
        app.processEvents()
        assert app.clipboard().text() == "test"
        assert tab.key_label.text() == donations.PIX_KEY
        assert tab.findChildren(QPushButton) == [tab.copy_button]
        assert tab.copy_button.height() >= tab.copy_button.fontMetrics().height() + 6
        tab.copy_button.click()
        assert app.clipboard().text() == tab.key_label.text()
        assert tab.copy_button.text() == "Chave Pix copiada"
        assert tab.reset.isActive()
        tab.reset.timeout.emit()
        assert tab.copy_button.text() == "Copiar chave Pix"
    finally:
        tab.close()
        app.processEvents()


def test_return_to_board(monkeypatch, tmp_path):
    app = QApplication.instance() or QApplication([])
    monkeypatch.setattr(MainWindow, "_check_accel", lambda _: None)
    win = MainWindow(str(tmp_path / "settings.json"))
    win.interactive = False
    win.show()
    try:
        assert win.main_tabs.currentWidget() is win.view
        win.main_tabs.setCurrentWidget(win.donation_tab)
        app.processEvents()
        assert not win.main_toolbar.isVisible() and not win.routing_dock.isVisible()
        win.act_settings.trigger()
        assert win.main_tabs.currentWidget() is win.donation_tab
        win.main_tabs.setCurrentWidget(win.view)
        assert win.main_toolbar.isVisible() and win.routing_dock.isVisible()
        assert win.dsn_path is None and win.job is None
        assert not (tmp_path / "settings.json").exists()
    finally:
        win.close()
        app.processEvents()
