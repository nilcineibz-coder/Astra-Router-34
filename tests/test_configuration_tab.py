import os
import json
import time

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest

pytest.importorskip("PySide6")
from PySide6.QtWidgets import QApplication, QComboBox, QDoubleSpinBox, QTabWidget
from PySide6.QtGui import QFont, QFontDatabase

from tests.conftest import demo_board
from weaveengine.app import MainWindow, SettingsDialog
from weaveengine.io.dsn import write_dsn
from weaveengine.settings import Settings, project_path


@pytest.fixture
def app():
    instance = QApplication.instance() or QApplication([])
    # Qt's headless platform cannot discover Windows system fonts reliably.
    font = os.path.join(os.environ.get("WINDIR", "C:/Windows"), "Fonts", "segoeui.ttf")
    if os.path.exists(font):
        QFontDatabase.addApplicationFont(font)
        instance.setFont(QFont("Segoe UI", 10))
    return instance


def test_regional_negotiation_limits_are_editable_in_their_own_tab(app, tmp_path):
    editor = SettingsDialog(Settings(), str(tmp_path / "settings.json"))
    tabs = editor.findChild(QTabWidget)
    tab = next(tabs.widget(i) for i in range(tabs.count())
               if tabs.tabText(i) == "Negociação e recuperação local")
    names = ("negociacao_mesmo_bloqueio", "negociacao_bloqueios_diferentes")
    assert tab.isAncestorOf(editor.controls["negociacao_adicional_min"])
    assert [editor.controls[name].value() for name in names] == [5, 10]
    assert all(tab.isAncestorOf(editor.controls[name]) for name in names)
    for name, value in zip(names, (4, 8)):
        editor.controls[name].setValue(value)
    saved = editor.settings()
    assert tuple(getattr(saved, name) for name in names) == (4, 8)
    editor.deleteLater()


def test_native_release_controls_stay_inactive_with_old_settings(app, tmp_path, monkeypatch):
    from weaveengine import features
    from weaveengine.io.dsn import Design
    monkeypatch.setattr(features, "NATIVE_INTEGRATIONS_ENABLED", False)
    chosen = Settings(fabrication_profile="original", native_plane_validation=True,
                      native_regions=[dict(layer="OLD_LAYER", net="OLD_NET", area="board",
                                           connection="thermal", priority=0)])
    editor = SettingsDialog(chosen, str(tmp_path / "settings.json"), embedded=True)
    editor.set_context(chosen, editor.path, design=Design("dsn-only", demo_board()))
    tabs = editor.findChild(QTabWidget)
    assert "Planos (integração adiada)" in [tabs.tabText(i) for i in range(tabs.count())]
    assert "DSN → SES" in editor.native_status.text()
    assert "desativadas" in editor.native_status.text()
    assert editor.native_editor.isHidden() and not editor.native_editor.isEnabled()
    for mode in ("legacy", "phased"):
        editor.writers["execution_mode"](mode)
        control = editor.controls["native_plane_validation"]
        assert control.isHidden() and not control.isEnabled()
    assert editor.settings() == chosen  # Deferred configuration survives for future work.
    assert editor.validate_configuration()  # Old native names do not block DSN routing.
    assert editor.layer_editor.isEnabled()
    assert editor.controls["connection_target"].isEnabled()
    editor.deleteLater()


@pytest.mark.parametrize("with_proof", [False, True])
def test_native_release_export_cannot_start_work_even_with_proof(app, tmp_path, monkeypatch, with_proof):
    from weaveengine import features
    from weaveengine.io.dsn import Design
    from weaveengine.router import Result
    monkeypatch.setattr(features, "NATIVE_INTEGRATIONS_ENABLED", False)
    monkeypatch.setattr(MainWindow, "_check_accel", lambda self: None)
    window = MainWindow(str(tmp_path / "settings.json"))
    window.interactive = False
    window.dsn_path = str(tmp_path / "design.dsn")
    window.routed_design = Design("dsn-only", demo_board())
    window.result = Result(window.routed_design.board, [], {}, {}, {}, {}, [], [])
    window.result.native_proof = object() if with_proof else None
    window.routed_settings = Settings(native_plane_validation=True)
    window._ses_checkpoint = (window.routed_design, window.result, window.routed_settings, (.2, .2))
    monkeypatch.setattr(window, "_show", lambda *a: None)
    monkeypatch.setattr(window, "_native_source", lambda: pytest.fail("disabled native source lookup"))
    monkeypatch.setattr("weaveengine.app.threading.Thread", lambda *a, **k: pytest.fail("disabled native thread"))
    monkeypatch.setattr("weaveengine.app.QFileDialog.getExistingDirectory", lambda *a, **k: pytest.fail("disabled native dialog"))
    window._idle()
    assert not window.act_native.isVisible() and not window.act_native.isEnabled()
    assert window.act_ses.isEnabled() and window.act_route.isEnabled()
    destination = tmp_path / "must-not-exist"
    assert not window.export_native(str(destination))
    window.export_native_dialog()
    assert window.native_job is None and not destination.exists()
    assert "adiadas e desativadas" in window.log.toPlainText()
    window.close()


