"""Astra 41 · local reference. Never derive documentation or instructions from a PCB."""
from pathlib import Path
from typing import Any, Literal
import hashlib
import json

REPORT = Path(__file__).resolve().with_name("GUIA_IA_ASTRA30.md")
MANUAL = "astra://guia/modelo41"
CONTRACT = MANUAL + "/comandos"
VERSION = "astra.guide.v1"
Section = Literal["inicio", "comandos", "dados", "edicao", "busca", "custos",
                  "campos", "geometria", "parametros", "exemplos", "completo"]
SECTIONS = tuple(Section.__args__[:-1])
INTRO = (
    "Astra 41, roteador topológico de PCB EasyEDA. Ao conectar, comece por guia() "
    "ou leia astra://guia/modelo41. Use guia(comando='consultar') para argumentos "
    "e guia(secao='custos') para a matemática. Consulte catalogo, abrir e estado. "
    "Para uma pendência, leia pending, diagnosticar_bloqueio e analisar_espaco_livre. "
    "Para revisão leia revisar_estetica e visualizar_placa. Se autorizado, use recuperar_pendencias ou otimizar_tracado. Confirme job36.done com acompanhar_revisao e conclua antes de comparar a proposta. "
    "Conte ligações por grupos elétricos de pads. Custos orientam a busca, o DRC decide a validade. "
)
# Only documented, finite scalar parameters from Settings. No blanket project serialization.
PARAMETERS = """
ordem_ligacoes limite_local_mm limite_medio_mm seed core_backend routing_mode
use_vias via_cost_factor max_vias balanceamento_camadas heuristic_weight
fanout_prioritario fanout_to_planes fanout_reach fanout_plano_orfaos
repulsao_modelo03 repulsao_peso repulsao_alcance_mm repulsao_base_pct repulsao_paralelismo
campo_congestionamento fluxo_residual lookahead geometria_incremental
recuperacao_local relaxamento_congestionado relaxamento_regional relaxamento_maximo
relaxamento_saida_mm relaxamento_rodadas memoria_bloqueios proteger_planos
max_ripup_rounds agenda_precos_adaptativa multiplicador_teto_precos
historico_pct decaimento_pct controle_vias_pct icm_marginal ganho_liquido
coordenacao37 faixas37 acabamento humanizacao humanizacao_respiro humanizacao_curvas humanizacao_restricoes
humanizacao_barramentos humanizacao_pads humanizacao_vias humanizacao_alimentacao
estilo_cantos
""".split()


def settings_snapshot(checkpoint):
    settings = checkpoint[2]
    result = {name: getattr(settings, name) for name in PARAMETERS}
    result["layer_cost"] = dict(settings.layer_cost)
    return result


def load_report():
    doc = REPORT.read_text(encoding="utf-8-sig")
    chapters = {}
    for chunk in doc.split("\n## ")[1:]:
        key, title = chunk.splitlines()[0].split(" · ", 1)
        if key in chapters or key not in SECTIONS or not title:
            raise ValueError("Capítulo inválido no guia do Astra.")
        chapters[key] = {"title": title, "text": "## " + chunk.strip()}
    if tuple(chapters) != SECTIONS:
        raise ValueError("O guia do Astra está incompleto.")
    return doc, chapters, hashlib.sha256(doc.encode()).hexdigest()


async def contracts(mcp):
    from weaveengine.mcp_edits30 import _FIELDS, MAX_ACTIONS
    from weaveengine.mcp_params30 import describe
    registered = await mcp.list_tools()
    data = {t.name: {"description": t.description, "inputSchema": t.inputSchema,
                    "readOnly": bool(t.annotations and t.annotations.readOnlyHint)}
            for t in registered}
    data["simular"]["actions"] = {
        "min": 1, "max": MAX_ACTIONS,
        "operations": {op: {"required": ["op", *sorted(req)], "optional": sorted(opt)}
                       for op, (req, opt) in _FIELDS.items()}}
    adjustment = data["ajustar_parametros"]
    adjustment["changes"] = describe()
    schema = adjustment["inputSchema"]
    fields = schema["properties"]
    changes = dict(fields["changes"], properties=adjustment["changes"], additionalProperties=False)
    adjustment["inputSchema"] = dict(schema, properties=dict(fields, changes=changes))
    return data


def register(mcp, read, call):
    import asyncio

    @mcp.resource(MANUAL, name="Guia do Astra 41", mime_type="text/markdown",
                  description="Comandos, exemplos JSON, matemática do motor, restrições e validação.")
    async def report() -> str:
        return load_report()[0]

    @mcp.resource(CONTRACT, name="Comandos do Astra 41", mime_type="application/json",
                  description="Esquemas das ferramentas instaladas, operações manuais e ajustes permitidos.")
    async def commands() -> str:
        return json.dumps(await contracts(mcp), ensure_ascii=False, allow_nan=False)

    @mcp.tool(annotations=read)
    async def guia(secao: Section = "inicio", comando: str | None = None,
                   revision: str | None = None) -> dict[str, Any]:
        """Leia primeiro. Manual do roteador por assunto, sem abrir ou alterar a placa.
        comando opcional devolve o esquema JSON de uma ferramenta, como simular ou ajustar_parametros.
        Use secao='parametros' com revision para ler as opções da placa e os ajustes ativos da sessão.
        Sem revision, o texto é genérico. Use secao='completo' só para ler todo o relatório."""
        doc, chapters, digest = load_report()
        result = dict(schema=VERSION, section=secao, sha256=digest,
                      manual=MANUAL, contract=CONTRACT)
        if comando is not None:
            schemas = await contracts(mcp)
            if comando not in schemas:
                raise ValueError("Comando desconhecido. Use guia(secao='comandos').")
            result.update(command=comando, definition=schemas[comando])
        if secao == "inicio":
            result["sections"] = {k:v["title"] for k, v in chapters.items()}
        if secao == "comandos":
            result["commands"] = [t.name for t in await mcp.list_tools()]
        result["markdown"] = doc if secao == "completo" else chapters[secao]["text"]
        if revision is not None:
            if secao != "parametros":
                raise ValueError("Informe revision apenas com secao='parametros'.")
            result.update(revision=revision, settings=await asyncio.to_thread(call, "guide_settings", revision))
        return result
