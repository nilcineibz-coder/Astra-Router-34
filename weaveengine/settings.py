"""User settings, kept in ``settings.json`` (design section 23).

Every knob a front end exposes lives here, with its default and a one-line
description. The file is plain JSON, so it can be edited by hand; unknown keys
are ignored and missing ones take their defaults.
"""
import json
import copy
import math
import os
import sys
import warnings
from dataclasses import asdict, dataclass, field, fields

from weaveengine.config_text import REPULSION_TEXT, REPULSION_RANGES
from weaveengine.core_backend import backend
from weaveengine.board import Rules
from weaveengine.plan.context import Options
from weaveengine.topo.costs import CostParams
from weaveengine.io.atomic import write_json
from weaveengine.fabrication import COLORS, apply_profile, sync_via_padstack

LAYER_COST_RANGE = (1.0, 10.0)
FANOUT_REACH_RANGE = (0.5, 6.0)
VIA_COST_FACTOR_RANGE = (0.05, 5.0)
MAX_VIAS_RANGE = (0, 12)
LIMITE_LOCAL_RANGE = (1.0, 30.0)
LIMITE_MEDIO_RANGE = (5.0, 100.0)


# name -> (label, description, group)
DESCRIPTIONS = {
    "recuperacao_local": ("Gerenciador de recuperação local", "Quando o avanço parar, revê os pads isolados no cobre validado, tenta novas vias e recupera passagens e sinais. Usa o tempo da busca.", "Negotiation"),
    "relaxamento_regional": ("Relaxar por região", "Com relaxamento ativo, antecipa pads sem saída e avança após cinco rodadas sem melhora local.", "Negotiation"),
    "proteger_planos": ("Proteger passagens dos planos", "Aumenta o custo de cruzar passagens estreitas de cobre dos planos.", "Routing"),
    "ganho_liquido": ("Recuperar ligações em conjunto", "Testa várias ligações que disputam a mesma passagem e exige ganho elétrico na validação.", "Negotiation"),
    "memoria_bloqueios": ("Memória de bloqueios", "No EasyEDA, repete buscas quando a passagem muda e revisa todas as pendências a cada dez rodadas.", "Negotiation"),
    "saidas_alternativas": ("Saídas alternativas de fanout", "Tenta uma trilha curta com dobra até uma via ou cobre da mesma rede em planos EasyEDA.", "Routing"),
    "negociacao_adicional_min": ("Negociação adicional (min)", "Tempo compartilhado após a primeira intervenção local. Zero usa todo o tempo de busca.", "Negotiation"),
    "negociacao_mesmo_bloqueio": ("Rodadas com o mesmo bloqueio", "Rodadas sem ganho na região antes de intervir quando o bloqueio se repete.", "Negotiation"),
    "negociacao_bloqueios_diferentes": ("Rodadas com bloqueios diferentes", "Rodadas sem ganho na região antes de intervir quando os bloqueios mudam.", "Negotiation"),
    "fanout_prioritario": ("Fanout prioritário dos planos", "Reserva vias e stubs de alimentação antes dos sinais, no EasyEDA.", "Routing"),
    "core_backend": ("Núcleo do mapa planar", "Backend usado para construir o mapa de roteamento.", "Speed"),
    "execution_mode": ("Controle da execução", "Busca e otimização têm limites separados. A busca termina quando atingir a primeira meta habilitada.", "Execution"),
    "search_time_limit": ("Tempo máximo de busca (minutos)", "Um único prazo para planejar, negociar sem limite de rodadas e recuperar pendências. Ao fim, a humanização parte do melhor resultado validado. Zero usa apenas a meta de ligações.", "Execution"),
    "connection_target": ("Meta de conexões válidas (%)", "Zero desliga a meta de conexões. Atingir esta porcentagem OU o tempo máximo encerra a busca por novas conexões e vias.", "Execution"),
    "optimization_time_limit": ("Tempo máximo de otimização (minutos)", "Zero desliga a otimização. Encurta trilhas e move ou remove vias existentes, preservando as conexões válidas.", "Execution"),
    "modo_completude": ("Ao detectar estagnação", "O Astra tenta recuperar uma ligação por vez. Escolha se deseja confirmar a entrada nesse modo.", "Execution"),
    "estagnacao_minutos": ("Tempo sem novas ligações", "Cada nova ligação validada reinicia a contagem. Durante a negociação, o Astra também aguarda seis rodadas da mesma variante.", "Execution"),
    "completude_minutos": ("Tempo máximo de recuperação", "A recuperação usa apenas o tempo restante da busca. A humanização tem tempo próprio. Uma validação já iniciada pode terminar após o limite.", "Execution"),
    "acabamento": ("Acabamento", "Limpa a geometria das trilhas do EasyEDA após a busca.", "Routing"),
    "humanizacao": ("Humanizar o traçado final", "Ajusta o cobre validado do EasyEDA dentro do tempo de otimização.", "Routing"),
    "respiro": ("Respiro legado", "Campo de compatibilidade das configurações anteriores.", "Routing"),
    "humanizacao_respiro": ("Respiro final", "Centraliza as trilhas no espaço livre após a busca.", "Routing"),
    "respiro_folga_alvo_mm": ("Folga-alvo do respiro (× folga do projeto)", "Limita o deslocamento em canais com espaço.", "Routing"),
    "humanizacao_curvas": ("Simplificar curvas", "Prefere menos dobras e segue o estilo de cantos escolhido.", "Routing"),
    "humanizacao_restricoes": ("Otimização com restrições", "No acabamento, redistribui trechos paralelos em conjunto preservando conexões e passagens.", "Routing"),
    "faixas37": ("Organizar feixes em faixas de 45°", "No acabamento de 45° com barramentos, simplifica curvas em conjunto sem trocar a ordem das trilhas. Mantém as ligações verificadas.", "Routing"),
    "humanizacao_barramentos": ("Uniformizar barramentos", "Alinha e espaça trilhas vizinhas que seguem juntas.", "Routing"),
    "humanizacao_pads": ("Alinhar entradas nos pads", "Tenta chegar pelo centro e pelo eixo do pad.", "Routing"),
    "humanizacao_vias": ("Alinhar e limpar vias", "Alinha vias próximas e testa a remoção de vias sem percurso.", "Routing"),
    "humanizacao_alimentacao": ("Alargar trilhas de alimentação", "Aproveita espaço em redes de plano ou com corrente informada.", "Routing"),
    "estilo_cantos": ("Estilo dos cantos", "Escolhe como desenhar os cantos no EasyEDA.", "Routing"),
    "remover_angulos_agudos": ("Remover ângulos agudos", "Chanfreia quinas agudas onde a folga permite.", "Routing"),
    "acabamento_alinhamento_graus": ("Tolerância de alinhamento (°)", "Une segmentos que diferem por menos deste ângulo.", "Routing"),
    "fanout_reach": ("Alcance do fanout (mm)", "Distância máxima entre o pad e a via ou o plano de sua rede no EasyEDA. Aumente até 4 mm para tentar alcançar ilhas mais distantes.", "Routing"),
    "easyeda_orfaos": ("Rotear pads órfãos", "Tenta unir por trilhas os componentes de cada rede de plano no EasyEDA.", "Routing"),
    "easyeda_planos": ("Planos EasyEDA", "Redes: recalcula o cobre dos planos após rotear. Obstáculos: reserva o preenchimento importado.", "Layers"),
    "layer_policies": ("Uso das camadas", "Escolha redes preferenciais, exclusivas ou proibidas para novas trilhas de cada camada. Os nomes seguem exatamente o projeto importado.", "Layers"),
    "native_plane_validation": ("Verificar conexões dos planos durante a execução", "Requer KiCad e a placa nativa vinculada ao DSN. No modo por fases, valida planos existentes e regiões configuradas dentro do tempo da fase. Desativado: planos não contam nas metas da busca.", "Native"),
    "native_regions": ("Regiões de cobre", "Planos explícitos para exportação nativa KiCad; exigem preenchimento e DRC da cópia exportada.", "Native"),
    "fabrication_profile": ("Regras de fabricação", "JLCPCB é o perfil recomendado. Compare os valores antes de substituir as regras gerais do DSN.", "DFM"),
    "solder_mask_color": ("Cor da máscara de solda", "A cor altera os limites de máscara; não altera por si só os afastamentos de cobre.", "DFM"),
    "copper_weight": ("Maior espessura de cobre", "Escolha a maior espessura entre todas as camadas. Perfil para FR4 convencional, cobre de 1 ou 2 oz.", "DFM"),
    "edge_process": ("Acabamento da borda", "Fresagem: mínimo de 0,20 mm. Corte em V: mínimo de 0,40 mm até o cobre.", "DFM"),
    "require_good_dfm": ("Exigir no mínimo Bom", "Mantém os alvos Bom e bloqueia o relaxamento local. Desmarque para liberar a outra opção.", "DFM"),
    "relaxamento_congestionado": ("Permitir relaxamento das regras em regiões congestionadas", "Ativa a saída adaptativa dos pads de plano no EasyEDA e o relaxamento local. Respeita os mínimos do projeto e de corrente. Incompatível com exigir Bom.", "DFM"),
    "relaxamento_maximo": ("Nível máximo do relaxamento", "Teto das regras locais ao subir de nível.", "DFM"),
    "relaxamento_saida_mm": ("Alcance na saída do pino (mm)", "Comprimento máximo do trecho estreitado, medido desde o contorno do pad.", "DFM"),
    "relaxamento_rodadas": ("Rodadas sem melhoria", "Número de rodadas consecutivas sem melhora antes de subir um nível.", "DFM"),
    "relaxamento_correntes": ("Corrente por rede (A)", "Opcional. Informe um objeto JSON, por exemplo {\"VCC\": 1.2}. A corrente limita a largura mínima do trecho estreitado.", "DFM"),
    "routing_mode": ("Modo de roteamento", "Seleciona um conjunto inicial de parâmetros; ajustes individuais continuam disponíveis", "Speed"),
    "workers": ("Trabalhadores", "Número de variantes em paralelo, de 1 a 6. Elas começam juntas e a memória física medida pode reduzir esse total.", "Speed"),
    "dados_frios_ssd": ("Dados frios no SSD", "Guarda diários e checkpoints em pasta temporária no disco C: durante a busca EasyEDA.", "Speed"),
    "seed": ("Random seed", "Same seed and settings give the same result", "Speed"),
    "time_limit": ("Limite de refinamento legado (minutos)", "Somente no modo legado: encerra refinamentos; a primeira busca e a validação podem terminar depois.", "Execution"),
    "drc_rounds": ("Design-rule repair rounds", "Reroute attempts for traces that fail the final check", "Routing"),
    "use_vias": ("Use vias", "Let a connection change layer through vias where that is the cheaper way", "Routing"),
    "via_cost_factor": ("Custo da via (multiplicador)", "Menor que 1 facilita a troca de camada.", "Routing"),
    "max_vias": ("Máximo de vias por ligação", "Limita as novas vias por ligação. Zero impede novas vias.", "Routing"),
    **{name: (*description, "Campo de repulsão") for name, description in REPULSION_TEXT.items()},
    "balanceamento_camadas": ("Balancear o uso das camadas", "No EasyEDA, compara rotas por camadas menos ocupadas para liberar passagens disputadas. Respeita as permissões por rede e o limite de vias.", "Routing"),
    "layer_cost": ("Custo de comprimento por camada", "Maior que 1 desestimula o uso daquela camada.", "Routing"),
    "global_selection": ("Global candidate selection", "Phase 1: choose routes for all nets together", "Routing"),
    "ordem_ligacoes": ("Ordem das ligações", "O Comp-Star V2 agrupa o EasyEDA em ligações locais, médias e longas.", "Routing"),
    "limite_local_mm": ("Limite das ligações locais (mm)", "Comprimento aéreo máximo de uma ligação local no Comp-Star V2.", "Routing"),
    "desvio_extra_mm": ("Comprimento extra máximo do desvio (mm)", "No EasyEDA, permite este comprimento além da rota de referência ao desviar de congestionamento. Zero deixa o motor comparar os custos sem limite automático de desvio.", "Routing"),
    "limite_medio_mm": ("Limite das ligações médias (mm)", "Comprimento aéreo máximo de uma ligação média. Use um valor maior que o limite local.", "Routing"),
    "regret_order": ("Commit in regret order", "Phase 2: most-constrained nets first", "Routing"),
    "lookahead": ("Look-ahead costs", "Airwire-crossing and barrier costs", "Routing"),
    "fanout_plano_orfaos": ("Fanout de plano para pads órfãos", "Procura um pescoço de até 2 mm até uma via ligada a um plano interno da mesma rede.", "Routing"),
    "recuperacao_cascata": ("Recuperar ligações em cascata", "Para placas congestionadas. Tenta até quatro níveis de deslocamento e aceita mais cobre se conectar mais terminais sem perder conexões. Requer o núcleo Rust atualizado.", "Routing"),
    "icm_marginal": ("ICM marginal", "Na seleção inicial, cobra apenas o excesso acrescentado por cada trilha.", "Routing"),
    "historico_pct": ("Histórico proporcional (%)", "De 0 a 10% do preço presente. Zero conserva a agenda clássica. Com histórico ativo a agenda adaptativa antiga é substituída.", "Routing"),
    "decaimento_pct": ("Decaimento do histórico (%)", "Redução por rodada do histórico proporcional, entre 0 e 20%.", "Routing"),
    "amortecimento_rodadas": ("Amortecer após pioras consecutivas", "Retoma o melhor estado após 1 a 6 rodadas de piora grave. Zero desativa.", "Routing"),
    "controle_vias_pct": ("Controle de vias (%)", "Ganho do ajuste de custo de vias móveis por rodada, de 0 a 100%. Zero desativa.", "Routing"),
    "pendencias_dirigidas": ("Recuperar pendências por bloqueio", "Após a negociação tenta liberar passagens compartilhadas e procurar vias alternativas.", "Routing"),
    "agenda_precos_adaptativa": ("Agenda de preços adaptativa", "Aumenta o preço de portões com excesso persistente.", "Routing"),
    "multiplicador_teto_precos": ("Multiplicador do teto de preços", "Multiplica o teto original na agenda adaptativa.", "Routing"),
    "rodadas_estagnacao": ("Rodadas de estagnação", "Rodadas consecutivas sem queda antes de duplicar o incremento histórico.", "Routing"),
    "saneamento_ponderado": ("Saneamento ponderado", "Prioriza retiradas que resolvem mais conflitos por ligação.", "Routing"),
    "legalizar_antes_checkpoint": ("Legalizar antes do checkpoint", "Remove excesso e preenche a cópia antes de desenhar.", "Routing"),
    "coordenacao37": ("Planejar saídas por componente", "No EasyEDA, agrupa saídas e compara caminhos em conjunto desde o início. Requer seleção conjunta. Substitui a escolha inicial e mantém a negociação topológica.", "Routing"),
    "geometria_incremental": ("Otimizar geometria durante a busca", "Compara curvas e feixes antes da inserção e reorganiza passagens congestionadas durante a negociação no EasyEDA.", "Routing"),
    "fluxo_residual": ("Prever demanda dos portões", "No EasyEDA, favorece desvios para preservar passagens com poucas alternativas. Não altera as folgas.", "Routing"),
    "reconexao_dinamica33": ("Reconexão dinâmica das redes", "No EasyEDA, procura outros terminais da mesma rede e tenta recuperar ligações retiradas pelo DRC. Para aproveitar o cobre do checkpoint, use o gerenciador local e a busca por fases.", "Routing"),
    "campo_congestionamento": ("Desviar de passagens congestionadas", "No EasyEDA, permite um caminho mais longo quando ele libera uma passagem disputada por outras ligações.", "Routing"),
    "demand": ("Demand map", "Reserve scarce channels for nets that need them", "Routing"),
    "busca_area_crescente": ("Busca com área crescente", "Começa perto das pontas e amplia a área quando a busca precisa sair da janela.", "Routing"),
    "arrancar_seletivo": ("Remoção seletiva na negociação", "Arranca apenas as ligações necessárias para aliviar portões estourados.", "Routing"),
    "ripup": ("Rip-up and reroute", "Phase 3: negotiate congestion", "Routing"),
    "refine": ("Refinement", "Phase 4: shorten each wire once routing is done", "Routing"),
    "candidates": ("Candidates per connection (K)", "Alternatives considered in Phase 1", "Routing"),
    "reroute_candidates": ("Candidates per reroute", "Alternatives considered in rip-up", "Routing"),
    "max_ripup_rounds": ("Rip-up round limit", "Upper bound on Phase 3 rounds", "Routing"),
    "heuristic_weight": ("Search heuristic weight", "1 = exact; above 1 is faster and less exact", "Routing"),
    "trace_width": ("Trace width (mm)", "Width of the default net class", "Rules"),
    "clearance": ("Clearance (mm)", "Copper to copper", "Rules"),
    "via_diameter": ("Via diameter (mm)", "Outer diameter of a via", "Rules"),
    "via_drill": ("Via drill (mm)", "Hole diameter of a via", "Rules"),
    "edge_clearance": ("Copper to board edge (mm)", "A DSN does not carry this rule", "Rules"),
    "margin": ("Safety margin (mm)", "Extra clearance routed with, so nothing sits exactly on a limit", "Rules"),
    "ignore_keepouts": ("Ignore keepout areas", "Drop the DSN's keepouts", "Rules"),
    "show_outlines": ("Component outlines", "Draw the outline of every part", "View"),
    "show_names": ("Component names", "Draw every part's reference", "View"),
    "gpu_compute": ("Usar GPU nos cálculos geométricos", "Opcional: usa CUDA em lotes de distâncias entre trilhas. Desligado usa somente CPU nos cálculos. Sem GPU compatível, retorna à CPU. A validação final permanece na CPU.", "Speed"),
    "gpu_drawing": ("Draw with the graphics card", "Much faster on large boards. If this machine cannot do it, or it once failed, "
                    "the ordinary drawing is used instead", "View"),
    "untangle": ("Undo long detours", "Move the traces that force a connection the long way round, where that leaves less copper", "Routing"),
    "narrow_to_reach": ("Narrow traces to reach fine-pitch pins", "Where a net's pads cannot be reached at its class's width, route it "
                        "narrower, down to the board's minimum track width (from the KiCad project)", "Routing"),
    "fanout_to_planes": ("Join pads to planes with vias", "A pad of a poured net (GND, say) that its pour does not reach on its "
                         "own layer gets a via beside it down to the pour, routed before the other traces", "Routing"),
    "slide_vias": ("Straighten vias", "Move each via to where its traces run through it with less of a bend", "Routing"),
    "smooth_corners": ("Round sharp corners", "Replace each sharp corner with the largest arc the design rules allow", "Routing"),
    "teardrops": ("Teardrops", "Add teardrops where traces meet pads and vias", "Teardrops"),
    "teardrops_in_ses": ("Write teardrops to the SES", "As fans of ordinary traces (SES has no filled shapes)", "Teardrops"),
    "teardrop_max_length": ("Longest teardrop (mm)", "Beyond the pad edge", "Teardrops"),
    "teardrop_max_width": ("Widest teardrop (mm)", "Across, at the pad", "Teardrops"),
    "teardrop_breathing": ("Teardrop breathing room", "Clearances kept from foreign copper; cramped teardrops are left out", "Teardrops"),
}


