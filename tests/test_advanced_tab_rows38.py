"""The advanced navigation must preserve every original settings page."""
import os

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
pytest.importorskip("PySide6")
from PySide6.QtGui import QFont, QFontDatabase
from PySide6.QtWidgets import QApplication, QTabWidget

from weaveengine.app import SettingsDialog
from weaveengine.settings import Settings


@pytest.fixture
def ui():
    app = QApplication.instance() or QApplication([])
    before = app.font()
    font = os.path.join(os.environ.get("WINDIR", "C:/Windows"), "Fonts", "segoeui.ttf")
    if os.path.isfile(font):
        QFontDatabase.addApplicationFont(font)
        app.setFont(QFont("Segoe UI", 9))
    yield app
    app.setFont(before)


@pytest.mark.parametrize("embedded", [False, True])
def test_advanced_rows_preserve_pages_and_settings(ui, tmp_path, embedded):
    config = Settings(workers=3, trace_width=0.127)
    editor = SettingsDialog(config, str(tmp_path / "settings.json"), embedded=embedded)
    tabs = editor.findChild(QTabWidget)
    rows = editor.advanced_rows
    try:
        editor.show()
        ui.processEvents()
        assert not rows.isVisible() and tabs.tabBar().isVisible()
        assert sum(tabs.isTabVisible(i) for i in range(tabs.count())) == rows.primary_count
        assert len(rows.buttons) == tabs.count() > rows.primary_count
        for width in (1100, 520, 1560, 800):
            editor.resize(width, 710)
            editor.advanced.setChecked(True)
            for _ in range(3):
                ui.processEvents()
            assert rows.isVisible() and not tabs.tabBar().isVisible()
            for i, button in enumerate(rows.buttons):
                button.click()
                ui.processEvents()
                assert tabs.currentIndex() == i and tabs.widget(i).isVisible()
                assert button.isChecked() and sum(b.isChecked() for b in rows.buttons) == 1
                assert button.text().replace("\n", " ") == tabs.tabText(i)
                assert rows.rect().contains(button.geometry())
                assert not any(button.geometry().intersects(b.geometry()) for b in rows.buttons[i+1:])
                metrics = button.fontMetrics()
                lines = button.text().splitlines()
                assert button.width() >= max(metrics.horizontalAdvance(line) for line in lines) + 14
                assert button.height() >= metrics.height() * len(lines)
            # Selecting the same tab again must not leave the bar without a highlight.
            rows.buttons[-1].click()
            assert rows.buttons[-1].isChecked()
            tabs.setCurrentIndex(rows.primary_count)
            assert rows.buttons[rows.primary_count].isChecked()
            editor.advanced.setChecked(False)
            ui.processEvents()
            assert not rows.isVisible() and tabs.tabBar().isVisible()
            assert 0 <= tabs.currentIndex() < rows.primary_count
            assert editor.settings() == config
        assert not (tmp_path / "settings.json").exists()
    finally:
        editor.close()
        editor.deleteLater()
