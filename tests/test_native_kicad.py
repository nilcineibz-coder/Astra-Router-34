"""Native export tests exercise the installed KiCad Python and real DRC CLI."""
import hashlib
import json
from pathlib import Path
import subprocess
import shutil

import pytest

from weaveengine.io.dsn import read_dsn
from weaveengine.io import native_kicad
from weaveengine.router import Result
from weaveengine.settings import Settings


def change_native(source, tools, body, *, export_dsn=False):
    script = source.parent / "change_fixture.py"
    script.write_text("import pcbnew,sys\nb=pcbnew.LoadBoard(sys.argv[1])\n" + body +
                      "\nassert pcbnew.SaveBoard(sys.argv[1],b)\n" +
                      ("assert pcbnew.ExportSpecctraDSN(b,sys.argv[2])\n" if export_dsn else ""), encoding="utf-8")
    code, out, err = native_kicad._run([tools["python"], script, source, source.with_suffix(".dsn")], 60, None)
    assert code == 0, out + err


@pytest.fixture(scope="module")
def kicad_tools():
    try:
        return native_kicad._tools(None)
    except ValueError as error:
        pytest.skip(str(error))


@pytest.fixture
def native_board(tmp_path, kicad_tools):
    source = tmp_path / "source.kicad_pcb"
    fixture = tmp_path / "create_fixture.py"
    fixture.write_text('''import pcbnew,sys
b=pcbnew.BOARD()
b.SetCopperLayerCount(2)
def v(x,y): return pcbnew.VECTOR2I(pcbnew.FromMM(x),pcbnew.FromMM(y))
nets={}
for code,name in enumerate(('GND','SIGNAL'),1):
    net=pcbnew.NETINFO_ITEM(b,name,code); b.Add(net); nets[name]=net
for name,x,y,netname in [('J1',10,10,'GND'),('J2',30,10,'GND'),('J3',20,20,'SIGNAL')]:
    fp=pcbnew.FOOTPRINT(b); fp.SetReference(name); fp.SetPosition(v(x,y)); b.Add(fp)
    pad=pcbnew.PAD(fp); pad.SetNumber('1'); pad.SetShape(pcbnew.PAD_SHAPE_CIRCLE)
    pad.SetAttribute(pcbnew.PAD_ATTRIB_PTH); pad.SetSize(v(2,2)); pad.SetDrillSize(v(.8,.8))
    pad.SetLayerSet(pcbnew.PAD.PTHMask()); pad.SetPosition(v(x,y)); pad.SetNet(nets[netname]); fp.Add(pad)
for a,z in [((0,0),(40,0)),((40,0),(40,30)),((40,30),(0,30)),((0,30),(0,0))]:
    edge=pcbnew.PCB_SHAPE(b); edge.SetShape(pcbnew.SHAPE_T_SEGMENT); edge.SetLayer(pcbnew.Edge_Cuts)
    edge.SetStart(v(*a)); edge.SetEnd(v(*z)); edge.SetWidth(pcbnew.FromMM(.05)); b.Add(edge)
via=pcbnew.PCB_VIA(b); via.SetPosition(v(20,15)); via.SetWidth(pcbnew.FromMM(.8)); via.SetDrill(pcbnew.FromMM(.3))
via.SetLayerPair(pcbnew.F_Cu,pcbnew.B_Cu); via.SetNet(nets['SIGNAL']); via.SetLocked(True); b.Add(via)
track=pcbnew.PCB_TRACK(b); track.SetStart(v(20,15)); track.SetEnd(v(20,20)); track.SetWidth(pcbnew.FromMM(.3))
track.SetLayer(pcbnew.F_Cu); track.SetNet(nets['SIGNAL']); track.SetLocked(True); b.Add(track)
assert pcbnew.SaveBoard(sys.argv[1],b)
assert pcbnew.ExportSpecctraDSN(b,sys.argv[2])
''', encoding="utf-8")
    code, out, err = native_kicad._run([kicad_tools["python"], fixture, source, source.with_suffix(".dsn")], 60, None)
    assert code == 0, out + err
    design = read_dsn(str(source.with_suffix(".dsn")))
    settings = Settings(fabrication_profile="original", margin=0, teardrops=False, teardrops_in_ses=False)
    clearance, edge, _ = settings.apply_rules(design)
    result = Result(design.board, [], {}, {}, {}, {}, [], [1], stats=dict(routed=0, connections=1))
    region = dict(layer="F.Cu", net="GND", outline=[[1,-1],[39,-1],[39,-29],[1,-29]],
                  holes=[[[2,-2],[4,-2],[4,-4],[2,-4]]], priority=1, connection="solid")
    return design, result, source, settings, (clearance, edge), region