# Settings stored as a number where 0 means "decide for me": name -> (what the
# automatic choice is, the value to start from when it is switched off). An
# editor shows these as a switch plus a number, not as a number with a magic 0.
AUTOMATIC = {
    "time_limit": ("No limit", 30.0),
    "trace_width": ("Use the value in the DSN", Rules.trace_width),
    "clearance": ("Use the value in the DSN", Rules.clearance),
    "via_diameter": ("Use the value in the DSN", Rules.via_diameter),
    "via_drill": ("Use the value in the DSN", Rules.via_drill),
    "edge_clearance": ("From the KiCad project beside the DSN, else the clearance", 0.5),
}


@dataclass
class Settings:
    execution_mode: str = "phased"
    search_time_limit: float = 30.0  # minutes; 0 disables the time goal
    connection_target: float = 100.0  # percentage; 0 disables the connection goal
    optimization_time_limit: float = 1.0  # minutes; 0 skips optimization
    modo_completude: str = "ask"
    estagnacao_minutos: int = 15
    completude_minutos: int = 30
    easyeda_planos: str = "redes"
    layer_policies: list[dict] = field(default_factory=list)
    native_plane_validation: bool = False
    native_regions: list[dict] = field(default_factory=list)
    fabrication_profile: str = "jlcpcb"
    solder_mask_color: str = "green"
    copper_weight: str = "1oz"
    edge_process: str = "routed"
    require_good_dfm: bool = True
    relaxamento_congestionado: bool = False
    relaxamento_maximo: str = "razoavel"
    relaxamento_saida_mm: float = 2.0
    relaxamento_rodadas: int = 6
    relaxamento_correntes: dict[str, float] = field(default_factory=dict)
    routing_mode: str = "balanced"
    workers: int = 1
    dados_frios_ssd: bool = False
    seed: int = 0
    time_limit: float = 0.0  # minutes; 0 = none
    drc_rounds: int = 4
    use_vias: bool = True
    global_selection: bool = True
    ordem_ligacoes: str = "comp_star_v2"
    limite_local_mm: float = 6.0
    desvio_extra_mm: float = 0.0
    limite_medio_mm: float = 25.0
    busca_area_crescente: bool = False
    arrancar_seletivo: bool = False
    regret_order: bool = True
    lookahead: bool = True
    fluxo_residual: bool = True
    reconexao_dinamica33: bool = False
    geometria_incremental: bool = True
    coordenacao37: bool = False
    campo_congestionamento: bool = True
    relaxamento_regional: bool = False
    proteger_planos: bool = False
    ganho_liquido: bool = False
    memoria_bloqueios: bool = True
    saidas_alternativas: bool = False
    demand: bool = True
    ripup: bool = True
    refine: bool = True
    candidates: int = 6
    reroute_candidates: int = 2
    max_ripup_rounds: int = 100
    heuristic_weight: float = 1.0
    trace_width: float = 0.0
    clearance: float = 0.0
    via_diameter: float = 0.0
    via_drill: float = 0.0
    edge_clearance: float = 0.0
    margin: float = 0.01
    ignore_keepouts: bool = False
    slide_vias: bool = True
    untangle: bool = True
    narrow_to_reach: bool = True
    fanout_to_planes: bool = True
    fanout_reach: float = 2.0
    acabamento: bool = True
    recuperacao_local: bool = False
    negociacao_adicional_min: int = 0
    negociacao_mesmo_bloqueio: int = 5
    negociacao_bloqueios_diferentes: int = 10
    humanizacao: bool = True
    respiro: bool = False
    humanizacao_respiro: bool = True
    humanizacao_curvas: bool = True
    humanizacao_restricoes: bool = True
    humanizacao_barramentos: bool = True
    faixas37: bool = False
    humanizacao_pads: bool = True
    humanizacao_vias: bool = True
    humanizacao_alimentacao: bool = True
    # Multiplier of the project's clearance, as shown in the UI.
    respiro_folga_alvo_mm: float = 1.5
    estilo_cantos: str = "arco"
    remover_angulos_agudos: bool = True
    acabamento_alinhamento_graus: float = 1.0
    easyeda_orfaos: bool = True
    fanout_prioritario: bool = True
    smooth_corners: bool = True
    show_outlines: bool = True
    show_names: bool = True
    gpu_drawing: bool = False
    gpu_compute: bool = False
    teardrops: bool = True
    teardrops_in_ses: bool = True
    teardrop_max_length: float = 1.0
    teardrop_max_width: float = 2.0
    teardrop_breathing: float = 1.5

    core_backend: str = field(default_factory=backend)
    via_cost_factor: float = 1.0
    max_vias: int = 4
    layer_cost: dict[str, float] = field(default_factory=dict)

    fanout_plano_orfaos: bool = False
    recuperacao_cascata: bool = False
    icm_marginal: bool = False
    historico_pct: int = 0
    decaimento_pct: int = 5
    amortecimento_rodadas: int = 0
    controle_vias_pct: int = 0
    pendencias_dirigidas: bool = False
    agenda_precos_adaptativa: bool = False
    multiplicador_teto_precos: float = 50.0
    rodadas_estagnacao: int = 3
    saneamento_ponderado: bool = False
    legalizar_antes_checkpoint: bool = False
    balanceamento_camadas: bool = True
    repulsao_modelo03: bool = True
    repulsao_peso: float = 1.0
    repulsao_paralelismo: float = 0.8
    repulsao_base_pct: int = 25
    repulsao_alcance_mm: float = 12.0
    repulsao_mostrar: bool = False

    # -- file ---------------------------------------------------------------
    @classmethod
    def new_project(cls):
        return cls(recuperacao_local=True, repulsao_peso=1.0, reconexao_dinamica33=True)

    @classmethod
    def load(cls, path: str | None = None) -> "Settings":
        """Settings from the file, or the defaults if it is missing or unreadable."""
        path = path or default_path()
        settings = cls.new_project()
        try:
            with open(path, encoding="utf-8") as f:
                data = json.load(f)
        except (OSError, ValueError):
            return settings
        if not isinstance(data, dict):
            return settings
        settings.repulsao_peso = 0.0  # legacy projects without fields
        settings.recuperacao_local = False
        settings.reconexao_dinamica33 = False  # old projects retain their search policy
        obsolete = [key for key in ("paralelo_negociacao", "localizar_em_lote") if data.get(key)]
        if obsolete:
            settings.load_warning = "Experimentos removidos e ignorados: " + ", ".join(obsolete)
            warnings.warn(settings.load_warning, UserWarning, stacklevel=2)
        if "fanout_prioritario" not in data:
            settings.fanout_prioritario = False
        removed = {"memory_adaptive", "memory_limit_mb", "memory_spill", "limitar_variantes_memoria"} & data.keys()
        if removed:
            settings.load_warning = "Opções antigas de memória ignoradas: " + ", ".join(sorted(removed))
            warnings.warn(settings.load_warning, UserWarning, stacklevel=2)
        if data.get("workers") == 0:
            old_portfolio = data.get("portfolio", 0)
            automatic = max(1, min(6, (os.cpu_count() or 1) - 1))
            data["workers"] = min(6, old_portfolio) if type(old_portfolio) is int and old_portfolio > 0 else automatic
        if "ordem_ligacoes" not in data:
            settings.ordem_ligacoes = "comp_star" if data.get("comp_star") is True else "arrependimento"
        # Migration: existing projects must not silently change fabrication rules.
        if "fabrication_profile" not in data:
            settings.fabrication_profile = "original"
        for field in fields(cls):
            if field.name in data:
                try:
                    value = data[field.name]
                    if field.name in ("layer_policies", "native_regions", "relaxamento_correntes"):
                        # Dropping a malformed restriction would silently allow
                        # routing on a forbidden layer. Keep it visible and let
                        # validation block routing until the user corrects it.
                        setattr(settings, field.name, copy.deepcopy(value))
                        continue
                    default = getattr(settings, field.name)
                    if isinstance(default, bool):
                        if type(value) is not bool:
                            continue
                    elif isinstance(default, int):
                        if type(value) is not int:
                            continue
                    elif isinstance(default, float):
                        if type(value) not in (int, float):
                            continue
                        value = float(value)
                    elif isinstance(default, dict):
                        if not isinstance(value, dict):
                            continue
                    elif not isinstance(value, str):
                        continue
                    if cls._field_error(field.name, value):
                        continue
                    setattr(settings, field.name, value)
                except (TypeError, ValueError, OverflowError):
                    pass  # a bad value in the file: keep the default
        if settings.limite_medio_mm <= settings.limite_local_mm:
            settings.limite_local_mm = cls.limite_local_mm
            settings.limite_medio_mm = cls.limite_medio_mm
        if settings.via_diameter and settings.via_drill >= settings.via_diameter:
            settings.via_diameter = settings.via_drill = 0.0
        if settings.require_good_dfm and settings.relaxamento_congestionado:
            settings.relaxamento_congestionado = False
            message = "Exigir no mínimo Bom prevaleceu sobre o relaxamento local, pois as duas opções estavam ligadas."
            settings.load_warning = "\n".join(filter(None, (getattr(settings, "load_warning", None), message)))
            warnings.warn(message, UserWarning, stacklevel=2)
        # Carry an older project's explicit time choice into the new search budget.
        # New-format files always retain their independent phase settings.
        if "execution_mode" not in data and "search_time_limit" not in data and settings.time_limit > 0:
            settings.search_time_limit = settings.time_limit
        if settings.execution_mode == "phased" and not (settings.search_time_limit or settings.connection_target):
            settings.search_time_limit = cls.search_time_limit
        return settings

    def save(self, path: str | None = None) -> str:
        path = path or default_path()
        self.validate()
        write_json(path, asdict(self))
        return path

    @staticmethod
    def _field_error(name, value):
        if name in ("estagnacao_minutos", "completude_minutos"):
            return None if type(value) is int and 1 <= value <= 1440 else "use de 1 a 1440 minutos inteiros"
        if name == "negociacao_adicional_min":
            return None if type(value) is int and value >= 0 else "use minutos inteiros a partir de zero"
        if name in ("negociacao_mesmo_bloqueio", "negociacao_bloqueios_diferentes"):
            return None if type(value) is int and value > 0 else "use um número inteiro positivo"
        if name == "relaxamento_correntes":
            if not isinstance(value, dict):
                return "use um objeto JSON com as correntes por rede, em ampères"
            for net, amps in value.items():
                if not isinstance(net, str) or not net.strip() or type(amps) not in (int, float) \
                        or not math.isfinite(amps) or amps <= 0:
                    return "cada rede precisa de um nome e uma corrente positiva e finita"
            return None
        if name == "relaxamento_saida_mm":
            if type(value) not in (int, float) or not math.isfinite(value) or value <= 0:
                return "use um comprimento positivo e finito"
            return None
        if name in ("limite_local_mm", "limite_medio_mm"):
            lo, hi = LIMITE_LOCAL_RANGE if name == "limite_local_mm" else LIMITE_MEDIO_RANGE
            if type(value) not in (int, float) or not lo <= value <= hi:
                return f"use um comprimento de {lo:g} a {hi:g} mm"
            return None
        if name == "respiro_folga_alvo_mm":
            if type(value) not in (int, float) or not 1 <= value <= 3:
                return "use um multiplicador de 1 a 3"
            return None
        if name == "acabamento_alinhamento_graus":
            if type(value) not in (int, float) or not 0 <= value <= 10:
                return "use um ângulo de 0 a 10 graus"
            return None
        if name == "fanout_reach":
            if type(value) not in (int, float) or not FANOUT_REACH_RANGE[0] <= value <= FANOUT_REACH_RANGE[1]:
                return "use um alcance de 0,5 a 6 mm"
            return None
        if name == "via_cost_factor":
            low, high = VIA_COST_FACTOR_RANGE
            if type(value) not in (int, float) or not low <= value <= high:
                return "use um multiplicador de 0,05 a 5"
            return None
        if name == "max_vias":
            low, high = MAX_VIAS_RANGE
            if type(value) is not int or not low <= value <= high:
                return "use um número inteiro de 0 a 12"
            return None
        if name == "layer_cost":
            if not isinstance(value, dict):
                return "use um objeto com os nomes das camadas e seus fatores"
            for layer, factor in value.items():
                if not isinstance(layer, str) or not layer.strip():
                    return "use nomes de camada não vazios"
                if type(factor) not in (int, float) or not LAYER_COST_RANGE[0] <= factor <= LAYER_COST_RANGE[1]:
                    return f"{layer}: use um fator de 1 a 10"
            return None
        if name == "native_regions":
            from weaveengine.native_regions import validate_regions
            try:
                validate_regions(value)
            except ValueError as error:
                return str(error)
            return None
        if name == "layer_policies":
            from weaveengine.layer_policy import validate_policies
            try:
                validate_policies(value)
            except ValueError as error:
                return str(error)
            return None
        if name in CHOICES:
            return None if isinstance(value, str) and value in dict(CHOICES[name]) else "opção desconhecida"
        default = getattr(Settings(), name)
        if name in REPULSION_RANGES:
            low, high, _ = REPULSION_RANGES[name]
            if type(value) not in (int, float) or not low <= value <= high:
                return f"use um número entre {low} e {high}"
        if isinstance(default, bool):
            return None if type(value) is bool else "use verdadeiro ou falso"
        if isinstance(default, int) and type(value) is not int:
            return "use um número inteiro"
        if isinstance(default, (int, float)):
            if type(value) not in (int, float) or not math.isfinite(value):
                return "use um número finito"
            minimum = 1 if name in {"candidates", "reroute_candidates", "heuristic_weight", "workers",
                                    "relaxamento_rodadas", "multiplicador_teto_precos", "rodadas_estagnacao"} else 0
            if value < minimum:
                return f"mínimo permitido: {minimum}"
            limit = {"historico_pct": 10, "decaimento_pct": 20, "amortecimento_rodadas": 6, "controle_vias_pct": 100}.get(name)
            if limit is not None and value > limit:
                return f"máximo permitido: {limit}"
            if name == "workers" and value > 6:
                return "máximo permitido: 6 trabalhadores"
            if name == "connection_target" and value > 100:
                return "máximo permitido: 100%"
        return None

    def validation_errors(self):
        errors = [f"{DESCRIPTIONS[f.name][0]}: {error}" for f in fields(self)
                  if (error := self._field_error(f.name, getattr(self, f.name)))]
        if (self._field_error("limite_local_mm", self.limite_local_mm) is None
                and self._field_error("limite_medio_mm", self.limite_medio_mm) is None
                and self.limite_medio_mm <= self.limite_local_mm):
            errors.append("O limite médio deve ser maior que o limite local.")
        if (type(self.negociacao_mesmo_bloqueio) is int
                and type(self.negociacao_bloqueios_diferentes) is int
                and self.negociacao_bloqueios_diferentes < self.negociacao_mesmo_bloqueio):
            errors.append("O limite para bloqueios diferentes deve ser pelo menos o limite para o mesmo bloqueio.")
        if (type(self.via_diameter) in (int, float) and type(self.via_drill) in (int, float)
                and self.via_diameter > 0 and self.via_drill >= self.via_diameter):
            errors.append("O diâmetro da via deve ser maior que o furo.")
        if self.execution_mode == "phased" and self.search_time_limit == 0 and self.connection_target == 0:
            errors.append("Habilite pelo menos uma meta de busca: tempo máximo ou porcentagem de conexões válidas.")
        return errors

    def validate(self):
        errors = self.validation_errors()
        if errors:
            raise ValueError("\n".join(errors))

    def select_mode(self, mode):
        if mode not in PRESETS:
            raise ValueError("Modo de roteamento desconhecido")
        self.routing_mode = mode
        for name, value in PRESETS[mode].items():
            setattr(self, name, value)

    def effective_workers(self):
        return self.workers

    # -- what the router takes ----------------------------------------------
    def options(self) -> Options:
        return Options(core_backend=self.core_backend, comp_star=self.ordem_ligacoes == "comp_star",
                       ordem_ligacoes=self.ordem_ligacoes, limite_local_mm=self.limite_local_mm,
                       desvio_extra_mm=self.desvio_extra_mm,
                       limite_medio_mm=self.limite_medio_mm, global_selection=self.global_selection, regret_order=self.regret_order, lookahead=self.lookahead,
                       demand=self.demand, ripup=self.ripup, refine=self.refine, vias=self.use_vias,
                       fanout_plano_orfaos=self.fanout_plano_orfaos,
                       recuperacao_cascata=self.recuperacao_cascata,
                       icm_marginal=self.icm_marginal,
                       historico_pct=self.historico_pct,
                       decaimento_pct=self.decaimento_pct,
                       amortecimento_rodadas=self.amortecimento_rodadas,
                       controle_vias_pct=self.controle_vias_pct,
                       pendencias_dirigidas=self.pendencias_dirigidas,
                       agenda_precos_adaptativa=self.agenda_precos_adaptativa,
                       multiplicador_teto_precos=self.multiplicador_teto_precos,
                       rodadas_estagnacao=self.rodadas_estagnacao,
                       saneamento_ponderado=self.saneamento_ponderado,
                       legalizar_antes_checkpoint=self.legalizar_antes_checkpoint,
                       balanceamento_camadas=self.balanceamento_camadas,
                       repulsao_modelo03=self.repulsao_modelo03,
                       repulsao_peso=self.repulsao_peso,
                       repulsao_paralelismo=self.repulsao_paralelismo,
                       repulsao_base_pct=self.repulsao_base_pct,
                       repulsao_alcance_mm=self.repulsao_alcance_mm,
                       repulsao_mostrar=self.repulsao_mostrar,
                       fluxo_residual=self.fluxo_residual, geometria_incremental=self.geometria_incremental,
                       coordenacao37=self.coordenacao37 and self.global_selection,
                       reconexao_dinamica33=self.reconexao_dinamica33,
                       campo_congestionamento=self.campo_congestionamento,
                       relaxamento_regional=self.relaxamento_regional,
                       proteger_planos=self.proteger_planos,
                       ganho_liquido=self.ganho_liquido,
                       memoria_bloqueios=self.memoria_bloqueios,
                       saidas_alternativas=self.saidas_alternativas,
                       busca_area_crescente=self.busca_area_crescente,
                       arrancar_seletivo=self.arrancar_seletivo,
                       slide=self.slide_vias, smooth=self.smooth_corners, untangle=self.untangle, narrow=self.narrow_to_reach, fanout=self.fanout_to_planes,
                       fanout_reach=self.fanout_reach, easyeda_orfaos=self.easyeda_orfaos, fanout_prioritario=self.fanout_prioritario, teardrops=self.teardrops, teardrop_max_length=self.teardrop_max_length,
                       teardrop_max_width=self.teardrop_max_width, teardrop_breathing=self.teardrop_breathing,
                       portfolio=self.workers, gpu_compute=self.gpu_compute)

    def cost_overrides(self, layers=None, *, warn=None) -> dict:
        """Resolve saved layer names against the board's routable layers."""
        overrides = {"K": self.candidates, "K_reroute": self.reroute_candidates,
                     "max_rounds": self.max_ripup_rounds, "h_weight": self.heuristic_weight}
        if layers is not None or self.via_cost_factor != type(self).via_cost_factor:
            overrides["via_cost_factor"] = self.via_cost_factor
        if layers is not None or self.max_vias != type(self).max_vias:
            overrides["max_vias"] = self.max_vias
        if layers is not None or self.layer_cost:
            indices = {name: i for i, name in enumerate(layers if layers is not None else ())}
            prices = {}
            for name, factor in self.layer_cost.items():
                if name not in indices:
                    message = f"Custo ignorado: camada de roteamento inexistente: {name}."
                    if warn is None:
                        warnings.warn(message, UserWarning, stacklevel=2)
                    else:
                        warn(message)
                elif factor > 1.0:
                    prices[indices[name]] = factor
            overrides["layer_cost"] = prices
        return overrides

    def apply_rules(self, design, dsn_path: str | None = None, *, relaxed=False) -> tuple[float, float, list[str]]:
        """Applies the rule overrides to ``design.board`` (in place) and adds the
        routing margin. Returns the clearance and edge clearance to *check*
        against (without the margin), and notes for the user."""
        self.validate()
        board, rules, notes = design.board, design.board.rules, []
        if self.campo_congestionamento and board.native_easyeda:
            from weaveengine.plan.pressure import gate_pressures
            if gate_pressures is None:
                notes.append("Desvio de passagens congestionadas indisponível nesta instalação. "
                             "A busca seguirá com os custos habituais.")
        previous_via = (rules.via_diameter, rules.via_drill)
        diameter = self.via_diameter or rules.via_diameter
        drill = self.via_drill or rules.via_drill
        if drill >= diameter or drill <= 0:
            raise ValueError("O diâmetro efetivo da via deve ser maior que o furo, que deve ser positivo.")
        from weaveengine.layer_policy import apply_policies
        apply_policies(board, self.layer_policies)
        from weaveengine.native_regions import resolve_regions
        from weaveengine import features
        if features.NATIVE_INTEGRATIONS_ENABLED:
            resolve_regions(board, self.native_regions)
        found = detected_rules(design, dsn_path)
        if self.ignore_keepouts:
            kept = [o for o in board.obstacles if o.net_id >= 0 or o.copper or hasattr(o,"native_id")]
            notes.append(f"ignoring {len(board.obstacles) - len(kept) + len(board.no_via)} keepout areas")
            board.obstacles, board.no_via = kept, []
        if self.trace_width > 0:
            rules.trace_width = self.trace_width
        if self.clearance > 0:
            rules.clearance = self.clearance
        if self.via_diameter > 0:
            rules.via_diameter = self.via_diameter
        if self.via_drill > 0:
            rules.via_drill = self.via_drill
        # Rules the board does not give and the settings do not set either: say what is used instead.
        notes += [f"WARNING: {text}" for text in undetected(found, self)]
        if design.dropped_wiring:
            notes.append(design.dropped_wiring)
        if design.kicad:
            notes.append(design.kicad)
        if design.walled:
            from weaveengine.io.dsn import walled_note
            notes.append(walled_note(design.walled))
        if self.edge_clearance > 0:
            rules.edge_clearance = self.edge_clearance
        elif found["edge_clearance"][0] is not None:
            rules.edge_clearance = max(found["edge_clearance"][0], rules.clearance)
            notes.append(f"edge clearance {rules.edge_clearance:g} mm, {found['edge_clearance'][1]}")
        native_original = board.native_easyeda and not self.require_good_dfm and not self.relaxamento_congestionado
        if self.fabrication_profile == "jlcpcb" and not native_original:
            project = kicad_project(dsn_path)
            if project:
                from weaveengine.io.kicad import project_rules
                try:
                    minimums = project_rules(project)
                except (OSError, ValueError, KeyError, TypeError) as error:
                    raise ValueError(f"Não foi possível verificar os mínimos elétricos de {project}: {error}") from error
                for name, field_name in {"min_track_width": "electrical_min_width", "min_clearance": "electrical_clearance",
                                         "edge_clearance": "electrical_edge", "min_drill": "electrical_via_drill",
                                         "via_diameter": "electrical_via_diameter", "via_annulus": "electrical_via_annulus",
                                         "hole_clearance": "electrical_hole_clearance"}.items():
                    value = minimums[name]
                    if not math.isfinite(value) or value < 0:
                        raise ValueError(f"Mínimo elétrico inválido no projeto KiCad: {name}")
                    setattr(rules, field_name, max(value, getattr(rules, field_name)))
            notes += apply_profile(design, self, relaxed=relaxed)
        elif board.native_easyeda and self.relaxamento_congestionado and not self.require_good_dfm:
            original = copy.copy(rules)
            notes += apply_profile(design, self)
            for name in ("trace_width", "clearance", "edge_clearance", "via_diameter", "via_drill"):
                value = getattr(original, name)
                if value is not None:
                    setattr(rules, name, max(value, getattr(rules, name)))
            design.fabrication["local_relaxation"] = True
        sync_via_padstack(design, previous_via, force=self.fabrication_profile == "jlcpcb")
        if board.plane_nets:
            names = ", ".join(sorted(design.net_names[n] for n in board.plane_nets))
            if board.estimated_planes and self.easyeda_orfaos:
                notes.append(f"Redes de plano com recuperação de pads órfãos: {names}")
            else:
                notes.append(f"{len(board.plane_nets)} nets have a copper plane and are not routed: {names}")
        if board.native_easyeda:
            rules.clearance = max(rules.clearance, rules.electrical_clearance)
        want_clearance = rules.clearance
        want_edge = rules.clearance if rules.edge_clearance is None else rules.edge_clearance
        rules.clearance = want_clearance + self.margin
        rules.edge_clearance = want_edge + self.margin
        rules.margin = self.margin
        if self.ordem_ligacoes == "comp_star_v2" and board.native_easyeda:
            notes.append(f"Comp-Star V2 ativo com limites de {self.limite_local_mm:g} e {self.limite_medio_mm:g} mm.")
        elif self.ordem_ligacoes == "comp_star":
            notes.append("Ordenação global Comp-Star ativa." if len(board.components) > 1 else
                         "Comp-Star ativo: a placa possui no máximo um componente importado. A ordem angular usa o centro geométrico dos pads.")
        return want_clearance, want_edge, notes


