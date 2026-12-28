"""Desktop handoff through a real MCP handshake and an isolated local catalog."""
import asyncio
import os
import sys
import site
from pathlib import Path
from datetime import timedelta
import threading

import pytest

from astra_mcp import server
from tests.test_mcp_workspace30 import setup
from weaveengine.live_feed30 import channels
from weaveengine.mcp_workspace30 import Workspace

sdk = Path(__file__).resolve().parents[1] / "deps_mcp30"
if sdk.is_dir():
    # Process the same pywin32.pth used by astra_mcp.bootstrap on Windows.
    site.addsitedir(str(sdk))
else:
    pytest.importorskip("mcp")
from mcp.shared.memory import create_connected_server_and_client_session as client
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client


def offered(tmp_path, monkeypatch, portable=False):
    publisher, source, _, _ = setup(tmp_path, monkeypatch, portable=portable)
    saved = Workspace(tmp_path).offer(source, publisher.active["checkpoint"])
    monkeypatch.setenv("ASTRA_MCP_BOARD", saved["board"])
    monkeypatch.setenv("ASTRA_MCP_PCB_UID", source.uid)
    monkeypatch.setenv("ASTRA_SESSION_LABEL", "OpenCode 33 a2f024")
    return saved, source, publisher.active["board"]


async def invoke(sess, name, **args):
    reply = await sess.call_tool(name, args)
    assert not reply.isError, reply.content
    return reply.structuredContent


@pytest.mark.parametrize("portable", [False, True])
def test_offered_copy_shown_automatically_label_and_tools_stable(tmp_path, monkeypatch, portable):
    saved, source, other = offered(tmp_path, monkeypatch, portable)
    project = Path(saved["editable"])
    before = project.read_bytes()
    service, ws = server(tmp_path)
    assert ws.active is None and not channels(tmp_path)
    assert "estado()" in service.instructions

    async def run():
        async with client(service, read_timeout_seconds=timedelta(seconds=20)) as s:
            assert len((await s.list_tools()).tools) == 17
            status = await invoke(s, "estado")
            assert status["board"] == saved["board"] and status["origin"] == "manual"
            assert status["pcb_uid"] == source.uid
            sid, row = next(iter(channels(tmp_path).items()))
            assert row["phase"] == "base" and row["metrics"]["valid"] == 1
            assert row["board"] == saved["board"]
            assert row["client"] == "OpenCode 33 a2f024 · stdio"
            another = await invoke(s, "abrir", board=other, pcb_uid=source.uid)
            assert another["board"] == other
            current = channels(tmp_path)[sid]
            assert current["client"] == row["client"] and current["board"] == other
    try:
        asyncio.run(run())
    finally:
        ws.close()
    assert not channels(tmp_path) and before == project.read_bytes()


@pytest.mark.parametrize("forbidden", ["../editar.epro2", "Placas MCP/editar.eprj2",
                                       "Resultados MCP/copia-20261225-102030-1234567890/editar.epro2"])
def test_unavailable_handoff_keeps_catalog_and_manual_open(tmp_path, monkeypatch, forbidden):
    _, source, _, _ = setup(tmp_path, monkeypatch)
    monkeypatch.setenv("ASTRA_MCP_BOARD", forbidden)
    monkeypatch.setenv("ASTRA_SESSION_LABEL", "OpenCode 33")
    service, ws = server(tmp_path)

    async def run():
        async with client(service) as s:
            status = await invoke(s, "estado")
            assert not status["opened"] and "startup_notice" in status
            assert forbidden not in status["startup_notice"]
            assert not channels(tmp_path)
            key = (await invoke(s, "catalogo"))["boards"][0]["board"]
            assert (await invoke(s, "abrir", board=key, pcb_uid=source.uid))["opened"]
            assert "startup_notice" not in await invoke(s, "estado")
            assert next(iter(channels(tmp_path).values()))["client"] == "OpenCode 33 · stdio"

    try:
        asyncio.run(run())
    finally:
        ws.close()


def test_http_cannot_inherit_private_stdio_handoff(tmp_path, monkeypatch):
    offered(tmp_path, monkeypatch)
    service, ws = server(tmp_path, http_port=18731)
    assert ws is None and "pré-carrega" not in service.instructions

    async def run():
        async with client(service) as s:
            assert not (await invoke(s, "estado"))["opened"]
            assert not channels(tmp_path)
    asyncio.run(run())


def test_slow_preload_does_not_block_tools_list_or_overtake_tool_requests(tmp_path, monkeypatch):
    saved, _, _ = offered(tmp_path, monkeypatch)
    service, ws = server(tmp_path)
    release = threading.Event()
    initial_open = ws.open

    def paused(*args):
        if not release.wait(7):
            raise RuntimeError("tools/list did not return in time")
        return initial_open(*args)
    monkeypatch.setattr(ws, "open", paused)

    async def run():
        async with client(service, read_timeout_seconds=timedelta(seconds=10)) as s:
            tools = await s.list_tools()
            assert len(tools.tools) == 17 and ws.active is None
            release.set()
            assert (await invoke(s, "estado"))["board"] == saved["board"]
    try:
        asyncio.run(run())
    finally:
        release.set()
        ws.close()


def test_private_stdio_publishes_even_before_first_tool(tmp_path, monkeypatch):
    saved, _, _ = offered(tmp_path, monkeypatch)
    root = Path(__file__).resolve().parents[1]
    # Run the installed protocol entry point against the synthetic catalog.
    launch = ("import sys; from pathlib import Path; sys.path.insert(0,sys.argv[1]); "
              "import astra_mcp; astra_mcp.serve(Path(sys.argv[2]))")
    options = StdioServerParameters(
        command=sys.executable, cwd=str(root),
        args=["-I", "-B", "-X", "utf8", "-c", launch, str(root), str(tmp_path)],
        env={name:os.environ[name] for name in ("LOCALAPPDATA","ASTRA_MCP_BOARD",
                                               "ASTRA_MCP_PCB_UID","ASTRA_SESSION_LABEL")})

    async def run():
        async with stdio_client(options) as (read, write):
            async with ClientSession(read, write, read_timeout_seconds=timedelta(seconds=50)) as s:
                await s.initialize()
                for _ in range(300):
                    if channels(tmp_path):
                        break
                    await asyncio.sleep(.05)
                row, = channels(tmp_path).values()
                assert row["board"] == saved["board"] and row["phase"] == "base"
                assert row["client"] == "OpenCode 33 a2f024 · stdio"
                status = await invoke(s, "estado")
                assert status["opened"] and status["board"] == row["board"]
    asyncio.run(run())
    assert not channels(tmp_path)
