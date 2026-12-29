"""Project-scoped OpenCode integration. No real CLI, network, projects or channels."""
import json
import os
import re
from types import SimpleNamespace
from urllib.parse import parse_qs, urlsplit

import pytest

from weaveengine import opencode308 as link


FIRST = "Resultados MCP/copia-20261226-110000-a1b2c3d4e5/editar.epro2"
SECOND = "Resultados MCP/copia-20261226-120000-b2c3d4e5f6/editar.eprj2"


@pytest.fixture
def project(tmp_path, monkeypatch):
    root = tmp_path / "A"
    python = root / (".venv/Scripts/python.exe" if os.name == "nt" else ".venv/bin/python")
    for path in (python, root / "astra_mcp.py", root / FIRST, root / SECOND):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.touch()
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "L"))
    monkeypatch.setenv("ASTRA_MCP_BOARD", "unrelated")
    monkeypatch.setenv("OPENCODE_SERVER_PASSWORD", "unrelated")
    monkeypatch.setenv("QT_QPA_PLATFORM", "offscreen")
    folder = str(tmp_path / "Pasta + ação & teste")
    other = str(tmp_path / "Outra")
    session = link.Link(folder, root)
    fake = SimpleNamespace(
        session=session, other=other, python=python,
        address="http://127.0.0.1:4412", active=folder,
        folders=[folder, other, folder, "relative"],
        states={"astra41_000011112222": "connected", "external": "disabled"},
        frames={}, writes=[], timeout=False, publish=True, drop_delete=False)
    monkeypatch.setattr(link, "cli_path", lambda: tmp_path / "mock.exe")
    monkeypatch.setattr(link, "channels", lambda root: fake.frames if root == session.root else {})

    def run(command, **kwargs):
        assert command[0] == str(tmp_path / "mock.exe")
        assert kwargs["stdin"] == link.subprocess.DEVNULL
        assert not kwargs.get("shell")
        assert not any(k.startswith(("ASTRA_", "OPENCODE_SERVER_")) or k == "QT_QPA_PLATFORM"
                       for k in kwargs["env"])
        if command[1:] == ["service", "status"]:
            return SimpleNamespace(stdout=fake.address, returncode=0)
        assert command[1] == "api"
        method, url = command[2:4]
        if method == "GET" and url == "/api/debug/location":
            data = [{"directory": d} for d in fake.folders]
        else:
            path = urlsplit(url)
            assert parse_qs(path.query) == {"location[directory]": [folder]}
            assert not path.fragment
            if method == "GET":
                assert path.path == "/api/mcp"
                data = {"location": {"directory": fake.active},
                        "data": [{"name": k, "status": {"status": v}} for k, v in fake.states.items()]}
            else:
                assert re.fullmatch(r"/api/experimental/mcp/astra41_[a-f0-9]{12}", path.path)
                name = path.path.rsplit("/", 1)[1]
                if method == "PUT":
                    assert command[4] == "--data"
                    config = json.loads(command[5])["config"]
                    fake.writes.append((method, name, config))
                    # Ownership must already be durable, even if the CLI times out.
                    record = json.loads(session.file.read_text(encoding="utf-8"))
                    assert name == "astra41_" + record["id"]
                    if fake.timeout:
                        raise link.subprocess.TimeoutExpired(command, 105)
                    fake.states[name] = "connected"
                    env = config["environment"]
                    if fake.publish:
                        fake.frames[name] = {"client": env["ASTRA_SESSION_LABEL"] + " · stdio",
                                             "board": env["ASTRA_MCP_BOARD"], "phase": "base"}
                else:
                    assert method == "DELETE"
                    fake.writes.append((method, name, None))
                    if not fake.drop_delete:
                        del fake.states[name]
                        fake.frames.pop(name, None)
                data = {}
        return SimpleNamespace(returncode=0, stdout=json.dumps(data))

    monkeypatch.setattr(link.subprocess, "run", run)
    # Never let a failed confirmation turn into a real 95-second wait.
    ticks = iter(range(0, 100000, 5))
    monkeypatch.setattr(link, "time", SimpleNamespace(monotonic=lambda: next(ticks), sleep=lambda _: None))
    return fake