RULES = ("trace_width", "clearance", "via_diameter", "via_drill", "edge_clearance")  # the rules settings can override

# Presets set search effort only. Manufacturing and electrical rules never change.
PRESETS = {
    "complete": dict(candidates=10, reroute_candidates=3, max_ripup_rounds=200,
                     heuristic_weight=1.0, untangle=True, refine=True, ripup=True,
                     fanout_to_planes=True, fanout_prioritario=True, easyeda_orfaos=True,
                     saidas_alternativas=True, fanout_plano_orfaos=True, recuperacao_local=True, campo_congestionamento=True,
                     balanceamento_camadas=True, repulsao_peso=1.0, busca_area_crescente=False),
    "short": dict(candidates=6, reroute_candidates=2, max_ripup_rounds=100,
                  heuristic_weight=1.0, refine=True, untangle=True,
                  campo_congestionamento=False, balanceamento_camadas=False, repulsao_peso=0.0),
    "speed": dict(candidates=3, reroute_candidates=1, max_ripup_rounds=30,
                  heuristic_weight=1.5, untangle=False),
    "balanced": dict(repulsao_peso=0.0, campo_congestionamento=True, balanceamento_camadas=True, candidates=6, reroute_candidates=2, max_ripup_rounds=100,
                     heuristic_weight=1.0, untangle=True),
    "quality": dict(candidates=10, reroute_candidates=3, max_ripup_rounds=200,
                    heuristic_weight=1.0, untangle=True),
}

