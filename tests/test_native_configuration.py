import copy
import json
import os
import threading
import time
from dataclasses import asdict

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest
from shapely.geometry import Polygon, MultiPolygon, box

from weaveengine.board import Board
from weaveengine.io.dsn import Design
from weaveengine.layer_policy import apply_policies
from weaveengine.native_regions import resolve_regions, validate_regions
from weaveengine.settings import Settings


@pytest.fixture(autouse=True)
def native_integrations(monkeypatch):
    """Exercise the retained integration explicitly, despite the release gate."""
    from weaveengine import features
    monkeypatch.setattr(features, "NATIVE_INTEGRATIONS_ENABLED", True)


def board():
    return Board(Polygon([(0, -10), (10, -10), (10, 0), (0, 0)],
                         [[(3, -3), (4, -3), (4, -4), (3, -4)]]),
                 layers=["F.Cu", "B.Cu"], net_names={0: "GND", 1: "VCC"})


def region(**changes):
    return dict(dict(layer="B.Cu", net="GND", area="board", connection="thermal", priority=0), **changes)


def test_full_board_zone_preserves_cutout_and_does_not_change_routing():
    b = board()
    before = copy.deepcopy(b)
    resolved = resolve_regions(b, [region()])
    assert len(resolved) == 1
    assert Polygon(resolved[0]["outline"], resolved[0]["holes"]).equals(b.outline)
    assert b == before and not b.plane_nets and not b.pours and not b.native_fills


def test_rectangle_uses_cad_y_and_clips_at_board_edge():
    resolved = resolve_regions(board(), [region(area="rectangle", bounds=[-2, 2, 5, 8], priority=3, connection="solid")])
    shape = Polygon(resolved[0]["outline"], resolved[0]["holes"])
    assert shape.equals(board().outline.intersection(box(-2, -8, 5, -2)))
    assert shape.bounds == (0, -8, 5, -2) and len(shape.interiors) == 1
    assert resolved[0]["priority"] == 3 and resolved[0]["connection"] == "solid"


def test_disconnected_intersection_becomes_separate_native_zones():
    b = board()
    b.outline = MultiPolygon([box(0, -4, 4, 0), box(6, -4, 10, 0)])
    resolved = resolve_regions(b, [region(area="rectangle", bounds=[0, 0, 10, 2])])
    assert len(resolved) == 2
    assert sum(Polygon(row["outline"]).area for row in resolved) == 16


@pytest.mark.parametrize("changes", [
    {"layer": ""}, {"net": " "}, {"area": "circle"}, {"extra": True},
    {"priority": True}, {"priority": -1}, {"priority": 2147483648}, {"connection": "none"},
    {"bounds": [0, 0, 1, 1]}, {"area": "rectangle"},
    {"area": "rectangle", "bounds": [0, 0, 0, 1]},
    {"area": "rectangle", "bounds": [0, 0, 1, float("inf")]},
    {"area": "rectangle", "bounds": [0, 0, 1, 10 ** 1000]},
    {"area": "rectangle", "bounds": [0, 0, 1, True]},
])
def test_invalid_native_regions_fail_closed(changes):
    with pytest.raises(ValueError):
        Settings(native_regions=[region(**changes)]).validate()


@pytest.mark.parametrize("row", [region(layer="Unknown"), region(net="Unknown"),
                                  region(area="rectangle", bounds=[11, 11, 12, 12])])
def test_unknown_names_or_empty_intersection_rejected(row):
    with pytest.raises(ValueError):
        resolve_regions(board(), [row])


def test_hard_policy_restricts_planes_but_track_block_and_preferences_do_not():
    b = board()
    for mode in ("exclusive", "forbidden"):
        apply_policies(b, [dict(layer="B.Cu", mode=mode, nets=["VCC" if mode == "exclusive" else "GND"])])
        with pytest.raises(ValueError, match="policy"):
            resolve_regions(b, [region()])
    for mode, nets in (("blocked", []), ("preferred", ["VCC"])):
        apply_policies(b, [dict(layer="B.Cu", mode=mode, nets=nets)])
        assert resolve_regions(b, [region()])


def test_region_settings_roundtrip_and_invalid_saved_configuration_is_preserved(tmp_path):
    path = tmp_path / "settings.json"
    original = Settings(native_regions=[region(area="rectangle", bounds=[.000001, 0, 9, 10])])
    original.save(str(path))
    assert Settings.load(str(path)) == original
    path.write_text(json.dumps({"native_regions": "broken"}), encoding="utf-8")
    loaded = Settings.load(str(path))
    assert loaded.native_regions == "broken"
    with pytest.raises(ValueError):
        loaded.validate()


