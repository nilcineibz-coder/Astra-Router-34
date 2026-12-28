from pathlib import Path
from types import SimpleNamespace
import pytest
from PySide6.QtCore import Qt
from PySide6.QtTest import QTest
from tests.test_configuration_tab import app
from weaveengine.io.easyeda_project import _inspect
from weaveengine.easyeda_view import ProjectViewer

def test_bottom_rotation_and_pad_selection(app):
    objects = {("COMPONENT","c"): {"layerId":2,"x":100,"y":200,"angle":90,
                                   "attrs":{"Designator":"J7","Footprint":"fp"}},
               ("PAD_NET",'["PAD_NET","c","7","p"]'): {"padNet":"GND"},
               ("LAYER",'["LAYER",2]'): {"layerName":"Bottom"}}
    foot = {("PAD","p"):dict(centerX=10,centerY=5,num="7",layerId=1,padAngle=30,
                             defaultPad=dict(padType="RECT",width=8,height=4))}
    b = _inspect("Test", objects, {"fp":foot})
    p, = b.pads
    assert (p.x,p.y) == pytest.approx((105*.0254,210*.0254))
    assert p.angle == 60 and p.layer == "Bottom" and p.net == "GND"
    view=ProjectViewer(Path("test.eprj2"), "revision", [b])
    view.show()
    app.processEvents()
    point=view.view.mapFromScene(view.items_by_pad[0].scenePos())
    QTest.mouseClick(view.view.viewport(), Qt.LeftButton, Qt.NoModifier, point)
    assert view.part_box.currentText()=="J7"
    assert "pino 7" in view.detail.text() and "rede GND" in view.detail.text()
    view.close()