CHOICES = {
    "modo_completude": (("ask", "Mediante solicitação"), ("auto", "Automático")),
    "relaxamento_maximo": (("25", "25%"), ("50", "50%"), ("75", "75%"), ("razoavel", "Razoável")),
    "ordem_ligacoes": (("arrependimento", "Arrependimento"), ("comp_star", "Comp-Star"),
                      ("comp_star_v2", "Comp-Star V2")),
    "estilo_cantos": (("arco", "Arco"), ("45", "45°"), ("nenhum", "Nenhum")),
    "easyeda_planos": (("redes", "Usar como redes"), ("obstaculos", "Preservar como obstáculos")),
    "core_backend": (("python", "Python"), ("rust", "Rust")),
    "execution_mode": (("phased", "Busca e otimização separadas"), ("legacy", "Motor legado")),
    "routing_mode": (("speed", "Velocidade"), ("balanced", "Equilíbrio"), ("quality", "Qualidade"), ("complete", "Máxima completude"), ("short", "Menor comprimento de cobre")),
    "fabrication_profile": (("jlcpcb", "JLCPCB — recomendado"), ("original", "Manter regras originais")),
    "solder_mask_color": tuple(COLORS.items()),
    "copper_weight": (("1oz", "Até 1 oz"), ("2oz", "Até 2 oz")),
    "edge_process": (("routed", "Fresagem"), ("vcut", "Corte em V")),
}


