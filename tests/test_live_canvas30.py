"""Live MCP view tests. No service or user project is needed."""
from copy import deepcopy
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
from PySide6.QtCore import QPointF
from PySide6.QtWidgets import QApplication
from shapely.geometry import box

from tests.test_mcp_inspect30 import case
from weaveengine.board import Pad
from weaveengine.live_canvas30 import create_canvas, pack_base, pack_frame, set_base, show_frame


def transport(d):
    s = json.dumps(d, allow_nan=False)
    assert "private_path" not in s
    return json.loads(s)


@pytest.fixture
def view():
    app = QApplication.instance() or QApplication([])
    widget = create_canvas()
    widget.resize(900, 550)
    yield widget
    widget.close()
    widget.deleteLater()
    app.processEvents()


def test_no_gui_required_in_mcp_process():
    root = Path(__file__).resolve().parents[1]
    cmd = "import sys;import weaveengine.live_canvas30;assert 'PySide6' not in sys.modules"
    subprocess.run([sys.executable, "-B", "-c", cmd], cwd=root, check=True)


def test_wire_via_diff_and_pending(case):
    before = deepcopy(case)
    r = case[1]
    r.stats["private_path"] = "C:/private"
    r.polylines[9][1] = (6, 6)
    r.vias.append(Pad.circle(35, 8, 8, .25, 0, is_via=True))
    changes = transport(pack_frame(case, before))
    assert changes["delta_wires"] == 1
    assert changes["delta_vias"] == 1
    assert changes["changed_vias"] == [list(r.vias[-1].centre)]
    assert changes["changed"][0][-1][1] == [6, 6]
    assert changes["removed"][0][-1][1] == [6, 5]
    assert len(changes["open"]) == 1
    assert pack_frame(before, case)["removed_vias"] == [list(r.vias[-1].centre)]
    r.polylines[9][1] = (6, 7)
    assert changes["changed"][0][-1][1] == [6, 6]


def test_overlay_filter_click_and_zoom(case, view):
    old = deepcopy(case)
    case[1].polylines[9][1] = (6, 6)
    case[1].vias.append(Pad.circle(35, 8, 8, .25, 0, is_via=True))
    base = transport(pack_base(case))
    frame = transport(pack_frame(case, old))
    assert base["layers"] == ["top", "bottom"]
    set_base(view, base)
    view.zoom_at(view.viewport().rect().center(), 2.)
    view.pan_by(7., 9.)
    transform = view.transform()
    show_frame(view, frame, True, True)
    assert len(view.last[0]) == 2 and len(view.last[1]) == 1
    assert view.last[6] == frame["changed"]
    assert view.pick(6, 6)["width"] == "0.25 mm"
    assert view.select_at(QPointF(8, -8))["kind"] == "via"
    assert view.select_at(QPointF(4, -5))["part"].startswith("U1")
    assert view.pick(18, 12)["kind"] == "via"
    assert len(view.areas) == 2
    view.set_layer_visible(1, False)
    assert not view.areas[0][0].isVisible()
    assert len(view.trace_items) == 1
    old_items = len(view.scene().items())
    for _ in range(3):
        show_frame(view, frame, False, False)
    assert view.transform() == transform
    assert len(view.scene().items()) < old_items
    assert not view.last[1] and not view.last[6] and not view.diff
    set_base(view, base)
    assert not view.visible[1] and view.transform() == transform
    view.set_layer_visible(1, True)
    assert view.areas[0][0].isVisible()


def test_worker_picture_and_reimport(case, view):
    set_base(view, transport(pack_base(case)))
    picture = dict(wires=[[1, 0, [[9., 5.], [17., 5.]]]], vias=[[9., 5.]],
                   open=[], rough=True, changed=[])
    show_frame(view, picture, False, True)
    assert len(view.trace_items) == 3
    assert view.pick(9., 5.)["kind"] == "via"
    assert view.pick(6, 5)["wire"] == 9
    show_frame(view, transport(pack_frame(case)), False, False)
    assert len(view.trace_items) == 2
    assert view.pick(9., 5.) is None
    new = deepcopy(case)
    new[1].board.obstacles.append(type(new[1].board.obstacles[0])(box(4, 4.9, 8, 5.1), 0, {0}))
    new[1].polylines = {}
    after = transport(pack_frame(new, case))
    assert not after["removed"]
    set_base(view, transport(pack_base(new)))
    show_frame(view, after, False, True)
    assert not view.trace_items
    assert view.areas[-1][0].isVisible()
    view.set_layer_visible(0, False)
    assert not view.areas[-1][0].isVisible()


def test_bad_coordinates_rejected(case, view):
    base = pack_base(case)
    base["pads"][0][-1][0][1] = float("nan")
    with pytest.raises(ValueError):
        set_base(view, base)
