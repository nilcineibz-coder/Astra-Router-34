"""Layer restrictions must survive configuration editing and reject bad names."""
import copy
import json
import os

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest

pytest.importorskip("PySide6")
from PySide6.QtCore import QTimer, Qt
from PySide6.QtWidgets import QApplication, QDialog, QTabWidget

from tests.conftest import demo_board
from tests.test_configuration_tab import app
from weaveengine.app import MainWindow, NetSelectionDialog, SettingsDialog
from weaveengine.io.dsn import read_dsn, write_dsn
from weaveengine.settings import Settings


def imported_design(tmp_path):
    board = demo_board()
    board.net_names = {1: "GND", 2: "DATA,A", 3: "DATA"}
    path = tmp_path / "layers.dsn"
    write_dsn(board, str(path))
    text = path.read_text().replace("(layer F.Cu (type signal))",
                                   "(layer F.Cu (type signal))\n(layer B.Cu (type signal))\n(layer In1.Cu (type signal))")
    path.write_text(text)
    return read_dsn(str(path), layers=["F.Cu", "B.Cu"]), path


def test_layer_policy_settings_roundtrip_and_old_json_migration(tmp_path):
    path = tmp_path / "settings.json"
    rows = [dict(layer="F.Cu", mode="exclusive", nets=["GND"]),
            dict(layer="B.Cu", mode="preferred", nets=["DATA,A"], preference_factor=.25),
            dict(layer="In1.Cu", mode="blocked", nets=[])]
    settings = Settings(layer_policies=rows)
    settings.save(str(path))
    restored = Settings.load(str(path))
    assert restored == settings
    restored.layer_policies[0]["nets"].append("DATA")
    assert rows[0]["nets"] == ["GND"]
    path.write_text(json.dumps({"workers": 1}))
    assert Settings.load(str(path)).layer_policies == []
    first, second = Settings(), Settings()
    first.layer_policies.append(rows[0])
    assert second.layer_policies == []


@pytest.mark.parametrize("rows", [
    None, {}, "F.Cu", [None], [{}],
    [dict(layer="F.Cu", mode="exclusive", nets=[])],
    [dict(layer="F.Cu", mode="preferred", nets=["GND"], preference_factor=0)],
    [dict(layer="F.Cu", mode="preferred", nets=["GND"], preference_factor=1.01)],
    [dict(layer="F.Cu", mode="preferred", nets=["GND"], preference_factor=True)],
    [dict(layer="F.Cu", mode="preferred", nets=["GND"], preference_factor=float("nan"))],
    [dict(layer="F.Cu", mode="preferred", nets=["GND"], preference_factor=float("inf"))],
    [dict(layer="F.Cu", mode="exclusive", nets="GND")],
    [dict(layer="F.Cu", mode="exclusive", nets=["GND", "GND"])],
    [dict(layer="F.Cu", mode="exclusive", nets=[False])],
    [dict(layer="F.Cu", mode="free", nets=["GND"])],
    [dict(layer="F.Cu", mode="blocked", nets=["GND"])],
    [dict(layer="F.Cu", mode="undefined", nets=[])],
    [dict(layer="F.Cu", mode="free", nets=[], silently_ignore=True)],
    [dict(layer="F.Cu", mode="free", nets=[]), dict(layer="F.Cu", mode="blocked", nets=[])],
])
def test_invalid_layer_settings_are_preserved_and_block_save(tmp_path, rows):
    path = tmp_path / "bad.json"
    original = json.dumps({"layer_policies": rows})
    path.write_text(original)
    loaded = Settings.load(str(path))
    assert loaded.validation_errors()
    with pytest.raises(ValueError):
        loaded.save(str(path))
    assert path.read_text() == original  # Bad restrictions were not silently removed.


@pytest.mark.parametrize("profile", ["original", "jlcpcb"])
@pytest.mark.parametrize("row, message", [
    (dict(layer="Top", mode="exclusive", nets=["GND"]), "Camada desconhecida"),
    (dict(layer="F.Cu", mode="exclusive", nets=["gnd"]), "Redes desconhecidas"),
])
def test_unknown_layer_or_net_fails_before_rule_changes(tmp_path, profile, row, message):
    design, _ = imported_design(tmp_path)
    original_rules = copy.deepcopy(design.board.rules)
    original_constraints = copy.deepcopy(design.board.layer_constraints)
    with pytest.raises(ValueError, match=message):
        Settings(fabrication_profile=profile, layer_policies=[row], trace_width=.8).apply_rules(design)
    assert design.board.rules == original_rules
    assert design.board.layer_constraints == original_constraints


