"""Layer balancing configuration and pre-feature checkpoint migration."""
from dataclasses import replace

import pytest

from tests.test_configuration_tab import app
from weaveengine import saved_checkpoint
from weaveengine.app import SettingsDialog
from weaveengine.board import Board
from weaveengine.io.dsn import Design
from weaveengine.io.easyeda_routing import ProjectBoard
from weaveengine.plan.context import Options
from weaveengine.resume import stamp_resume, verify_resume
from weaveengine.router import Result
from weaveengine.session import _router_options
from weaveengine.settings import Settings


def native_source(tmp_path):
    path = tmp_path / "board.epro2"
    path.write_bytes(b"board")
    return ProjectBoard.select(str(path), "pcb", 1)


def test_layer_balancing_defaults_persistence_and_validation(tmp_path):
    path = tmp_path / "settings.json"
    path.write_text('{"campo_congestionamento": false}', encoding="utf-8")
    assert Settings().balanceamento_camadas
    assert not Options().balanceamento_camadas
    settings = Settings.load(path)
    assert settings.options().balanceamento_camadas
    assert not settings.options().campo_congestionamento
    replace(settings, balanceamento_camadas=False).save(path)
    assert not Settings.load(path).options().balanceamento_camadas
    with pytest.raises(ValueError, match="Balancear"):
        replace(settings, balanceamento_camadas=1).validate()


def test_layer_balancing_editor_and_native_scope(app, tmp_path):
    settings = Settings(campo_congestionamento=False, recuperacao_local=False, humanizacao=False)
    design = Design("board", Board.rectangle(10, 12, layers=["A", "B"]))
    editor = SettingsDialog(settings, str(tmp_path / "settings.json"), embedded=True)
    try:
        control = editor.controls["balanceamento_camadas"]
        editor.set_context(settings, editor.path, design=design)
        assert not control.isEnabled()
        assert not _router_options(design, settings).balanceamento_camadas
        design.board.native_easyeda = True
        editor.set_context(settings, editor.path, design=design)
        assert control.isEnabled() and control.isChecked()
        assert _router_options(design, editor.settings()).balanceamento_camadas
        control.setChecked(False)
        assert not _router_options(design, editor.settings()).balanceamento_camadas
        design.board.layers = ["A"]
        editor.set_context(settings, editor.path, design=design)
        assert not control.isEnabled()
        assert not _router_options(design, settings).balanceamento_camadas
    finally:
        editor.deleteLater()


def test_layer_balancing_resume_identity(tmp_path):
    source = native_source(tmp_path)
    enabled = Settings()
    disabled = replace(enabled, balanceamento_camadas=False)
    state = stamp_resume({}, None, source, enabled)
    assert state["resume_settings"]["balanceamento_camadas"]
    with pytest.raises(ValueError, match="configurações"):
        verify_resume(source, disabled, state)
    del state["resume_settings"]["balanceamento_camadas"]
    verify_resume(source, disabled, state)
    with pytest.raises(ValueError, match="configurações"):
        verify_resume(source, enabled, state)

    dsn = tmp_path / "board.dsn"
    dsn.write_bytes(b"dsn")
    legacy = stamp_resume({}, None, dsn, enabled)
    del legacy["resume_settings"]["balanceamento_camadas"]
    verify_resume(dsn, enabled, legacy)


def test_old_native_checkpoint_recovers_original_settings(tmp_path, monkeypatch):
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))
    source = native_source(tmp_path)
    board = Board.rectangle(10, 12, layers=["A", "B"])
    board.native_easyeda = True
    result = Result(board, [], {}, {}, {}, {}, [], [], stats={"bounded_checkpoint": True},
                    kept={"maps": True, "snapshot": True, "logs": []})
    settings = Settings()
    identity = stamp_resume({}, None, source, settings)
    del identity["resume_settings"]["balanceamento_camadas"]
    del settings.balanceamento_camadas  # like a Settings pickle from before this field existed
    owner = saved_checkpoint.begin(source)
    assert saved_checkpoint.write(source, settings, Design("board", board), result, None, owner, identity=identity)
    _, restored, actual, _ = saved_checkpoint.load(source)
    assert not actual.balanceamento_camadas
    verify_resume(source, actual, restored.kept)