def test_mode_changes_effort_without_overwriting_rules(app):
    editor = SettingsDialog(Settings(trace_width=1.2, clearance=.4), "unused", embedded=True)
    editor.findChild(QComboBox, "routing_mode").setCurrentIndex(0)
    settings = editor.settings()
    assert settings.routing_mode == "speed" and settings.candidates == 3
    assert settings.trace_width == 1.2 and settings.clearance == .4
    custom = Settings(routing_mode="quality", candidates=7, workers=2, trace_width=.5)
    editor.load(custom)
    assert editor.settings() == custom  # loading a preset label does not reapply it
    editor.deleteLater()


def test_local_relaxation_and_good_are_mutually_exclusive(app):
    editor = SettingsDialog(Settings(), "unused", embedded=True)
    good, local = (editor.controls[name] for name in ("require_good_dfm", "relaxamento_congestionado"))
    assert good.isChecked() and not local.isEnabled()
    good.setChecked(False)
    assert local.isEnabled()
    local.setChecked(True)
    assert not good.isEnabled() and editor.settings().relaxamento_congestionado
    assert not editor.controls["relaxamento_maximo"].isHidden()
    local.setChecked(False)
    assert good.isEnabled() and editor.controls["relaxamento_maximo"].isHidden()
    editor.deleteLater()


def test_workers_control_roundtrips_and_presets_preserve_it(app, tmp_path):
    selected = Settings(workers=3)
    editor = SettingsDialog(selected, "unused", embedded=True)
    assert editor.settings() == selected
    editor.findChild(QComboBox, "routing_mode").setCurrentIndex(0)
    assert editor.settings().workers == 3
    path = str(tmp_path / "memory.json")
    editor.writers["workers"](6)
    editor.settings().save(path)
    assert Settings.load(path).workers == 6
    assert Settings(workers=True).validation_errors()
    assert Settings(workers=0).validation_errors()
    assert Settings(workers=7).validation_errors()
    editor.deleteLater()


def test_phase_controls_persist_independent_limits_and_disable_legacy(app, tmp_path):
    chosen = Settings(search_time_limit=2.5, connection_target=80, optimization_time_limit=.5, time_limit=12)
    path = str(tmp_path / "phase-settings.json")
    editor = SettingsDialog(chosen, path, embedded=True)
    tabs = editor.findChild(QTabWidget)
    assert "Metas e fases" in [tabs.tabText(i) for i in range(tabs.count())]
    assert editor.controls["search_time_limit"].isEnabled()
    assert not editor.controls["time_limit"].isEnabled()
    assert editor.settings() == chosen
    editor.writers["execution_mode"]("legacy")
    assert not editor.controls["search_time_limit"].isEnabled()
    assert not editor.controls["connection_target"].isEnabled()
    assert not editor.controls["optimization_time_limit"].isEnabled()
    assert editor.controls["time_limit"].isEnabled()
    editor.writers["execution_mode"]("phased")
    editor.writers["optimization_time_limit"](0)
    editor.writers["search_time_limit"](0)
    assert editor.validate_configuration()  # percentage alone is an enabled goal
    editor.settings().save(path)
    restored = Settings.load(path)
    assert restored.connection_target == 80 and restored.search_time_limit == 0
    assert restored.optimization_time_limit == 0 and restored.time_limit == 12
    editor.writers["connection_target"](0)
    saved = []
    editor.saved.connect(saved.append)
    editor._save()
    assert not saved and "pelo menos uma meta" in editor.feedback.text()
    editor.writers["search_time_limit"](.1)
    assert editor.validate_configuration()  # time alone is an enabled goal
    assert editor.findChild(QDoubleSpinBox, "connection_target").maximum() == 100
    editor.deleteLater()


