"""Check guide consistency against the MCP implementation, without opening a board."""
from pathlib import Path
import sys
import json
import asyncio
import re

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))


async def verify_guide(session, welcome):
    from guia_astra30 import MANUAL, CONTRACT, SECTIONS, load_report
    doc, _, digest = load_report()
    assert "guia(" in welcome.instructions and MANUAL in welcome.instructions
    resources = {r.uri.__str__():r.mimeType for r in (await session.list_resources()).resources}
    assert resources.get(MANUAL) == "text/markdown" and resources.get(CONTRACT) == "application/json"
    assert (await session.read_resource(MANUAL)).contents[0].text == doc
    schemas = json.loads((await session.read_resource(CONTRACT)).contents[0].text)
    tools = {t.name for t in (await session.list_tools()).tools}
    assert set(schemas) == tools
    first = await session.call_tool("guia", {})
    assert not first.isError and set(first.structuredContent["sections"]) == set(SECTIONS)
    for key in SECTIONS:
        result = await session.call_tool("guia", {"secao":key})
        assert not result.isError and result.structuredContent["sha256"] == digest
        assert result.structuredContent["markdown"].startswith("## " + key + " · ")
        assert "settings" not in result.structuredContent
    cmd = await session.call_tool("guia", {"comando":"simular"})
    assert cmd.structuredContent["definition"] == schemas["simular"]
    assert not (await session.call_tool("estado", {})).structuredContent["opened"]
    print("OK • instruções, 2 recursos, 10 capítulos, esquemas e leitura sem placa", flush=True)


async def inspect(save):
    from astra_mcp import bootstrap, server
    bootstrap()
    from guia_astra30 import contracts, load_report, PARAMETERS, settings_snapshot, VERSION
    from weaveengine.settings import Settings
    import jsonschema
    service, ws = server()
    try:
        contract = await contracts(service)
        doc, chapters, digest = load_report()
        settings = settings_snapshot((None,None,Settings(),None))
        assert set(settings) == set(PARAMETERS) | {"layer_cost"}
        listed = set(re.findall(r"^\| " + chr(96) + r"(\w+)" + chr(96) + r" \|", chapters["comandos"]["text"], re.M))
        added = {"analisar_espaco_livre", "diagnosticar_bloqueio", "ajustar_parametros", "rotear_ligacao"}
        assert set(contract) == listed and len(listed) == 17 and added <= listed
        manual = chapters["edicao"]["text"]
        for op, spec in contract["simular"]["actions"]["operations"].items():
            line = next(l for l in manual.splitlines() if l.startswith("| " + chr(96) + op + chr(96)))
            fields = set(re.findall(r"\w+", line.split("|")[2]))
            assert fields == (set(spec["required"]) - {"op"}) | set(spec["optional"])
        blocks = re.findall(chr(96)*3 + r"json\n(.+?)\n" + chr(96)*3, doc, re.S)
        count = 0
        examples = set()
        for block in blocks:
            for sample in json.loads(block):
                jsonschema.validate(sample["arguments"], contract[sample["name"]]["inputSchema"])
                examples.add(sample["name"])
                count += 1
        assert count == 17 and added <= examples
        data = dict(schema=VERSION, sha256=digest, sections=chapters, commands=contract)
        dest = ROOT / "GUIA_IA_ASTRA30.json"
        if save:
            dest.write_text(json.dumps(data, indent=2, ensure_ascii=False, allow_nan=False) + "\n",
                            encoding="utf-8", newline="\n")
        assert json.loads(dest.read_text(encoding="utf-8")) == data
        print(f"OK • {len(chapters)} capítulos, {len(contract)} ferramentas, 6 operações, "
              f"{len(settings)} parâmetros e {count} exemplos. SHA-256 {digest}")
    finally:
        ws.close()


if __name__ == "__main__":
    asyncio.run(inspect("--gerar" in sys.argv))
