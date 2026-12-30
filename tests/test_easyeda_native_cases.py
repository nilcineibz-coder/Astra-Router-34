import json
from zipfile import ZipFile

import pytest

from tests.test_easyeda_routing import named_plane_rows, native_rows
from weaveengine.execution import connection_counts, verified_connectivity
from weaveengine.io.dsn import read_dsn
from weaveengine.io.easyeda_output import _write_copy
from weaveengine.io.easyeda_project import read_project, MIL
from weaveengine.io.easyeda_routing import ProjectBoard
from weaveengine.plan.context import Options
from weaveengine.router import route_board


def route(design):
    return route_board(design.board, workers=1, options=Options(portfolio=1, teardrops=False))


def make_design(tmp_path, rows, *, easyeda_planos="redes", version=None):
    path = tmp_path / "synthetic.epro2"
    header = {"docType": "PCB", "uuid": "pcb", "editVersion": version}
    records = [json.dumps({"type": "DOCHEAD"}) + "||" + json.dumps(header) + "|"]
    records.extend(json.dumps({"type": tag, "id": key, "ticket": i}) + "||" + json.dumps(value) + "|"
                   for i, ((tag, key), value) in enumerate(rows.items(), 1))
    with ZipFile(path, "w") as archive:
        archive.writestr("small.epru", "\n".join(records))
    return read_dsn(path, easyeda_planos=easyeda_planos)


@pytest.mark.parametrize("inner", [[], [33, 28], [33, 28, 42, 55]])
@pytest.mark.parametrize("side", [1, 2])
def test_named_pours_and_physical_stack(tmp_path, inner, side):
    rows = named_plane_rows()
    for i, layer in enumerate([1, *inner, 2]):
        if layer in inner:
            rows["LAYER", json.dumps(["LAYER", layer])] = dict(use=True, layerType="SIGNAL")
        for key in list(rows):
            if key[0] == "LAYER_PHYS" and json.loads(key[1])[1] == layer:
                del rows[key]
        rows["LAYER_PHYS", json.dumps(["LAYER_PHYS", layer])] = dict(zIndex=i)
    rows.pop(("LINE", "fixed"))
    rows["POLY", "outline"]["path"] = ["R", 0, 300, 400, 300, 0]
    rows["PAD", "0"].update(centerX=80, centerY=150)
    rows["PAD", "1"].update(centerX=260, centerY=150)
    rows["POUR", "a"].update(layerId=side, netName=" gNd ", path=["R", 20, 280, 360, 260, 0])
    rows.pop(("POURED", '["POURED","a"]'))
    design = make_design(tmp_path, rows)
    assert list(design.native_layers.values()) == [1, *inner, 2]
    assert design.board.pours[0][:2] == (design.net_ids["GND"], [1, *inner, 2].index(side))
    assert "interpreted as" in design.dropped_wiring
    assert connection_counts(verified_connectivity(route(design))) == (1, 1)


@pytest.mark.parametrize(("version", "path"), [
    ("3.2.209", ["R", 3, 9, 1, 1, 0]),
    ("2.2.42", ["R", 30, 90, 10, 10, 0]),
    (None, None),
])
def test_cache_formats_and_outline_fallback(tmp_path, version, path):
    rows = native_rows()
    key = ("POURED", '["POURED","a"]')
    if path is None:
        del rows[key]
        bounds = (0, 0, 100, 100)
    else:
        rows[key] = dict(pourFill=[dict(fill=True, path=[path])])
        bounds = (10, 80, 20, 90)
    design = make_design(tmp_path, rows, easyeda_planos="obstaculos", version=version)
    assert design.board.obstacles[0].shape.bounds == pytest.approx(tuple(x * MIL for x in bounds))
    assert not route(design).violations


@pytest.mark.parametrize("order", [0, 1])
def test_foreign_pours_use_file_priority_and_warn_on_ties(tmp_path, order):
    rows = named_plane_rows()
    rows["NET", '["NET","V+"]'] = {}
    rows["POUR", "a"]["order"] = 0
    rows["POUR", "b"] = dict(layerId=1, order=order, netName="V+", path=["R", 45, 75, 60, 50, 0])
    design = make_design(tmp_path, rows)
    assert ("Overlap excluded from connectivity" in design.dropped_wiring) == (order == 0)
    report = route(design).stats["plane_islands"]
    assert report["nets"]["GND"]["plane_net"]


def test_artwork_and_partial_via_reserve_copper(tmp_path):
    rows = named_plane_rows()
    rows["POLY", "logo"] = dict(layerId=1, path=["R", 30, 35, 10, 10, 0])
    rows["STRING", "text"] = dict(layerId=1, path=["R", 60, 35, 10, 10, 0])
    rows["VIA", "blind"] = dict(centerX=55, centerY=22, viaDiameter=12, holeDiameter=6,
                               netName="GND", unusedInnerLayers=[34])
    design = make_design(tmp_path, rows)
    reserved = {o.native_id for o in design.board.obstacles if o.copper}
    assert {"logo", "text", "blind"} <= reserved
    assert "partial span" in design.dropped_wiring
    assert not route(design).violations


def test_portable_project_selection_and_export(tmp_path):
    source = tmp_path / "input.epro2"
    records = []
    def add(tag, value, **meta):
        records.append(json.dumps(dict(type=tag, **meta)) + "||" + json.dumps(value) + "|")
    for uid, side in (("a", 1), ("b", 2)):
        rows = named_plane_rows()
        rows["POUR", "a"]["layerId"] = side
        add("DOCHEAD", dict(docType="PCB", uuid=uid, editVersion="3.2.209"))
        add("META", dict(title=uid), id="META")
        for (tag, key), value in rows.items():
            add(tag, value, id=key, ticket=len(records))
    with ZipFile(source, "w") as archive:
        archive.writestr("project2.json", "{}")
        archive.writestr("design.epru", "\n".join(records))
    before = source.read_bytes()
    revision, boards = read_project(source)
    assert [b.uid for b in boards] == ["a", "b"]
    with pytest.raises(ValueError, match="Select a board"):
        read_dsn(source)
    selected = ProjectBoard.select(str(source), boards[1].uid, revision)
    assert read_dsn(selected).board.pours[0][1] == 1
    assert not route(read_dsn(selected)).violations
    target = tmp_path / "result.epro2"
    copy = _write_copy(selected, target, {}, [], lambda design: None, repour=True)
    assert source.read_bytes() == before
    assert copy.uid == "b"
    assert read_dsn(copy).native_pour_cache_count == 0
    revision, _ = read_project(target)
    a = ProjectBoard.select(str(target), "a", revision)
    assert read_dsn(a).native_pour_cache_count == 1