def test_project_scope_update_and_disconnect_only_our_server(project):
    s = project.session
    before = project.states.copy()
    assert link.projects() == [s.directory, project.other]
    assert link.Link(project.other, s.root).file != s.file
    assert link.Link(s.directory, s.root / "another").file != s.file
    s.disconnect()
    assert not project.writes
    first, row = s.connect(FIRST, "pcb-A")
    method, key, config = project.writes[0]
    assert method == "PUT" and key not in before
    assert config["type"] == "local" and not config["pool"]
    assert config["command"] == [str(project.python), "-I", "-B", "-X", "utf8", str(s.root / "astra_mcp.py")]
    assert config["cwd"] == str(s.root)
    assert config["environment"]["ASTRA_MCP_PCB_UID"] == "pcb-A"
    assert row["board"] == FIRST
    assert row["client"] == "OpenCode 33 " + first["nonce"] + " · stdio"
    # Recreating the GUI object must rediscover its own connection.
    reopened = link.Link(s.directory, s.root)
    assert reopened.inspect() == (first, "connected", row)
    assert reopened.connect(FIRST, "pcb-A") == (first, row)
    assert len(project.writes) == 1
    second, frame = reopened.connect(SECOND, "pcb-B")
    assert second["id"] == first["id"] and second["nonce"] != first["nonce"]
    assert frame["board"] == SECOND and frame["client"] != row["client"]
    reopened.disconnect()
    reopened.disconnect()
    assert project.states == before
    assert [(m, k) for m, k, _ in project.writes] == [("PUT", key), ("PUT", key), ("DELETE", key)]


@pytest.mark.parametrize("fault", ["remote", "inactive", "switched", "corrupt", "external", "missing"])
def test_refuse_ambiguous_scope_or_invalid_copy(project, fault):
    s = project.session
    board = FIRST
    if fault == "remote":
        project.address = "http://example.org:4412"
    elif fault == "inactive":
        project.folders = [project.other]
    elif fault == "switched":
        project.active = project.other
    elif fault == "corrupt":
        s.file.parent.mkdir(parents=True, exist_ok=True)
        s.file.write_text('{"id":"000011112222"}', encoding="utf-8")
    elif fault == "external":
        board = str(s.root / FIRST)
    else:
        board = FIRST.replace("a1b2c3d4e5", "0000000000")
    with pytest.raises(link.LinkError):
        s.connect(board, "pcb-A")
    assert not project.writes


@pytest.mark.parametrize("attributes", [
    {"phase": "proposal"}, {"phase": "search"}, {"phase": "saved", "busy": True}])
def test_no_update_or_disconnect_during_proposal_or_search(project, attributes):
    s = project.session
    record, row = s.connect(FIRST, "pcb-A")
    row.update(attributes)
    with pytest.raises(link.LinkError):
        s.connect(SECOND, "pcb-B")
    with pytest.raises(link.LinkError):
        s.disconnect()
    assert len(project.writes) == 1
    assert s.inspect() == (record, "connected", row)


def test_ambiguous_live_session_preserves_connection(project):
    s = project.session
    _, row = s.connect(FIRST, "pcb-A")
    project.frames["duplicate"] = dict(row)
    with pytest.raises(link.LinkError):
        s.disconnect()
    assert len(project.writes) == 1


def test_failed_update_preserves_previous_live_registration(project):
    s = project.session
    record, row = s.connect(FIRST, "pcb-A")
    project.timeout = True
    with pytest.raises(link.LinkError):
        s.connect(SECOND, "pcb-B")
    assert s.inspect() == (record, "connected", row)
    assert [m for m, _, _ in project.writes] == ["PUT", "PUT"]


def test_open_server_without_matching_frame_is_not_success(project):
    s = project.session
    project.publish = False
    with pytest.raises(link.LinkError):
        s.connect(FIRST, "pcb-A")
    record, status, row = s.inspect()
    assert record["board"] == FIRST and status == "connected" and row is None
    with pytest.raises(link.LinkError):
        s.connect(SECOND, "pcb-B")
    assert len(project.writes) == 1


def test_unconfirmed_delete_is_not_success(project):
    s = project.session
    record, row = s.connect(FIRST, "pcb-A")
    project.drop_delete = True
    with pytest.raises(link.LinkError):
        s.disconnect()
    assert s.inspect() == (record, "connected", row)
    assert [m for m, _, _ in project.writes] == ["PUT", "DELETE"]


def test_36_link_and_feed_use_only_this_models_profile(tmp_path,monkeypatch):
    from weaveengine.live_feed30 import location
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))
    assert location(tmp_path).parent == tmp_path / "Astra41" / "live"
    assert link._storage(tmp_path, str(tmp_path)).parent == tmp_path / "Astra41" / "links41"