@pytest.mark.parametrize("values", [
    {"connection_target": 101}, {"connection_target": True}, {"search_time_limit": -1},
    {"optimization_time_limit": float("inf")}, {"search_time_limit": float("nan")},
    {"search_time_limit": 0, "connection_target": 0}, {"execution_mode": "unknown"},
])
def test_invalid_phase_settings_cannot_be_saved(tmp_path, values):
    path = tmp_path / "invalid.json"
    with pytest.raises(ValueError):
        Settings(**values).save(str(path))
    assert not path.exists()


def test_phase_settings_migrate_old_limit_and_safely_repair_invalid_json(tmp_path):
    path = tmp_path / "old.json"
    path.write_text(json.dumps({"time_limit": 12.5}))
    migrated = Settings.load(str(path))
    assert migrated.execution_mode == "phased" and migrated.search_time_limit == 12.5
    assert migrated.connection_target == 100 and migrated.optimization_time_limit == 1
    path.write_text(json.dumps({"time_limit": 12.5, "search_time_limit": 0, "connection_target": 85}))
    assert Settings.load(str(path)).search_time_limit == 0
    path.write_text(json.dumps({"search_time_limit": 0, "connection_target": 0}))
    repaired = Settings.load(str(path))
    repaired.validate()
    assert repaired.search_time_limit == 30
    path.write_text(json.dumps({"connection_target": 100.1, "optimization_time_limit": "off"}))
    repaired = Settings.load(str(path))
    assert repaired.connection_target == 100 and repaired.optimization_time_limit == 1


def test_execution_events_show_actual_phase_without_legacy_eta(app, tmp_path, monkeypatch):
    class EventJob:
        def __init__(self):
            self.events = []
        def poll(self):
            events, self.events = self.events, []
            return events
        def running(self):
            return True
        def cancel(self):
            pass
    monkeypatch.setattr(MainWindow, "_check_accel", lambda self: None)
    window = MainWindow(str(tmp_path / "phase-ui.json"))
    window.interactive = False
    window.started = time.time() - 5
    window.job = EventJob()
    window.tracker = None  # The legacy estimator must not be consulted for phase events.
    window.job.events = [{"type": "execution", "stage": "search", "valid": 3, "total": 10,
                          "remaining_seconds": 30}]
    window.pump()
    assert window.pass_label.text() == "Busca"
    assert "conexões válidas: 3/10" in window.phase_label.text()
    assert "limite restante da fase:" in window.time_label.text()
    assert window.progress.maximum() == 0  # No fabricated overall completion estimate.
    phase_before = dict(window.execution)
    window.job.events = [{"type": "native_validation", "stage": "drc", "text": "Preenchendo e verificando planos"}]
    window.pump()
    assert "Preenchendo e verificando planos" in window.log.toPlainText()
    assert window.execution == phase_before
    assert window.pass_label.text() == "Busca" and "3/10" in window.phase_label.text()
    assert "limite restante da fase:" in window.time_label.text()
    window.job.events = [{"type": "execution", "stage": "optimize", "reason": "connection_target",
                          "remaining_seconds": 20}]
    window.pump()
    assert window.pass_label.text() == "Otimização"
    assert "sem criar novas vias" in window.phase_label.text()
    assert "3/10" in window.phase_label.text()
    window.job.events = [{"type": "execution", "stage": "validate", "reason": "optimization_time"}]
    window.pump()
    assert window.pass_label.text() == "Validação final"
    assert "fora dos limites" in window.time_label.text()
    assert "restante" not in window.time_label.text()
    assert window.execution["until"] is None
    window.job.events = [{"type": "memory_sample", "workers": [{}, {}], "used_fraction": .86}]
    window.pump()
    assert "86.0%" in window.statusBar().currentMessage()
    assert "2 trabalhador(es)" in window.statusBar().currentMessage()
    window.job.events = [{"type": "execution", "stage": "optimize", "reason": "memory_safety"}]
    window.pump()
    assert "limite de memória atingido" in window.phase_label.text()
    window.job.events = [{"type": "execution", "stage": "complete"}]
    window.pump()
    assert window.pass_label.text() == "Concluído"
    assert window.progress.maximum() == 1000 and window.progress.value() == 1000
    window.job = None
    window.close()


