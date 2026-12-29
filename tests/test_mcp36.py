"""Protocol contract of the five Astra 36 tools. No IDE, network or user board."""
import asyncio
import base64
import json
from datetime import timedelta
from pathlib import Path
import site
from threading import Event

import pytest

from astra_mcp import server
from tests.test_mcp_workspace30 import setup
from weaveengine.mcp_workspace30 import Workspace

sdk = Path(__file__).resolve().parents[1] / "deps_mcp30"
if sdk.is_dir():
    site.addsitedir(str(sdk))  # process the same Windows DLL bootstrap as astra_mcp
else:
    pytest.importorskip("mcp")
from mcp.shared.memory import create_connected_server_and_client_session as client


READ = {"revisar_estetica", "visualizar_placa"}
STAGED = {"recuperar_pendencias", "otimizar_tracado", "acompanhar_revisao"}


async def call(session, name, **arguments):
    reply = await session.call_tool(name, arguments)
    assert not reply.isError, reply.content
    return reply.structuredContent


async def refuse(session, name, **arguments):
    reply = await session.call_tool(name, arguments)
    assert reply.isError, (name, arguments, reply.content)


async def image(session, revision, **kwargs):
    result = await session.call_tool("visualizar_placa", dict(revision=revision, **kwargs))
    assert not result.isError, result.content
    content, = result.content
    assert content.type == "image" and content.mimeType == "image/png"
    png = base64.b64decode(content.data, validate=True)
    assert png.startswith(b"\x89PNG\r\n\x1a\n")
    assert 0 < int.from_bytes(png[16:20], "big") <= 1280
    assert 0 < int.from_bytes(png[20:24], "big") <= 1280
    return png


async def finish(session, revision):
    async with asyncio.timeout(30):
        while True:
            poll = await call(session, "acompanhar_revisao", revision=revision)
            assert not poll["saved"]
            if poll["job36"]["done"]:
                break
            await asyncio.sleep(.02)
    completed = await call(session, "acompanhar_revisao", revision=revision, acao="concluir")
    assert completed["saved"] is False
    return completed


def exercise(tmp_path, monkeypatch, scenario, *, zigzag=False):
    # A real MCP client may inherit a desktop configuration. Never preload it.
    monkeypatch.delenv("ASTRA_MCP_BOARD", raising=False)
    monkeypatch.delenv("ASTRA_MCP_PCB_UID", raising=False)
    publisher, source, _, action = setup(tmp_path, monkeypatch, portable=True)
    original = Path(source).read_bytes()
    board = publisher.active["board"]
    if zigzag:
        cp = publisher.active["checkpoint"]
        x, y = action["start"]
        cp[1].polylines[73] = [(x,y), (x-2,y), (x-3,y+1), (x-4,y+1), (x-5,y), (x-6,y)]
        cp[1].wire_net[73], cp[1].wire_layer[73] = action["net"], 0
        offer = Workspace(tmp_path)
        try:
            board = offer.offer(source, cp)["board"]
        finally:
            offer.close()
    publisher.close()
    snapshot = (tmp_path/board).read_bytes()
    api, ws = server(tmp_path)

    async def run():
        async with client(api, read_timeout_seconds=timedelta(seconds=30)) as session:
            info = await call(session, "abrir", board=board, pcb_uid=source.uid)
            assert info["overview"]["metrics"]["routed"] == 1
            await scenario(session, info["revision"])

    try:
        asyncio.run(run())
    finally:
        ws.close()
    assert (tmp_path/board).read_bytes() == snapshot
    assert Path(source).read_bytes() == original


def test_protocol_safe_defaults_and_refusals(tmp_path, monkeypatch):
    async def scenario(s, rev):
        tools = {t.name: t for t in (await s.list_tools()).tools}
        for name in READ | STAGED:
            tool = tools[name]
            assert "revision" in tool.inputSchema["required"]
            assert tool.annotations.readOnlyHint == (name in READ)
            assert not tool.annotations.openWorldHint and not tool.annotations.destructiveHint
            await refuse(s, name, revision="invalid")
        props = tools["recuperar_pendencias"].inputSchema["properties"]
        assert not props["allow_move"]["default"] and not props["polish"]["default"]
        await refuse(s, "visualizar_placa", revision=rev, box=[-1, 0, 8, 8])
        await refuse(s, "revisar_estetica", revision=rev, limit=101)
        await refuse(s, "recuperar_pendencias", revision=rev, connections=[999])
        await refuse(s, "recuperar_pendencias", revision=rev, connections=[1, 1])
        await refuse(s, "recuperar_pendencias", revision=rev, seconds=901)
        await refuse(s, "otimizar_tracado", revision=rev, seconds=61)
        await refuse(s, "otimizar_tracado", revision=rev, wire=999)
        await refuse(s, "acompanhar_revisao", revision=rev, acao="concluir")
        status = await call(s, "estado")
        assert status["revision"] == rev and "job36" not in status and "proposal" not in status
        assert not (tmp_path/"Resultados MCP").exists()

    exercise(tmp_path, monkeypatch, scenario)


