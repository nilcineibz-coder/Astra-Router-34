"""Native checkpoint contracts, using KiCad's real filled-copper graph."""
import copy
import json
from pathlib import Path
import pickle
import sys
import time

import pytest

from tests.test_native_kicad import native_board, kicad_tools, change_native, digest
from weaveengine.io import native_kicad as native
from weaveengine.native_proof import NativeProofProvider, publish


def test_native_graph_keeps_two_islands_of_one_zone_disconnected(native_board, kicad_tools, tmp_path):
    design, _, source, _, _, _ = native_board
    change_native(source, kicad_tools, '''
z=pcbnew.ZONE(b); z.SetLayer(pcbnew.F_Cu); z.SetNet(b.FindNet('GND'))
def rectangle(poly,x0,y0,x1,y1):
    i=poly.NewOutline()
    for x,y in ((x0,y0),(x1,y0),(x1,y1),(x0,y1)):
        poly.Append(pcbnew.FromMM(x),pcbnew.FromMM(y),i,-1)
rectangle(z.Outline(),5,5,35,15)
fill=pcbnew.SHAPE_POLY_SET()
rectangle(fill,8,8,12,12); rectangle(fill,28,8,32,12)
z.SetFilledPolysList(pcbnew.F_Cu,fill); z.SetIsFilled(True); b.Add(z)
''')
    data = native._worker(tmp_path, kicad_tools,
                          dict(action="connectivity", board=str(source), expected=native._expected(design)), None)
    graph = data["native_connectivity"]
    ground = [row["terminals"] for row in graph["partitions"] if row["net"] == "GND"]
    assert len(ground) == 2 and all(len(group) == 1 for group in ground)
    assert len(graph["terminals"]) == 3
    assert sum(map(lambda row: len(row["terminals"]), graph["partitions"])) == 3


def test_proof_partial_complete_cache_pinning_and_exact_publication(native_board, kicad_tools, tmp_path, monkeypatch):
    design, result, source, settings, want, region = native_board
    before = digest(source)
    provider = NativeProofProvider(design, source, settings, tools=kicad_tools, cache_dir=tmp_path, cache_size=1)
    partial = provider.validate(result, want, deadline=time.monotonic() + 90)
    assert partial.admissible and not partial.complete
    assert (partial.valid, partial.total) == (0, 1)
    assert sum(sum(map(len, groups)) for groups in partial.partitions.values()) == 3
    assert partial.matches_result(result)
    provider.preserve(partial)
    original_export = native.export_native
    monkeypatch.setattr(native, "export_native", lambda *args, **kwargs: pytest.fail("cache hit refilled again"))
    assert provider.validate(result, want, deadline=time.monotonic() + 5) == partial
    monkeypatch.setattr(native, "export_native", original_export)
    provider.regions = [region]
    complete = provider.validate(result, want, deadline=time.monotonic() + 90)
    assert complete.admissible and complete.complete
    assert (complete.valid, complete.total) == (1, 1)
    assert complete.identity_sha256 != partial.identity_sha256
    assert complete.context_sha256 != partial.context_sha256  # Changing regions is a context change.
    assert complete.matches_settings(settings, regions=[region], want=want)
    assert not complete.matches_settings(settings, regions=[], want=want)
    changed_settings = copy.deepcopy(settings)
    changed_settings.native_plane_validation = not settings.native_plane_validation
    assert not complete.matches_settings(changed_settings)
    assert complete.report["proof_configuration"]["settings"]["native_plane_validation"] is settings.native_plane_validation
    assert Path(partial.artifact_dir).exists()
    changed = copy.deepcopy(result)
    changed.board.rules.clearance += .01
    assert not complete.matches_result(changed)
    changed = copy.deepcopy(result)
    changed.polylines[123] = [(1, -1), (2, -1)]
    changed.wire_net[123] = next(iter(design.net_ids.values()))
    changed.wire_layer[123] = 0
    assert not complete.matches_result(changed)
    provider.unpin(partial)
    assert not Path(partial.artifact_dir).exists()
    provider.preserve(complete)
    detached = pickle.loads(pickle.dumps(complete))
    provider.close()
    monkeypatch.setattr(native, "_run", lambda *args, **kwargs: pytest.fail("publish ran KiCad again"))
    evidence = Path(complete.artifact_dir) / "native-proof.json"
    previous = evidence.read_bytes()
    evidence.write_bytes(previous + b"\n")
    with pytest.raises(ValueError, match="artefato nativo foi alterado"):
        publish(detached, tmp_path / "tampered")
    assert not (tmp_path / "tampered").exists()
    evidence.write_bytes(previous)
    with pytest.raises(native.NativeExportCancelled):
        publish(detached, tmp_path / "cancelled", cancel=lambda: True)
    assert not (tmp_path / "cancelled").exists()
    publication = publish(detached, tmp_path / "published")
    assert publication["complete"] and publication["exact_validated_bytes"]
    for name, expected in complete.manifest:
        assert digest(tmp_path / "published" / name) == expected
    assert digest(source) == before
    Path(publication["board"]).write_bytes(Path(publication["board"]).read_bytes() + b"\n")
    # Mutating a delivered copy does not mutate the retained proven checkpoint.
    assert digest(complete.report["board"]) == complete.report["board_sha256"]


def test_absolute_deadline_terminates_process_and_is_not_renewed(tmp_path):
    cancelled = native.budget_cancel(deadline=time.monotonic() + .2)
    before = time.monotonic()
    with pytest.raises(native.NativeDeadlineExceeded):
        native._run([sys.executable, "-c", "import time;time.sleep(20)"], 60, cancelled)
    assert time.monotonic() - before < 2
    with pytest.raises(native.NativeDeadlineExceeded):
        native._run([sys.executable, "-c", "print('too late')"], 60, cancelled)


def test_late_native_result_is_not_admitted_or_left_cached(native_board, kicad_tools, tmp_path, monkeypatch):
    design, result, source, settings, want, region = native_board
    provider = NativeProofProvider(design, source, settings, [region], kicad_tools, cache_dir=tmp_path)
    deadline = time.monotonic() + 60
    original = native.export_native
    def expire_after_export(*args, **kwargs):
        report = original(*args, **kwargs)
        monkeypatch.setattr(native.time, "monotonic", lambda: deadline + 1)
        return report
    monkeypatch.setattr(native, "export_native", expire_after_export)
    with pytest.raises(native.NativeDeadlineExceeded):
        provider.validate(result, want, deadline=deadline)
    assert not provider._cache
    assert list(provider.directory.iterdir()) == []