def digest(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def test_real_native_refill_connects_ground_and_preserves_fixed_antipad(native_board, kicad_tools, tmp_path):
    design, result, source, settings, want, region = native_board
    before = digest(source)
    events = []
    report = native_kicad.export_native(design, result, source, tmp_path / "native", settings, want,
                                        regions=[region], tools=kicad_tools, on_event=events.append)
    assert digest(source) == before
    assert report["complete"] and report["accepted"], report["validation"]
    assert report["validation"]["unconnected"] == []
    assert report["fixed_copper_preserved"] and report["pad_geometry_preserved"]
    assert report["board_sha256"] == digest(report["board"])
    assert report["drc_sha256"] == digest(report["drc_report"])
    assert [event["stage"] for event in events] == ["preflight", "import", "drc", "complete"]
    probe = tmp_path / "probe.py"
    probe.write_text('''import pcbnew,sys,json
b=pcbnew.LoadBoard(sys.argv[1]); z=next(z for z in b.Zones() if z.GetNetname()=='GND')
def at(x,y):return z.GetFilledPolysList(pcbnew.F_Cu).Contains(pcbnew.VECTOR2I(pcbnew.FromMM(x),pcbnew.FromMM(y)))
print(json.dumps(dict(pad=at(10,10),via=at(20,15),hole=at(3,3),filled=z.IsFilled(),fixed=sum(t.IsLocked() for t in b.GetTracks()))))
''')
    code, out, err = native_kicad._run([kicad_tools["python"], probe, report["board"]], 60, None)
    assert code == 0, err
    checks = json.loads(out)
    assert checks == dict(pad=True, via=False, hole=False, filled=True, fixed=2)
    assert Path(report["reference_dsn"]).name == "reference-before-import.dsn"
    assert not Path(report["board"]).with_suffix(".dsn").exists()
    # Existing zones are checked as well as newly requested regions.
    snapshot = json.loads((Path(report["board"]).parent / "worker-request.json").read_text())["snapshot"]
    inspection = native_kicad._worker(tmp_path, kicad_tools,
        dict(action="verify", board=report["board"], snapshot=snapshot,
             policies=[dict(layer="F.Cu", allowed=["SIGNAL"], forbidden=[])]), None)
    assert any(item["kind"] == "zone" and item["net"] == "GND" for item in inspection["policy_violations"])


def test_native_unconnected_copy_is_saved_for_review(native_board, kicad_tools, tmp_path):
    design, result, source, settings, want, _ = native_board
    report = native_kicad.export_native(design, result, source, tmp_path / "review", settings, want, tools=kicad_tools)
    assert not report["complete"] and not report["accepted"]
    assert report["validation"]["unconnected"]
    assert Path(report["board"]).is_file() and Path(report["report"]).is_file()


@pytest.mark.parametrize("field,value", [("net", "TYPO"), ("layer", "Top"), ("connection", "unknown")])
def test_unknown_region_values_preserve_source_and_create_no_destination(native_board, kicad_tools, tmp_path, field, value):
    design, result, source, settings, want, region = native_board
    before = digest(source)
    region[field] = value
    with pytest.raises(ValueError):
        native_kicad.export_native(design, result, source, tmp_path / "bad", settings, want, [region], kicad_tools)
    assert digest(source) == before and not (tmp_path / "bad").exists()


def test_mismatched_pad_position_rejected_without_touching_original(native_board, kicad_tools, tmp_path):
    design, result, source, settings, want, region = native_board
    design.board.pads[0].anchor = (design.board.pads[0].centre[0] + 1, design.board.pads[0].centre[1])
    before = digest(source)
    with pytest.raises(ValueError, match="posição diferente"):
        native_kicad.export_native(design, result, source, tmp_path / "mismatch", settings, want, [region], kicad_tools)
    assert digest(source) == before and not (tmp_path / "mismatch").exists()


def test_cli_failure_does_not_publish_partial_directory(native_board, kicad_tools, tmp_path, monkeypatch):
    design, result, source, settings, want, region = native_board
    before = digest(source)
    real_run = native_kicad._run
    def fail_cli(args, timeout, cancel):
        if str(args[0]) == kicad_tools["cli"]:
            return 99, "", "simulated DRC failure"
        return real_run(args, timeout, cancel)
    monkeypatch.setattr(native_kicad, "_run", fail_cli)
    with pytest.raises(ValueError, match="código 99"):
        native_kicad.export_native(design, result, source, tmp_path / "failure", settings, want, [region], kicad_tools)
    assert digest(source) == before and not (tmp_path / "failure").exists()
    assert not list(tmp_path.glob(".weaveengine-native-*"))


def test_existing_destination_and_cancellation_preserve_source(native_board, kicad_tools, tmp_path):
    design, result, source, settings, want, region = native_board
    before = digest(source)
    with pytest.raises(ValueError, match="pasta nova"):
        native_kicad.export_native(design, result, source, tmp_path, settings, want, [region], kicad_tools)
    with pytest.raises(native_kicad.NativeExportCancelled):
        native_kicad.export_native(design, result, source, tmp_path / "cancel", settings, want, [region], kicad_tools, cancel=lambda: True)
    assert digest(source) == before and not (tmp_path / "cancel").exists()


@pytest.mark.parametrize("suffix", [".kicad_pcb", ".kicad_pro", ".kicad_dru"])
def test_changed_or_added_source_files_require_reimport(native_board, kicad_tools, tmp_path, suffix):
    design, result, source, settings, want, region = native_board
    path = source.with_suffix(suffix)
    path.write_text(path.read_text() + "\n" if path.exists() else "{}")
    before = digest(source)
    with pytest.raises(ValueError, match="mud.*desde"):
        native_kicad.export_native(design, result, source, tmp_path / "changed", settings, want, [region], kicad_tools)
    assert not (tmp_path / "changed").exists() and digest(source) == before


def test_stale_dsn_pad_size_before_hash_capture_is_rejected(native_board, kicad_tools, tmp_path):
    _, _, source, settings, _, region = native_board
    change_native(source, kicad_tools, "p=next(iter(b.FindFootprintByReference('J1').Pads()))\np.SetSize(pcbnew.VECTOR2I(pcbnew.FromMM(3),pcbnew.FromMM(3)))")
    design = read_dsn(str(source.with_suffix(".dsn")))  # New hash, but the DSN still has the old 2 mm pad.
    clearance, edge, _ = settings.apply_rules(design)
    result = Result(design.board, [], {}, {}, {}, {}, [], [1])
    before = digest(source)
    with pytest.raises(ValueError, match="Geometria do pad"):
        native_kicad.export_native(design, result, source, tmp_path / "stale", settings, (clearance, edge), [region], kicad_tools)
    assert not (tmp_path / "stale").exists() and digest(source) == before


@pytest.mark.parametrize("back", [False, True])
def test_native_rotated_and_backside_footprint_parity(native_board, kicad_tools, tmp_path, back):
    _, _, source, settings, _, _ = native_board
    body = "f=b.FindFootprintByReference('J2')\nf.SetOrientationDegrees(37)\n"
    if back:
        body += "f.Flip(f.GetPosition(),False)\n"
    change_native(source, kicad_tools, body, export_dsn=True)
    design = read_dsn(str(source.with_suffix(".dsn")))
    settings.apply_rules(design)
    copy_dir = tmp_path / "rotation-check"
    copy_dir.mkdir()
    copy_board = copy_dir / source.name
    shutil.copy2(source, copy_board)
    fresh = copy_board.with_suffix(".dsn")
    native_kicad._worker(copy_dir, kicad_tools, dict(action="preflight", board=str(copy_board), dsn=str(fresh)), None)
    assert native_kicad._check_dsn_pair(design, fresh)["pads"] == 3
    from weaveengine.io.ses import write_ses
    result = Result(design.board, [], {}, {}, {}, {}, [], [])
    session = copy_board.with_suffix(".ses")
    write_ses(design, result, str(session), False)
    imported = native_kicad._worker(copy_dir, kicad_tools, dict(action="import", board=str(copy_board), ses=str(session),
        expected=native_kicad._expected(design), regions=[], rules={}, protected_ids=native_kicad._fixed_ids(source, design)), None)
    assert imported["pad_geometry_preserved"] and imported["fixed_copper_preserved"]


def test_through_via_fixed_geometry_matches_all_four_physical_layers(native_board, kicad_tools):
    _, _, source, settings, _, _ = native_board
    change_native(source, kicad_tools, "b.SetCopperLayerCount(4)", export_dsn=True)
    design = read_dsn(str(source.with_suffix(".dsn")))
    settings.apply_rules(design)
    assert set(design.board.layers + design.board.unrouted) == {"F.Cu", "In1.Cu", "In2.Cu", "B.Cu"}
    assert len(native_kicad._fixed_ids(source, design)) == 2


def test_blind_via_fixed_geometry_matches_front_and_first_inner_layer(native_board, kicad_tools):
    _, _, source, settings, _, _ = native_board
    change_native(source, kicad_tools,
        "b.SetCopperLayerCount(4)\nv=next(t for t in b.GetTracks() if isinstance(t,pcbnew.PCB_VIA))\n"
        "v.SetViaType(pcbnew.VIATYPE_BLIND)\nv.SetLayerPair(pcbnew.F_Cu,pcbnew.In1_Cu)", export_dsn=True)
    design = read_dsn(str(source.with_suffix(".dsn")))
    settings.apply_rules(design)
    assert len(native_kicad._fixed_ids(source, design)) == 2
    via = next(obstacle for obstacle in design.board.obstacles if obstacle.via)
    names = design.board.layers + design.board.unrouted
    assert {name for layer, name in enumerate(names) if via.on(layer)} == {"F.Cu", "In1.Cu"}


def test_jlc_project_floor_and_severity_updates_preserve_explicit_classes(tmp_path):
    path = tmp_path / "board.kicad_pro"
    data = {"board": {"design_settings": {"rules": {"min_copper_edge_clearance": 0, "min_track_width": .4},
             "rule_severities": {"copper_edge_clearance": "ignore"}, "drc_exclusions": ["old exclusion"]}},
             "net_settings": {"classes": [{"name": "Default", "track_width": .1},
                                          {"name": "Power", "track_width": 1.5, "clearance": .5}]}}
    path.write_text(json.dumps(data))
    from weaveengine.board import Rules
    native_kicad._project_rules(path, Rules(trace_width=.2, clearance=.2, edge_clearance=.3), Settings())
    actual = json.loads(path.read_text())
    assert actual["net_settings"]["classes"][1] == data["net_settings"]["classes"][1]
    modified = actual["board"]["design_settings"]
    assert modified["rules"]["min_copper_edge_clearance"] == pytest.approx(.3)
    assert modified["rules"]["min_track_width"] == .4
    assert modified["rules"]["solder_mask_to_copper_clearance"] == .09
    assert modified["rule_severities"]["copper_edge_clearance"] == "error"
    assert modified["drc_exclusions"] == []


@pytest.mark.parametrize("propagate_pad_clearance", [True, False])
def test_jlc_mask_to_final_plane_clearance_is_measured_and_respected(native_board, kicad_tools, tmp_path,
                                                                  monkeypatch, propagate_pad_clearance):
    _, _, source, _, _, region = native_board
    change_native(source, kicad_tools,
        "p=next(iter(b.FindFootprintByReference('J3').Pads()))\n"
        "p.SetLayerSet(pcbnew.PAD.PTHMask())\n"
        "p.SetLocalSolderMaskMargin(pcbnew.FromMM(.15))", export_dsn=True)
    design = read_dsn(str(source.with_suffix(".dsn")))
    settings = Settings(fabrication_profile="jlcpcb", require_good_dfm=True, margin=0,
                        teardrops=False, teardrops_in_ses=False)
    clearance, edge, _ = settings.apply_rules(design)
    result = Result(design.board, [], {}, {}, {}, {}, [], [1])
    before = digest(source)
    if not propagate_pad_clearance:
        # Reproduce the previous native behavior without effective pad or mask
        # rules. The independent final geometry check must reject that copy.
        real_worker = native_kicad._worker
        def without_pad_clearance(stage, tools, payload, cancel):
            payload = dict(payload)
            if payload["action"] == "import":
                payload["pad_clearances"] = {}
            return real_worker(stage, tools, payload, cancel)
        monkeypatch.setattr(native_kicad, "_worker", without_pad_clearance)
        real_project_rules = native_kicad._project_rules
        def without_mask_rule(path, rules, settings):
            changes = real_project_rules(path, rules, settings)
            data = json.loads(path.read_text())
            data["board"]["design_settings"]["rules"]["solder_mask_to_copper_clearance"] = 0
            path.write_text(json.dumps(data))
            return changes
        monkeypatch.setattr(native_kicad, "_project_rules", without_mask_rule)
    report = native_kicad.export_native(design, result, source, tmp_path / "mask", settings,
                                        (clearance, edge), [region], kicad_tools)
    assert report["accepted"] is propagate_pad_clearance, report["validation"]
    assert report["final_fill_checks"]["checked_mask_apertures"] == 6
    from weaveengine.io.kicad import read_kicad
    from shapely.geometry import Point
    fills = read_kicad(str(Path(report["board"]).with_suffix(".dsn"))).fills
    aperture = Point(20, -20).buffer(1.15, quad_segs=256)
    gap = min(aperture.distance(shape) for net, layer, shape in fills if net == "GND" and layer == "F.Cu")
    if propagate_pad_clearance:
        assert report["validation"]["manufacturing_violations"] == []
        assert any(row["pad"] == "J3-1" and row["after_mm"] >= .242 for row in report["pad_rule_changes"])
        assert gap >= .09
    else:
        assert report["validation"]["errors"] == []  # KiCad DRC alone does not catch this case.
        assert any(row["type"] == "mask_to_foreign_fill" for row in report["validation"]["manufacturing_violations"])
        assert gap < .09
    assert digest(source) == before


@pytest.mark.parametrize("severity", ["warning", "ignore"])
def test_original_critical_check_disabled_prevents_acceptance(native_board, kicad_tools, tmp_path, severity):
    _, _, source, settings, _, region = native_board
    change_native(source, kicad_tools,
        "t=pcbnew.PCB_TRACK(b)\n"
        "t.SetStart(pcbnew.VECTOR2I(pcbnew.FromMM(10),pcbnew.FromMM(.1)))\n"
        "t.SetEnd(pcbnew.VECTOR2I(pcbnew.FromMM(10),pcbnew.FromMM(10)))\n"
        "t.SetWidth(pcbnew.FromMM(.3))\nt.SetLayer(pcbnew.F_Cu)\n"
        "t.SetNet(b.FindNet('GND'))\nt.SetLocked(True)\nb.Add(t)", export_dsn=True)
    project = source.with_suffix(".kicad_pro")
    project.write_text(json.dumps({"board": {"design_settings": {
        "rules": {"min_copper_edge_clearance": .3},
        "rule_severities": {"copper_edge_clearance": severity}}}}))
    design = read_dsn(str(source.with_suffix(".dsn")))
    clearance, edge, _ = settings.apply_rules(design)
    result = Result(design.board, [], {}, {}, {}, {}, [], [1])
    before = {str(path): digest(path) for path in (source, project)}
    report = native_kicad.export_native(design, result, source, tmp_path / "disabled", settings,
                                        (clearance, edge), [region], kicad_tools)
    assert not report["accepted"] and not report["complete"]
    assert "copper_edge_clearance" in report["validation"]["checks_not_enforced"]
    assert report["validation"]["unconnected"] == []
    assert report["validation"]["errors"] == []
    assert {str(path): digest(path) for path in (source, project)} == before
