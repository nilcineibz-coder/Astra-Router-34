"""Black-box behavior of the MCP workspace, isolated from the user's profile."""
import json
from pathlib import Path

import pytest

from tests.test_easyeda_copper_roundtrip import project
from weaveengine.io.dsn import read_dsn
from weaveengine.mcp_workspace30 import Workspace
from weaveengine.settings import Settings, project_path


def setup(tmp_path, monkeypatch, portable=False):
    (tmp_path / "profile" / "Temp").mkdir(parents=True)
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "profile"))
    base = tmp_path / "Placas MCP"
    base.mkdir()
    source = project(base, portable)
    Settings(core_backend="rust", workers=1, global_selection=False, fabrication_profile="original",
             connection_target=100, search_time_limit=1, optimization_time_limit=0,
             smooth_corners=False, teardrops=False).save(project_path(source))
    key = Path(source).relative_to(tmp_path).as_posix()
    ws = Workspace(tmp_path)
    assert key in {row["board"] for row in ws.catalog()["boards"]}
    assert not ws.state()["opened"]
    if portable:
        assert ws.open(key)["selection_required"]
    info = ws.open(key, source.uid)
    assert info["origin"] == "source"
    pads = ws.read("pads", info["revision"])
    assert len(pads["items"]) == 3 and info["overview"]["metrics"]["routed"] == 1
    p = max(ws.active["checkpoint"][0].board.pads, key=lambda p: p.centre[0])
    x,y = p.centre
    action = dict(op="draw", net=p.net_id, layer=0, start=[x,y], end=[x-3,y])
    return ws, source, info["revision"], action


@pytest.mark.parametrize("portable", [False, True])
def test_propose_inspect_discard_publish_and_reopen(tmp_path, monkeypatch, portable):
    ws, source, rev, action = setup(tmp_path, monkeypatch, portable)
    original = Path(source).read_bytes()
    trial = ws.propose(rev, [action])
    pid = trial["proposal"]["id"]
    assert not trial["saved"] and not ws.out.exists()
    assert ws.read("traces", rev, pid)["total"] == 1 and ws.read("traces", rev)["total"] == 0
    with pytest.raises(ValueError):
        ws.open(ws.active["board"])
    with pytest.raises(ValueError):
        ws.save("other", pid)
    with pytest.raises(ValueError):
        ws.save(rev, "invalid")
    ws.discard(rev, pid)
    assert ws.pending is None and ws.read("traces", rev)["total"] == 0
    trial = ws.propose(rev, [action])
    saved = ws.save(rev, trial["proposal"]["id"])
    assert Path(source).read_bytes() == original
    assert saved["revision"] != rev and Path(saved["native"]).is_file()
    assert Path(saved["editable"]).is_file()
    assert json.loads(Path(saved["report"]).read_text(encoding="utf-8"))["source_board"].endswith(Path(source).name)
    ws = Workspace(tmp_path)
    reopened = ws.open(saved["board"], source.uid)
    assert reopened["origin"] == "manual"
    assert reopened["overview"]["counts"]["traces"] == 1
    meta = ws.export_json(reopened["revision"])
    data = json.loads(Path(meta["path"]).read_text(encoding="utf-8"))
    assert len(data["traces"]) == 1 and data["traces"][0]["points"] and len(data["pending"]) == 1
    assert len(data["pads"]) == meta["counts"]["pads"] == 3
    assert Path(source).read_bytes() == original


def test_no_path_escape_and_fail_closed_when_external_change(tmp_path, monkeypatch):
    ws, source, revision, action = setup(tmp_path, monkeypatch)
    for key in ("../bad.eprj2", "D:/bad.eprj2", "Placas MCP/../Placas MCP/source.eprj2", str(source)):
        with pytest.raises(ValueError):
            ws.open(key)
    assert ws.active["revision"] == revision
    with pytest.raises(ValueError):
        ws.propose(revision, [action, {"op":"draw"}])
    assert not ws.pending
    p = ws.propose(revision,[action])["proposal"]
    Path(project_path(source)).write_text("{}",encoding="utf-8")
    with pytest.raises(ValueError,match="mudaram"):
        ws.save(revision, p["id"])
    ws.discard(revision, p["id"])
    with pytest.raises(ValueError):
        ws.start(revision, 30, 1)
    assert not ws.out.exists()


@pytest.mark.parametrize("bad", [(0,1,0),(481,1,0),(5,7,0),(5,2,61),(True,1,0)])
def test_budget_rejected_before_start(tmp_path, monkeypatch, bad):
    ws, _, rev, _ = setup(tmp_path, monkeypatch)
    with pytest.raises(ValueError):
        ws.start(rev, *bad)
    assert ws.job is None and not ws.out.exists()


def test_isolated_routing_and_publication(tmp_path, monkeypatch):
    ws, source, rev, action = setup(tmp_path, monkeypatch)
    before = Path(source).read_bytes()
    key = ws.save(rev, ws.propose(rev,[action])["proposal"]["id"])["board"]
    new_rev = ws.active["revision"]
    try:
        start = ws.start(new_rev, 1, 1)
        with pytest.raises(ValueError):
            ws.propose(new_rev, [action])
        ws.job._reader.join(timeout=85)
        status = ws.progress()["job"]
        assert status["status"] == "completed" and status["valid"] == 2, json.dumps(status)
        p = ws.finish(new_rev)["proposal"]
        assert p["summary"]["after"] == 2 and p["summary"]["delta"] == 1
        full = ws.save(new_rev, p["id"])
        assert Path(full["native"]).is_file() and full["board"] != key
        assert ws.open(full["board"])["overview"]["metrics"]["pending"] == 0
        assert Path(source).read_bytes() == before
    finally:
        ws.close()


def test_desktop_offer_is_local_and_reopenable(tmp_path, monkeypatch):
    ws, source, rev, action = setup(tmp_path, monkeypatch)
    original = Path(source).read_bytes()
    ws.propose(rev, [action])
    snapshot = ws.pending["checkpoint"]
    from types import SimpleNamespace
    from weaveengine import mcp_workspace30
    from weaveengine.manual_host30 import ManualHost
    monkeypatch.setattr(mcp_workspace30, "Workspace", lambda root: Workspace(tmp_path))
    logs = []
    host = ManualHost()
    host.native_job = host.job = None
    host._editing = host.interactive = host._route_close_pending = False
    host.dsn_path, host._ses_checkpoint, host.say = source, snapshot, logs.append
    host.offer_mcp()
    assert not host._editing and "disponível" in logs[0]
    key, = [b["board"] for b in ws.catalog()["boards"] if b["board"].startswith("Resultados MCP/")]
    assert Workspace(tmp_path).open(key)["overview"]["counts"]["traces"] == 1
    assert Path(source).read_bytes() == original
