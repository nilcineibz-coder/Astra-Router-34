from tests.test_configuration_tab import app
from weaveengine.app import SettingsDialog
from weaveengine.settings import DESCRIPTIONS, Settings


def test_help_and_interactions(app, tmp_path):
    path = str(tmp_path / "settings.json")
    editor = SettingsDialog(Settings(), path, embedded=True)
    try:
        assert set(editor.option_hints) == set(DESCRIPTIONS) - {"respiro"}
        assert all(label.text().strip() for label in editor.option_hints.values())
        assert not editor.settings().recuperacao_cascata
        editor.writers["recuperacao_cascata"](True)
        editor.writers["max_vias"](0)
        assert "zero" in editor.option_warnings["recuperacao_cascata"].text()
        editor.writers["max_vias"](3)
        assert "zero" not in editor.option_warnings["recuperacao_cascata"].text()
        editor.writers["untangle"](True)
        editor.writers["refine"](False)
        assert "Refinar" in editor.option_warnings["untangle"].text()
        editor.writers["refine"](True)
        assert editor.option_warnings["untangle"].isHidden()
        editor.settings().save(path)
        assert Settings.load(path).options().recuperacao_cascata
    finally:
        editor.deleteLater()
