"""EasyEDA round-trip checks must catch edits that leave terminal partitions intact."""
import json
import sqlite3
from contextlib import closing
from copy import deepcopy
from pathlib import Path
from zipfile import ZipFile

import pytest

from tests.test_easyeda_output import partial_project
from weaveengine.board import Pad
from weaveengine.io import easyeda_output as output
from weaveengine.io.dsn import read_dsn
from weaveengine.io.easyeda_project import MIL, _history, read_project
from weaveengine.io.easyeda_routing import ProjectBoard
from weaveengine.router import Result
from weaveengine.settings import Settings


def project(tmp_path, portable):
    source = partial_project(tmp_path / "source.eprj2")
    if not portable:
        return source
    with closing(sqlite3.connect(source)) as db:
        block, = _history(db, "ab", source.revision)
    # The selected board is second. The first board reuses its copper IDs.
    lines = block.splitlines()
    first = next(i for i, s in enumerate(lines) if '"docType": "PCB"' in s)
    other = lines[first:].copy()
    other[0] = other[0].replace('"uuid": "pcb"', '"uuid": "other"')
    path = tmp_path / "source.epro2"
    with ZipFile(path, "w") as archive:
        archive.writestr("design.epru", "\n".join(lines[:first] + other + lines[first:]))
    revision, boards = read_project(path)
    assert [b.uid for b in boards] == ["other", "pcb"]
    return ProjectBoard.select(str(path), "pcb", revision)


def checkpoint(source):
    design = read_dsn(source)
    board = deepcopy(design.board)
    # The via diameter lies between two SES grid points. Its drill is unquantized.
    design.via_shapes = []
    board.rules.via_diameter = 24.0000042 * MIL
    board.rules.via_drill = 11.987654 * MIL
    net = design.net_ids["GND"]
    tip = (23.56789123, 7.89123456)
    via = Pad.circle(100, *tip, board.rules.via_diameter / 2, net, is_via=True)
    result = Result(board, [], {}, {0: [(5.123456, 4.12), (11.1, 4.12), tip]},
                    {0: net}, {0: 0}, [], [], [via])
    return design, result, Settings(fabrication_profile="original", teardrops=False), (.2032, .2032)


@pytest.mark.parametrize("portable", [False, True])
def test_native_copper_matches_grid_and_preserves_fixed_ids(tmp_path, portable):
    source = project(tmp_path, portable)
    original = Path(source).read_bytes()
    before = output._project_copper(source)
    saved = checkpoint(source)
    target = tmp_path / ("out" + Path(source).suffix)
    copy = output.save_routing(source, target, saved)
    assert copy.uid == source.uid
    assert Path(source).read_bytes() == original
    copper = output._project_copper(copy)
    for ident, item in before.items():
        assert copper.pop(ident) == item
    assert len(copper) == 3
    via, = [v for (kind, _), v in copper.items() if kind == "VIA"]
    assert via["propagationDelay"] == 0
    assert all(v["groupId"] == 0 for v in copper.values())
    resolution = saved[0].resolution
    assert via["viaDiameter"] == pytest.approx(round(24.0000042 * resolution) / resolution, abs=1e-12)
    assert via["holeDiameter"] == pytest.approx(11.987654, abs=1e-12)
    assert via["centerX"] == pytest.approx(20 + round(23.56789123 / MIL * resolution) / resolution)
    assert via["centerY"] == pytest.approx(-200 + round(7.89123456 / MIL * resolution) / resolution)
    if portable:
        other = ProjectBoard.select(str(copy), "other", copy.revision)
        assert output._project_copper(other) == before


@pytest.mark.parametrize("tag,field,value", [
    ("LINE", "width", 21), ("LINE", "startX", 400), ("LINE", "endY", 33.00000001),
    ("LINE", "layerId", 2), ("LINE", "netName", ""), ("VIA", "centerY", 445),
    ("VIA", "viaDiameter", 25), ("VIA", "holeDiameter", 12),
    ("VIA", "unusedInnerLayers", [33]), ("VIA", "netName", ""),
    ("LINE", "omit", None), ("VIA", "duplicate", None), ("VIA", "overwrite", None),
])
def test_rejects_changed_copper_before_publication(tmp_path, monkeypatch, tag, field, value):
    source = project(tmp_path, portable=tag == "VIA")
    original = Path(source).read_bytes()
    target = tmp_path / ("out" + Path(source).suffix)
    edit = output._edit_records

    def corrupt(*args, **kwargs):
        records, count = edit(*args, **kwargs)
        for i, row in enumerate(records):
            header, body = row.split("||")
            h = json.loads(header)
            if h["type"] != tag:
                continue
            data = json.loads(body.removesuffix("|"))
            if field == "omit":
                records.pop(i)
            elif field == "duplicate":
                records.append(json.dumps(dict(h, id="extra")) + "||" + body)
            elif field == "overwrite":
                records[i] = json.dumps(dict(h, id="e51")) + "||" + body
            else:
                data[field] = value
                records[i] = header + "||" + json.dumps(data) + "|"
            break
        return records, count

    monkeypatch.setattr(output, "_edit_records", corrupt)
    with pytest.raises(ValueError, match="[Cc]obre"):
        output.save_routing(source, target, checkpoint(source))
    assert not target.exists()
    assert Path(source).read_bytes() == original


@pytest.mark.parametrize("shapes", [
    [["circle", "TopLayer", "24"]],
    [["circle", "TopLayer", "24"], ["circle", "BottomLayer", "22"]],
])
def test_rejects_ses_stack_unrepresentable_as_normal_via(tmp_path, shapes):
    source = project(tmp_path, portable=False)
    saved = checkpoint(source)
    saved[0].via_shapes = shapes
    target = tmp_path / "out.eprj2"
    with pytest.raises(ValueError, match="via passante uniforme"):
        output.save_routing(source, target, saved)
    assert not target.exists()