def test_native_plane_validation_default_roundtrip_and_boolean_validation(tmp_path):
    path = tmp_path / "settings.json"
    path.write_text("{}")
    assert Settings.load(str(path)).native_plane_validation is False
    Settings(native_plane_validation=True).save(str(path))
    assert Settings.load(str(path)).native_plane_validation is True
    with pytest.raises(ValueError, match="true or false"):
        Settings(native_plane_validation=1).validate()


def test_settings_application_checks_region_policy_for_non_gui_callers():
    design = Design("test", board(), net_ids={"GND": 0, "VCC": 1})
    settings = Settings(fabrication_profile="original", native_regions=[region()],
                        layer_policies=[dict(layer="B.Cu", mode="exclusive", nets=["VCC"])])
    with pytest.raises(ValueError, match="policy"):
        settings.apply_rules(design)


def test_plane_controls_display_reserved_net_name_without_opening_dialog(app):
    from weaveengine.app import SettingsDialog
    settings = Settings(layer_policies=[dict(layer="B.Cu", mode="exclusive", nets=["GND"])])
    editor = SettingsDialog(settings, "unused", embedded=True)
    editor.set_context(settings, "unused", design=Design("test", board(), net_ids={"GND": 0, "VCC": 1}))
    assert "GND" in editor.layer_editor._rows[1]["button"].text()
    editor.deleteLater()


@pytest.fixture
def app():
    pytest.importorskip("PySide6")
    from PySide6.QtWidgets import QApplication
    from PySide6.QtGui import QFontDatabase, QFont
    instance = QApplication.instance() or QApplication([])
    font = os.path.join(os.environ.get("WINDIR", "C:/Windows"), "Fonts", "segoeui.ttf")
    if os.path.isfile(font):
        QFontDatabase.addApplicationFont(font)
        instance.setFont(QFont("Segoe UI", 10))
    return instance


def test_native_tab_edits_exact_names_and_preserves_numeric_precision(app):
    from PySide6.QtWidgets import QTabWidget
    from weaveengine.app import SettingsDialog
    design = Design("test", board(), net_ids={"GND": 0, "VCC": 1})
    chosen = Settings(fabrication_profile="original", native_regions=[region(area="rectangle", bounds=[.000001, 0, 9, 10])])
    editor = SettingsDialog(chosen, "unused", embedded=True)
    editor.set_context(chosen, "unused", design=design)
    tabs = editor.findChild(QTabWidget)
    assert "Copper planes" in [tabs.tabText(i) for i in range(tabs.count())]
    assert editor.settings() == chosen and editor.validate_configuration()
    native = editor.native_editor
    native._rows[0]["bounds"][0].setText("3,5")
    assert editor.settings().native_regions[0]["bounds"][0] == 3.5
    native._add()
    assert len(native.value()) == 2 and native.value()[1]["net"] == "GND"
    native._remove()
    assert len(native.value()) == 1
    native._rows[0]["bounds"][0].setText("inválido")
    assert not editor.validate_configuration()
    editor.deleteLater()


def test_native_validation_checkbox_and_linked_source_feedback(app, tmp_path):
    from PySide6.QtWidgets import QCheckBox
    from weaveengine.app import SettingsDialog
    chosen = Settings(native_plane_validation=True)
    editor = SettingsDialog(chosen, "unused", embedded=True)
    control = editor.findChild(QCheckBox, "native_plane_validation")
    assert control.isChecked() and control.isEnabled()
    assert "time from that phase" in control.toolTip()
    assert "No KiCad source" in editor.native_status.text()
    source = tmp_path / "original.kicad_pcb"
    source.write_text("source")
    design = Design("test", board(), net_ids={"GND": 0, "VCC": 1})
    design.board.native_fill_status = dict(source_path=str(source), source_sha256="bound")
    editor.set_context(chosen, "unused", design=design)
    assert "KiCad source linked" in editor.native_status.text()
    control.setChecked(False)
    assert not editor.settings().native_plane_validation and "do not count" in editor.native_status.text()
    editor.writers["execution_mode"]("legacy")
    assert not control.isEnabled()
    editor.writers["execution_mode"]("phased")
    assert control.isEnabled() and not control.isChecked()
    editor.deleteLater()


def test_invalid_and_missing_region_names_remain_visible_in_editor(app):
    from weaveengine.app import SettingsDialog
    editor = SettingsDialog(Settings(native_regions="broken"), "unused", embedded=True)
    assert editor.settings().native_regions == "broken" and not editor.validate_configuration()
    editor.native_editor.load([])
    design = Design("test", board(), net_ids={"GND": 0, "VCC": 1})
    chosen = Settings(native_regions=[region(net="MISSING")])
    editor.set_context(chosen, "unused", design=design)
    assert "MISSING" in editor.native_editor._rows[0]["net"].currentText()
    assert not editor.validate_configuration()
    editor.deleteLater()