def test_new_tab_saves_and_reloads_each_project(app, tmp_path, monkeypatch):
    monkeypatch.setattr(MainWindow, "_check_accel", lambda self: None)
    global_path = str(tmp_path / "global.json")
    Settings(seed=9).save(global_path)
    a, b = str(tmp_path / "a.dsn"), str(tmp_path / "b.dsn")
    write_dsn(demo_board(), a)
    write_dsn(demo_board(), b)
    window = MainWindow(global_path)
    window.interactive = False
    assert window.main_tabs.count() == 5
    assert window.main_tabs.tabText(4) == "Doações"
    assert window.main_tabs.tabText(3) == "Assistência"
    assert window.main_tabs.tabText(2) == "IA ao vivo"
    assert window.main_tabs.tabText(1) == "Configuração do roteamento"
    assert window.open(a)
    assert window.settings.seed == 9
    window.configuration.writers["workers"](2)
    window.configuration.writers["margin"](.025)
    window.configuration._save()
    assert Settings.load(project_path(a)).margin == .025
    assert Settings.load(global_path).margin == Settings().margin
    assert window.open(b)
    assert window.settings.margin == Settings().margin
    assert window.open(a)
    assert window.settings.workers == 2 and window.settings.margin == .025
    window.edit_settings()
    assert window.main_tabs.currentWidget() is window.configuration
    window.show()
    app.processEvents()
    window.grab().save(str(tmp_path / "configuration.png"))
    window.close()


@pytest.mark.parametrize("search_reason", ["native_validation_failed", "connection_target"])
def test_native_validation_failure_labels_preserved_checkpoint_without_repeating_details(app, tmp_path, monkeypatch, search_reason):
    from weaveengine.io.dsn import Design
    from weaveengine.router import Result
    monkeypatch.setattr(MainWindow, "_check_accel", lambda self: None)
    window = MainWindow(str(tmp_path / "native-failure.json"))
    window.interactive = False
    window.run_key = None
    monkeypatch.setattr(window, "_idle", lambda: None)
    design = Design("failure", demo_board())
    result = Result(design.board, [], {}, {}, {}, {}, [], [], stats=dict(
        routed=1, connections=2, vias=0, length_ratio=1.0, final_accepted=True,
        native_validation_failures=["KiCad indisponível"],
        execution=dict(search_stop_reason=search_reason, cancelled=False)))
    window.say("Verificação nativa interrompida: KiCad indisponível")
    window._finished(dict(result=result, design=design, want=(.2, .3), settings=Settings(), seconds=2.0))
    assert window.pass_label.text() == "Checkpoint preservado"
    assert "1/2 conexões verificadas" in window.phase_label.text()
    assert "interrompida pela verificação nativa" in window.phase_label.text()
    assert window.log.toPlainText().count("KiCad indisponível") == 1
    window.close()


@pytest.mark.parametrize("groups,expected_pairs", [
    ({frozenset({1, 2, 3})}, 0),
    ({frozenset({1, 2}), frozenset({3})}, 1),
])
def test_native_final_display_uses_proven_groups_and_omits_old_search_notes(app, tmp_path, monkeypatch, groups, expected_pairs):
    from tests.test_execution import routing
    from tests.test_native_freeze import Proof
    from weaveengine.io.dsn import Design
    monkeypatch.setattr(MainWindow, "_check_accel", lambda self: None)
    window = MainWindow(str(tmp_path / "native-display.json"))
    window.interactive = False
    window.run_key = None
    result = routing()
    result.connections.clear()  # Old search pairs cannot describe newly proven native groups.
    result.native_proof = Proof({0: frozenset(groups)})
    result.stats.update(routed=2 - expected_pairs, connections=2, vias=0, ripup_rounds=0, length=12,
                        length_ratio=1, wires_per_layer={"F.Cu": 1}, plane_left=[1], buried_pads=[3],
                        execution=dict(search_stop_reason="exhausted"), final_accepted=True)
    design = Design("native", result.board, net_ids={"GND": 0})
    window.view.set_board(result.board)
    monkeypatch.setattr(window, "_idle", lambda: window._show(result))
    monkeypatch.setattr("weaveengine.app.plane_left_note", lambda *a: pytest.fail("old plane diagnostic displayed"))
    monkeypatch.setattr("weaveengine.app.unreachable_note", lambda *a: pytest.fail("old buried diagnostic displayed"))
    window._finished(dict(result=result, design=design, want=(.2, .3), settings=Settings(), seconds=2.0))
    assert len(window.view.last[1]) == expected_pairs
    if expected_pairs:
        by_id = {pad.pad_id: pad.centre for pad in result.board.pads}
        assert window.view.last[1] == [(by_id[1], by_id[3])]
    assert result.stats["plane_left"] == [1] and result.stats["buried_pads"] == [3]
    window.close()