def project_path(dsn_path):
    stem = os.path.splitext(os.path.abspath(dsn_path))[0]
    if getattr(dsn_path, "uid", None):
        stem += "-" + dsn_path.uid
    return stem + ".weaveengine.json"


def kicad_project(dsn_path: str | None) -> str | None:
    """The KiCad project file of the same name beside the DSN, if there is one."""
    if getattr(dsn_path, "uid", None):
        return None
    project = (dsn_path.rsplit(".", 1)[0] + ".kicad_pro") if dsn_path else ""
    return project if project and os.path.exists(project) else None


def detected_rules(design, dsn_path: str | None) -> dict[str, tuple[float | None, str]]:
    """What the board itself says for each rule in ``RULES``, before any setting
    overrides it: name -> (value in mm, where it came from), or (None, what is
    used instead) when the board does not give it. Read ``design`` as
    ``read_dsn`` returned it. The edge clearance is in no DSN; it comes from
    the KiCad project beside the file, else the clearance stands in for it."""
    rules, out = design.board.rules, {}
    for name in RULES[:-1]:
        value = getattr(rules, name)
        out[name] = (None, f"the built-in {value:g} mm is used") if name in design.defaulted else (value, "from the DSN")
    if getattr(dsn_path, "uid", None):
        return {key: (getattr(rules, key), "do projeto EasyEDA Pro") for key in RULES}
    project = kicad_project(dsn_path)
    edge = 0.0
    if project:
        from weaveengine.io.check import kicad_project_rules
        try:
            edge = kicad_project_rules(project)["edge_clearance"]
        except (OSError, ValueError, KeyError, TypeError):
            edge = 0.0
    if edge > 0:
        out["edge_clearance"] = (edge, f"from {os.path.basename(project)}")
    else:
        stem = os.path.basename((dsn_path or "board.dsn").rsplit(".", 1)[0])
        where = f"{os.path.basename(project)} sets none" if project else f"there is no {stem}.kicad_pro beside the DSN"
        out["edge_clearance"] = (None, f"a DSN does not carry it and {where}; the clearance is used ({rules.clearance:g} mm unless set)")
    return out


