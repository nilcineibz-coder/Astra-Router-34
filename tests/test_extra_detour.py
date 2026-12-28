from weaveengine import _core
from weaveengine.settings import Settings


def test_extra_length_and_project_roundtrip(tmp_path):
    path = tmp_path / "settings.json"
    assert Settings().desvio_extra_mm == 0
    Settings(desvio_extra_mm=150).save(path)
    assert Settings.load(path).options().desvio_extra_mm == 150
    assert _core.accept_extra_detour(20, 30, 20, 170, 40, 10, 150)
    assert not _core.accept_extra_detour(20, 30, 20, 170.01, 40, 10, 150)
    assert not _core.accept_extra_detour(20, 30, 20, 160, 10, 10, 150)