def test_final_variant_snapshot_is_labelled_provisional_during_phase(app, tmp_path, monkeypatch):
    monkeypatch.setattr(MainWindow, "_check_accel", lambda self: None)
    window = MainWindow(str(tmp_path / "preview.json"))
    window.interactive = False
    window.execution = dict(stage="search", valid=3, total=10)
    window.phase_label.setText("conexões válidas: 3/10")
    window._draw_snapshot(dict(variant=0, final=True, wires=[], open=[], vias=[], routed=10, total=10,
                               rounds=0, overflow=0, length=0, per_layer={}))
    assert window.stats["routed"].text() == "10 / 10 (prévia)"
    assert "ainda não validada" in window.stats["showing"].text()
    assert window.phase_label.text() == "conexões válidas: 3/10"
    window.close()


def test_invalid_settings_cannot_be_saved(app, tmp_path):
    editor = SettingsDialog(Settings(), str(tmp_path / "settings.json"), embedded=True)
    editor.writers["via_diameter"](.4)
    editor.writers["via_drill"](.5)
    saved = []
    editor.saved.connect(saved.append)
    editor._save()
    assert not saved and "diâmetro" in editor.feedback.text()
    editor.deleteLater()


def test_configuration_is_locked_while_job_runs(app, tmp_path, monkeypatch):
    class BackgroundJob:
        def __init__(self, *args):
            self.active = False
        def start(self):
            self.active = True
        def running(self):
            return self.active
        def cancel(self):
            self.active = False
        def request_stop(self):
            self.stop_requested = True
        def poll(self):
            return []
    monkeypatch.setattr(MainWindow, "_check_accel", lambda self: None)
    monkeypatch.setattr("weaveengine.app.Job", BackgroundJob)
    path = str(tmp_path / "board.dsn")
    write_dsn(demo_board(), path)
    window = MainWindow(str(tmp_path / "defaults.json"))
    window.interactive = False
    assert window.open(path)
    window.route()
    assert not window.configuration.isEnabled()
    assert not window.save_project_configuration(Settings(seed=99))
    window.stop()
    assert window.job.stop_requested and not window.configuration.isEnabled()
    assert not window.act_stop.isEnabled() and window.settings.seed != 99
    window.job.active = False
    window._idle()
    assert window.configuration.isEnabled()
    window.close()


def test_dfm_choices_roundtrip_and_mode_preserves_them(app, tmp_path):
    settings = Settings(solder_mask_color="black", copper_weight="2oz", require_good_dfm=False)
    editor = SettingsDialog(settings, str(tmp_path / "dfm.json"), embedded=True)
    assert "Preta" in editor.dfm_preview.text()
    editor.findChild(QComboBox, "routing_mode").setCurrentIndex(0)
    selected = editor.settings()
    assert selected.solder_mask_color == "black" and selected.copper_weight == "2oz"
    assert not selected.require_good_dfm
    editor.findChild(QComboBox, "solder_mask_color").setCurrentIndex(0)
    assert "Verde" in editor.dfm_preview.text()
    editor.settings().save(editor.path)
    assert Settings.load(editor.path) == editor.settings()
    from tests.test_fabrication import design_with_lines
    from weaveengine.fabrication import report
    design, _ = design_with_lines()
    design.board.rules.trace_width = .15
    editor.show_dfm_report(report(design, Settings()))
    assert "Razoável" in editor.dfm_result.text() and "Largura mínima" in editor.dfm_result.text()
    assert "Pendente:" in editor.dfm_result.text()
    editor.deleteLater()