@pytest.fixture
def window(app, tmp_path, monkeypatch):
    from weaveengine.app import MainWindow
    from weaveengine.router import Result
    monkeypatch.setattr(MainWindow, "_check_accel", lambda self: None)
    monkeypatch.setattr(MainWindow, "_show", lambda *args: None)
    w = MainWindow(str(tmp_path / "settings.json"))
    w.interactive = False
    w.dsn_path = str(tmp_path / "design.dsn")
    (tmp_path / "design.kicad_pcb").write_text("test source", encoding="utf-8")
    w.design = w.routed_design = Design("test", board(), net_ids={"GND": 0, "VCC": 1})
    w.result = Result(w.routed_design.board, [], {}, {}, {}, {}, [], [])
    w.want = (.2, .2)
    w.routed_settings = Settings(fabrication_profile="original", native_regions=[region()])
    w._idle()
    yield w
    if w.native_job is not None:
        w.stop()
        drain(app, w)
    w.close()
    w.deleteLater()


def drain(app, window):
    deadline = time.monotonic() + 3
    while window.native_job is not None and time.monotonic() < deadline:
        window.pump()
        app.processEvents()
        time.sleep(.005)
    assert window.native_job is None, "background exporter did not terminate"


def test_native_export_runs_in_background_with_routed_configuration_snapshot(app, window, monkeypatch, tmp_path):
    from weaveengine.io import native_kicad
    entered, release = threading.Event(), threading.Event()
    received = {}
    ui_thread = threading.get_ident()
    def export(design, result, source, destination, settings, want, *, regions, cancel, on_event):
        received.update(thread=threading.get_ident(), settings=settings, regions=regions, want=want)
        on_event(dict(stage="drc", text="Verificando planos"))
        entered.set()
        release.wait(2)
        return dict(accepted=True, complete=True, board="board.kicad_pcb", report="native-report.json",
                    validation=dict(errors=[], warnings=[], unconnected=[]))
    monkeypatch.setattr(native_kicad, "export_native", export)
    window.settings.native_regions = [region(net="VCC")]
    assert window.act_native.isEnabled()
    assert window.export_native(str(tmp_path / "copy"))
    try:
        assert entered.wait(1) and received["thread"] != ui_thread
        window.pump()
        assert window.phase_label.text() == "Verificando planos"
        assert not window.configuration.isEnabled() and not window.act_route.isEnabled()
        assert not window.save_project_configuration(Settings())
        assert received["settings"] is not window.routed_settings
        assert received["regions"][0]["net"] == "GND"  # current editor has VCC, old run had GND
        window.routed_settings.native_regions[0]["net"] = "VCC"
        assert received["settings"].native_regions[0]["net"] == "GND"
    finally:
        release.set()
        drain(app, window)
    assert window.native_report["accepted"] and window.configuration.isEnabled()
    assert window.act_native.isEnabled() and not window.act_stop.isEnabled()
    assert "All connections are complete" in window.phase_label.text()


@pytest.mark.parametrize("outcome", ["error", "review"])
def test_native_export_failure_or_review_restores_controls(app, window, monkeypatch, tmp_path, outcome):
    from weaveengine.io import native_kicad
    def export(*args, **kwargs):
        if outcome == "error":
            raise ValueError("CLI unavailable")
        return dict(accepted=False, complete=False, validation=dict(errors=[{"type": "clearance"}], warnings=[], unconnected=[]))
    monkeypatch.setattr(native_kicad, "export_native", export)
    assert window.export_native(str(tmp_path / "copy"))
    drain(app, window)
    assert window.configuration.isEnabled() and window.act_native.isEnabled() and not window.act_stop.isEnabled()
    assert ("failed" if outcome == "error" else "Review required") in window.phase_label.text()


def test_stop_cancels_native_worker_and_close_waits_for_cleanup(app, window, monkeypatch, tmp_path):
    from weaveengine.io import native_kicad
    entered, cleaned = threading.Event(), threading.Event()
    def export(*args, cancel, **kwargs):
        entered.set()
        assert cancel.wait(2)
        cleaned.set()
        raise native_kicad.NativeExportCancelled("cancelled safely")
    monkeypatch.setattr(native_kicad, "export_native", export)
    window.show()
    assert window.export_native(str(tmp_path / "copy")) and entered.wait(1)
    window.close()
    assert window._native_close_pending and window.isVisible()
    drain(app, window)
    assert cleaned.is_set() and not window.isVisible()


