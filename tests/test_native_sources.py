import hashlib

from weaveengine.io.kicad import read_kicad


def test_native_source_fingerprint_includes_missing_and_changed_project_files(tmp_path):
    dsn = tmp_path / "board.dsn"
    pcb = dsn.with_suffix(".kicad_pcb")
    pcb.write_text("(kicad_pcb (version 20250210))", encoding="utf-8")
    initial = read_kicad(str(dsn)).fill_status
    assert initial["source_sha256"] == hashlib.sha256(pcb.read_bytes()).hexdigest()
    assert initial["source_related_sha256"] == {".kicad_pro": None, ".kicad_dru": None}
    for suffix in (".kicad_pro", ".kicad_dru"):
        path = dsn.with_suffix(suffix)
        path.write_text("{}" if suffix == ".kicad_pro" else "(version 1)", encoding="utf-8")
        before = read_kicad(str(dsn)).fill_status["source_related_sha256"]
        assert before[suffix] == hashlib.sha256(path.read_bytes()).hexdigest()
        path.write_bytes(path.read_bytes() + b"\n")
        after = read_kicad(str(dsn)).fill_status["source_related_sha256"]
        assert after[suffix] != before[suffix]
    assert initial["source_related_sha256"] == {".kicad_pro": None, ".kicad_dru": None}