def test_import_comparison_honours_and_remembers_original_rule_choice(app, tmp_path, monkeypatch):
    from PySide6.QtCore import QTimer
    from PySide6.QtWidgets import QMessageBox
    monkeypatch.setattr(MainWindow, "_check_accel", lambda self: None)
    path = str(tmp_path / "comparison.dsn")
    write_dsn(demo_board(), path)
    window = MainWindow(str(tmp_path / "no-global-settings.json"))
    selected = []
    def choose_original():
        for dialog in QApplication.topLevelWidgets():
            if isinstance(dialog, QMessageBox):
                for button in dialog.buttons():
                    if button.text() == "Manter originais":
                        selected.append(dialog.informativeText())
                        button.click()
                        return
                dialog.reject()
    QTimer.singleShot(0, choose_original)
    assert window.open(path)
    assert selected and "Largura das trilhas" in selected[0]
    assert window.settings.fabrication_profile == "original"
    assert Settings.load(project_path(path)).fabrication_profile == "original"
    assert window.open(path)  # saved decision: no second modal dialog
    assert len(selected) == 1
    window.close()


def test_rendered_and_selected_width_follow_effective_rules(app):
    from weaveengine.app import BoardView
    from weaveengine.board import Board, Rules
    board = Board.rectangle(20, 20, Rules(trace_width=1))
    board.net_names = {0: "A"}
    view = BoardView()
    view.set_board(board)
    effective = Rules(trace_width=.2, net_drawn={0: .15})
    view.use_rules(effective)
    view.show_routing([(0, 0, [(3, 10), (17, 10)])])
    assert view.pick(10, 10)["width"] == "0.15 mm"
    assert view.trace_items[0][1] == .15
    assert board.rules.trace_width == 1  # input remains available for comparison
    view.close()



def test_layer_cost_controls_follow_the_routing_layers(app, tmp_path):
    from weaveengine.io.dsn import Design
    from tests.test_router import two_layer_wall_board

    chosen = Settings(via_cost_factor=0.3, max_vias=0, layer_cost={"B.Cu": 1.75, "Other": 2.0})
    editor = SettingsDialog(chosen, str(tmp_path / "settings.json"))
    assert editor.settings() == chosen
    editor.set_context(chosen, editor.path, design=Design("two-layer", two_layer_wall_board()))
    factor, limit = (editor.controls[key] for key in ("via_cost_factor", "max_vias"))
    assert (factor.minimum(), factor.maximum()) == (0.05, 5.0)
    assert (limit.minimum(), limit.maximum()) == (0, 12)
    by_layer = editor.layer_cost_editor.spins
    assert list(by_layer) == ["F.Cu", "B.Cu"]
    assert (by_layer["F.Cu"].value(), by_layer["B.Cu"].value()) == (1.0, 1.75)
    by_layer["F.Cu"].setValue(1.5)
    by_layer["B.Cu"].setValue(1.0)
    assert editor.settings().layer_cost == {"F.Cu": 1.5, "Other": 2.0}
    editor.restore_defaults()
    assert editor.settings().layer_cost == {}
    editor.close()

@pytest.mark.parametrize("mode, additional_minutes, round_limit", [
    ("phased", 0, None),
    ("legacy", 30, 100),
])
def test_effective_config_matches_file_and_editor(app, tmp_path, mode, additional_minutes, round_limit):
    from weaveengine.session import effective_config
    path = str(tmp_path / "config.json")
    editor = SettingsDialog(Settings(execution_mode="legacy"), path)
    try:
        # Older projects retain these values for a return to legacy mode.
        # A phased run must neither stop early nor extend its shared deadline.
        editor.writers["negociacao_adicional_min"](30)
        editor.writers["max_ripup_rounds"](100)
        editor.writers["fanout_plano_orfaos"](True)
        editor.writers["execution_mode"](mode)
        editor.writers["search_time_limit"](60)
        editor.writers["optimization_time_limit"](20)
        current = editor.settings()
        current.save(path)
        saved = Settings.load(path)
        assert saved.execution_mode == mode
        assert saved.negociacao_adicional_min == 30 and saved.max_ripup_rounds == 100
        loaded = effective_config(saved)
        assert loaded == effective_config(current)
        assert loaded["gestao38"] == (mode == "phased")
        assert loaded["negotiation_minutes"] == additional_minutes
        assert loaded["negotiation_round_limit"] == round_limit
        assert (loaded["search_minutes"], loaded["optimization_minutes"]) == (60, 20)
        assert loaded["options"]["fanout_plano_orfaos"]
    finally:
        editor.deleteLater()