def undetected(found: dict, settings: "Settings | None" = None) -> list[str]:
    """One line per rule the board does not give and ``settings`` (if given) do not set either."""
    labels = {"trace_width": "trace width", "clearance": "clearance", "via_diameter": "via diameter",
              "via_drill": "via drill", "edge_clearance": "copper to board edge clearance"}
    return [f"{labels[name]} not detected: {text}" for name, (value, text) in found.items()
            if value is None and (settings is None or getattr(settings, name) <= 0)]


def default_path() -> str:
    """``settings.json`` beside the program: next to ``main.py`` when run from
    source, next to the application (in the folder that holds WeaveEngine.app
    or the executable) when packaged, so the app and its settings travel
    together. Not inside the .app bundle itself: that would break its signature
    and be thrown away by the next build. If that folder cannot be written to
    (an app in /Applications, say), the user's configuration folder is used."""
    if not getattr(sys, "frozen", False):
        return os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "settings.json")
    here = os.path.dirname(os.path.abspath(sys.executable))
    if sys.platform == "darwin" and ".app/Contents/MacOS" in here + "/":
        here = os.path.dirname(here.split(".app/Contents/MacOS")[0])  # the folder containing the .app
    beside = os.path.join(here, "settings.json")
    if os.path.exists(beside) or os.access(here, os.W_OK):
        return beside
    base = (os.path.expanduser("~/Library/Application Support") if sys.platform == "darwin"
            else os.environ.get("APPDATA") or os.environ.get("XDG_CONFIG_HOME") or os.path.expanduser("~/.config"))
    return os.path.join(base, "WeaveEngine", "settings.json")


def cost_params(settings: Settings, pmap, layers=None) -> CostParams:
    return CostParams.for_map(pmap, **settings.cost_overrides(layers))
