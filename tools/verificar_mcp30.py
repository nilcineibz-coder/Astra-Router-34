"""Offline end-to-end MCP check on a temporary native test board. No model calls."""
import asyncio
import json
import os
from pathlib import Path
import sys
import tempfile

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from astra_mcp import bootstrap
bootstrap()
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

async def check_synthetic(root, transport=stdio_client):
    from weaveengine.live_feed30 import channels, location, watching
    def mirror():
        [row] = channels(root).values()
        watching(location(root) / row["id"])
        return row
    from tests.test_easyeda_output import partial_project
    from weaveengine.settings import Settings, project_path
    from weaveengine.io.dsn import read_dsn
    (root / "Temp").mkdir()
    (root / "Placas MCP").mkdir()
    source = partial_project(root / "Placas MCP" / "demo.eprj2")
    before = Path(source).read_bytes()
    settings = Settings(workers=1, global_selection=False, core_backend="rust",
                        fabrication_profile="original", connection_target=100, search_time_limit=1,
                        optimization_time_limit=0, smooth_corners=False, teardrops=False)
    settings.save(project_path(source))
    design = read_dsn(source)
    p = max(design.board.pads, key=lambda p:p.centre[0])
    x, y = p.centre
    # Only this integration test redirects the catalog to a controlled temporary folder.
    launch = "import sys;sys.path.insert(0,sys.argv[1]);import astra_mcp;astra_mcp.serve(sys.argv[2])"
    params = StdioServerParameters(command=sys.executable, args=["-B","-I","-X","utf8","-c",launch,str(ROOT),str(root)],
                                   cwd=str(ROOT), env={"LOCALAPPDATA":str(root),"OPENBLAS_NUM_THREADS":"1",
                                   "NUMBA_CACHE_DIR":str(root/"cache")})
    async with transport(params) as (reader, writer), ClientSession(reader, writer) as session:
        from tools.verificar_guia30 import verify_guide
        welcome = await session.initialize()
        await verify_guide(session, welcome)
        assert len((await session.list_tools()).tools) == 17
        async def call(name, **fields):
            r = await asyncio.wait_for(session.call_tool(name, fields), 90)
            assert not r.isError, r.content
            data = r.structuredContent
            assert isinstance(data,dict) and json.loads(r.content[0].text) == data
            return data
        [record] = (await call("catalogo"))["boards"]
        opened = await call("abrir", board=record["board"])
        assert mirror()["phase"] == "base"
        rev = opened["revision"]
        pending = await call("consultar", revision=rev, kind="pending")
        assert pending["total"] == 1
        item = pending["items"][0]
        diag = await call("diagnosticar_bloqueio",revision=rev,connection=item["id"])
        assert diag["src"]["pad_id"] == item["src"]["pad_id"]
        area = await call("analisar_espaco_livre",revision=rev,net=item["net"])
        assert any(l["free_area_mm2"]>0 for l in area["layers"])
        cfg = await call("ajustar_parametros",revision=rev,changes={"via_cost_factor":.85})
        assert cfg["revision"] != rev and cfg["values"]["via_cost_factor"] == .85
        rev = cfg["revision"]
        # A fresh temporary profile compiles the numerical backend on first use.
        routed = await call("rotear_ligacao",revision=rev,connection=item["id"],seconds=60)
        assert routed["proposal"], routed
        proposal = routed["proposal"]
        print("Ligação entre camadas em",proposal["summary"]["elapsed_seconds"],"s",flush=True)
        assert proposal["summary"]["delta"]==1 and mirror()["phase"]=="proposal"
        assert mirror()["metrics"]["valid"]==2
        await call("descartar",revision=rev,proposal=proposal["id"])
        assert mirror()["metrics"]["valid"]==1
        print("OK • diagnóstico, espaço, custo temporário, ligação individual e reversão", flush=True)
        wrong = await session.call_tool("simular", {"revision":"old","actions":[]})
        assert wrong.isError
        actions = [{"op":"draw","net":p.net_id,"layer":0,"start":[x,y],"end":[x-3,y]}]
        test = await call("simular", revision=rev, actions=actions)
        key = test["proposal"]["id"]
        assert mirror()["phase"] == "proposal" and mirror()["changes"]["wires"] == 1
        assert (await call("consultar",revision=rev,kind="traces",proposal=key))["total"] == 1
        await call("descartar",revision=rev,proposal=key)
        assert mirror()["phase"] == "discarded"
        assert (await call("consultar",revision=rev,kind="traces"))["total"] == 0
        test = await call("simular",revision=rev,actions=actions)
        saved = await call("salvar_copia",revision=rev,proposal=test["proposal"]["id"])
        rev = saved["revision"]
        assert mirror()["phase"] == "saved"
        print("OK • conexão, leitura, revisão, simulação, descarte e cópia verificada", flush=True)
        assert not (await call("estado"))["overrides"]
        rev = (await call("ajustar_parametros",revision=rev,changes={"repulsao_peso":.9}))["revision"]
        await call("iniciar_busca",revision=rev,minutes=1,workers=1)
        for _ in range(180):
            mirror()
            step = await call("andamento")
            if step["job"]["status"] in ("completed","failed"):
                break
            await asyncio.sleep(.5)
        assert step["job"]["status"]=="completed", step
        for _ in range(60):
            if mirror()["phase"] == "ready":
                break
            await asyncio.sleep(.1)
        assert mirror()["phase"]=="ready" and mirror()["metrics"]["valid"]==2
        result = await call("finalizar_busca",revision=rev)
        assert mirror()["phase"]=="proposal" and mirror()["changes"]["automatic"]
        print("OK • desenho ao vivo, descarte, cópia, busca e proposta revalidada",flush=True)
        summary=result["proposal"]["summary"]
        assert summary["after"]==2 and summary["before"]==1
        assert summary["overrides"] == {"repulsao_peso":.9}
        branch=await call("salvar_copia",revision=rev,proposal=result["proposal"]["id"])
        reopened=await call("abrir",board=branch["board"])
        assert not reopened["overrides"]
        saved_cfg = (await call("guia",secao="parametros",revision=reopened["revision"]))["settings"]
        assert saved_cfg["repulsao_peso"] == settings.repulsao_peso
        assert reopened["overview"]["metrics"]["pending"]==0
        report=await call("exportar_json",revision=reopened["revision"])
        assert not json.loads(Path(report["path"]).read_text(encoding="utf-8"))["pending"]
        assert before==Path(source).read_bytes()
        print("OK • busca 1/2 → 2/2, exportação, nova abertura e preservação da origem",flush=True)


if __name__ == "__main__":
    with tempfile.TemporaryDirectory(prefix="mcp30-") as folder:
        os.environ["LOCALAPPDATA"]=folder
        try:
            asyncio.run(check_synthetic(Path(folder)))
        except BaseException as error:
            while hasattr(error, "exceptions"):
                error = error.exceptions[0]
            raise error from None
