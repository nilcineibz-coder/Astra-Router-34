import pytest

from tests.test_io import KICAD_STYLE
from weaveengine.io.dsn import read_dsn


@pytest.mark.parametrize("wiring, message", [
    ('(wire (polyline_path F.Cu 250 5900 -5000 8000 -5000) (net GND) (type fix))', "geometria não suportada"),
    ('(wire (path F.Cu 250 5900 -5000 8000 -5000) (polyline_path F.Cu 250 8000 -5000 9000 -5000) (type protect))', "geometria não suportada"),
    ('(wire (polygon F.Cu 0 0 0 1 1) (type fix))', "geometria vazia"),
    ('(wire (path Unknown.Cu 250 5900 -5000 8000 -5000) (type fix))', "camada desconhecida"),
    ('(via MissingStack 8000 -5000 (net GND) (type fix))', "padstack MissingStack"),
])
def test_unreadable_fixed_copper_blocks_import_instead_of_disappearing(tmp_path, wiring, message):
    path = tmp_path / "fixed.dsn"
    path.write_text(KICAD_STYLE.replace("(wiring)", f"(wiring {wiring})"), encoding="utf-8")
    with pytest.raises(ValueError, match=message):
        read_dsn(str(path))