def test_table_uses_imported_layers_and_exact_net_choices(app, tmp_path):
    design, path = imported_design(tmp_path)
    editor = SettingsDialog(Settings(), str(tmp_path / "project.json"), embedded=True)
    editor.set_context(Settings(), editor.path, design=design)
    table = editor.layer_editor.table
    assert [table.item(i, 0).text() for i in range(table.rowCount())] == ["F.Cu", "B.Cu", "In1.Cu"]
    assert "Camadas e redes" in [editor.findChild(QTabWidget).tabText(i) for i in range(editor.findChild(QTabWidget).count())]
    assert editor.settings().layer_policies == []  # Merely opening the editor changes nothing.
    mode = table.cellWidget(0, 1)
    mode.setCurrentIndex(mode.findData("exclusive"))
    assert not editor.validate_configuration()
    assert "pelo menos uma rede" in editor.feedback.text()

    def choose_named_net():
        for dialog in QApplication.topLevelWidgets():
            if isinstance(dialog, NetSelectionDialog):
                for i in range(dialog.list.count()):
                    item = dialog.list.item(i)
                    item.setCheckState(Qt.Checked if item.data(Qt.UserRole) == "DATA,A" else Qt.Unchecked)
                dialog.accept()
                return
    QTimer.singleShot(0, choose_named_net)
    table.cellWidget(0, 2).click()
    assert editor.settings().layer_policies == [dict(layer="F.Cu", mode="exclusive", nets=["DATA,A"])]
    assert editor.validate_configuration()
    settings = editor.settings()
    settings.save(editor.path)
    editor.set_context(Settings.load(editor.path), editor.path, design=design)
    assert editor.settings() == settings
    settings.apply_rules(design, str(path))
    chosen_net = design.net_ids["DATA,A"]
    assert design.board.can_route(chosen_net, 0)
    assert not design.board.can_route(design.net_ids["DATA"], 0)
    assert "não cria" in editor.layer_editor.context.text()
    editor.deleteLater()


def test_editor_preserves_unknown_names_and_allows_explicit_removal(app, tmp_path):
    design, _ = imported_design(tmp_path)
    settings = Settings(layer_policies=[dict(layer="Obsolete.Cu", mode="exclusive", nets=["Old,Net"])])
    editor = SettingsDialog(settings, "unused", embedded=True)
    editor.set_context(settings, "unused", design=design)
    table = editor.layer_editor.table
    assert table.rowCount() == 4 and "não encontrada" in table.item(3, 0).text()
    assert editor.settings() == settings
    assert not editor.validate_configuration() and "Camada desconhecida" in editor.feedback.text()
    table.setCurrentCell(3, 0)
    editor.layer_editor.remove.click()
    assert editor.settings().layer_policies == []
    assert editor.validate_configuration()
    editor.deleteLater()


def test_malformed_loaded_policies_need_explicit_discard_in_editor(app, tmp_path):
    design, _ = imported_design(tmp_path)
    settings = Settings(layer_policies=None)
    editor = SettingsDialog(settings, "unused", embedded=True)
    editor.set_context(settings, "unused", design=design)
    assert editor.settings().layer_policies is None
    assert not editor.layer_editor.table.isEnabled()
    assert not editor.validate_configuration()
    editor.layer_editor.reset_invalid.click()
    assert editor.layer_editor.table.isEnabled()
    assert editor.settings().layer_policies == []
    assert editor.validate_configuration()
    editor.deleteLater()


def test_preference_factor_roundtrip_and_validation_without_silent_clamping(app, tmp_path):
    design, _ = imported_design(tmp_path)
    settings = Settings(layer_policies=[dict(layer="F.Cu", mode="preferred", nets=["GND"], preference_factor=1e-20)])
    editor = SettingsDialog(settings, "unused", embedded=True)
    editor.set_context(settings, "unused", design=design)
    assert editor.settings() == settings
    factor = editor.layer_editor.table.cellWidget(0, 3)
    factor.setText("0,25")
    assert editor.validate_configuration()
    assert editor.settings().layer_policies[0]["preference_factor"] == .25
    for text in ("", "texto", "0", "1,1", "nan", "inf"):
        factor.setText(text)
        assert not editor.validate_configuration()
    editor.deleteLater()


def test_invalid_saved_policy_blocks_job_before_process_start(app, tmp_path, monkeypatch):
    monkeypatch.setattr(MainWindow, "_check_accel", lambda self: None)
    calls = []
    monkeypatch.setattr("weaveengine.app.Job", lambda *args: calls.append(args))
    _, path = imported_design(tmp_path)
    window = MainWindow(str(tmp_path / "global.json"))
    window.interactive = False
    assert window.open(str(path))
    bad = Settings(layer_policies=[dict(layer="F.Cu", mode="exclusive", nets=["TYPO"])])
    window.configuration.load(bad)
    window.route()
    assert not calls and "Redes desconhecidas" in window.configuration.feedback.text()
    assert window.main_tabs.currentWidget() is window.configuration
    assert not window.save_project_configuration(bad)
    window.close()