def test_recovery_image_discard_then_explicit_publish(tmp_path, monkeypatch):
    async def scenario(s, rev):
        old = await image(s, rev, pending=False)
        pending = await call(s, "consultar", revision=rev, kind="pending")
        connection = pending["items"][0]["id"]

        async def recover():
            start = await call(s, "recuperar_pendencias", revision=rev, connections=[connection],
                               seconds=15, limit=1, allow_vias=False, polish=True)
            assert start["job36"]["operation"] == "recover" and not start["saved"]
            result = await finish(s, rev)
            p = result["proposal"]
            summary = p["summary"]
            assert summary["before"] == 1 and summary["after"] == 2 and summary["drc_ok"]
            assert summary["via_delta"] == 0 and summary["recovery"]["connected"] == 1
            assert "quality" in summary and not summary["recovery"]["allow_move"]
            return p["id"]

        pid = await recover()
        assert (await call(s, "consultar", revision=rev, kind="pending"))["total"] == 1
        assert (await call(s, "consultar", revision=rev, proposal=pid, kind="pending"))["total"] == 0
        assert await image(s, rev, proposal=pid, pending=False) != old
        assert not (tmp_path/"Resultados MCP").exists()
        await refuse(s, "otimizar_tracado", revision=rev)
        await refuse(s, "salvar_copia", revision=rev, proposal="unknown")
        discarded = await call(s, "descartar", revision=rev, proposal=pid)
        assert discarded["discarded"] == pid
        await refuse(s, "visualizar_placa", revision=rev, proposal=pid)
        assert await image(s, rev, pending=False) == old
        new = await recover()
        assert new != pid
        saved = await call(s, "salvar_copia", revision=rev, proposal=new)
        assert saved["saved"] and saved["revision"] != rev
        for key in ("native", "editable", "report"):
            p = Path(saved[key]).resolve()
            assert p.is_file() and p.is_relative_to((tmp_path/"Resultados MCP").resolve())
        assert json.loads(Path(saved["report"]).read_text(encoding="utf-8"))["proposal"]["id"] == new
        await refuse(s, "recuperar_pendencias", revision=rev)
        await refuse(s, "visualizar_placa", revision=rev)
        reopened = await call(s, "abrir", board=saved["board"], pcb_uid="pcb")
        assert reopened["overview"]["metrics"]["pending"] == 0

    exercise(tmp_path, monkeypatch, scenario)


def test_quality_reviews_real_trace_and_reversible_proposal(tmp_path, monkeypatch):
    async def scenario(s, rev):
        scope = dict(layer=0, net="GND", box=[33.,13.,44.,18.])
        initial = await call(s, "revisar_estetica", revision=rev, **scope)
        row, = initial["issues"]
        assert row["wire"] == 73 and row["bends"] == 4 and row["editable"]
        base = await image(s, rev, **scope)
        start = await call(s, "otimizar_tracado", revision=rev, wire=row["wire"],
                           limit=1, seconds=10, **scope)
        assert not start["saved"] and start["job36"]["operation"] == "quality"
        pending = (await finish(s, rev))["proposal"]
        summary = pending["summary"]
        quality = summary["quality"]
        assert summary["before"] == summary["after"] == 1 and not summary["via_delta"]
        assert quality["changed"] == [73] and quality["drc_ok"]
        assert quality["after"]["length_mm"] < quality["before"]["length_mm"]
        improved = await call(s, "revisar_estetica", revision=rev, proposal=pending["id"], **scope)
        assert improved["metrics"]["bends"] == 0
        assert await image(s, rev, proposal=pending["id"], **scope) != base
        assert (await call(s, "revisar_estetica", revision=rev, **scope)) == initial
        await call(s, "descartar", revision=rev, proposal=pending["id"])
        assert (await call(s, "revisar_estetica", revision=rev, **scope)) == initial

    exercise(tmp_path, monkeypatch, scenario, zigzag=True)


def test_stop_poll_conclude_and_exclusive_job(tmp_path, monkeypatch):
    # Synchronize at the worker boundary, avoiding a race with a tiny board
    # finishing before the MCP client can request a stop. Run the real worker.
    from weaveengine import recovery36
    recover = recovery36.recover
    waiting, resume = Event(), Event()

    def barrier(*args, **kwargs):
        waiting.set()
        assert resume.wait(15)
        return recover(*args, **kwargs)

    monkeypatch.setattr(recovery36, "recover", barrier)

    async def scenario(s, rev):
        await call(s, "recuperar_pendencias", revision=rev, limit=1)
        try:
            assert await asyncio.to_thread(waiting.wait, 5)
            early = await call(s, "acompanhar_revisao", revision=rev, acao="concluir")
            assert not early["job36"]["done"]
            await refuse(s, "acompanhar_revisao", revision="stale", acao="parar")
            await refuse(s, "otimizar_tracado", revision=rev)
            await refuse(s, "recuperar_pendencias", revision=rev)
            after = await call(s, "acompanhar_revisao", revision=rev, acao="parar")
            assert after["job36"]["stopping"] and not after["saved"]
        finally:
            resume.set()
        result = await finish(s, rev)
        assert result["proposal"] is None and result["report"]["stopped"]
        assert not result["report"]["delta"]
        status = await call(s, "estado")
        assert status["revision"] == rev and "job36" not in status and "proposal" not in status

    exercise(tmp_path, monkeypatch, scenario)