def test_native_export_refuses_existing_destination_and_missing_source(window, tmp_path):
    assert not window.export_native(str(tmp_path))
    (tmp_path / "design.kicad_pcb").unlink()
    window._idle()
    assert not window.act_native.isEnabled()
    assert not window.export_native(str(tmp_path / "copy"))


def checkpoint_for(window):
    from weaveengine.native_proof import NativeProof, result_signature
    report = dict(proof_configuration=dict(settings=asdict(window.routed_settings), want=list(window.want),
                  regions=resolve_regions(window.routed_design.board, window.routed_settings.native_regions)))
    proof = NativeProof("identity", "input", "context", result_signature(window.result), (), (), True, True,
                        "unused", (), json.dumps(report), (), "10.0")
    window.result.native_proof = proof
    return proof


def test_proven_export_uses_snapshot_without_source_or_new_refill(app, window, monkeypatch, tmp_path):
    from weaveengine import native_proof
    from weaveengine.io import native_kicad
    proof = checkpoint_for(window)
    (tmp_path / "design.kicad_pcb").unlink()
    window.settings.native_regions = [region(net="VCC")]
    received = {}
    ui_thread = threading.get_ident()
    def publish(selected, destination, *, cancel):
        received.update(proof=selected, thread=threading.get_ident(), cancel=cancel)
        return dict(accepted=True, complete=True, admissible=True, exact_validated_bytes=True,
                    validation=dict(errors=[], warnings=[], unconnected=[]))
    monkeypatch.setattr(native_proof, "publish", publish)
    monkeypatch.setattr(native_kicad, "export_native", lambda *a, **k: pytest.fail("proven export refilled again"))
    window._idle()
    assert window.act_native.isEnabled() and window._native_source() is None
    assert window.export_native(str(tmp_path / "exact-copy"))
    drain(app, window)
    assert received["proof"] == proof and received["thread"] != ui_thread
    assert window.native_report["exact_validated_bytes"]
    assert "No additional plane fill" in window.log.toPlainText()
    assert "next run" in window.log.toPlainText()


@pytest.mark.parametrize("change", ["geometry", "settings", "want"])
def test_proven_export_rejects_mismatch_without_silent_refill(app, window, monkeypatch, tmp_path, change):
    from weaveengine import native_proof
    from weaveengine.io import native_kicad
    checkpoint_for(window)
    if change == "geometry":
        window.result.board.rules.clearance += .1
    elif change == "settings":
        window.routed_settings.native_regions = [region(net="VCC")]
    else:
        window.want = (.9, .9)
    monkeypatch.setattr(native_proof, "publish", lambda *a, **k: pytest.fail("mismatched proof published"))
    monkeypatch.setattr(native_kicad, "export_native", lambda *a, **k: pytest.fail("mismatch silently refilled"))
    assert window.export_native(str(tmp_path / "stale"))
    drain(app, window)
    assert window.native_report is None and "Run routing again" in window.log.toPlainText()


def test_proven_publication_preserves_async_cancellation(app, window, monkeypatch, tmp_path):
    from weaveengine import native_proof
    from weaveengine.io.native_kicad import NativeExportCancelled
    checkpoint_for(window)
    entered = threading.Event()
    def publish(proof, destination, *, cancel):
        entered.set()
        assert cancel.wait(2)
        raise NativeExportCancelled("checkpoint preservado")
    monkeypatch.setattr(native_proof, "publish", publish)
    assert window.export_native(str(tmp_path / "cancelled-proof")) and entered.wait(1)
    window.stop()
    drain(app, window)
    assert "canceled" in window.phase_label.text() and window.act_native.isEnabled()


def test_native_source_prefers_imported_bound_path(window, tmp_path):
    source = tmp_path / "bound.kicad_pcb"
    source.write_text("bound")
    window.routed_design.board.native_fill_status = dict(source_path=str(source), source_sha256="bound")
    assert window._native_source() == str(source)


def test_required_missing_native_checkpoint_blocks_all_export_work(window, monkeypatch, tmp_path):
    from weaveengine import native_proof
    from weaveengine.io import native_kicad
    window.result.native_proof = None
    window.result.stats["native_validation_required"] = True
    monkeypatch.setattr(native_kicad, "export_native", lambda *a, **k: pytest.fail("missing checkpoint caused a new refill"))
    monkeypatch.setattr(native_proof, "publish", lambda *a, **k: pytest.fail("missing checkpoint was published"))
    monkeypatch.setattr(threading.Thread, "start", lambda self: pytest.fail("export thread started without checkpoint"))
    assert not window.export_native(str(tmp_path / "missing-checkpoint"))
    assert window.native_job is None
    assert "did not produce a validated native checkpoint" in window.log.toPlainText()
    assert "run routing again" in window.log.toPlainText()
    assert not (tmp_path / "missing-checkpoint").exists()
